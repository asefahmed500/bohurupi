"""AI Agent Platform REST API: registry, runs, approvals, automation rules, audit, health."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlmodel import Session, select

from app.agents.audit import verify_audit_chain
from app.agents.orchestrator import run_orchestrated
from app.agents.rbac import resolve_autonomy_mode
from app.agents.registry import (
    ensure_default_agents,
    get_agent,
    list_agents_for_role,
    update_agent_definition,
)
from app.agents.runtime import decide_approval, execute_agent_run
from app.agents.tools import TOOL_REGISTRY
from app.agents.types import AutonomyMode
from app.db.models import (
    AgentApproval,
    AgentAuditEvent,
    AgentAutomationRule,
    AgentRun,
    AgentStep,
    User,
)
from app.db.session import get_session
from app.deps import get_current_user, require_admin

router = APIRouter(prefix="/agents", tags=["agents"])


# ---- Schemas ----


class AgentPatchIn(BaseModel):
    status: Literal["active", "paused", "disabled"] | None = None
    autonomy_mode: AutonomyMode | None = None
    max_steps: int | None = Field(default=None, ge=1, le=25)
    timeout_s: int | None = Field(default=None, ge=5, le=300)
    model_name: str | None = None


class RunCreateIn(BaseModel):
    goal: str = Field(min_length=2, max_length=4000)
    agent_slug: str | None = None  # omit or "auto" to use multi-agent orchestrator
    autonomy_mode: AutonomyMode | None = None
    explicit_tools: list[dict[str, Any]] | None = None
    idempotency_key: str | None = Field(default=None, max_length=128)


class ApprovalDecisionIn(BaseModel):
    decision: Literal["approve", "reject"]
    note: str = Field(default="", max_length=500)


class RuleCreateIn(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    agent_slug: str
    trigger_type: Literal["event", "schedule", "manual"] = "event"
    trigger_config: dict[str, Any] = Field(default_factory=dict)
    goal_template: str = Field(min_length=2, max_length=2000)
    autonomy_mode: AutonomyMode = "supervised"


class RulePatchIn(BaseModel):
    is_active: bool | None = None
    autonomy_mode: AutonomyMode | None = None


# ---- Agent Registry ----


@router.get("")
def list_agents(
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    agents = list_agents_for_role(session, user.role)
    return {
        "agents": [
            {
                "slug": a.slug,
                "name": a.name,
                "description": a.description,
                "category": a.category,
                "version": a.version,
                "status": a.status,
                "autonomy_mode": a.autonomy_mode,
                "allowed_roles": a.allowed_roles,
                "allowed_tools": [
                    {
                        "name": t,
                        "risk": TOOL_REGISTRY[t].risk,
                        "requires_approval": TOOL_REGISTRY[t].requires_approval,
                        "description": TOOL_REGISTRY[t].description,
                    }
                    for t in (a.allowed_tools or [])
                    if t in TOOL_REGISTRY
                ],
                "max_steps": a.max_steps,
                "timeout_s": a.timeout_s,
            }
            for a in agents
        ]
    }


@router.patch("/{slug}")
def patch_agent(
    slug: str,
    body: AgentPatchIn,
    _admin: User = Depends(require_admin),
    session: Session = Depends(get_session),
):
    updated = update_agent_definition(
        session,
        slug,
        status=body.status,
        autonomy_mode=body.autonomy_mode,
        max_steps=body.max_steps,
        timeout_s=body.timeout_s,
        model_name=body.model_name,
    )
    if updated is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Unknown agent '{slug}'")
    return updated


# ---- Runs & Execution ----


@router.post("/runs", status_code=201)
def create_run(
    body: RunCreateIn,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    ensure_default_agents(session)
    try:
        if not body.agent_slug or body.agent_slug == "auto":
            run = run_orchestrated(
                session,
                user=user,
                goal=body.goal,
                autonomy_mode=body.autonomy_mode,
                idempotency_key=body.idempotency_key,
            )
        else:
            run = execute_agent_run(
                session,
                user=user,
                agent_slug=body.agent_slug,
                goal=body.goal,
                autonomy_mode=body.autonomy_mode,
                explicit_tools=body.explicit_tools,
                idempotency_key=body.idempotency_key,
            )
    except PermissionError as e:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(e)) from e
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e)) from e

    return _serialize_run_detail(session, run)


@router.get("/runs")
def list_runs(
    limit: int = Query(default=30, ge=1, le=200),
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    stmt = select(AgentRun).order_by(AgentRun.created_at.desc())  # type: ignore[union-attr]
    if user.role != "admin":
        stmt = stmt.where(AgentRun.user_id == user.id)
    rows = session.exec(stmt.limit(limit)).all()
    return {"runs": rows}


@router.get("/runs/{run_id}")
def get_run(
    run_id: str,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    run = session.get(AgentRun, run_id)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Run not found")
    if user.role != "admin" and run.user_id != user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not authorized to view this run")
    return _serialize_run_detail(session, run)


@router.post("/runs/{run_id}/cancel")
def cancel_run(
    run_id: str,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    run = session.get(AgentRun, run_id)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Run not found")
    if user.role != "admin" and run.user_id != user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not authorized to cancel this run")
    if run.status in ("completed", "failed", "cancelled"):
        return run
    # Runtime cancel: audited, expires pending approvals, resolves the parent run.
    from app.agents.runtime import cancel_run as cancel_run_audited

    return cancel_run_audited(session, run=run, user=user)


@router.post("/runs/{run_id}/retry", status_code=201)
def retry_run(
    run_id: str,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    from app.agents.runtime import retry_agent_run

    try:
        retried = retry_agent_run(session, run_id=run_id, user=user)
    except PermissionError as e:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(e)) from e
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e)) from e
    return _serialize_run_detail(session, retried)


def _serialize_run_detail(session: Session, run: AgentRun) -> dict[str, Any]:
    steps = session.exec(
        select(AgentStep).where(AgentStep.run_id == run.id).order_by(AgentStep.step_index.asc())  # type: ignore[union-attr]
    ).all()
    approvals = session.exec(select(AgentApproval).where(AgentApproval.run_id == run.id)).all()
    return {
        "run": run,
        "steps": steps,
        "approvals": approvals,
    }


# ---- Approvals ----


@router.get("/approvals")
def list_approvals(
    status_filter: str = Query(default="pending", alias="status"),
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    stmt = select(AgentApproval).order_by(AgentApproval.created_at.desc())  # type: ignore[union-attr]
    if status_filter != "all":
        stmt = stmt.where(AgentApproval.status == status_filter)
    if user.role != "admin":
        stmt = stmt.where(AgentApproval.requested_by_user_id == user.id)
    rows = session.exec(stmt.limit(100)).all()
    return {"approvals": rows}


@router.post("/approvals/{approval_id}/decide")
def decide(
    approval_id: str,
    body: ApprovalDecisionIn,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    try:
        approval, run = decide_approval(
            session,
            approval_id=approval_id,
            decider=user,
            decision=body.decision,
            note=body.note,
        )
    except PermissionError as e:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(e)) from e
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e)) from e
    return {"approval": approval, "run": run}


# ---- Automation Rules ----


@router.get("/rules")
def list_rules(
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    stmt = select(AgentAutomationRule).order_by(AgentAutomationRule.created_at.desc())  # type: ignore[union-attr]
    if user.role != "admin":
        stmt = stmt.where(AgentAutomationRule.owner_id == user.id)
    return {"rules": session.exec(stmt).all()}


@router.post("/rules", status_code=201)
def create_rule(
    body: RuleCreateIn,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    agent = get_agent(session, body.agent_slug)
    if agent is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Unknown agent '{body.agent_slug}'")
    if user.role not in (agent.allowed_roles or []):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            f"Role '{user.role}' cannot create automation rules for agent '{body.agent_slug}'",
        )
    rule = AgentAutomationRule(
        name=body.name,
        agent_slug=body.agent_slug,
        trigger_type=body.trigger_type,
        trigger_config=body.trigger_config,
        goal_template=body.goal_template,
        # Store the effective (clamped) mode: a rule can never grant more autonomy
        # than its owner's role ceiling.
        autonomy_mode=resolve_autonomy_mode(None, body.autonomy_mode, user.role),
        owner_id=user.id,
    )
    session.add(rule)
    session.commit()
    session.refresh(rule)
    return rule


@router.patch("/rules/{rule_id}")
def patch_rule(
    rule_id: str,
    body: RulePatchIn,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    rule = session.get(AgentAutomationRule, rule_id)
    if rule is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Rule not found")
    if user.role != "admin" and rule.owner_id != user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not authorized to modify this rule")
    if body.is_active is not None:
        rule.is_active = body.is_active
    if body.autonomy_mode is not None:
        rule.autonomy_mode = body.autonomy_mode
    session.add(rule)
    session.commit()
    session.refresh(rule)
    return rule


@router.post("/rules/{rule_id}/run", status_code=201)
def run_rule_now(
    rule_id: str,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    """Trigger an automation rule immediately and return the full durable run trace."""
    rule = session.get(AgentAutomationRule, rule_id)
    if rule is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Rule not found")
    if user.role != "admin" and rule.owner_id != user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not authorized to run this rule")
    try:
        run = execute_agent_run(
            session,
            user=user,
            agent_slug=rule.agent_slug,
            goal=rule.goal_template,
            autonomy_mode=resolve_autonomy_mode(None, rule.autonomy_mode, user.role),
        )
    except PermissionError as e:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(e)) from e
    except ValueError as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(e)) from e

    rule.last_run_at = datetime.now(UTC)
    session.add(rule)
    session.commit()
    return _serialize_run_detail(session, run)


@router.delete("/rules/{rule_id}", status_code=204)
def delete_rule(
    rule_id: str,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    rule = session.get(AgentAutomationRule, rule_id)
    if rule is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Rule not found")
    if user.role != "admin" and rule.owner_id != user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not authorized to delete this rule")
    session.delete(rule)
    session.commit()


# ---- Audit & Health ----


@router.get("/audit")
def list_audit(
    limit: int = Query(default=50, ge=1, le=500),
    verify: bool = Query(default=False),
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    stmt = select(AgentAuditEvent).order_by(AgentAuditEvent.created_at.desc())  # type: ignore[union-attr]
    if user.role != "admin":
        stmt = stmt.where(AgentAuditEvent.user_id == user.id)
    events = session.exec(stmt.limit(limit)).all()
    resp: dict[str, Any] = {"events": events}
    if verify and user.role == "admin":
        resp["chain"] = verify_audit_chain(session)
    return resp


@router.get("/health")
def health(
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session),
):
    agents = ensure_default_agents(session)
    active_count = sum(1 for a in agents if a.status == "active")
    pending_approvals = int(
        session.exec(
            select(func.count()).select_from(AgentApproval).where(AgentApproval.status == "pending")
        ).one()
    )
    total_runs = int(session.exec(select(func.count()).select_from(AgentRun)).one())
    return {
        "status": "ok",
        "agents_total": len(agents),
        "agents_active": active_count,
        "pending_approvals": pending_approvals if user.role == "admin" else None,
        "total_runs": total_runs if user.role == "admin" else None,
    }
