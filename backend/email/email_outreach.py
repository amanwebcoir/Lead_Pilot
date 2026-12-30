"""
Email outreach orchestration for LeadPilot.

Handles:
- Creating email campaigns from leads with AI-generated content
- Queueing emails for delivery
- Tracking campaign performance
- Generating outreach emails with AI
"""

from datetime import datetime, timezone
from typing import Tuple, List, Dict, Optional

from sqlalchemy import func, and_, or_
from sqlalchemy.exc import IntegrityError

from backend.core.db import Session, Lead, Campaign
from backend.email.email_models import EmailCampaign, EmailQueue, EmailLog
from backend.email.email_sender import get_next_eligible_sender, send_email_via_sender, mark_sender_cooldown
from backend.email.email_queue import process_email, get_pending_campaign_emails
from backend.services_tracking.lead_quality import normalize_email


def _utcnow() -> datetime:
    """Get current UTC datetime without tzinfo (for SQLAlchemy compatibility)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def get_campaign_leads_with_intelligence(campaign_id: int) -> List[Dict]:
    """
    Get leads from a campaign along with their intelligence data.
    
    Returns:
        List of lead dicts with intelligence info
    """
    with Session() as s:
        leads = (
            s.query(Lead)
            .filter(Lead.campaign_id == campaign_id)
            .order_by(Lead.id.desc())
            .all()
        )
        
        return [
            {
                "id": lead.id,
                "name": lead.business_name,
                "email": lead.email,
                "phone": lead.phone,
                "website": lead.website,
                "category": lead.category,
                "address": lead.address,
                "has_email": bool(lead.email),
                "has_intelligence": bool(lead.pain_points or lead.recommendations),
                "score": lead.score,
                "status": lead.status,
            }
            for lead in leads
        ]


def get_outreach_email_campaign_id(source_campaign_id: int) -> Optional[int]:
    """
    Get the email campaign ID associated with a source lead campaign.
    
    Returns:
        Email campaign ID or None
    """
    with Session() as s:
        email_campaign = (
            s.query(EmailCampaign)
            .filter(EmailCampaign.source_campaign_id == source_campaign_id)
            .first()
        )
        return email_campaign.id if email_campaign else None


def get_queued_lead_ids(source_campaign_id: int) -> set[int]:
    """
    Get IDs of leads already queued for email in this campaign.
    
    Returns:
        Set of lead IDs
    """
    email_campaign_id = get_outreach_email_campaign_id(source_campaign_id)
    if not email_campaign_id:
        return set()
    
    with Session() as s:
        queued_lead_ids = (
            s.query(EmailQueue.lead_id)
            .filter(EmailQueue.campaign_id == email_campaign_id)
            .all()
        )
        return {lid[0] for lid in queued_lead_ids if lid[0]}


def auto_generate_email_for_lead(lead: Dict) -> Tuple[bool, str, str]:
    """
    Auto-generate email subject and body for a lead.
    
    Args:
        lead: Lead dict with intelligence data
    
    Returns:
        (success, subject_or_error, body)
    """
    # This is a placeholder - in real usage, would call AI
    business_name = lead.get("name", "")
    category = lead.get("category", "")
    
    if not business_name:
        return False, "No business name", ""
    
    subject = f"Partnership Opportunity for {business_name} - {category} Services"
    body = f"""Hi {business_name},

I noticed your business in {category} and thought this partnership opportunity might be relevant to you.

We help businesses like yours improve their online presence and generate more leads.

Would you be open to a brief 15-minute call to explore how we could help?

Best regards"""
    
    return True, subject, body


def create_email_campaign_from_leads(
    campaign_name: str,
    source_campaign_id: int,
    emails: List[Dict],  # [{"lead_id": id, "subject": str, "body": str}, ...]
) -> Tuple[bool, int, str]:
    """
    Create an email campaign and queue emails for delivery.
    
    Args:
        campaign_name: Name for the email campaign
        source_campaign_id: ID of the source lead campaign
        emails: List of email dicts with lead_id, subject, body
    
    Returns:
        (success, num_queued, error_message)
    """
    if not emails:
        return False, 0, "No emails to queue"
    
    try:
        with Session() as s:
            # Check if email campaign already exists
            existing = (
                s.query(EmailCampaign)
                .filter(EmailCampaign.source_campaign_id == source_campaign_id)
                .first()
            )
            
            if existing:
                email_campaign = existing
            else:
                # Create new email campaign
                email_campaign = EmailCampaign(
                    name=f"{campaign_name} - Outreach",
                    source_campaign_id=source_campaign_id,
                    status="active",
                )
                s.add(email_campaign)
                s.flush()  # Get the ID
            
            now = _utcnow()
            queued_count = 0
            skipped_count = 0
            no_email_count = 0
            processed_lead_ids = set()
            
            # Queue each email
            for email_data in emails:
                lead_id = email_data.get("lead_id")
                recipient_email = email_data.get("recipient_email")
                subject = email_data.get("subject", "")
                body = email_data.get("body", "")
                if not lead_id or lead_id in processed_lead_ids:
                    skipped_count += 1
                    continue
                processed_lead_ids.add(lead_id)
                already_queued = (
                    s.query(EmailQueue.id)
                    .filter(
                        EmailQueue.campaign_id == email_campaign.id,
                        EmailQueue.lead_id == lead_id,
                    )
                    .first()
                )
                if already_queued:
                    skipped_count += 1
                    continue
                
                lead = s.query(Lead).filter(Lead.id == lead_id).first()
                if not lead:
                    skipped_count += 1
                    continue
                lead_email = normalize_email(lead.email)
                if not lead_email:
                    no_email_count += 1
                    continue
                recipient_email = normalize_email(recipient_email) if recipient_email else lead_email
                if not recipient_email or recipient_email != lead_email:
                    skipped_count += 1
                    continue
                
                # Create queue entry
                try:
                    with s.begin_nested():
                        s.add(
                            EmailQueue(
                                campaign_id=email_campaign.id,
                                lead_id=lead_id,
                                recipient_email=recipient_email,
                                subject=subject,
                                body=body,
                                status="pending",
                                attempt_count=0,
                                max_attempts=5,
                                created_at=now,
                            )
                        )
                        s.flush()
                    queued_count += 1
                except IntegrityError:
                    skipped_count += 1
            
            # Update campaign counts
            s.flush()
            email_campaign.total_leads += len(emails)
            email_campaign.queued_count += queued_count
            email_campaign.skipped_count += skipped_count
            email_campaign.no_email_count += no_email_count
            s.commit()
            
            return True, queued_count, ""
    
    except Exception as e:
        return False, 0, str(e)


def send_queued_campaign_emails(source_campaign_id: int, batch_size: int = 20) -> Dict:
    """
    Send all pending emails for a campaign.
    
    Returns:
        Dict with sent, failed, errors
    """
    batch_size = min(max(int(batch_size), 1), 100)
    email_campaign_id = get_outreach_email_campaign_id(source_campaign_id)
    if not email_campaign_id:
        return {
            "success": False,
            "complete": False,
            "processed": 0,
            "sent": 0,
            "failed": 0,
            "remaining": 0,
            "errors": ["No email campaign found"],
        }
    
    try:
        pending_emails = get_pending_campaign_emails(email_campaign_id, batch_size)
        sent = 0
        failed = 0
        errors = []
        for email_data in pending_emails:
            success, message = process_email(email_data)
            if success:
                sent += 1
            else:
                failed += 1
                errors.append(f"Queue item {email_data['id']}: {message}")

        with Session() as s:
            remaining = (
                s.query(func.count(EmailQueue.id))
                .filter(
                    EmailQueue.campaign_id == email_campaign_id,
                    EmailQueue.status.in_(
                        [
                            "pending",
                            "processing",
                            "retry_scheduled",
                            "quota_deferred",
                            "outcome_unknown",
                        ]
                    ),
                )
                .scalar()
                or 0
            )
        if not pending_emails and remaining:
            errors.append(
                "No eligible queue items were processed; the campaign may be paused "
                "or a scheduled retry may not yet be due."
            )
        return {
            "success": failed == 0 and (bool(pending_emails) or remaining == 0),
            "complete": remaining == 0,
            "processed": len(pending_emails),
            "sent": sent,
            "failed": failed,
            "remaining": remaining,
            "batch_size": batch_size,
            "errors": errors[:10],
        }
    
    except Exception as e:
        return {
            "success": False,
            "complete": False,
            "processed": 0,
            "sent": 0,
            "failed": 0,
            "remaining": 0,
            "errors": [f"Queue processing failed: {type(e).__name__}"],
        }


def get_campaign_email_stats(source_campaign_id: int) -> Dict:
    """
    Get email statistics for a campaign.
    
    Returns:
        Dict with sent, failed, pending, suppressed counts
    """
    try:
        with Session() as s:
            total_leads = (
                s.query(func.count(Lead.id))
                .filter(Lead.campaign_id == source_campaign_id)
                .scalar()
                or 0
            )
            without_email = (
                s.query(func.count(Lead.id))
                .filter(
                    Lead.campaign_id == source_campaign_id,
                    or_(Lead.email.is_(None), func.trim(Lead.email) == ""),
                )
                .scalar()
                or 0
            )

        email_campaign_id = get_outreach_email_campaign_id(source_campaign_id)
        if not email_campaign_id:
            return {
                "sent": 0,
                "failed": 0,
                "pending": 0,
                "processing": 0,
                "cancelled": 0,
                "retry_scheduled": 0,
                "quota_deferred": 0,
                "outcome_unknown": 0,
                "queued": 0,
                "skipped": 0,
                "without_email": without_email,
                "total_leads": total_leads,
            }
        
        with Session() as s:
            queue_counts = (
                s.query(
                    EmailQueue.status,
                    func.count(EmailQueue.id),
                )
                .filter(EmailQueue.campaign_id == email_campaign_id)
                .group_by(EmailQueue.status)
                .all()
            )
            
            stats = {
                "sent": 0,
                "failed": 0,
                "pending": 0,
                "processing": 0,
                "cancelled": 0,
                "retry_scheduled": 0,
                "quota_deferred": 0,
                "outcome_unknown": 0,
            }
            
            for status, count in queue_counts:
                if status in stats:
                    stats[status] = count
            
            # Get detailed metrics
            today = _utcnow().date()
            sent_today = (
                s.query(func.count(EmailLog.id))
                .filter(
                    EmailLog.campaign_id == email_campaign_id,
                    EmailLog.status == "sent",
                    func.date(EmailLog.created_at) == today,
                )
                .scalar()
                or 0
            )
            
            stats["sent_today"] = sent_today
            campaign_counts = (
                s.query(
                    EmailCampaign.queued_count,
                    EmailCampaign.skipped_count,
                    EmailCampaign.no_email_count,
                    EmailCampaign.total_leads,
                )
                .filter(EmailCampaign.id == email_campaign_id)
                .first()
            )
            stats["queued"] = (
                stats["pending"]
                + stats["processing"]
                + stats["retry_scheduled"]
                + stats["quota_deferred"]
                + stats["outcome_unknown"]
            )
            stats["skipped"] = campaign_counts.skipped_count if campaign_counts else 0
            stats["without_email"] = without_email
            stats["total_leads"] = total_leads
            stats["total_logs"] = (
                s.query(func.count(EmailLog.id))
                .filter(EmailLog.campaign_id == email_campaign_id)
                .scalar()
                or 0
            )
            
            return stats
    
    except Exception as e:
        return {
            "error": str(e),
            "sent": 0,
            "failed": 0,
            "pending": 0,
            "processing": 0,
            "cancelled": 0,
            "retry_scheduled": 0,
            "quota_deferred": 0,
            "outcome_unknown": 0,
            "queued": 0,
            "skipped": 0,
            "without_email": 0,
            "total_leads": 0,
        }
