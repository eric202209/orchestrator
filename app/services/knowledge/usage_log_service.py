"""Record what one knowledge retrieval returned and which requests it made."""

from __future__ import annotations

import json
from typing import Any, Optional

from sqlalchemy.orm import Session

from app.models import KnowledgeUsageLog, LogEntry, Session as SessionModel
from app.schemas.knowledge import KnowledgeContext


def log_usage(
    context: KnowledgeContext,
    session_id: int,
    task_id: Optional[int],
    used_in_prompt: bool,
    db: Session,
) -> None:
    """Write one KnowledgeUsageLog row per item in context.retrieved_items."""
    for rank, item_ref in enumerate(context.retrieved_items):
        log = KnowledgeUsageLog(
            session_id=session_id,
            task_id=task_id,
            knowledge_item_id=item_ref.id,
            trigger_phase=context.trigger_phase,
            retrieval_reason=context.retrieval_reason,
            retrieval_query=context.query,
            confidence=item_ref.confidence,
            rank=rank,
            used_in_prompt=used_in_prompt,
            was_effective=None,
        )
        db.add(log)
    db.commit()


def log_retrieval(
    *,
    db: Session,
    session_id: Optional[int],
    task_id: Optional[int],
    task_execution_id: Optional[int],
    trigger_phase: str,
    context: KnowledgeContext | None,
    embedding_request: dict[str, Any] | None,
) -> None:
    """Record one retrieval and its embedding request, apart from coding requests.

    An embedding request consumes model capacity but no workflow provider
    allowance. Its usage stays null when the provider did not report any.
    """

    session = db.query(SessionModel).filter(SessionModel.id == session_id).first()
    db.add(
        LogEntry(
            session_id=session_id,
            session_instance_id=session.instance_id if session else None,
            task_id=task_id,
            task_execution_id=task_execution_id,
            level="INFO",
            message="[KNOWLEDGE_RETRIEVAL_RECORDED]",
            log_metadata=json.dumps(
                {
                    "request_kind": "knowledge_retrieval",
                    "trigger_phase": trigger_phase,
                    "retrieval_status": "completed" if context else "failed",
                    "retrieval_reason": context.retrieval_reason if context else None,
                    "retrieved_items": len(context.retrieved_items) if context else 0,
                    "embedding_request": embedding_request
                    or {"status": "not_requested"},
                    "workflow_provider_allowance_consumed": False,
                },
                default=str,
            ),
        )
    )
    db.commit()
