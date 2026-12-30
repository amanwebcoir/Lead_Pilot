"""
Resumable LeadPilot workflow graph.

Stages:
  lead_discovery -> lead_extraction -> lead_cleaning -> deduplication
  -> enrichment -> intelligence_audit -> lead_qualification -> email_generation
  -> approval -> email_sending -> reply_tracking -> response_classification
  -> followup_scheduling

Runs the existing checkpointed workflow deterministically with pluggable nodes.
Groq AI nodes are provided through `build_groq_workflow_handlers`.
"""

from __future__ import annotations

from typing import Callable

from backend.workflows.checkpoints import save_checkpoint
from backend.workflows.routing import (
    route_after_approval,
    route_after_cleaning,
    route_after_deduplication,
    route_after_qualification,
    route_after_reply_check,
)
from backend.workflows.state import LeadWorkflowState

WORKFLOW_NODES = [
    "lead_discovery",
    "lead_extraction",
    "lead_cleaning",
    "deduplication",
    "enrichment",
    "intelligence_audit",
    "lead_qualification",
    "email_generation",
    "approval",
    "email_sending",
    "reply_tracking",
    "response_classification",
    "followup_scheduling",
]


def build_groq_workflow_handlers(
    invoker: Callable[[str, str], tuple[bool, str]] | None = None,
) -> dict[str, Callable[[LeadWorkflowState], LeadWorkflowState]]:
    """Build opt-in Groq AI handlers for the existing LangGraph-compatible runner."""
    from backend.ai.groq_client import (
        analyze_lead_intelligence,
        classify_reply,
        generate_email_draft_structured,
        generate_followup_copy,
    )
    from backend.services_tracking.contact_safety import (
        contact_suppression_reason,
        is_do_not_contact_status,
    )

    def format_items(value: list[str] | str | None) -> str:
        if isinstance(value, list):
            return "\n".join(str(item) for item in value)
        return str(value or "")

    def intelligence_handler(state: LeadWorkflowState) -> LeadWorkflowState:
        ok, result, error = analyze_lead_intelligence(
            business_name=state.get("business_name", ""),
            category=state.get("category", ""),
            website=state.get("website", ""),
            facts=state.get("verified_facts", ""),
            invoker=invoker,
        )
        if not ok or result is None:
            state["intelligence_ready"] = False
            state.setdefault("errors", []).append(f"intelligence_audit: {error}")
            return state
        state["intelligence_ready"] = True
        state["intelligence_summary"] = result.business_summary
        state["industry"] = result.industry
        state["intelligence_confidence"] = result.confidence_score
        state["pain_points"] = result.pain_points
        state["recommendations"] = result.recommendations
        return state

    def email_handler(state: LeadWorkflowState) -> LeadWorkflowState:
        ok, result, error = generate_email_draft_structured(
            business_name=state.get("business_name", ""),
            category=state.get("category", ""),
            website=state.get("website", ""),
            pain_points=format_items(state.get("pain_points", "")),
            recommendations=format_items(state.get("recommendations", "")),
            invoker=invoker,
        )
        if not ok or result is None:
            state["email_generated"] = False
            state.setdefault("errors", []).append(f"email_generation: {error}")
            return state
        email_body = result.body.strip()
        call_to_action = result.call_to_action.strip()
        if call_to_action and call_to_action.casefold() not in email_body.casefold():
            email_body = f"{email_body}\n\n{call_to_action}"
        state["email_subject"] = result.subject
        state["email_body"] = email_body
        state["email_generated"] = True
        return state

    def reply_handler(state: LeadWorkflowState) -> LeadWorkflowState:
        ok, result, error = classify_reply(
            subject=state.get("reply_subject", ""),
            sender_email=state.get("reply_sender_email", ""),
            body=state.get("reply_body", ""),
            invoker=invoker,
        )
        if not ok or result is None:
            state.setdefault("errors", []).append(f"response_classification: {error}")
            state["reply_category"] = "Unclear"
            return state
        state["reply_category"] = result.category
        reason = contact_suppression_reason(result.category, state.get("reply_body", ""))
        if reason == "unsubscribe":
            state["unsubscribed"] = True
        elif reason:
            state["do_not_contact"] = True
            state["rejected"] = True
        return state

    def followup_handler(state: LeadWorkflowState) -> LeadWorkflowState:
        if (
            state.get("unsubscribed", False)
            or state.get("hard_bounce", False)
            or state.get("do_not_contact", False)
            or state.get("rejected", False)
            or is_do_not_contact_status(state.get("lead_status", ""))
        ):
            state["followup_scheduled"] = False
            state.setdefault("notes", []).append(
                "Contact suppression prevents follow-up generation."
            )
            return state
        ok, result, error = generate_followup_copy(
            business_name=state.get("business_name", ""),
            previous_subject=state.get("email_subject", ""),
            sequence_number=int(state.get("followup_sequence_number") or 1),
            delay_days=int(state.get("followup_delay_days") or 3),
            invoker=invoker,
            conversation_history=state.get("conversation_history", ""),
        )
        if not ok or result is None:
            state["followup_scheduled"] = False
            state.setdefault("errors", []).append(f"followup_scheduling: {error}")
            return state
        if result.should_send and not result.body.strip():
            state["followup_scheduled"] = False
            state.setdefault("errors", []).append(
                "followup_scheduling: Groq returned an empty follow-up body."
            )
            return state
        state["followup_scheduled"] = result.should_send
        state["followup_subject"] = result.subject
        state["followup_body"] = result.body
        if not result.should_send:
            state.setdefault("notes", []).append(
                result.reason or "Groq recommended not sending a follow-up."
            )
        return state

    return {
        "intelligence_audit": intelligence_handler,
        "email_generation": email_handler,
        "response_classification": reply_handler,
        "followup_scheduling": followup_handler,
    }


def _default_clean_node(state: LeadWorkflowState) -> LeadWorkflowState:
    name = (state.get("business_name") or "").strip()
    state["business_name"] = name
    state["is_valid"] = bool(name)
    state["current_node"] = "lead_cleaning"
    return state


def _default_enrichment_node(state: LeadWorkflowState) -> LeadWorkflowState:
    has_email = bool((state.get("email") or "").strip())
    has_phone = bool((state.get("phone") or "").strip())
    state["enrichment_status"] = "complete" if (has_email or has_phone) else "incomplete"
    state["current_node"] = "enrichment"
    return state


def _default_qualification_node(state: LeadWorkflowState) -> LeadWorkflowState:
    score = int(state.get("intelligence_score") or 0)
    has_email = bool((state.get("email") or "").strip())
    state["qualified"] = has_email and score >= 40
    state["current_node"] = "lead_qualification"
    return state


def run_lead_workflow(
    initial_state: LeadWorkflowState,
    node_handlers: dict[str, Callable[[LeadWorkflowState], LeadWorkflowState]] | None = None,
    persist_checkpoints: bool = True,
) -> LeadWorkflowState:
    """Execute the resumable lead-processing workflow with conditional routing."""
    handlers = node_handlers or {}
    state: LeadWorkflowState = dict(initial_state)
    state.setdefault("errors", [])
    state.setdefault("notes", [])
    state.setdefault("status", "running")
    thread_id = state.get("thread_id") or f"lead-{state.get('lead_id') or 'new'}"
    state["thread_id"] = thread_id

    def _checkpoint(node: str, status: str = "running") -> None:
        state["current_node"] = node
        state["status"] = status
        if persist_checkpoints:
            save_checkpoint(
                thread_id=thread_id,
                current_node=node,
                status=status,
                state=state,
                lead_id=state.get("lead_id"),
                campaign_id=state.get("campaign_id"),
            )

    # 1. Discovery & Extraction
    for node in ("lead_discovery", "lead_extraction"):
        if node in handlers:
            state = handlers[node](state)
        _checkpoint(node)

    # 2. Cleaning
    clean_fn = handlers.get("lead_cleaning", _default_clean_node)
    state = clean_fn(state)
    if route_after_cleaning(state) == "skip_invalid":
        state["notes"].append("Invalid lead skipped before enrichment and email generation.")
        _checkpoint("lead_cleaning", status="skipped")
        return state
    _checkpoint("lead_cleaning")

    # 3. Deduplication
    if "deduplication" in handlers:
        state = handlers["deduplication"](state)
    if route_after_deduplication(state) == "skip_duplicate":
        state["notes"].append("Duplicate lead skipped.")
        _checkpoint("deduplication", status="skipped")
        return state
    _checkpoint("deduplication")

    # 4. Enrichment
    enrich_fn = handlers.get("enrichment", _default_enrichment_node)
    state = enrich_fn(state)
    _checkpoint("enrichment")

    # 5. Intelligence Audit
    if "intelligence_audit" in handlers:
        state = handlers["intelligence_audit"](state)
    _checkpoint("intelligence_audit")
    if state.get("intelligence_ready") is False:
        state["notes"].append("Intelligence failed; subsequent AI steps were skipped.")
        _checkpoint("intelligence_audit", status="failed")
        return state

    # 6. Lead Qualification
    qual_fn = handlers.get("lead_qualification", _default_qualification_node)
    state = qual_fn(state)
    if route_after_qualification(state) == "skip_unqualified":
        state["notes"].append("Lead not qualified; email generation skipped.")
        _checkpoint("lead_qualification", status="skipped")
        return state
    _checkpoint("lead_qualification")

    # 7. Email Generation
    if "email_generation" in handlers:
        state = handlers["email_generation"](state)
    _checkpoint("email_generation")

    # 8. Approval Gate
    if "approval" in handlers:
        state = handlers["approval"](state)
    next_after_approval = route_after_approval(state)
    if next_after_approval == "wait_approval":
        state["notes"].append("Waiting for user approval before sending.")
        _checkpoint("approval", status="waiting_approval")
        return state
    if next_after_approval == "pause_quota":
        state["notes"].append("Sender paused due to SMTP quota limit.")
        _checkpoint("approval", status="paused")
        return state
    if next_after_approval == "skip_email":
        state["notes"].append("Email generation failed; sending was skipped.")
        _checkpoint("email_generation", status="skipped")
        return state
    _checkpoint("approval")

    # 9. Email Sending
    if "email_sending" in handlers:
        state = handlers["email_sending"](state)
    _checkpoint("email_sending")

    # 10. Reply Tracking & Routing
    if "reply_tracking" in handlers:
        state = handlers["reply_tracking"](state)
    reply_route = route_after_reply_check(state)
    if reply_route == "suppress_unsubscribe":
        state["notes"].append("Lead unsubscribed; future outreach suppressed.")
        _checkpoint("reply_tracking", status="completed")
        return state
    if reply_route == "suppress_bounce":
        state["notes"].append("Hard bounce detected; further attempts suppressed.")
        _checkpoint("reply_tracking", status="completed")
        return state

    if reply_route == "response_classification":
        if "response_classification" in handlers:
            state = handlers["response_classification"](state)
        state["followup_scheduled"] = False
        state["notes"].append("Reply detected; follow-up cancelled.")
        _checkpoint("response_classification", status="completed")
        return state

    # 11. Follow-up Scheduling
    if "followup_scheduling" in handlers:
        state = handlers["followup_scheduling"](state)
    _checkpoint("followup_scheduling", status="completed")
    return state
