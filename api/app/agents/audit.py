"""Tamper-evident, sequence-ordered, hash-chained audit logging for all agent operations."""

from __future__ import annotations

import hashlib
import json
import threading
from typing import Any

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app.agents.types import redact_sensitive
from app.db.models import AgentAuditEvent

_audit_lock = threading.Lock()


def _compute_hash(
    prev_hash: str,
    run_id: str | None,
    user_id: str,
    user_role: str,
    agent_slug: str,
    action: str,
    resource: str,
    outcome: str,
    details: dict[str, Any],
) -> str:
    """sha256 over the canonical event body. `seq` deliberately stays outside the
    hash: it only fixes verification order (it is unique + indexed), while the
    `prev_hash` link is what makes reordering or editing detectable."""
    payload = json.dumps(
        {
            "prev_hash": prev_hash,
            "run_id": run_id,
            "user_id": user_id,
            "user_role": user_role,
            "agent_slug": agent_slug,
            "action": action,
            "resource": resource,
            "outcome": outcome,
            "details": details,
        },
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def record_audit_event(
    session: Session,
    *,
    user_id: str,
    user_role: str,
    agent_slug: str,
    action: str,
    outcome: str = "allowed",
    resource: str = "",
    run_id: str | None = None,
    details: dict[str, Any] | None = None,
) -> AgentAuditEvent:
    """Append an immutable, monotonically sequenced, hash-chained audit event.

    An in-process lock serialises writers; the UNIQUE index on `seq` turns a
    cross-process race into an IntegrityError that is retried, so the chain can
    never fork or silently skip a link.
    """
    safe_details = redact_sensitive(details or {})
    last_exc: Exception | None = None
    for _attempt in range(5):
        with _audit_lock:
            try:
                last = session.exec(
                    select(AgentAuditEvent)
                    .order_by(AgentAuditEvent.seq.desc(), AgentAuditEvent.created_at.desc())  # type: ignore[union-attr]
                    .limit(1)
                ).first()
                max_seq = session.exec(
                    select(func.coalesce(func.max(AgentAuditEvent.seq), 0))
                ).one()
                next_seq = int(max_seq or 0) + 1
                prev_hash = last.event_hash if last else "GENESIS"
                ev_hash = _compute_hash(
                    prev_hash=prev_hash,
                    run_id=run_id,
                    user_id=user_id,
                    user_role=user_role,
                    agent_slug=agent_slug,
                    action=action,
                    resource=resource,
                    outcome=outcome,
                    details=safe_details,
                )
                event = AgentAuditEvent(
                    seq=next_seq,
                    run_id=run_id,
                    user_id=user_id,
                    user_role=user_role,
                    agent_slug=agent_slug,
                    action=action,
                    resource=resource,
                    outcome=outcome,
                    details=safe_details,
                    prev_hash=prev_hash,
                    event_hash=ev_hash,
                )
                session.add(event)
                session.commit()
                session.refresh(event)
                return event
            except IntegrityError as e:
                session.rollback()
                last_exc = e
    raise RuntimeError("Failed to record audit event after retries") from last_exc


def verify_audit_chain(session: Session, limit: int = 5000) -> dict[str, Any]:
    """Verify hash-chain integrity across stored audit events in sequence order."""
    total = int(session.exec(select(func.count()).select_from(AgentAuditEvent)).one() or 0)
    events = session.exec(
        select(AgentAuditEvent)
        .order_by(AgentAuditEvent.seq.asc(), AgentAuditEvent.created_at.asc())  # type: ignore[union-attr]
        .limit(limit)
    ).all()
    expected_prev = "GENESIS"
    for idx, ev in enumerate(events):
        recomputed = _compute_hash(
            prev_hash=ev.prev_hash,
            run_id=ev.run_id,
            user_id=ev.user_id,
            user_role=ev.user_role,
            agent_slug=ev.agent_slug,
            action=ev.action,
            resource=ev.resource,
            outcome=ev.outcome,
            details=ev.details or {},
        )
        if ev.prev_hash != expected_prev or ev.event_hash != recomputed:
            return {
                "valid": False,
                "checked": idx + 1,
                "total": total,
                "broken_at_id": ev.id,
                "broken_at_seq": ev.seq,
            }
        expected_prev = ev.event_hash
    return {
        "valid": True,
        "checked": len(events),
        "total": total,
        "broken_at_id": None,
        "broken_at_seq": None,
    }
