"""Outbound webhook & event-driven agent automation.

Real HTTP deliveries, HMAC-SHA256 signed, with a delivery log, PLUS event-driven
AgentAutomationRule dispatch when real app events fire (tickets, voice training/
moderation, messages, conversation deletion).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

import httpx
from sqlmodel import Session, select

from app.agent.web_tools import _safe_url
from app.agents.rbac import resolve_autonomy_mode
from app.config import settings
from app.db.models import AgentAutomationRule, User, Webhook, WebhookDelivery
from app.db.session import engine

logger = logging.getLogger("bohurupi.automation")
_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="bohurupi-webhook")

EVENTS = (
    "message.created",
    "ticket.created",
    "voice.trained",
    "voice.moderated",
    "conversation.deleted",
    "agent.run.completed",
    "agent.run.failed",
    "agent.approval.requested",
)

# Events that may trigger event-driven AgentAutomationRule rows (agent.* excluded to prevent loops)
RULE_TRIGGER_EVENTS = frozenset(
    {
        "message.created",
        "ticket.created",
        "voice.trained",
        "voice.moderated",
        "conversation.deleted",
    }
)

_TEMPLATE_VAR = re.compile(r"\{([a-zA-Z0-9_]+)\}")


def render_goal_template(template: str, payload: dict) -> str:
    """Safely substitute `{key}` placeholders from an event payload without format-string risks."""

    def _replace(match: re.Match) -> str:
        key = match.group(1)
        val = payload.get(key)
        return str(val)[:200] if val is not None else match.group(0)

    return _TEMPLATE_VAR.sub(_replace, template)


def deliver(
    webhook: Webhook,
    event: str,
    payload: dict,
    *,
    session: Session | None = None,
) -> WebhookDelivery:
    """Synchronous signed delivery (used by the test endpoint, agent tools, and worker)."""
    delivery = WebhookDelivery(webhook_id=webhook.id, event=event)
    body = json.dumps(
        {"event": event, "data": payload, "at": datetime.now(UTC).isoformat()},
        ensure_ascii=False,
    ).encode("utf-8")

    def _save(d: WebhookDelivery) -> WebhookDelivery:
        if session is not None:
            session.add(d)
            session.commit()
            session.refresh(d)
            return d
        with Session(engine) as s:
            s.add(d)
            s.commit()
            s.refresh(d)
            return d

    if not (settings.webhook_allow_private or _safe_url(webhook.url)):
        delivery.error = "Only public http(s) URLs are allowed"
        return _save(delivery)

    signature = "sha256=" + hmac.new(webhook.secret.encode(), body, hashlib.sha256).hexdigest()
    try:
        with httpx.Client(timeout=settings.webhook_timeout_s) as client:
            response = client.post(
                webhook.url,
                content=body,
                headers={
                    "Content-Type": "application/json",
                    "X-Bohurupi-Event": event,
                    "X-Bohurupi-Signature": signature,
                },
            )
        delivery.status_code = response.status_code
        delivery.ok = 200 <= response.status_code < 300
        if not delivery.ok:
            delivery.error = response.text[:300]
    except Exception as e:
        delivery.error = f"{type(e).__name__}: {str(e)[:200]}"
    return _save(delivery)


def trigger_event_rules(session: Session, event: str, payload: dict) -> list[str]:
    """Synchronously evaluate & run matching active event-driven AgentAutomationRules.

    Returns the list of created AgentRun IDs.
    """
    if event not in RULE_TRIGGER_EVENTS:
        return []
    from app.agents.runtime import execute_agent_run

    rules = session.exec(
        select(AgentAutomationRule).where(
            AgentAutomationRule.is_active == True,  # noqa: E712
            AgentAutomationRule.trigger_type == "event",
        )
    ).all()
    run_ids: list[str] = []
    for rule in rules:
        cfg = rule.trigger_config or {}
        configured_event = cfg.get("event")
        if configured_event and configured_event != event:
            continue
        owner = session.get(User, rule.owner_id)
        if owner is None or not owner.is_active:
            continue
        goal = render_goal_template(rule.goal_template, payload)
        try:
            run = execute_agent_run(
                session,
                user=owner,
                agent_slug=rule.agent_slug,
                goal=goal,
                autonomy_mode=resolve_autonomy_mode(None, rule.autonomy_mode, owner.role),
                skip_rate_limit=True,
            )
            rule.last_run_at = datetime.now(UTC)
            session.add(rule)
            session.commit()
            run_ids.append(run.id)
        except Exception:
            logger.exception("Event-driven agent rule %s failed for event %s", rule.id, event)
    return run_ids


def _run_event_rules_bg(event: str, payload: dict) -> None:
    try:
        with Session(engine) as session:
            trigger_event_rules(session, event, payload)
    except Exception:
        logger.exception("Background event-rule dispatch failed for %s", event)


def emit_event(event: str, payload: dict) -> int:
    """Fan out an event to every subscribed active webhook and event-driven agent rules.

    Synchronous and safe from both async endpoints and sync code (no running
    event loop required). Deliveries run in a small worker pool so requests
    never wait on external endpoints.
    """
    if event not in EVENTS:
        return 0
    try:
        with Session(engine) as session:
            hooks = session.exec(
                select(Webhook).where(Webhook.is_active == True)  # noqa: E712
            ).all()
            targets = [
                Webhook(
                    id=h.id,
                    url=h.url,
                    secret=h.secret,
                    owner_id=h.owner_id,
                    events=h.events,
                )
                for h in hooks
                if event in (h.events or [])
            ]
            has_event_rules = (
                event in RULE_TRIGGER_EVENTS
                and session.exec(
                    select(AgentAutomationRule.id).where(
                        AgentAutomationRule.is_active == True,  # noqa: E712
                        AgentAutomationRule.trigger_type == "event",
                    ).limit(1)
                ).first()
                is not None
            )
    except Exception:
        # Isolated test engines may not have initialized the global engine's tables
        return 0

    for hook in targets:
        _executor.submit(deliver, hook, event, payload)
    if has_event_rules:
        _executor.submit(_run_event_rules_bg, event, dict(payload))
    return len(targets)
