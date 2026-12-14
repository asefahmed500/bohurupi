"""Durable, RBAC-enforced agent execution runtime.

Split into two phases so a run survives restarts:

  prepare_run(...)   authorization, injection guard, autonomy ceiling, planning
                     -> persists an AgentRun row with status ``queued``
  execute_run(...)   executes the recorded plan (tool gates, retries, deadline,
                     synthesis) -> terminal status or ``waiting_approval``

``execute_agent_run`` is the synchronous convenience wrapper (prepare + execute).
The ARQ worker calls ``execute_prepared_run`` on the persisted row instead.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import ValidationError
from sqlalchemy import func
from sqlmodel import Session, select

from app.agents.audit import record_audit_event
from app.agents.llm_engine import plan_with_llm, synthesize_with_llm
from app.agents.rbac import can_decide_approval, rate_limit_for_user, resolve_autonomy_mode
from app.agents.registry import get_agent
from app.agents.tools import TOOL_REGISTRY
from app.agents.types import (
    AutonomyMode,
    ExecutionContext,
    ToolResult,
    ToolSpec,
    detect_prompt_injection,
    redact_sensitive,
)
from app.db.models import (
    AgentApproval,
    AgentDefinition,
    AgentMemory,
    AgentRun,
    AgentStep,
    UsageEvent,
    User,
)
from app.services import cache as cache_svc
from app.services.automation import emit_event

logger = logging.getLogger("bohurupi.agents.runtime")

APPROVAL_TTL_HOURS = 24
MAX_CONCURRENT_RUNS_PER_USER = 5
TRANSIENT_RETRIES = 1  # extra attempts for idempotent tools that raise
ACTIVE_STATUSES = ("queued", "running")


def _as_utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


# ---- Scoped memory -----------------------------------------------------------------


def set_memory(
    session: Session,
    *,
    scope: str,
    owner_id: str,
    agent_slug: str,
    key: str,
    value: dict[str, Any],
    ttl_seconds: int | None = None,
) -> AgentMemory:
    existing = session.exec(
        select(AgentMemory).where(
            AgentMemory.scope == scope,
            AgentMemory.owner_id == owner_id,
            AgentMemory.agent_slug == agent_slug,
            AgentMemory.key == key,
        )
    ).first()
    expires = datetime.now(UTC) + timedelta(seconds=ttl_seconds) if ttl_seconds else None
    if existing is not None:
        existing.value = redact_sensitive(value)
        existing.expires_at = expires
        existing.updated_at = datetime.now(UTC)
        session.add(existing)
        session.commit()
        session.refresh(existing)
        return existing
    row = AgentMemory(
        scope=scope,
        owner_id=owner_id,
        agent_slug=agent_slug,
        key=key,
        value=redact_sensitive(value),
        expires_at=expires,
    )
    session.add(row)
    session.commit()
    session.refresh(row)
    return row


def get_memory(
    session: Session,
    *,
    scope: str,
    owner_id: str,
    agent_slug: str,
    key: str,
) -> dict[str, Any] | None:
    row = session.exec(
        select(AgentMemory).where(
            AgentMemory.scope == scope,
            AgentMemory.owner_id == owner_id,
            AgentMemory.agent_slug == agent_slug,
            AgentMemory.key == key,
        )
    ).first()
    if row is None:
        return None
    if row.expires_at is not None and _as_utc(row.expires_at) < datetime.now(UTC):
        return None
    return row.value


def list_memories(
    session: Session, *, user: User, agent_slug: str | None = None
) -> list[AgentMemory]:
    """Memory visible to a user: their own user-scoped entries; every scope for admins."""
    stmt = select(AgentMemory).order_by(AgentMemory.updated_at.desc())  # type: ignore[union-attr]
    if user.role != "admin":
        stmt = stmt.where(AgentMemory.scope == "user", AgentMemory.owner_id == user.id)
    if agent_slug:
        stmt = stmt.where(AgentMemory.agent_slug == agent_slug)
    now = datetime.now(UTC)
    rows = session.exec(stmt.limit(100)).all()
    return [r for r in rows if r.expires_at is None or _as_utc(r.expires_at) >= now]


def delete_memory(session: Session, *, memory_id: str, user: User) -> bool:
    row = session.get(AgentMemory, memory_id)
    if row is None:
        return False
    if user.role != "admin" and not (row.scope == "user" and row.owner_id == user.id):
        raise PermissionError("Not authorized to delete this memory entry")
    session.delete(row)
    session.commit()
    return True


# ---- Planning ----------------------------------------------------------------------


def _extract_int(text: str, default: int, pattern: str) -> int:
    m = re.search(pattern, text, re.IGNORECASE)
    return int(m.group(1)) if m else default


def _has(goal: str, *keywords: str) -> bool:
    return any(k in goal for k in keywords)


def authorized_tool_schemas(agent: AgentDefinition, user_role: str) -> list[dict[str, Any]]:
    """Catalog of the agent's tools this role may actually call (fed to the LLM planner)."""
    schemas: list[dict[str, Any]] = []
    for name in agent.allowed_tools or []:
        spec = TOOL_REGISTRY.get(name)
        if spec and spec.can_be_called_by(user_role):
            schemas.append(
                {
                    "name": spec.name,
                    "description": spec.description,
                    "risk": spec.risk,
                    "requires_approval": spec.requires_approval,
                    "parameters": spec.input_schema.model_json_schema(),
                }
            )
    return schemas


def plan_tools_for_goal(agent: AgentDefinition, goal: str, user_role: str) -> list[dict[str, Any]]:
    """Deterministic fallback planner used when no LLM is configured or it fails."""
    g = goal.lower()
    allowed = set(agent.allowed_tools or [])
    planned: list[dict[str, Any]] = []

    def _add(tool_name: str, args: dict[str, Any] | None = None, rationale: str = "") -> None:
        spec = TOOL_REGISTRY.get(tool_name)
        if spec and tool_name in allowed and spec.can_be_called_by(user_role):
            planned.append({"tool": tool_name, "args": args or {}, "rationale": rationale})

    if agent.slug == "operations":
        if _has(g, "escalate", "overdue"):
            hours = _extract_int(g, 24, r"(\d+)\s*h")
            _add(
                "list_support_tickets", {"status": "open"}, "Inspect open tickets before escalation"
            )
            _add(
                "escalate_overdue_tickets",
                {"older_than_hours": hours},
                "Escalate overdue open tickets",
            )
        elif _has(g, "ticket", "support", "issue", "queue"):
            status = "escalated" if "escalated" in g else "all" if "all" in g else "open"
            _add("list_support_tickets", {"status": status}, "Review the support ticket queue")
        if _has(g, "moderat", "clone", "voice"):
            _add("list_moderation_queue", {}, "Check voices waiting for moderation")
        if _has(g, "engine", "tts", "health", "kokoro", "edge"):
            _add("get_engine_health", {}, "Check TTS engine health")
        if not planned:
            _add("list_support_tickets", {"status": "open"}, "Inspect the open support queue")
            _add("list_moderation_queue", {}, "Inspect pending voice moderation")
            _add("get_engine_health", {}, "Verify TTS engine availability")

    elif agent.slug == "bi":
        days = 7 if _has(g, "week", "7 d", "7d") else _extract_int(g, 30, r"(\d+)\s*d")
        _add("get_usage_analytics", {"days": days}, f"Analyze {days}-day usage totals")
        if _has(
            g, "compar", "trend", "anomal", "change", "growth", "drop", "spike", "month", "period"
        ):
            _add(
                "compare_usage_periods",
                {"period_days": min(days, 30)},
                "Compare against the prior period",
            )
        if _has(g, "kpi", "overview", "performance", "organization", "business", "dashboard"):
            _add("get_business_kpis", {}, "Aggregate organization KPIs")
        if _has(g, "report", "executive", "export"):
            _add("generate_executive_report", {"days": days}, "Compile an executive report")
        if _has(g, "ticket", "support"):
            _add("list_support_tickets", {"status": "all"}, "Include support volume")
        if _has(g, "engine", "health"):
            _add("get_engine_health", {}, "Include engine availability")

    elif agent.slug == "workflow":
        if _has(g, "webhook", "delivery", "fail", "automation", "notif"):
            _add("list_webhooks", {}, "Inspect webhook subscriptions and failures")
        if _has(g, "retention", "cleanup", "expire", "purge"):
            _add("cleanup_expired_conversations_now", {}, "Run retention cleanup")
        if _has(g, "escalate", "overdue"):
            hours = _extract_int(g, 24, r"(\d+)\s*h")
            _add(
                "escalate_overdue_tickets", {"older_than_hours": hours}, "Escalate overdue tickets"
            )
        elif _has(g, "ticket", "support"):
            _add("list_support_tickets", {"status": "open"}, "Inspect open tickets")
        if not planned:
            _add("list_webhooks", {}, "Check webhook automation health")

    elif agent.slug == "communication":
        if _has(g, "unanswered", "ticket", "follow", "support", "escalat", "queue"):
            _add("identify_unanswered_tickets", {}, "Find tickets needing follow-up")
        if _has(g, "draft", "reply", "respond", "response", "email", "message", "answer"):
            _add(
                "draft_customer_response",
                {"customer_question": goal[:2000]},
                "Draft a grounded reply",
            )
        if _has(g, "conversation", "history", "chat", "recent"):
            _add("get_user_conversations", {"limit": 10}, "List recent conversations")
        if not planned:
            _add("identify_unanswered_tickets", {}, "Identify unanswered tickets")
            _add("get_user_conversations", {"limit": 10}, "List recent conversations")

    elif agent.slug == "data":
        if _has(g, "business", "tenant", "coverage", "knowledge", "kb", "doc"):
            _add("list_businesses_overview", {}, "Inspect tenants and knowledge coverage")
        if _has(
            g,
            "quality",
            "duplicate",
            "inconsisten",
            "missing",
            "stale",
            "hygiene",
            "audit",
            "validat",
        ):
            _add("audit_data_quality", {}, "Run a cross-module data quality audit")
        if not planned:
            _add("audit_data_quality", {}, "Check data integrity across records")
            _add("list_businesses_overview", {}, "Summarize tenant knowledge bases")

    elif agent.slug == "compliance":
        if _has(g, "consent", "voice", "biometric", "training"):
            _add("audit_voice_consents", {}, "Audit voice consents and training jobs")
        if _has(g, "audit", "security", "chain", "denied", "access"):
            _add("audit_security_events", {}, "Verify the audit chain and denied access")
        if _has(g, "moderat", "pending"):
            _add("list_moderation_queue", {}, "Review pending voice moderation")
        if not planned:
            _add("audit_voice_consents", {}, "Audit voice consents")
            _add("audit_security_events", {}, "Verify the audit hash chain")

    elif agent.slug == "assistant":
        _add("get_personal_briefing", {}, "Compile a role-aware briefing")
        if _has(g, "conversation", "chat", "history", "recent"):
            _add("get_user_conversations", {"limit": 10}, "List recent conversations")
        if _has(g, "usage", "analytics", "quota", "month"):
            _add("get_usage_analytics", {"days": 30}, "Check 30-day usage")
        if _has(g, "webhook"):
            _add("list_webhooks", {}, "Check webhooks")
        if _has(g, "engine", "health"):
            _add("get_engine_health", {}, "Check TTS engine status")

    return planned[: agent.max_steps]


def _sanitize_explicit_plan(
    agent: AgentDefinition, explicit_tools: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    plan: list[dict[str, Any]] = []
    for item in explicit_tools[: agent.max_steps]:
        if not isinstance(item, dict) or not isinstance(item.get("tool"), str):
            raise ValueError("explicit_tools must be a list of {tool, args} objects")
        args = item.get("args") or {}
        if not isinstance(args, dict):
            raise ValueError("explicit_tools args must be an object")
        plan.append(
            {"tool": item["tool"], "args": args, "rationale": "Explicitly requested by user"}
        )
    return plan


# ---- Guards ------------------------------------------------------------------------


def enforce_run_guards(session: Session, user: User, *, skip_rate_limit: bool = False) -> None:
    """Per-user run rate limit and in-flight concurrency ceiling. Raises RuntimeError on breach."""
    if not skip_rate_limit:
        limit = rate_limit_for_user(user)
        if not cache_svc.allow_rate(user.id, "agent_run", limit, 60):
            raise RuntimeError(
                f"Agent run rate limit reached ({limit} runs/minute for the {user.plan} plan)."
            )
    active = int(
        session.exec(
            select(func.count())
            .select_from(AgentRun)
            .where(AgentRun.user_id == user.id, AgentRun.status.in_(ACTIVE_STATUSES))  # type: ignore[attr-defined]
        ).one()
    )
    if active >= MAX_CONCURRENT_RUNS_PER_USER:
        raise RuntimeError(
            f"Concurrency limit reached ({MAX_CONCURRENT_RUNS_PER_USER} active runs). "
            "Cancel or wait for an active run."
        )


def _deny(
    session: Session, user: User, agent_slug: str, action: str, reason: str, **details: Any
) -> None:
    record_audit_event(
        session,
        user_id=user.id,
        user_role=user.role,
        agent_slug=agent_slug,
        action=action,
        resource=agent_slug,
        outcome="denied",
        details={"reason": reason, **details},
    )


# ---- Phase 1: prepare --------------------------------------------------------------


def prepare_run(
    session: Session,
    *,
    user: User,
    agent_slug: str,
    goal: str,
    autonomy_mode: AutonomyMode | None = None,
    explicit_tools: list[dict[str, Any]] | None = None,
    idempotency_key: str | None = None,
    parent_run_id: str | None = None,
    shared_context: dict[str, Any] | None = None,
    skip_rate_limit: bool = False,
) -> AgentRun:
    """Authorize and plan a run; persist it as ``queued`` without executing anything."""
    if idempotency_key:
        existing = session.exec(
            select(AgentRun).where(
                AgentRun.user_id == user.id, AgentRun.idempotency_key == idempotency_key
            )
        ).first()
        if existing is not None:
            return existing

    agent = get_agent(session, agent_slug)
    if agent is None:
        raise ValueError(f"Unknown agent '{agent_slug}'")
    if user.role not in (agent.allowed_roles or []):
        _deny(
            session,
            user,
            agent_slug,
            "agent.denied",
            f"Role '{user.role}' cannot invoke agent '{agent_slug}'",
        )
        raise PermissionError(f"Role '{user.role}' is not authorized to use agent '{agent_slug}'")
    if agent.status != "active":
        raise PermissionError(f"Agent '{agent_slug}' is currently {agent.status}")

    injection = detect_prompt_injection(goal)
    if injection:
        _deny(session, user, agent_slug, "prompt_injection.blocked", injection)
        raise PermissionError(injection)

    try:
        mode = resolve_autonomy_mode(autonomy_mode, agent.autonomy_mode, user.role)
    except PermissionError as e:
        _deny(session, user, agent_slug, "autonomy.denied", str(e), requested_mode=autonomy_mode)
        raise

    if parent_run_id is None:
        enforce_run_guards(session, user, skip_rate_limit=skip_rate_limit)

    plan_tokens, plan_cost, plan_model, understood = 0, 0.0, "", ""
    if explicit_tools is not None:
        plan = _sanitize_explicit_plan(agent, explicit_tools)
    else:
        understood, plan, plan_tokens, plan_cost, plan_model = _plan(
            session, agent, user, goal, shared_context
        )

    run = AgentRun(
        agent_slug=agent.slug,
        parent_run_id=parent_run_id,
        user_id=user.id,
        user_role=user.role,
        autonomy_mode=mode,
        goal=goal,
        understood_intent=understood or _intent(agent, goal, plan),
        status="queued",
        plan=plan,
        shared_context=redact_sensitive(shared_context or {}),
        idempotency_key=idempotency_key,
        tokens_used=plan_tokens,
        cost_usd=plan_cost,
        model_used=plan_model,
    )
    session.add(run)
    session.commit()
    session.refresh(run)
    return run


def _plan(
    session: Session,
    agent: AgentDefinition,
    user: User,
    goal: str,
    shared_context: dict[str, Any] | None,
) -> tuple[str, list[dict[str, Any]], int, float, str]:
    """LLM planner bounded to the authorized tool catalog, else the deterministic planner."""
    context = dict(shared_context or {})
    last = get_memory(
        session, scope="user", owner_id=user.id, agent_slug=agent.slug, key="last_run"
    )
    if last:
        context["memory_previous_run"] = last
    llm_plan = plan_with_llm(
        agent_name=agent.name,
        system_prompt=agent.system_prompt,
        goal=goal,
        user_role=user.role,
        allowed_tool_schemas=authorized_tool_schemas(agent, user.role),
        max_steps=agent.max_steps,
        model_override=agent.model_name,
        shared_context=context,
        timeout_s=_llm_timeout(agent),
    )
    if llm_plan is not None:
        understood, steps, tokens, cost, model = llm_plan
        return understood, steps, tokens, cost, model
    return "", plan_tools_for_goal(agent, goal, user.role), 0, 0.0, ""


def _intent(agent: AgentDefinition, goal: str, plan: list[dict[str, Any]]) -> str:
    tools = ", ".join(dict.fromkeys(str(p.get("tool")) for p in plan)) or "no tools"
    return f"{agent.name}: {goal.strip()[:240]} | plan: {tools}"


def _llm_timeout(agent: AgentDefinition) -> int:
    # Bounded LLM budget per call: long enough for a normal completion, short enough
    # that an unhealthy provider cannot stall a run for minutes.
    return max(5, min(12, int(agent.timeout_s or 60) // 5))


def _plan_usage(run: AgentRun) -> tuple[str, int, float]:
    """Plan-phase usage is attached by the planner; it lives on the run once executed."""
    return run.model_used, run.tokens_used, run.cost_usd


# ---- Phase 2: execute --------------------------------------------------------------


def execute_run(session: Session, run: AgentRun, *, user: User) -> AgentRun:
    """Execute a prepared (queued) run. All authority is re-read from the database here."""
    agent = get_agent(session, run.agent_slug)
    spec_problem = None
    if agent is None or agent.status != "active":
        spec_problem = f"Agent '{run.agent_slug}' is no longer active"
    elif not user.is_active:
        spec_problem = "Requesting user is no longer active"
    elif user.role not in (agent.allowed_roles or []):
        spec_problem = f"Role '{user.role}' is no longer authorized for agent '{run.agent_slug}'"
    elif user.id != run.user_id:
        spec_problem = "Run does not belong to the executing user"
    if spec_problem:
        run.status = "failed"
        run.error = spec_problem
        run.finished_at = datetime.now(UTC)
        session.add(run)
        session.commit()
        _deny(session, user, run.agent_slug, "run.revalidation_failed", spec_problem)
        return run

    planned_by = (
        _plan(session, agent, user, run.goal, run.shared_context)
        if run.plan
        in (
            None,
            [],
        )
        else None
    )
    if planned_by is not None:
        run.understood_intent, run.plan, tokens, cost, model = planned_by
        run.model_used, run.tokens_used, run.cost_usd = model, tokens, round(cost, 6)
    # Re-check the injection guard against LLM-free replans (defense in depth)
    injection = detect_prompt_injection(run.goal)
    if injection:
        run.status = "failed"
        run.error = injection
        run.finished_at = datetime.now(UTC)
        session.add(run)
        session.commit()
        _deny(session, user, run.agent_slug, "prompt_injection.blocked", injection)
        return run

    run.status = "running"
    run.started_at = datetime.now(UTC)
    session.add(run)
    session.commit()
    session.refresh(run)

    record_audit_event(
        session,
        user_id=user.id,
        user_role=user.role,
        agent_slug=agent.slug,
        action="run.started",
        resource=f"run:{run.id}",
        outcome="allowed",
        run_id=run.id,
        details={
            "autonomy_mode": run.autonomy_mode,
            "planned_steps": len(run.plan or []),
            "model": run.model_used or "deterministic",
        },
    )

    ctx = ExecutionContext(
        session=session,
        user=user,
        agent_slug=agent.slug,
        run_id=run.id,
        autonomy_mode=run.autonomy_mode,  # type: ignore[arg-type]
        shared_context=dict(run.shared_context or {}),
    )

    accessed: set[str] = set()
    actions: list[dict[str, Any]] = []
    summaries: list[str] = []
    data: dict[str, Any] = {}
    call_counts: dict[str, int] = {}
    tokens, cost = run.tokens_used, run.cost_usd
    retries_total = 0
    waiting = failed = False
    last_error: str | None = None
    deadline = datetime.now(UTC) + timedelta(seconds=int(agent.timeout_s or 60))

    for idx, item in enumerate(run.plan or []):
        # Cooperative cancellation + deadline (another process may cancel a background run)
        session.refresh(run)
        if run.status == "cancelled":
            _audit(session, user, agent.slug, run, "run.cancelled", "denied")
            return run
        if datetime.now(UTC) > deadline:
            failed = True
            last_error = f"Run exceeded its {agent.timeout_s}s execution budget after {idx} step(s)"
            actions.append({"tool": item.get("tool"), "status": "skipped", "error": last_error})
            summaries.append(f"{item.get('tool')}: skipped ({last_error})")
            continue

        tool_name = str(item.get("tool", ""))
        call_counts[tool_name] = call_counts.get(tool_name, 0) + 1
        limit = TOOL_REGISTRY[tool_name].max_calls_per_run if tool_name in TOOL_REGISTRY else 1
        if call_counts[tool_name] > limit:
            failed = True
            last_error = f"Tool '{tool_name}' exceeded its per-run call limit ({limit})"
            actions.append({"tool": tool_name, "status": "denied", "error": last_error})
            summaries.append(f"{tool_name}: {last_error}")
            continue

        step, result, approval, retries = execute_tool_step(
            ctx, agent, tool_name, item.get("args") or {}, idx
        )
        retries_total += retries
        if approval is not None:
            waiting = True
            actions.append(
                {
                    "tool": tool_name,
                    "status": "waiting_approval",
                    "approval_id": approval.id,
                    "step_id": step.id,
                    "summary": approval.action_summary,
                }
            )
            summaries.append(f"Approval required for '{tool_name}'.")
            continue
        if step.status in ("denied", "failed"):
            failed = True
            last_error = step.error
            actions.append(
                {"tool": tool_name, "status": step.status, "step_id": step.id, "error": step.error}
            )
            summaries.append(f"{tool_name}: {step.error}")
            continue
        assert result is not None
        accessed.update(result.resources)
        tokens += result.tokens_used
        cost += result.cost_usd
        actions.append(
            {
                "tool": tool_name,
                "status": "completed",
                "step_id": step.id,
                "summary": result.summary,
            }
        )
        summaries.append(result.summary)
        data[tool_name] = result.data

    summary = "\n".join(summaries) if summaries else "No actions were required."
    if data and not waiting:
        synth = synthesize_with_llm(
            agent_name=agent.name,
            system_prompt=agent.system_prompt,
            goal=run.goal,
            tool_summaries=summaries,
            result_data=data,
            model_override=agent.model_name,
            timeout_s=_llm_timeout(agent),
        )
        if synth is not None:
            summary, s_tokens, s_cost, s_model = synth
            tokens += s_tokens
            cost += s_cost
            run.model_used = run.model_used or s_model

    run.accessed_resources = sorted(accessed)
    run.actions_taken = actions
    run.result_data = redact_sensitive(data)
    run.result_summary = summary
    run.tokens_used = tokens
    run.cost_usd = round(cost, 6)
    run.retry_count = retries_total
    if waiting:
        run.status = "waiting_approval"
    elif failed and not data:
        run.status = "failed"
        run.error = last_error
        run.finished_at = datetime.now(UTC)
    else:
        run.status = "completed"
        if failed:
            run.error = last_error  # partial: some steps failed, others produced results
        run.finished_at = datetime.now(UTC)
    session.add(run)
    session.commit()
    session.refresh(run)

    if tokens:
        session.add(UsageEvent(user_id=user.id, type="agent_llm", chars=tokens, seconds=0.0))
        session.commit()

    set_memory(
        session,
        scope="user",
        owner_id=user.id,
        agent_slug=agent.slug,
        key="last_run",
        value={"run_id": run.id, "status": run.status, "summary": summary[:300]},
        ttl_seconds=86400,
    )
    _emit_run_event(run, agent.slug)
    return run


def _audit(
    session: Session, user: User, agent_slug: str, run: AgentRun, action: str, outcome: str
) -> None:
    record_audit_event(
        session,
        user_id=user.id,
        user_role=user.role,
        agent_slug=agent_slug,
        action=action,
        resource=f"run:{run.id}",
        outcome=outcome,
        run_id=run.id,
    )


def _emit_run_event(run: AgentRun, agent_slug: str) -> None:
    if run.status == "completed":
        emit_event("agent.run.completed", {"run_id": run.id, "agent_slug": agent_slug})
    elif run.status == "failed":
        emit_event(
            "agent.run.failed", {"run_id": run.id, "agent_slug": agent_slug, "error": run.error}
        )


def execute_agent_run(
    session: Session,
    *,
    user: User,
    agent_slug: str,
    goal: str,
    autonomy_mode: AutonomyMode | None = None,
    explicit_tools: list[dict[str, Any]] | None = None,
    idempotency_key: str | None = None,
    parent_run_id: str | None = None,
    shared_context: dict[str, Any] | None = None,
    skip_rate_limit: bool = False,
) -> AgentRun:
    """Prepare and execute a single specialized agent run in one call."""
    run = prepare_run(
        session,
        user=user,
        agent_slug=agent_slug,
        goal=goal,
        autonomy_mode=autonomy_mode,
        explicit_tools=explicit_tools,
        idempotency_key=idempotency_key,
        parent_run_id=parent_run_id,
        shared_context=shared_context,
        skip_rate_limit=skip_rate_limit,
    )
    if run.status != "queued":
        return run  # idempotent replay of an already-executed run
    return execute_run(session, run, user=user)


def execute_prepared_run(session: Session, run_id: str) -> AgentRun | None:
    """Worker entry point: load a persisted queued run and execute it under fresh authority."""
    from app.agents.orchestrator import execute_orchestrated

    run = session.get(AgentRun, run_id)
    if run is None or run.status != "queued":
        return run
    user = session.get(User, run.user_id)
    if user is None:
        run.status = "failed"
        run.error = "Requesting user no longer exists"
        run.finished_at = datetime.now(UTC)
        session.add(run)
        session.commit()
        return run
    if run.agent_slug == "orchestrator":
        return execute_orchestrated(session, run, user=user)
    return execute_run(session, run, user=user)


# ---- Tool step: RBAC, validation, gates, retries ------------------------------------


def _denied_step(
    ctx: ExecutionContext,
    agent: AgentDefinition,
    tool_name: str,
    raw_args: dict[str, Any],
    step_index: int,
    status: str,
    err: str,
    action: str,
    **extra: Any,
) -> tuple[AgentStep, None, None, int]:
    step = AgentStep(
        run_id=ctx.run_id,
        step_index=step_index,
        step_type="tool_call",
        agent_slug=agent.slug,
        tool_name=tool_name,
        input_data=redact_sensitive(raw_args),
        status=status,
        error=err,
    )
    ctx.session.add(step)
    ctx.session.commit()
    record_audit_event(
        ctx.session,
        user_id=ctx.user_id,
        user_role=ctx.user_role,
        agent_slug=agent.slug,
        action=action,
        resource=tool_name,
        outcome="denied" if status == "denied" else "failed",
        run_id=ctx.run_id,
        details={"reason": err, "step_id": step.id, **extra},
    )
    return step, None, None, 0


def execute_tool_step(
    ctx: ExecutionContext,
    agent: AgentDefinition,
    tool_name: str,
    raw_args: dict[str, Any],
    step_index: int,
    *,
    bypass_approval_check: bool = False,
) -> tuple[AgentStep, ToolResult | None, AgentApproval | None, int]:
    """Authorize, validate, gate, then execute one tool call.

    Returns ``(step, result, approval, retries_used)``. Approval gates are decided
    server-side from the tool contract and the run's autonomy mode — never by the model.
    """
    t0 = time.perf_counter()
    spec = TOOL_REGISTRY.get(tool_name)

    if spec is None or tool_name not in (agent.allowed_tools or []):
        err = f"Tool '{tool_name}' is not allowed for agent '{agent.slug}'."
        return _denied_step(
            ctx, agent, tool_name, raw_args, step_index, "denied", err, "tool.denied"
        )
    if not spec.can_be_called_by(ctx.user_role):
        err = f"Role '{ctx.user_role}' is not authorized to invoke tool '{tool_name}'."
        return _denied_step(
            ctx,
            agent,
            tool_name,
            raw_args,
            step_index,
            "denied",
            err,
            "tool.denied",
            required_permission=spec.required_permission,
        )
    try:
        validated = spec.input_schema.model_validate(raw_args)
    except ValidationError as e:
        first = e.errors()[0] if e.errors() else {}
        err = f"Invalid arguments for '{tool_name}': {first.get('msg', 'validation failed')}"
        return _denied_step(
            ctx, agent, tool_name, raw_args, step_index, "failed", err, "tool.validation_failed"
        )
    safe_args = redact_sensitive(validated.model_dump())

    if ctx.autonomy_mode == "assistant" and spec.risk != "read":
        err = f"Autonomy mode 'assistant' is read-only; '{tool_name}' was not executed."
        return _denied_step(
            ctx, agent, tool_name, safe_args, step_index, "denied", err, "tool.denied"
        )

    # Mandatory gates (requires_approval) can never be bypassed by any autonomy mode.
    if not bypass_approval_check and spec.needs_approval_for_mode(ctx.autonomy_mode):  # type: ignore[arg-type]
        return _open_approval(ctx, agent, spec, safe_args, step_index), None, _last_approval(ctx), 0

    retries = 0
    attempts = 1 + (TRANSIENT_RETRIES if spec.idempotent else 0)
    result: ToolResult | None = None
    for attempt in range(attempts):
        try:
            result = spec.handler(ctx, validated)
            break
        except Exception as e:  # tool crashed: recorded, never silently swallowed
            ctx.session.rollback()
            if attempt + 1 < attempts:
                retries += 1
                time.sleep(0.05 * (attempt + 1))
                continue
            err = f"{type(e).__name__}: {str(e)[:200]}"
            logger.error("Tool '%s' crashed in run %s: %s", tool_name, ctx.run_id, err)
            step = AgentStep(
                run_id=ctx.run_id,
                step_index=step_index,
                step_type="tool_call",
                agent_slug=agent.slug,
                tool_name=tool_name,
                input_data=safe_args,
                status="failed",
                error=err,
                duration_ms=int((time.perf_counter() - t0) * 1000),
            )
            ctx.session.add(step)
            ctx.session.commit()
            record_audit_event(
                ctx.session,
                user_id=ctx.user_id,
                user_role=ctx.user_role,
                agent_slug=agent.slug,
                action="tool.failed",
                resource=tool_name,
                outcome="failed",
                run_id=ctx.run_id,
                details={"error": err, "retries": retries, "step_id": step.id},
            )
            return (
                step,
                ToolResult(ok=False, summary="Tool execution failed", error=err),
                None,
                retries,
            )

    assert result is not None
    duration_ms = int((time.perf_counter() - t0) * 1000)
    step = AgentStep(
        run_id=ctx.run_id,
        step_index=step_index,
        step_type="tool_call",
        agent_slug=agent.slug,
        tool_name=tool_name,
        input_data=safe_args,
        output_data=redact_sensitive({"summary": result.summary, "data": result.data}),
        status="completed" if result.ok else "failed",
        error=result.error,
        duration_ms=duration_ms,
    )
    ctx.session.add(step)
    ctx.session.commit()
    session_refresh(ctx.session, step)
    record_audit_event(
        ctx.session,
        user_id=ctx.user_id,
        user_role=ctx.user_role,
        agent_slug=agent.slug,
        action="tool.executed" if result.ok else "tool.failed",
        resource=tool_name,
        outcome="executed" if result.ok else "failed",
        run_id=ctx.run_id,
        details={
            "duration_ms": duration_ms,
            "retries": retries,
            "summary": result.summary,
            "resources": result.resources,
            "step_id": step.id,
        },
    )
    return step, result, None, retries


def session_refresh(session: Session, obj: Any) -> None:
    session.refresh(obj)


def _open_approval(
    ctx: ExecutionContext,
    agent: AgentDefinition,
    spec: ToolSpec,
    safe_args: dict[str, Any],
    step_index: int,
) -> AgentStep:
    step = AgentStep(
        run_id=ctx.run_id,
        step_index=step_index,
        step_type="approval_gate",
        agent_slug=agent.slug,
        tool_name=spec.name,
        input_data=safe_args,
        status="waiting_approval",
    )
    ctx.session.add(step)
    ctx.session.commit()
    ctx.session.refresh(step)
    approval = AgentApproval(
        run_id=ctx.run_id,
        step_id=step.id,
        agent_slug=agent.slug,
        tool_name=spec.name,
        action_summary=f"{agent.name} requests approval to run '{spec.name}' with {safe_args}",
        arguments=safe_args,
        requested_by_user_id=ctx.user_id,
        # mandatory gates keep the contract's approver; mode confirmations go to the requester
        required_role=spec.approval_role if spec.requires_approval else "requester",
        status="pending",
        expires_at=datetime.now(UTC) + timedelta(hours=APPROVAL_TTL_HOURS),
    )
    ctx.session.add(approval)
    ctx.session.commit()
    ctx.session.refresh(approval)
    record_audit_event(
        ctx.session,
        user_id=ctx.user_id,
        user_role=ctx.user_role,
        agent_slug=agent.slug,
        action="approval.requested",
        resource=spec.name,
        outcome="pending_approval",
        run_id=ctx.run_id,
        details={"approval_id": approval.id, "arguments": safe_args, "step_id": step.id},
    )
    emit_event(
        "agent.approval.requested",
        {"approval_id": approval.id, "run_id": ctx.run_id, "tool": spec.name},
    )
    step.output_data = {"approval_id": approval.id, "action_summary": approval.action_summary}
    ctx.session.add(step)
    ctx.session.commit()
    return step


def _last_approval(ctx: ExecutionContext) -> AgentApproval | None:
    return ctx.session.exec(
        select(AgentApproval)
        .where(AgentApproval.run_id == ctx.run_id)
        .order_by(AgentApproval.created_at.desc())  # type: ignore[union-attr]
    ).first()


# ---- Approvals ---------------------------------------------------------------------


def _cancel_sibling_approvals(session: Session, run: AgentRun, decider_id: str, note: str) -> int:
    siblings = session.exec(
        select(AgentApproval).where(
            AgentApproval.run_id == run.id, AgentApproval.status == "pending"
        )
    ).all()
    for sib in siblings:
        sib.status = "cancelled"
        sib.decided_by_user_id = decider_id
        sib.decision_note = note
        sib.decided_at = datetime.now(UTC)
        session.add(sib)
    return len(siblings)


def _finish_run(session: Session, run: AgentRun) -> AgentRun:
    session.add(run)
    session.commit()
    session.refresh(run)
    if run.parent_run_id:
        reconcile_parent_run(session, run.parent_run_id)
    return run


def decide_approval(
    session: Session,
    *,
    approval_id: str,
    decider: User,
    decision: str,
    note: str = "",
) -> tuple[AgentApproval, AgentRun]:
    """Approve or reject a pending gate, re-validating every permission right before execution."""
    approval = session.get(AgentApproval, approval_id)
    if approval is None:
        raise ValueError("Approval request not found")
    if approval.status != "pending":
        raise ValueError(f"Approval is already '{approval.status}'")
    if _as_utc(approval.expires_at) < datetime.now(UTC):
        approval.status = "expired"
        session.add(approval)
        session.commit()
        raise ValueError("Approval request has expired")

    if not can_decide_approval(decider, approval):
        record_audit_event(
            session,
            user_id=decider.id,
            user_role=decider.role,
            agent_slug=approval.agent_slug,
            action="approval.denied",
            resource=approval.id,
            outcome="denied",
            run_id=approval.run_id,
            details={"reason": "Not authorized to decide this approval"},
        )
        raise PermissionError("You are not authorized to decide this approval request")
    if decision not in ("approve", "reject"):
        raise ValueError("decision must be 'approve' or 'reject'")

    run = session.get(AgentRun, approval.run_id)
    if run is None:
        raise ValueError("Associated agent run not found")

    approval.status = "approved" if decision == "approve" else "rejected"
    approval.decided_by_user_id = decider.id
    approval.decision_note = note
    approval.decided_at = datetime.now(UTC)
    session.add(approval)
    session.commit()

    record_audit_event(
        session,
        user_id=decider.id,
        user_role=decider.role,
        agent_slug=approval.agent_slug,
        action=f"approval.{approval.status}",
        resource=approval.tool_name,
        outcome="allowed" if decision == "approve" else "denied",
        run_id=run.id,
        details={
            "approval_id": approval.id,
            "note": note,
            "self_approved": decider.id == approval.requested_by_user_id,
        },
    )

    if decision == "reject":
        _cancel_sibling_approvals(session, run, decider.id, "Cancelled after a sibling rejection")
        run.status = "cancelled"
        run.error = f"Approval rejected by {decider.email}: {note or 'no reason provided'}"
        run.finished_at = datetime.now(UTC)
        return approval, _finish_run(session, run)

    # Re-validate the requester, the agent, AND the tool's role contract immediately before execution.
    requester = session.get(User, approval.requested_by_user_id)
    agent = get_agent(session, approval.agent_slug)
    spec = TOOL_REGISTRY.get(approval.tool_name)
    revalidation = (
        requester is not None
        and requester.is_active
        and agent is not None
        and agent.status == "active"
        and requester.role in (agent.allowed_roles or [])
        and spec is not None
        and approval.tool_name in (agent.allowed_tools or [])
        and spec.can_be_called_by(requester.role)
    )
    if not revalidation:
        err = "Revalidation failed before execution: the requester, role, or agent changed"
        record_audit_event(
            session,
            user_id=decider.id,
            user_role=decider.role,
            agent_slug=approval.agent_slug,
            action="approval.revalidation_failed",
            resource=approval.tool_name,
            outcome="denied",
            run_id=run.id,
            details={"approval_id": approval.id, "reason": err},
        )
        run.status = "failed"
        run.error = err
        run.finished_at = datetime.now(UTC)
        return approval, _finish_run(session, run)

    assert requester is not None and agent is not None
    ctx = ExecutionContext(
        session=session,
        user=requester,
        agent_slug=agent.slug,
        run_id=run.id,
        autonomy_mode=run.autonomy_mode,  # type: ignore[arg-type]
        shared_context=dict(run.shared_context or {}),
    )
    step_count = int(
        session.exec(
            select(func.count()).select_from(AgentStep).where(AgentStep.run_id == run.id)
        ).one()
    )
    _, result, _, retries = execute_tool_step(
        ctx,
        agent,
        approval.tool_name,
        approval.arguments or {},
        step_count,
        bypass_approval_check=True,
    )
    run.retry_count = (run.retry_count or 0) + retries

    actions = list(run.actions_taken or [])
    data = dict(run.result_data or {})
    if result is not None and result.ok:
        actions.append(
            {"tool": approval.tool_name, "status": "completed", "summary": result.summary}
        )
        data[approval.tool_name] = redact_sensitive(result.data)
        run.actions_taken = actions
        run.result_data = data
        run.accessed_resources = sorted(set(run.accessed_resources or []) | set(result.resources))
        run.result_summary = (
            f"{run.result_summary}\nApproved and executed: {result.summary}".strip()
        )
        run.error = None
        still_pending = session.exec(
            select(AgentApproval).where(
                AgentApproval.run_id == run.id, AgentApproval.status == "pending"
            )
        ).first()
        run.status = "waiting_approval" if still_pending is not None else "completed"
        run.finished_at = None if still_pending is not None else datetime.now(UTC)
    else:
        run.status = "failed"
        run.error = (
            result.error if result is not None else None
        ) or "Approved tool execution failed"
        run.finished_at = datetime.now(UTC)
    return approval, _finish_run(session, run)


def cancel_run(session: Session, *, run: AgentRun, user: User) -> AgentRun:
    """Cancel a run that has not reached a terminal state; pending gates are cancelled with it."""
    if user.role != "admin" and run.user_id != user.id:
        raise PermissionError("Not authorized to cancel this run")
    if run.status in ("completed", "failed", "cancelled"):
        return run
    _cancel_sibling_approvals(session, run, user.id, "Run cancelled")
    run.status = "cancelled"
    run.error = run.error or f"Cancelled by {user.email}"
    run.finished_at = datetime.now(UTC)
    record_audit_event(
        session,
        user_id=user.id,
        user_role=user.role,
        agent_slug=run.agent_slug,
        action="run.cancelled",
        resource=f"run:{run.id}",
        outcome="denied",
        run_id=run.id,
    )
    return _finish_run(session, run)


# ---- Recovery & maintenance --------------------------------------------------------


def reconcile_parent_run(session: Session, parent_run_id: str) -> AgentRun | None:
    """Recompute an orchestrated parent's status from its children after a child resolves."""
    parent = session.get(AgentRun, parent_run_id)
    if parent is None:
        return None
    children = session.exec(
        select(AgentRun)
        .where(AgentRun.parent_run_id == parent_run_id)
        .order_by(AgentRun.created_at.asc())  # type: ignore[union-attr]
    ).all()
    if not children:
        return parent
    statuses = {c.status for c in children}
    parent.accessed_resources = sorted({r for c in children for r in (c.accessed_resources or [])})
    parent.tokens_used = sum(c.tokens_used or 0 for c in children)
    parent.cost_usd = round(sum(c.cost_usd or 0.0 for c in children), 6)
    if run_is_active_status(statuses) or "waiting_approval" in statuses:
        parent.status = "waiting_approval"
    elif "completed" in statuses:
        parent.status, parent.finished_at = "completed", datetime.now(UTC)
    elif statuses == {"cancelled"}:
        parent.status, parent.finished_at = "cancelled", datetime.now(UTC)
    else:
        parent.status, parent.finished_at = "failed", datetime.now(UTC)
        parent.error = next((c.error for c in children if c.error), "Delegated runs failed")
    session.add(parent)
    session.commit()
    session.refresh(parent)
    return parent


def run_is_active_status(statuses: set[str]) -> bool:
    return bool(statuses & set(ACTIVE_STATUSES))


def recover_interrupted_runs(session: Session, stale_after_seconds: int = 180) -> int:
    """Fail runs left ``running`` by a crash/restart (too old to be genuinely in flight)."""
    cutoff = datetime.now(UTC) - timedelta(seconds=stale_after_seconds)
    recovered = 0
    for run in session.exec(select(AgentRun).where(AgentRun.status == "running")).all():
        if _as_utc(run.started_at or run.created_at) > cutoff:
            continue
        run.status = "failed"
        run.error = "Interrupted by a process restart — safe to retry"
        run.finished_at = datetime.now(UTC)
        session.add(run)
        session.commit()
        record_audit_event(
            session,
            user_id=run.user_id,
            user_role=run.user_role,
            agent_slug=run.agent_slug,
            action="run.recovered_interrupted",
            resource=f"run:{run.id}",
            outcome="failed",
            run_id=run.id,
        )
        recovered += 1
    return recovered


def expire_stale_approvals(session: Session) -> int:
    """Expire overdue pending gates; a run left without any pending gate is cancelled."""
    now = datetime.now(UTC)
    expired = 0
    for approval in session.exec(
        select(AgentApproval).where(AgentApproval.status == "pending")
    ).all():
        if _as_utc(approval.expires_at) >= now:
            continue
        approval.status = "expired"
        session.add(approval)
        session.commit()
        run = session.get(AgentRun, approval.run_id)
        if run is not None and run.status == "waiting_approval":
            _cancel_sibling_approvals(
                session, run, approval.requested_by_user_id, "Sibling approval expired"
            )
            session.commit()
            still_pending = session.exec(
                select(AgentApproval).where(
                    AgentApproval.run_id == run.id, AgentApproval.status == "pending"
                )
            ).first()
            if still_pending is None:
                run.status = "cancelled"
                run.error = "Approval request expired before a decision was made"
                run.finished_at = now
                _finish_run(session, run)
                continue
        expired += 1
    return expired


def retry_agent_run(session: Session, *, run_id: str, user: User) -> AgentRun:
    """Re-run a failed or cancelled run as a NEW run under the user's current permissions."""
    from app.agents.orchestrator import run_orchestrated

    original = session.get(AgentRun, run_id)
    if original is None:
        raise ValueError("Run not found")
    if user.role != "admin" and original.user_id != user.id:
        raise PermissionError("Not authorized to retry this run")
    if original.status not in ("failed", "cancelled"):
        raise ValueError(
            f"Only failed or cancelled runs can be retried (status: {original.status})"
        )
    if original.agent_slug == "orchestrator":
        retried = run_orchestrated(
            session, user=user, goal=original.goal, autonomy_mode=original.autonomy_mode
        )  # type: ignore[arg-type]
    else:
        retried = execute_agent_run(
            session,
            user=user,
            agent_slug=original.agent_slug,
            goal=original.goal,
            autonomy_mode=original.autonomy_mode,  # type: ignore[arg-type]
        )
    retried.error = f"{retried.error + ' | ' if retried.error else ''}retry of run {original.id}"
    session.add(retried)
    session.commit()
    session.refresh(retried)
    return retried
