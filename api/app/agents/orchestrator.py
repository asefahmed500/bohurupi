"""Multi-agent orchestrator: routes, decomposes, and coordinates specialized Bohurupi agents
using structured delegation messages and shared workflow state."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlmodel import Session, select

from app.agents.audit import record_audit_event
from app.agents.llm_engine import decompose_with_llm, synthesize_with_llm
from app.agents.rbac import resolve_autonomy_mode
from app.agents.registry import list_agents_for_role
from app.agents.runtime import enforce_run_guards, execute_agent_run
from app.agents.types import AutonomyMode, detect_prompt_injection, redact_sensitive
from app.db.models import AgentRun, AgentStep, User
from app.services.automation import emit_event


def select_agents_for_goal(goal: str, available_slugs: set[str]) -> list[str]:
    """Deterministic multi-agent router matching natural-language goals to specialized agents."""
    g = goal.lower()
    selected: list[str] = []

    if any(
        k in g
        for k in (
            "usage",
            "analytics",
            "kpi",
            "trend",
            "month",
            "report",
            "metric",
            "performance",
            "period",
        )
    ):
        if "bi" in available_slugs:
            selected.append("bi")
    if any(
        k in g for k in ("ticket", "support", "moderat", "engine", "tts", "operations", "overdue")
    ):
        if "operations" in available_slugs:
            selected.append("operations")
    if any(
        k in g
        for k in (
            "data quality",
            "duplicate",
            "hygiene",
            "inconsisten",
            "validate",
            "knowledge",
            "tenant",
            "coverage",
        )
    ):
        if "data" in available_slugs:
            selected.append("data")
    if any(
        k in g
        for k in (
            "draft",
            "reply",
            "respond",
            "follow-up",
            "follow up",
            "email",
            "unanswered",
            "summarize",
            "conversation",
        )
    ):
        if "communication" in available_slugs:
            selected.append("communication")
    if any(
        k in g for k in ("webhook", "automation", "workflow", "delivery", "escalat", "retention")
    ):
        if "workflow" in available_slugs:
            selected.append("workflow")
    if any(k in g for k in ("compliance", "audit", "consent", "security", "policy", "chain")):
        if "compliance" in available_slugs:
            selected.append("compliance")
    if any(k in g for k in ("briefing", "summary", "my ", "personal", "daily", "status")):
        if "assistant" in available_slugs and not selected:
            selected.append("assistant")

    if not selected:
        if "assistant" in available_slugs:
            selected.append("assistant")
        elif available_slugs:
            selected.append(sorted(available_slugs)[0])

    return selected


def run_orchestrated(
    session: Session,
    *,
    user: User,
    goal: str,
    autonomy_mode: AutonomyMode | None = None,
    idempotency_key: str | None = None,
    skip_rate_limit: bool = False,
) -> AgentRun:
    """Coordinate multiple specialized agents via structured delegation and shared workflow state."""
    # 1. Idempotency check BEFORE creating any orchestrated run
    if idempotency_key:
        existing = session.exec(
            select(AgentRun).where(
                AgentRun.user_id == user.id,
                AgentRun.idempotency_key == idempotency_key,
            )
        ).first()
        if existing is not None:
            return existing

    # 2. Prompt injection guard
    injection = detect_prompt_injection(goal)
    if injection:
        record_audit_event(
            session,
            user_id=user.id,
            user_role=user.role,
            agent_slug="orchestrator",
            action="prompt_injection.blocked",
            resource="orchestrator",
            outcome="denied",
            details={"reason": injection},
        )
        raise PermissionError(injection)

    # 3. Validate autonomy mode against user role ceiling
    effective_mode = resolve_autonomy_mode(autonomy_mode, "copilot", user.role)

    # 4. Rate & concurrency limits
    enforce_run_guards(session, user, skip_rate_limit=skip_rate_limit)

    available = [a for a in list_agents_for_role(session, user.role) if a.status == "active"]
    if not available:
        raise PermissionError("No active agents are available for your role")
    active_slugs = {a.slug for a in available}

    # 5. Decompose via LLM if configured, else deterministic multi-agent selection
    tokens_used = 0
    cost_usd = 0.0
    model_used = ""
    understood_intent = ""
    delegations: list[dict[str, str]] = []

    llm_decomp = decompose_with_llm(
        goal=goal,
        user_role=user.role,
        available_agents=[
            {"slug": a.slug, "name": a.name, "description": a.description, "tools": a.allowed_tools}
            for a in available
        ],
    )
    if llm_decomp is not None:
        understood_intent, delegations, d_tok, d_cost, model_used = llm_decomp
        tokens_used += d_tok
        cost_usd += d_cost
    else:
        slugs = select_agents_for_goal(goal, active_slugs)
        delegations = [
            {"agent_slug": s, "sub_goal": goal, "rationale": "Matched domain capability"}
            for s in slugs
        ]
        understood_intent = f"Multi-agent orchestration across: {', '.join(slugs)}"

    # Single-agent goal: delegate directly without parent wrapper overhead
    if len(delegations) == 1:
        return execute_agent_run(
            session,
            user=user,
            agent_slug=delegations[0]["agent_slug"],
            goal=delegations[0]["sub_goal"],
            autonomy_mode=autonomy_mode,
            idempotency_key=idempotency_key,
            skip_rate_limit=True,  # already verified above
        )

    parent = AgentRun(
        agent_slug="orchestrator",
        user_id=user.id,
        user_role=user.role,
        autonomy_mode=effective_mode,
        goal=goal,
        understood_intent=understood_intent,
        status="running",
        plan=[
            {
                "delegate_to": d["agent_slug"],
                "goal": d["sub_goal"],
                "rationale": d.get("rationale", ""),
            }
            for d in delegations
        ],
        model_used=model_used,
        tokens_used=tokens_used,
        cost_usd=round(cost_usd, 6),
        idempotency_key=idempotency_key,
        started_at=datetime.now(UTC),
    )
    session.add(parent)
    session.commit()
    session.refresh(parent)

    record_audit_event(
        session,
        user_id=user.id,
        user_role=user.role,
        agent_slug="orchestrator",
        action="orchestration.started",
        resource=f"run:{parent.id}",
        outcome="allowed",
        run_id=parent.id,
        details={"delegates": [d["agent_slug"] for d in delegations]},
    )

    accessed: list[str] = []
    actions: list[dict[str, Any]] = []
    summaries: list[str] = []
    combined_data: dict[str, Any] = {}
    shared_state: dict[str, Any] = {"original_goal": goal, "handoffs": []}
    any_waiting = False
    any_completed = False
    step_idx = 0

    for d in delegations:
        slug = d["agent_slug"]
        sub_goal = d["sub_goal"]
        try:
            sub_run = execute_agent_run(
                session,
                user=user,
                agent_slug=slug,
                goal=sub_goal,
                autonomy_mode=autonomy_mode,
                parent_run_id=parent.id,
                shared_context=shared_state,
                skip_rate_limit=True,
            )
        except Exception as e:
            err = f"{type(e).__name__}: {str(e)[:200]}"
            step = AgentStep(
                run_id=parent.id,
                step_index=step_idx,
                step_type="delegation",
                agent_slug=slug,
                tool_name=f"delegate:{slug}",
                input_data={"goal": sub_goal},
                status="failed",
                error=err,
            )
            step_idx += 1
            session.add(step)
            session.commit()
            actions.append({"agent": slug, "status": "failed", "error": err})
            summaries.append(f"[{slug}] Failed: {err}")
            continue

        step = AgentStep(
            run_id=parent.id,
            step_index=step_idx,
            step_type="delegation",
            agent_slug=slug,
            tool_name=f"delegate:{slug}",
            input_data={
                "goal": sub_goal,
                "rationale": d.get("rationale", ""),
                "handoff_keys": list(shared_state.keys()),
            },
            output_data={
                "sub_run_id": sub_run.id,
                "status": sub_run.status,
                "summary": sub_run.result_summary,
                "accessed_resources": sub_run.accessed_resources,
            },
            status=sub_run.status,
            error=sub_run.error,
        )
        step_idx += 1
        session.add(step)
        session.commit()

        # Pass structured findings forward into shared workflow context for downstream agents
        handoff_msg = {
            "from_agent": slug,
            "sub_run_id": sub_run.id,
            "status": sub_run.status,
            "summary": sub_run.result_summary[:400],
            "resources": sub_run.accessed_resources or [],
        }
        shared_state["handoffs"].append(handoff_msg)
        shared_state[slug] = {
            "status": sub_run.status,
            "summary": sub_run.result_summary[:400],
        }

        accessed.extend(sub_run.accessed_resources or [])
        actions.append(
            {
                "agent": slug,
                "sub_run_id": sub_run.id,
                "status": sub_run.status,
                "summary": sub_run.result_summary,
            }
        )
        summaries.append(f"[{slug}] {sub_run.result_summary}")
        combined_data[slug] = sub_run.result_data
        tokens_used += sub_run.tokens_used
        cost_usd += sub_run.cost_usd
        if sub_run.status == "waiting_approval":
            any_waiting = True
        if sub_run.status == "completed":
            any_completed = True

    final_summary = "\n".join(summaries)
    if combined_data and not any_waiting:
        synth = synthesize_with_llm(
            agent_name="Bohurupi Multi-Agent Orchestrator",
            system_prompt=(
                "Combine the verified findings from the delegated specialist agents into one "
                "clear executive response with actionable recommendations."
            ),
            goal=goal,
            tool_summaries=summaries,
            result_data=combined_data,
        )
        if synth is not None:
            s_text, s_tok, s_cost, s_model = synth
            final_summary = s_text
            tokens_used += s_tok
            cost_usd += s_cost
            model_used = model_used or s_model

    parent.accessed_resources = sorted(set(accessed))
    parent.actions_taken = actions
    parent.shared_context = redact_sensitive(shared_state)
    parent.result_data = redact_sensitive(combined_data)
    parent.result_summary = final_summary
    parent.tokens_used = tokens_used
    parent.cost_usd = round(cost_usd, 6)
    parent.model_used = model_used

    if any_waiting:
        parent.status = "waiting_approval"
    elif any_completed:
        parent.status = "completed"
        parent.finished_at = datetime.now(UTC)
        emit_event("agent.run.completed", {"run_id": parent.id, "agent_slug": "orchestrator"})
    else:
        parent.status = "failed"
        parent.finished_at = datetime.now(UTC)
        emit_event("agent.run.failed", {"run_id": parent.id, "agent_slug": "orchestrator"})

    session.add(parent)
    session.commit()
    session.refresh(parent)
    return parent
