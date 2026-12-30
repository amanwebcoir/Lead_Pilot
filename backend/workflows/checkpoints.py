"""SQLite-backed checkpoint persistence for LangGraph workflows."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import select

from backend.automation.automation_models import WorkflowCheckpoint
from backend.core.db import Session
from backend.workflows.state import sanitize_state_for_checkpoint


def save_checkpoint(
    thread_id: str,
    current_node: str,
    status: str,
    state: dict[str, Any],
    lead_id: int | None = None,
    campaign_id: int | None = None,
    last_error: str = "",
) -> None:
    """Persist sanitized workflow state to SQLite."""
    clean = sanitize_state_for_checkpoint(state)
    payload = json.dumps(clean, default=str)
    with Session() as s:
        existing = s.scalar(
            select(WorkflowCheckpoint).where(WorkflowCheckpoint.thread_id == thread_id)
        )
        if existing:
            existing.current_node = current_node
            existing.status = status
            existing.state_json = payload
            existing.last_error = last_error
            if lead_id is not None:
                existing.lead_id = lead_id
            if campaign_id is not None:
                existing.campaign_id = campaign_id
        else:
            s.add(
                WorkflowCheckpoint(
                    thread_id=thread_id,
                    lead_id=lead_id,
                    campaign_id=campaign_id,
                    current_node=current_node,
                    status=status,
                    state_json=payload,
                    last_error=last_error,
                )
            )
        s.commit()


def load_checkpoint(thread_id: str) -> dict[str, Any] | None:
    """Load a previously saved workflow checkpoint by thread_id."""
    with Session() as s:
        row = s.scalar(
            select(WorkflowCheckpoint).where(WorkflowCheckpoint.thread_id == thread_id)
        )
        if not row:
            return None
        try:
            state = json.loads(row.state_json or "{}")
        except json.JSONDecodeError:
            state = {}
        return {
            "thread_id": row.thread_id,
            "lead_id": row.lead_id,
            "campaign_id": row.campaign_id,
            "current_node": row.current_node,
            "status": row.status,
            "state": state,
            "last_error": row.last_error,
        }
