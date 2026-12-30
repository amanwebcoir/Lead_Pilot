"""
Phase 2: Lead Score Backfill - Safely calculate and store quality scores for existing leads.

Features:
- Idempotent processing: safe to rerun without duplicating records
- Batch processing: memory-efficient for large lead counts
- Progress tracking: monitor backfill progress
- Duplicate prevention: check for existing scores before creating new ones
- Verification: confirm all qualified leads now have scores
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import and_, or_, select, func, text

from backend.core.db import Lead, LeadQualityScore, Session
from backend.services_tracking.lead_quality import validate_lead_contact
from backend.services_tracking.lead_scoring import calculate_lead_score

logger = logging.getLogger(__name__)


class BackfillProgress:
    """Track backfill progress and statistics."""

    def __init__(self):
        self.total_leads = 0
        self.processed = 0
        self.created_scores = 0
        self.skipped_existing = 0
        self.invalid_leads = 0
        self.errors = 0
        self.error_details: list[dict] = []
        self.started_at: datetime | None = None
        self.finished_at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize progress to dictionary."""
        elapsed = None
        if self.started_at:
            end = self.finished_at or datetime.now(timezone.utc)
            elapsed = (end - self.started_at).total_seconds()

        return {
            "total_leads": self.total_leads,
            "processed": self.processed,
            "created_scores": self.created_scores,
            "skipped_existing": self.skipped_existing,
            "invalid_leads": self.invalid_leads,
            "errors": self.errors,
            "error_details": self.error_details[-10:],  # Last 10 errors
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
            "elapsed_seconds": elapsed,
            "percent_complete": int((self.processed / max(1, self.total_leads)) * 100),
        }


def get_backfill_status() -> dict[str, Any]:
    """Get current backfill status without running the backfill."""
    with Session() as s:
        total_leads = s.scalar(select(func.count(Lead.id)))
        leads_with_scores = s.scalar(
            select(func.count(Lead.id)).where(
                Lead.id.in_(select(LeadQualityScore.lead_id))
            )
        )
        leads_without_scores = total_leads - leads_with_scores

        # Check for leads missing scores that have valid contacts
        qualified_without_scores = s.scalar(
            select(func.count(Lead.id)).where(
                and_(
                    ~Lead.id.in_(select(LeadQualityScore.lead_id)),
                    or_(
                        Lead.email != "",
                        Lead.phone != "",
                    ),
                )
            )
        )

        return {
            "total_leads": total_leads,
            "leads_with_scores": leads_with_scores,
            "leads_without_scores": leads_without_scores,
            "qualified_without_scores": qualified_without_scores,
            "percent_scored": int((leads_with_scores / max(1, total_leads)) * 100),
        }


def backfill_lead_scores(
    batch_size: int = 100,
    max_batches: int | None = None,
    skip_existing: bool = True,
) -> BackfillProgress:
    """
    Backfill lead quality scores for existing leads.

    Args:
        batch_size: Number of leads to process per batch
        max_batches: Maximum number of batches to process (None = all)
        skip_existing: If True, skip leads that already have scores (idempotent)

    Returns:
        BackfillProgress with statistics and results
    """
    progress = BackfillProgress()
    progress.started_at = datetime.now(timezone.utc)

    try:
        with Session() as s:
            # Count total leads to process
            total_query = select(func.count(Lead.id))
            if skip_existing:
                total_query = total_query.where(
                    ~Lead.id.in_(select(LeadQualityScore.lead_id))
                )
            progress.total_leads = s.scalar(total_query) or 0

            if progress.total_leads == 0:
                logger.info("No leads to backfill (all have scores or none exist)")
                progress.finished_at = datetime.utcnow()
                return progress

            logger.info(f"Starting backfill of {progress.total_leads} leads in batches of {batch_size}")

            batch_count = 0
            offset = 0

            while offset < progress.total_leads:
                # Check batch limit
                if max_batches is not None and batch_count >= max_batches:
                    logger.info(f"Reached max batches limit ({max_batches})")
                    break

                # Fetch batch of leads
                query = select(Lead).order_by(Lead.id)
                if skip_existing:
                    query = query.where(
                        ~Lead.id.in_(select(LeadQualityScore.lead_id))
                    )
                query = query.offset(offset).limit(batch_size)

                leads_batch = s.scalars(query).all()
                if not leads_batch:
                    break

                # Process each lead in batch
                for lead in leads_batch:
                    try:
                        # Validate lead has valid contact
                        contact_check = validate_lead_contact(lead.email, lead.phone)
                        if not contact_check["valid"]:
                            progress.invalid_leads += 1
                            progress.processed += 1
                            continue

                        # Check if score already exists (extra safety check)
                        existing_score = s.scalar(
                            select(LeadQualityScore).where(
                                LeadQualityScore.lead_id == lead.id
                            )
                        )
                        if existing_score:
                            progress.skipped_existing += 1
                            progress.processed += 1
                            continue

                        # Calculate score
                        overall_score, breakdown = calculate_lead_score(
                            email=lead.email or "",
                            phone=lead.phone or "",
                            business_name=lead.business_name or "",
                            category=lead.category or "",
                            website=lead.website or "",
                            address=lead.address or "",
                            rating=lead.rating or 0.0,
                            reviews=lead.reviews or 0,
                            place_id=lead.place_id or "",
                        )

                        # Create score record
                        score_record = LeadQualityScore(
                            lead_id=lead.id,
                            overall_score=overall_score,
                            contact_validity_score=breakdown["contact_validity"]["score"],
                            business_relevance_score=breakdown["business_relevance"]["score"],
                            website_info_score=breakdown["website_info"]["score"],
                            service_opportunity_score=breakdown["service_opportunity"]["score"],
                            data_completeness_score=breakdown["data_completeness"]["score"],
                            score_breakdown_json=json.dumps(breakdown),
                            scoring_notes=f"Backfilled on {datetime.now(timezone.utc).isoformat()}",
                        )

                        s.add(score_record)
                        progress.created_scores += 1
                        progress.processed += 1

                    except Exception as e:
                        progress.errors += 1
                        progress.processed += 1
                        error_msg = f"Lead {lead.id}: {str(e)[:100]}"
                        logger.warning(error_msg)
                        progress.error_details.append({
                            "lead_id": lead.id,
                            "business_name": lead.business_name or "Unknown",
                            "error": str(e)[:100],
                        })

                # Commit batch
                try:
                    s.commit()
                    batch_count += 1
                    offset += batch_size
                    logger.info(
                        f"Processed batch {batch_count}: {progress.processed}/{progress.total_leads} "
                        f"({progress.created_scores} created, {progress.skipped_existing} skipped)"
                    )
                except Exception as e:
                    s.rollback()
                    logger.error(f"Batch commit failed: {e}")
                    progress.errors += 1
                    raise

    except Exception as e:
        logger.error(f"Backfill failed: {e}")
        progress.errors += 1
        raise
    finally:
        progress.finished_at = datetime.now(timezone.utc)

    logger.info(
        f"Backfill complete: {progress.created_scores} new scores, "
        f"{progress.skipped_existing} skipped, {progress.errors} errors"
    )
    return progress


def verify_backfill_coverage() -> dict[str, Any]:
    """
    Verify that all qualified leads now have quality scores.
    
    Returns dict with:
    {
        "all_qualified_scored": bool,
        "qualified_leads": int,
        "qualified_with_scores": int,
        "qualified_without_scores": int,
        "unscored_lead_ids": list[int],
    }
    """
    with Session() as s:
        # Find all leads with valid contact
        qualified_leads = s.scalars(
            select(Lead).where(
                or_(
                    Lead.email != "",
                    Lead.phone != "",
                )
            )
        ).all()

        qualified_with_scores = 0
        unscored_ids = []

        for lead in qualified_leads:
            score = s.scalar(
                select(LeadQualityScore).where(
                    LeadQualityScore.lead_id == lead.id
                )
            )
            if score:
                qualified_with_scores += 1
            else:
                unscored_ids.append(lead.id)

        total_qualified = len(qualified_leads)
        all_scored = len(unscored_ids) == 0

        return {
            "all_qualified_scored": all_scored,
            "qualified_leads": total_qualified,
            "qualified_with_scores": qualified_with_scores,
            "qualified_without_scores": len(unscored_ids),
            "unscored_lead_ids": unscored_ids[:100],  # First 100
            "unscored_count_total": len(unscored_ids),
        }


def cleanup_duplicate_scores(dry_run: bool = True) -> dict[str, int]:
    """
    Identify and report on any duplicate quality score records.
    
    This should not normally occur with idempotent backfill, but useful for detection.
    """
    with Session() as s:
        # Find leads with multiple score records (should not happen)
        duplicates = s.execute(
            text("""
                SELECT lead_id, COUNT(*) as cnt
                FROM lead_quality_scores
                GROUP BY lead_id
                HAVING COUNT(*) > 1
            """)
        ).all()

        duplicate_count = len(duplicates)

        records_to_delete = sum(max(0, count - 1) for _, count in duplicates)
        if duplicate_count > 0 and not dry_run:
            logger.warning(f"Found {duplicate_count} leads with duplicate quality scores")
            # Keep newest score, delete older ones
            for lead_id, _ in duplicates:
                records = s.scalars(
                    select(LeadQualityScore)
                    .where(LeadQualityScore.lead_id == lead_id)
                    .order_by(LeadQualityScore.created_at.desc())
                ).all()

                # Keep newest, delete rest
                for old_record in records[1:]:
                    s.delete(old_record)

            s.commit()

        return {
            "duplicate_leads": duplicate_count,
            "records_deleted": 0 if dry_run else records_to_delete,
            "records_would_delete": records_to_delete,
            "dry_run": dry_run,
        }
