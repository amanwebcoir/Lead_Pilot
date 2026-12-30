"""Pydantic schemas for all AI-generated structured outputs."""

from typing import Literal
from pydantic import BaseModel, Field

ReplyCategory = Literal[
    "Interested",
    "Not Interested",
    "Positive",
    "Negative",
    "Meeting Requested",
    "Out of Office",
    "Unclear",
]


class LeadIntelligenceOutput(BaseModel):
    """Structured business intelligence audit produced from verified site facts."""

    business_summary: str = Field(default="", description="Concise summary of what the business does.")
    industry: str = Field(default="", description="Inferred or verified industry category.")
    business_needs: list[str] = Field(default_factory=list, description="Likely business needs based on facts.")
    pain_points: list[str] = Field(default_factory=list, description="Observable pain points from audit checks.")
    sales_opportunities: list[str] = Field(default_factory=list, description="Concrete sales opportunities.")
    recommendations: list[str] = Field(default_factory=list, description="Actionable service recommendations.")
    outreach_angle: str = Field(default="", description="Recommended outreach hook and next step.")
    confidence_score: int = Field(default=50, ge=0, le=100)


class LeadQualificationOutput(BaseModel):
    """Lead qualification decision and reasoning."""

    qualified: bool = Field(default=False)
    lead_score: int = Field(default=0, ge=0, le=100)
    confidence_score: int = Field(default=50, ge=0, le=100)
    qualification_status: Literal["QUALIFIED", "REVIEW", "DISQUALIFIED"] = "REVIEW"
    reason: str = Field(default="")


class EmailDraftOutput(BaseModel):
    """Personalized cold outreach email draft."""

    subject: str = Field(min_length=1, max_length=240)
    body: str = Field(min_length=1)
    call_to_action: str = Field(default="")
    context_used: str = Field(default="")


class ReplyClassificationOutput(BaseModel):
    """Classification of an actual incoming prospect reply."""

    category: ReplyCategory = "Unclear"
    confidence: int = Field(default=50, ge=0, le=100)
    summary: str = Field(default="")
    recommended_action: str = Field(default="")
    should_cancel_followup: bool = True


class FollowUpRecommendationOutput(BaseModel):
    """Follow-up email recommendation and copy."""

    should_send: bool = True
    subject: str = Field(default="")
    body: str = Field(default="")
    reason: str = Field(default="No reply received to previous outreach.")
