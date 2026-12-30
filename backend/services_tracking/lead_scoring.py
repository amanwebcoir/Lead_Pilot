"""
Phase 2: Lead Quality Scoring System

Implements transparent, deterministic scoring from 0-100 based on:
- Contact validity (email/phone): 25 points
- Business/service relevance: 25 points  
- Website/business information: 20 points
- Potential service opportunity: 20 points
- Data completeness: 10 points

Total: 100 points
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from backend.services_tracking.lead_quality import normalize_email, normalize_phone


def _hash_lead_data(source_data: dict) -> str:
    """Create deterministic hash of lead source data for duplicate prevention."""
    normalized = {
        "business_name": (source_data.get("business_name") or "").strip().lower(),
        "email": normalize_email(source_data.get("email", "")),
        "phone": normalize_phone(source_data.get("phone", "")),
        "address": (source_data.get("address") or "").strip().lower(),
        "place_id": (source_data.get("place_id") or "").strip(),
        "website": (source_data.get("website") or "").strip().lower(),
    }
    data_str = json.dumps(normalized, sort_keys=True)
    return hashlib.sha256(data_str.encode()).hexdigest()


def score_contact_validity(email: str, phone: str) -> tuple[int, str]:
    """
    Score contact validity: 25 points max
    
    - Valid email + valid phone: 25 points (complete)
    - Valid email only: 20 points (acceptable)
    - Valid phone only: 20 points (acceptable)
    - Both missing/invalid: 0 points (rejected elsewhere)
    """
    clean_email = normalize_email(email)
    clean_phone = normalize_phone(phone)
    
    has_email = bool(clean_email)
    has_phone = bool(clean_phone)
    
    if has_email and has_phone:
        return 25, "Valid email and phone"
    elif has_email:
        return 20, "Valid email only"
    elif has_phone:
        return 20, "Valid phone only"
    else:
        return 0, "No valid contact"


def score_business_relevance(
    business_name: str,
    category: str,
    website: str,
) -> tuple[int, str]:
    """
    Score business/service relevance: 25 points max
    
    Heuristic assessment based on data presence and quality indicators.
    """
    score = 0
    notes = []
    
    # Business name: 10 points
    if business_name and len(business_name.strip()) >= 3:
        score += 10
        notes.append("Business name present")
    
    # Category: 10 points
    if category and len(category.strip()) >= 3:
        score += 10
        notes.append("Category specified")
    
    # Website presence: 5 bonus points
    if website and website.strip() and "://" in website:
        score += 5
        notes.append("Website present")
    
    return min(score, 25), " | ".join(notes) if notes else "Limited business information"


def score_website_info(
    website: str,
    email: str,
    phone: str,
) -> tuple[int, str]:
    """
    Score website and business information: 20 points max
    
    Indicates data completeness around online presence.
    """
    score = 0
    notes = []
    
    # Website present: 10 points
    if website and website.strip() and "://" in website:
        score += 10
        notes.append("Has website")
    
    # Website + contact: 10 bonus points
    clean_email = normalize_email(email)
    clean_phone = normalize_phone(phone)
    if website and website.strip() and (clean_email or clean_phone):
        score += 10
        notes.append("Website with contact")
    
    return min(score, 20), " | ".join(notes) if notes else "No website information"


def score_service_opportunity(
    email: str,
    phone: str,
    website: str,
    address: str,
) -> tuple[int, str]:
    """
    Score service opportunity: 20 points max
    
    Likelihood that this lead represents a real business opportunity.
    """
    score = 0
    notes = []
    
    clean_email = normalize_email(email)
    clean_phone = normalize_phone(phone)
    
    # Multiple contact methods: 10 points
    contact_methods = sum([bool(clean_email), bool(clean_phone), bool(website and "://" in website)])
    if contact_methods >= 2:
        score += 10
        notes.append(f"Multiple contact methods ({contact_methods})")
    elif contact_methods == 1:
        score += 5
        notes.append("Single contact method")
    
    # Physical address: 10 points
    if address and len(address.strip()) >= 5:
        score += 10
        notes.append("Physical address present")
    
    return min(score, 20), " | ".join(notes) if notes else "Limited opportunity signals"


def score_data_completeness(
    email: str,
    phone: str,
    website: str,
    address: str,
    business_name: str,
    category: str,
    rating: float,
    reviews: int,
    place_id: str,
) -> tuple[int, str]:
    """
    Score data completeness: 10 points max
    
    How complete is the lead profile.
    """
    fields_present = sum([
        bool(email),
        bool(phone),
        bool(website),
        bool(address),
        bool(business_name),
        bool(category),
        bool(place_id),
        rating > 0,
        reviews > 0,
    ])
    
    total_fields = 9
    score = int((fields_present / total_fields) * 10)
    
    return min(score, 10), f"{fields_present}/{total_fields} fields present"


def calculate_lead_score(
    email: str = "",
    phone: str = "",
    business_name: str = "",
    category: str = "",
    website: str = "",
    address: str = "",
    rating: float = 0.0,
    reviews: int = 0,
    place_id: str = "",
) -> tuple[int, dict[str, Any]]:
    """
    Calculate overall lead quality score (0-100).
    
    Returns:
        (overall_score, breakdown_dict)
    
    breakdown_dict contains:
    {
        "contact_validity": {"score": 20, "notes": "..."},
        "business_relevance": {"score": 25, "notes": "..."},
        "website_info": {"score": 15, "notes": "..."},
        "service_opportunity": {"score": 18, "notes": "..."},
        "data_completeness": {"score": 8, "notes": "..."},
        "overall": {"score": 86, "category": "High Quality"}
    }
    """
    contact_score, contact_notes = score_contact_validity(email, phone)
    business_score, business_notes = score_business_relevance(business_name, category, website)
    website_score, website_notes = score_website_info(website, email, phone)
    opportunity_score, opportunity_notes = score_service_opportunity(email, phone, website, address)
    completeness_score, completeness_notes = score_data_completeness(
        email, phone, website, address, business_name, category, rating, reviews, place_id
    )
    
    overall_score = (
        contact_score +
        business_score +
        website_score +
        opportunity_score +
        completeness_score
    )
    
    # Categorize overall score
    if overall_score >= 80:
        category = "High Quality"
    elif overall_score >= 60:
        category = "Good"
    elif overall_score >= 40:
        category = "Average"
    else:
        category = "Low Quality"
    
    breakdown = {
        "contact_validity": {
            "score": contact_score,
            "max_score": 25,
            "notes": contact_notes,
        },
        "business_relevance": {
            "score": business_score,
            "max_score": 25,
            "notes": business_notes,
        },
        "website_info": {
            "score": website_score,
            "max_score": 20,
            "notes": website_notes,
        },
        "service_opportunity": {
            "score": opportunity_score,
            "max_score": 20,
            "notes": opportunity_notes,
        },
        "data_completeness": {
            "score": completeness_score,
            "max_score": 10,
            "notes": completeness_notes,
        },
        "overall": {
            "score": overall_score,
            "max_score": 100,
            "category": category,
        },
    }
    
    return overall_score, breakdown


def categorize_score(score: int) -> str:
    """Categorize a numerical score."""
    if score >= 80:
        return "High Quality"
    elif score >= 60:
        return "Good"
    elif score >= 40:
        return "Average"
    else:
        return "Low Quality"
