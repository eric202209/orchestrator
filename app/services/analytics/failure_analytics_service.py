"""FailureAnalyticsService — Phase 15A-3.

Read-only failure, recovery, and churn metrics over existing data.
Sources:
  - sessions.repair_churn_stopped (DB)
  - task_executions.failure_category / status (DB)
  - orchestration event journal (EXECUTION_RECOVERY_* events)

Does not write to any table. Does not emit events. No runtime behavior changes.

Window note for event-journal fields:
  Events carry a "timestamp" field (ISO 8601). This service filters them per
  window using that field. Events with a missing or unparseable timestamp are
  counted only in the all_time window, not in 7d or 30d.
  See docs/roadmap/phase15a-3-failure-analytics-service.md for details.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Dict, Optional

from sqlalchemy import func as sa_func
from sqlalchemy.orm import Session as DbSession

from app.models import Session as SessionModel
from app.services.analytics.windows import (
    failure_category_distribution,
    window_starts,
    windowed_response,
)
from app.services.orchestration.events.event_types import EventType


_RECOVERY_ATTEMPT = EventType.EXECUTION_RECOVERY_ATTEMPTED
_RECOVERY_SUCCESS = EventType.EXECUTION_RECOVERY_SUCCEEDED
_RECOVERY_FAILED = EventType.EXECUTION_RECOVERY_FAILED


def _parse_event_timestamp(ts: Any) -> Optional[datetime]:
    if not ts or not isinstance(ts, str):
        return None
    try:
        dt = datetime.fromisoformat(ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt
    except (ValueError, TypeError):
        return None


def _empty_event_bucket() -> Dict[str, int]:
    return {
        "recovery_attempts": 0,
        "recovery_successes": 0,
        "recovery_failures": 0,
        "budget_exhaustion_count": 0,
    }


class FailureAnalyticsService:
    """Computes failure, recovery, and churn metrics from existing DB state
    and orchestration event journals.

    Instantiate with a SQLAlchemy session; call compute() to get the full
    metrics response dict. All queries are SELECT-only.
    """

    def __init__(self, db: DbSession) -> None:
        self._db = db

    def compute(self) -> Dict[str, Any]:
        now = datetime.now(UTC)
        events = self._collect_event_journal_windows(now)
        return windowed_response(
            now, lambda label, since: self._compute_window(since, events[label])
        )

    # ── private helpers ────────────────────────────────────────────────────────

    def _compute_window(
        self,
        since: Optional[datetime],
        event_totals: Dict[str, int],
    ) -> Dict[str, Any]:
        attempts = event_totals["recovery_attempts"]
        successes = event_totals["recovery_successes"]
        success_rate: Optional[float] = (
            round(successes / attempts, 4) if attempts > 0 else None
        )
        return {
            "recovery_attempts": attempts,
            "recovery_successes": successes,
            "recovery_failures": event_totals["recovery_failures"],
            "recovery_success_rate": success_rate,
            "budget_exhaustion_count": event_totals["budget_exhaustion_count"],
            "churn_guard_activations": self._churn_guard_activations(since),
            "failure_category_distribution": failure_category_distribution(
                self._db, since
            ),
            # Per-category recovery outcomes require correlating ATTEMPTED events
            # with their outcome events by a shared execution ID, which the current
            # event schema does not expose. Returning {} until that field is added.
            "failure_category_recovery": {},
        }

    def _churn_guard_activations(self, since: Optional[datetime]) -> int:
        q = self._db.query(sa_func.count(SessionModel.id)).filter(
            SessionModel.deleted_at.is_(None),
            SessionModel.repair_churn_stopped.is_(True),
        )
        if since is not None:
            q = q.filter(SessionModel.created_at >= since)
        result = q.scalar()
        return int(result) if result is not None else 0

    def _collect_event_journal_windows(
        self, now: datetime
    ) -> Dict[str, Dict[str, int]]:
        """Walk all non-deleted sessions/tasks and tally recovery events per window.

        Events are bucketed by their "timestamp" field. Events with a missing
        or unparseable timestamp are counted only in all_time.
        """
        from app.services.orchestration.state.persistence import (
            read_orchestration_events,
        )
        from app.services.analytics.event_journal_targets import (
            load_event_journal_targets,
        )

        thresholds = window_starts(now)
        per_window: Dict[str, Dict[str, int]] = {
            label: _empty_event_bucket() for label in thresholds
        }

        for target in load_event_journal_targets(self._db):
            try:
                events = read_orchestration_events(
                    target.project_dir,
                    target.session_id,
                    target.task_id,
                    project_id=target.project_id,
                )
            except Exception:
                continue

            for event in events:
                try:
                    et = event.get("event_type", "")
                    if et not in (
                        _RECOVERY_ATTEMPT,
                        _RECOVERY_SUCCESS,
                        _RECOVERY_FAILED,
                    ):
                        continue

                    event_ts = _parse_event_timestamp(event.get("timestamp"))

                    for label, threshold in thresholds.items():
                        if threshold is not None:
                            if event_ts is None or event_ts < threshold:
                                continue

                        bucket = per_window[label]
                        if et == _RECOVERY_ATTEMPT:
                            bucket["recovery_attempts"] += 1
                        elif et == _RECOVERY_SUCCESS:
                            bucket["recovery_successes"] += 1
                        elif et == _RECOVERY_FAILED:
                            bucket["recovery_failures"] += 1
                            details = event.get("details") or {}
                            if details.get("budget_exhausted"):
                                bucket["budget_exhaustion_count"] += 1
                except Exception:
                    continue

        return per_window
