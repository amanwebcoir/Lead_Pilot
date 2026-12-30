"""Conditional routing rules for the LeadPilot LangGraph workflow."""

from backend.workflows.state import LeadWorkflowState


def route_after_cleaning(state: LeadWorkflowState) -> str:
    if not state.get("is_valid", True):
        return "skip_invalid"
    return "deduplication"


def route_after_deduplication(state: LeadWorkflowState) -> str:
    if state.get("is_duplicate", False):
        return "skip_duplicate"
    return "enrichment"


def route_after_qualification(state: LeadWorkflowState) -> str:
    if not state.get("qualified", False):
        return "skip_unqualified"
    return "email_generation"


def route_after_approval(state: LeadWorkflowState) -> str:
    if state.get("email_generated") is False:
        return "skip_email"
    if state.get("approval_status") != "approved":
        return "wait_approval"
    if state.get("smtp_quota_paused", False):
        return "pause_quota"
    return "email_sending"


def route_after_reply_check(state: LeadWorkflowState) -> str:
    if (
        state.get("unsubscribed", False)
        or state.get("do_not_contact", False)
        or state.get("rejected", False)
    ):
        return "suppress_unsubscribe"
    if state.get("hard_bounce", False):
        return "suppress_bounce"
    if state.get("reply_detected", False):
        return "response_classification"
    return "followup_scheduling"
