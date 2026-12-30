"""
Phase 2: Rejected Lead Tracking

Tracks why leads are rejected (invalid contact, duplicates, etc.)
to avoid re-rejecting the same lead during replayed scraping.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

from sqlalchemy import func, select

from backend.core.db import Lead, RejectedLead, ScrapeJob, Session


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _hash_lead_data(source_data: dict) -> str:
    """Create deterministic hash of lead source data."""
    normalized = {
        "business_name": (source_data.get("business_name") or "").strip().lower(),
        "email": (source_data.get("email") or "").strip().lower(),
        "phone": (source_data.get("phone") or "").strip(),
        "address": (source_data.get("address") or "").strip().lower(),
        "place_id": (source_data.get("place_id") or "").strip(),
    }
    data_str = json.dumps(normalized, sort_keys=True)
    return hashlib.sha256(data_str.encode()).hexdigest()


def track_rejected_lead(
    campaign_id: int,
    source_data: dict,
    rejection_reason: str,
    rejection_category: str = "unknown",
    invalid_email: str = "",
    invalid_phone: str = "",
    duplicate_of_lead_id: int | None = None,
    scrape_job_id: int | None = None,
    session: Session | None = None,
) -> bool:
    """
    Record a rejected lead to avoid re-rejecting it on replayed scraping.
    
    Args:
        campaign_id: Campaign this lead was rejected from
        source_data: Original lead data dict
        rejection_reason: Human-readable rejection reason
        rejection_category: Category (contact_validation, duplicate, incomplete, etc.)
        invalid_email: If contact validation failed, store the invalid email
        invalid_phone: If contact validation failed, store the invalid phone
        duplicate_of_lead_id: If duplicate, ID of the lead it matched
        scrape_job_id: Which scrape job discovered this lead
        session: Optional existing session (if None, creates a new one and commits)
    
    Returns:
        True if successfully recorded, False if already recorded with same hash
    """
    validation_hash = _hash_lead_data(source_data)
    
    should_close = False
    if session is None:
        session = Session()
        should_close = True
    
    try:
        # Check if already rejected with same data
        existing = session.scalar(
            select(RejectedLead).where(
                RejectedLead.campaign_id == campaign_id,
                RejectedLead.validation_hash == validation_hash,
            )
        )
        if existing:
            return False
        
        # Record rejection
        rejected = RejectedLead(
            campaign_id=campaign_id,
            source_data_json=json.dumps(source_data),
            rejection_reason=rejection_reason[:200],
            rejection_category=rejection_category[:50],
            invalid_email=invalid_email[:220],
            invalid_phone=invalid_phone[:80],
            duplicate_of_lead_id=duplicate_of_lead_id,
            scrape_job_id=scrape_job_id,
            validation_hash=validation_hash,
        )
        session.add(rejected)
        if should_close:
            # Only commit if we own the session
            session.commit()
        # If not should_close, let the caller handle commit
        return True
    finally:
        if should_close:
            session.close()


def was_lead_rejected(campaign_id: int, source_data: dict) -> tuple[bool, str]:
    """
    Check if this lead data was already rejected in this campaign.
    
    Returns:
        (was_rejected, reason)
    """
    validation_hash = _hash_lead_data(source_data)
    
    with Session() as s:
        rejected = s.scalar(
            select(RejectedLead).where(
                RejectedLead.campaign_id == campaign_id,
                RejectedLead.validation_hash == validation_hash,
            )
        )
        if rejected:
            return True, rejected.rejection_reason
        return False, ""


def get_rejection_summary(campaign_id: int) -> dict:
    """Get summary of rejections for a campaign."""
    with Session() as s:
        total_rejected = s.query(func.count(RejectedLead.id)).filter(
            RejectedLead.campaign_id == campaign_id
        ).scalar() or 0
        
        by_category = s.query(
            RejectedLead.rejection_category,
            func.count(RejectedLead.id),
        ).filter(
            RejectedLead.campaign_id == campaign_id
        ).group_by(
            RejectedLead.rejection_category
        ).all()
        
        return {
            "total_rejected": total_rejected,
            "by_category": {cat: count for cat, count in by_category},
        }


def clear_rejections_for_scrape(scrape_job_id: int) -> int:
    """
    Clear rejection records from a specific scrape job.
    
    Used when retrying a scrape with fresh criteria.
    """
    with Session() as s:
        result = s.query(RejectedLead).filter(
            RejectedLead.scrape_job_id == scrape_job_id
        ).delete(synchronize_session=False)
        s.commit()
        return result
