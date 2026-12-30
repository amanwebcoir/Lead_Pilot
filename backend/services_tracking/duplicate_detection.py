"""
Phase 2: Advanced Duplicate Detection

Uses multiple signals to detect duplicates:
- Google Maps Place ID (strongest)
- Normalized business name + address
- Normalized email address
- Normalized phone number
- Website domain

Avoids false positives from shared resources (domain, phone, etc.)
"""

from __future__ import annotations

from urllib.parse import urlparse

from sqlalchemy import func, or_, select, and_

from backend.core.db import Lead, Session
from backend.services_tracking.lead_quality import normalize_email, normalize_phone


def _normalize_domain(website: str) -> str:
    """Extract normalized domain from website URL."""
    if not website or not website.strip():
        return ""
    try:
        if "://" not in website:
            website = f"http://{website}"
        parsed = urlparse(website)
        domain = parsed.netloc.lower()
        # Remove common prefixes
        for prefix in ("www.", "mail.", "smtp."):
            if domain.startswith(prefix):
                domain = domain[len(prefix):]
        return domain
    except Exception:
        return ""


def find_duplicate_by_place_id(
    campaign_id: int,
    place_id: str,
    session: Session | None = None,
) -> Lead | None:
    """
    Check for duplicate by Google Maps Place ID (strongest signal).
    
    Returns the matching lead if found, else None.
    
    Args:
        campaign_id: Campaign to search within
        place_id: Place ID to look for
        session: Optional existing session (if None, creates a new one)
    """
    if not place_id or not place_id.strip():
        return None
    
    should_close = False
    if session is None:
        session = Session()
        should_close = True
    
    try:
        return session.scalar(
            select(Lead).where(
                Lead.campaign_id == campaign_id,
                Lead.place_id == place_id.strip(),
            )
        )
    finally:
        if should_close:
            session.close()


def find_duplicate_by_name_address(
    campaign_id: int,
    business_name: str,
    address: str,
    session: Session | None = None,
) -> Lead | None:
    """
    Check for duplicate by normalized business name + address.
    
    Less reliable than Place ID but useful when Place ID is unavailable.
    
    Args:
        campaign_id: Campaign to search within
        business_name: Business name to match
        address: Address to match
        session: Optional existing session (if None, creates a new one)
    """
    if not business_name or not business_name.strip():
        return None
    
    name_normalized = business_name.strip().lower()
    addr_normalized = (address or "").strip().lower()
    
    should_close = False
    if session is None:
        session = Session()
        should_close = True
    
    try:
        return session.scalar(
            select(Lead).where(
                Lead.campaign_id == campaign_id,
                func.lower(func.trim(Lead.business_name)) == name_normalized,
                func.lower(func.trim(Lead.address)) == addr_normalized,
            )
        )
    finally:
        if should_close:
            session.close()


def find_duplicate_by_email(
    campaign_id: int,
    email: str,
    session: Session | None = None,
) -> Lead | None:
    """
    Check for duplicate by normalized email.
    
    Less reliable - multiple businesses can share email or email can be generic.
    
    Args:
        campaign_id: Campaign to search within
        email: Email to match
        session: Optional existing session (if None, creates a new one)
    """
    clean_email = normalize_email(email)
    if not clean_email:
        return None
    
    should_close = False
    if session is None:
        session = Session()
        should_close = True
    
    try:
        return session.scalar(
            select(Lead).where(
                Lead.campaign_id == campaign_id,
                func.lower(func.trim(Lead.email)) == clean_email,
            )
        )
    finally:
        if should_close:
            session.close()


def find_duplicate_by_phone(
    campaign_id: int,
    phone: str,
    session: Session | None = None,
) -> Lead | None:
    """
    Check for duplicate by normalized phone.
    
    Less reliable - shared business lines, switching providers, etc.
    
    Args:
        campaign_id: Campaign to search within
        phone: Phone to match
        session: Optional existing session (if None, creates a new one)
    """
    clean_phone = normalize_phone(phone)
    if not clean_phone:
        return None
    
    should_close = False
    if session is None:
        session = Session()
        should_close = True
    
    try:
        return session.scalar(
            select(Lead).where(
                Lead.campaign_id == campaign_id,
                func.lower(func.trim(Lead.phone)) == clean_phone,
            )
        )
    finally:
        if should_close:
            session.close()


def find_duplicate_by_domain(
    campaign_id: int,
    website: str,
    session: Session | None = None,
) -> Lead | None:
    """
    Check for duplicate by website domain.
    
    Weak signal - multiple businesses can share domain, franchises, etc.
    Should not be used alone to mark as duplicate.
    
    Args:
        campaign_id: Campaign to search within
        website: Website URL to extract domain from
        session: Optional existing session (if None, creates a new one)
    """
    domain = _normalize_domain(website)
    if not domain:
        return None
    
    should_close = False
    if session is None:
        session = Session()
        should_close = True
    
    try:
        return session.scalar(
            select(Lead).where(
                Lead.campaign_id == campaign_id,
                func.lower(func.trim(Lead.website)).like(f"%{domain}%"),
            )
        )
    finally:
        if should_close:
            session.close()


def detect_duplicate_comprehensive(
    campaign_id: int,
    place_id: str = "",
    business_name: str = "",
    address: str = "",
    email: str = "",
    phone: str = "",
    website: str = "",
    session: Session | None = None,
) -> tuple[Lead | None, str]:
    """
    Detect duplicate using multiple signals in priority order.
    
    Returns:
        (matching_lead, signal_used) if duplicate found
        (None, "") if not a duplicate
    
    Signal priority:
    1. Place ID (strongest, most reliable)
    2. Name + Address (good when both present)
    3. Email (weaker, can be shared)
    4. Phone (weaker, can be shared)
    5. Domain (weakest, avoid false positives)
    
    Args:
        campaign_id: Campaign to search within
        place_id: Google Maps Place ID
        business_name: Business name
        address: Business address
        email: Contact email
        phone: Contact phone
        website: Business website
        session: Optional existing session (if None, creates new ones for each lookup)
    """
    
    # Signal 1: Place ID (strongest)
    if place_id and place_id.strip():
        dup = find_duplicate_by_place_id(campaign_id, place_id, session)
        if dup:
            return dup, f"place_id:{place_id}"
    
    # Signal 2: Name + Address (good combination)
    if business_name and address:
        dup = find_duplicate_by_name_address(campaign_id, business_name, address, session)
        if dup:
            return dup, f"name_address:{business_name}|{address}"
    
    # Signal 3: Email (weaker, can be shared)
    if email:
        dup = find_duplicate_by_email(campaign_id, email, session)
        if dup and dup.email and dup.email.strip():
            # Additional check: email must be specific (not generic/shared)
            # If name/address match too, it's likely a duplicate
            if business_name and address and dup.business_name and dup.address:
                name_similar = (
                    business_name.strip().lower() in dup.business_name.strip().lower() or
                    dup.business_name.strip().lower() in business_name.strip().lower()
                )
                if name_similar:
                    return dup, f"email_with_similar_name:{email}"
    
    # Signal 4: Phone (weaker, can be shared)
    if phone:
        dup = find_duplicate_by_phone(campaign_id, phone, session)
        if dup and dup.phone and dup.phone.strip():
            # Similar name/address check
            if business_name and address and dup.business_name and dup.address:
                name_similar = (
                    business_name.strip().lower() in dup.business_name.strip().lower() or
                    dup.business_name.strip().lower() in business_name.strip().lower()
                )
                if name_similar:
                    return dup, f"phone_with_similar_name:{phone}"
    
    # Signal 5: Domain (weakest, avoid false positives)
    # Only use if other signals are weak and name matches well
    if website and business_name:
        dup_domain = find_duplicate_by_domain(campaign_id, website, session)
        if dup_domain and dup_domain.business_name:
            # Check for name similarity to avoid false positives
            name_normalized = business_name.strip().lower()
            dup_name_normalized = dup_domain.business_name.strip().lower()
            if name_normalized == dup_name_normalized:
                return dup_domain, f"domain_exact_name:{website}"
    
    return None, ""


def get_duplicate_summary(campaign_id: int) -> dict:
    """
    Get summary of duplicate detection patterns in a campaign.
    """
    with Session() as s:
        # Leads with duplicate place_ids
        place_id_dups = s.query(
            func.count(Lead.id)
        ).filter(
            Lead.campaign_id == campaign_id,
            Lead.place_id != "",
        ).group_by(
            Lead.place_id
        ).having(
            func.count(Lead.id) > 1
        ).count()
        
        # Leads with duplicate email (non-empty)
        email_dups = s.query(
            func.count(Lead.id)
        ).filter(
            Lead.campaign_id == campaign_id,
            Lead.email != "",
        ).group_by(
            func.lower(func.trim(Lead.email))
        ).having(
            func.count(Lead.id) > 1
        ).count()
        
        # Leads with duplicate phone (non-empty)
        phone_dups = s.query(
            func.count(Lead.id)
        ).filter(
            Lead.campaign_id == campaign_id,
            Lead.phone != "",
        ).group_by(
            func.lower(func.trim(Lead.phone))
        ).having(
            func.count(Lead.id) > 1
        ).count()
        
        return {
            "place_id_duplicate_groups": place_id_dups,
            "email_duplicate_groups": email_dups,
            "phone_duplicate_groups": phone_dups,
        }
