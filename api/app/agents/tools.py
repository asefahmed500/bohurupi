"""Registered, schema-validated, RBAC-enforced tools backed by real Bohurupi services.

Every tool operates exclusively through Bohurupi's validated SQLModel/service layer,
enforces user/tenant isolation, declares explicit input schemas, risk classes,
permission requirements, execution limits, and mandatory approval gates.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlmodel import select

from app.agents.audit import verify_audit_chain
from app.agents.llm_engine import draft_text_with_llm
from app.agents.rbac import has_permission
from app.agents.types import ExecutionContext, ToolResult, ToolSpec
from app.db.models import (
    AgentApproval,
    AgentAuditEvent,
    AgentRun,
    AudioAsset,
    Business,
    Consent,
    Conversation,
    KnowledgeChunk,
    KnowledgeDocument,
    Message,
    SupportTicket,
    UsageEvent,
    User,
    Voice,
    VoiceTrainingJob,
    Webhook,
    WebhookDelivery,
)
from app.engines.registry import get_registry
from app.services import automation, conversation_cleanup, knowledge, storage, voice_profile
from app.services.automation import emit_event

# ---- Input Schemas ----


class EmptyInput(BaseModel):
    pass


class ListTicketsInput(BaseModel):
    status: Literal["all", "open", "escalated", "closed"] = "open"
    business_slug: str | None = None
    limit: int = Field(default=25, ge=1, le=100)


class CreateTicketInput(BaseModel):
    business_slug: str = Field(min_length=1, max_length=60)
    subject: str = Field(min_length=2, max_length=160)
    message: str = Field(min_length=2, max_length=4000)
    customer_email: str = Field(default="", max_length=160)


class UpdateTicketInput(BaseModel):
    ticket_id: str = Field(min_length=1)
    status: Literal["open", "escalated", "closed"]


class EscalateOverdueTicketsInput(BaseModel):
    older_than_hours: int = Field(default=24, ge=1, le=720)


class UsageAnalyticsInput(BaseModel):
    days: int = Field(default=30, ge=1, le=365)


class ComparePeriodsInput(BaseModel):
    period_days: int = Field(default=14, ge=1, le=180)


class GenerateReportInput(BaseModel):
    days: int = Field(default=30, ge=1, le=365)
    title: str = Field(default="Bohurupi Operations & Usage Report", max_length=160)


class ModerateVoiceInput(BaseModel):
    voice_id: str = Field(min_length=1)
    decision: Literal["approve", "reject"]


class TrainVoiceInput(BaseModel):
    voice_id: str = Field(min_length=1)


class ToggleEngineInput(BaseModel):
    engine_name: str = Field(min_length=1)
    enabled: bool


class SearchKnowledgeInput(BaseModel):
    business_slug: str = Field(min_length=1)
    query: str = Field(min_length=1, max_length=500)
    top_k: int = Field(default=4, ge=1, le=10)


class AddKnowledgeDocInput(BaseModel):
    business_slug: str = Field(min_length=1, max_length=60)
    title: str = Field(min_length=2, max_length=160)
    content: str = Field(min_length=10, max_length=100_000)
    source: str = Field(default="agent", max_length=160)


class DeleteKnowledgeDocInput(BaseModel):
    document_id: str = Field(min_length=1)


class ListConversationsInput(BaseModel):
    limit: int = Field(default=15, ge=1, le=50)


class SummarizeConversationInput(BaseModel):
    conversation_id: str = Field(min_length=1)


class DraftCustomerResponseInput(BaseModel):
    ticket_id: str | None = None
    business_slug: str | None = None
    customer_question: str = Field(default="", max_length=2000)


class DispatchWebhookInput(BaseModel):
    webhook_id: str = Field(min_length=1)
    event: Literal[
        "message.created",
        "ticket.created",
        "voice.trained",
        "voice.moderated",
        "conversation.deleted",
        "agent.run.completed",
    ] = "agent.run.completed"
    message: str = Field(min_length=1, max_length=1000)


class UpdateUserAccountInput(BaseModel):
    user_id: str = Field(min_length=1)
    plan: Literal["free", "pro", "studio"] | None = None
    role: Literal["user", "admin"] | None = None
    is_active: bool | None = None


# ---- Helper utilities ----


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


# ---- Tool Handlers ----


def _list_support_tickets(ctx: ExecutionContext, args: ListTicketsInput) -> ToolResult:
    stmt = select(SupportTicket).order_by(SupportTicket.created_at.desc())  # type: ignore[union-attr]
    if args.status != "all":
        stmt = stmt.where(SupportTicket.status == args.status)
    if args.business_slug:
        biz = ctx.session.exec(select(Business).where(Business.slug == args.business_slug)).first()
        if biz is None:
            return ToolResult(
                ok=False,
                summary=f"Business '{args.business_slug}' not found.",
                error=f"Business '{args.business_slug}' not found",
            )
        stmt = stmt.where(SupportTicket.business_id == biz.id)

    rows = ctx.session.exec(stmt.limit(args.limit)).all()
    biz_map = {b.id: b.slug for b in ctx.session.exec(select(Business)).all()}
    now = datetime.now(UTC)
    overdue_count = 0
    tickets = []
    for t in rows:
        created = _as_utc(t.created_at)
        age_hours = round((now - created).total_seconds() / 3600, 1) if created else 0.0
        is_overdue = t.status == "open" and age_hours >= 24.0
        if is_overdue:
            overdue_count += 1
        tickets.append(
            {
                "id": t.id,
                "business_id": t.business_id,
                "business_slug": biz_map.get(t.business_id, ""),
                "conversation_id": t.conversation_id,
                "subject": t.subject,
                "status": t.status,
                "customer_email": t.customer_email,
                "age_hours": age_hours,
                "overdue": is_overdue,
                "created_at": t.created_at.isoformat() if t.created_at else None,
            }
        )
    return ToolResult(
        ok=True,
        summary=(
            f"Found {len(tickets)} support ticket(s) (filter={args.status}, "
            f"{overdue_count} overdue >24h)."
        ),
        data={"tickets": tickets, "count": len(tickets), "overdue_count": overdue_count},
        resources=[f"support_tickets:{args.status}"],
    )


def _create_support_ticket(ctx: ExecutionContext, args: CreateTicketInput) -> ToolResult:
    biz = ctx.session.exec(select(Business).where(Business.slug == args.business_slug)).first()
    if biz is None or not biz.is_active:
        return ToolResult(
            ok=False,
            summary=f"Active business '{args.business_slug}' not found.",
            error=f"Business '{args.business_slug}' not found",
        )
    ticket = SupportTicket(
        business_id=biz.id,
        customer_email=args.customer_email or ctx.user.email,
        subject=args.subject[:160],
        message=args.message[:4000],
        status="open",
    )
    ctx.session.add(ticket)
    ctx.session.commit()
    ctx.session.refresh(ticket)
    emit_event(
        "ticket.created",
        {"ticket_id": ticket.id, "business_id": biz.id, "subject": ticket.subject},
    )
    return ToolResult(
        ok=True,
        summary=f"Created support ticket '{ticket.subject}' for '{biz.name}' (id={ticket.id[:8]}).",
        data={
            "ticket_id": ticket.id,
            "business_slug": biz.slug,
            "subject": ticket.subject,
            "status": ticket.status,
        },
        resources=[f"support_ticket:{ticket.id}", f"business:{biz.slug}"],
    )


def _update_support_ticket(ctx: ExecutionContext, args: UpdateTicketInput) -> ToolResult:
    ticket = ctx.session.get(SupportTicket, args.ticket_id)
    if ticket is None:
        return ToolResult(
            ok=False, summary="Ticket not found.", error=f"Ticket {args.ticket_id} not found"
        )
    old_status = ticket.status
    ticket.status = args.status
    ctx.session.add(ticket)
    ctx.session.commit()
    ctx.session.refresh(ticket)
    return ToolResult(
        ok=True,
        summary=f"Updated ticket '{ticket.subject}' from {old_status} to {ticket.status}.",
        data={"ticket_id": ticket.id, "old_status": old_status, "new_status": ticket.status},
        resources=[f"support_ticket:{ticket.id}"],
    )


def _escalate_overdue_tickets(
    ctx: ExecutionContext, args: EscalateOverdueTicketsInput
) -> ToolResult:
    cutoff = datetime.now(UTC) - timedelta(hours=args.older_than_hours)
    rows = ctx.session.exec(
        select(SupportTicket).where(
            SupportTicket.status == "open",
            SupportTicket.created_at <= cutoff,  # type: ignore[operator]
        )
    ).all()
    escalated_ids: list[str] = []
    for t in rows:
        t.status = "escalated"
        ctx.session.add(t)
        escalated_ids.append(t.id)
    if escalated_ids:
        ctx.session.commit()
    return ToolResult(
        ok=True,
        summary=f"Escalated {len(escalated_ids)} overdue open ticket(s) older than {args.older_than_hours}h.",
        data={"escalated_ids": escalated_ids, "count": len(escalated_ids)},
        resources=["support_tickets:open"],
    )


def _identify_unanswered_tickets(ctx: ExecutionContext, _args: EmptyInput) -> ToolResult:
    open_tickets = ctx.session.exec(
        select(SupportTicket)
        .where(SupportTicket.status.in_(["open", "escalated"]))  # type: ignore[attr-defined]
        .order_by(SupportTicket.created_at.asc())  # type: ignore[union-attr]
        .limit(50)
    ).all()
    unanswered: list[dict] = []
    for t in open_tickets:
        last_role = None
        if t.conversation_id:
            last_msg = ctx.session.exec(
                select(Message)
                .where(Message.conversation_id == t.conversation_id)
                .order_by(Message.created_at.desc())  # type: ignore[union-attr]
                .limit(1)
            ).first()
            last_role = last_msg.role if last_msg else None
        unanswered.append(
            {
                "ticket_id": t.id,
                "subject": t.subject,
                "status": t.status,
                "customer_email": t.customer_email,
                "conversation_id": t.conversation_id,
                "last_message_role": last_role,
                "needs_follow_up": last_role != "assistant" or t.status == "escalated",
                "created_at": t.created_at.isoformat() if t.created_at else None,
            }
        )
    return ToolResult(
        ok=True,
        summary=f"Identified {len(unanswered)} open/escalated ticket(s) requiring attention.",
        data={"tickets": unanswered, "count": len(unanswered)},
        resources=["support_tickets:open", "messages"],
    )


def _get_usage_analytics(ctx: ExecutionContext, args: UsageAnalyticsInput) -> ToolResult:
    since = datetime.now(UTC) - timedelta(days=args.days)
    is_org = has_permission(ctx.user_role, "analytics:org")

    stmt = select(
        UsageEvent.type,
        func.count(),
        func.coalesce(func.sum(UsageEvent.chars), 0),
        func.coalesce(func.sum(UsageEvent.seconds), 0.0),
    ).where(UsageEvent.created_at >= since)  # type: ignore[arg-type]

    if not is_org:
        # Strict user-level data isolation
        stmt = stmt.where(UsageEvent.user_id == ctx.user_id)

    rows = ctx.session.exec(stmt.group_by(UsageEvent.type)).all()
    by_type: dict[str, dict] = {}
    total_events = 0
    total_chars = 0
    total_seconds = 0.0
    for ev_type, count, chars, seconds in rows:
        by_type[str(ev_type)] = {
            "count": int(count),
            "chars": int(chars),
            "seconds": round(float(seconds), 2),
        }
        total_events += int(count)
        total_chars += int(chars)
        total_seconds += float(seconds)

    scope = "organization" if is_org else f"user:{ctx.user_id}"
    return ToolResult(
        ok=True,
        summary=(
            f"Usage ({scope}, last {args.days}d): {total_events} events, "
            f"{total_chars} chars, {round(total_seconds, 1)}s audio."
        ),
        data={
            "scope": scope,
            "days": args.days,
            "totals": {
                "events": total_events,
                "chars": total_chars,
                "seconds": round(total_seconds, 2),
            },
            "by_type": by_type,
        },
        resources=[f"usage_events:{scope}"],
    )


def _compare_usage_periods(ctx: ExecutionContext, args: ComparePeriodsInput) -> ToolResult:
    now = datetime.now(UTC)
    cur_start = now - timedelta(days=args.period_days)
    prev_start = now - timedelta(days=args.period_days * 2)
    is_org = has_permission(ctx.user_role, "analytics:org")

    def _window(start: datetime, end: datetime) -> dict[str, float]:
        stmt = select(
            func.count(),
            func.coalesce(func.sum(UsageEvent.chars), 0),
            func.coalesce(func.sum(UsageEvent.seconds), 0.0),
        ).where(
            UsageEvent.created_at >= start,  # type: ignore[arg-type]
            UsageEvent.created_at < end,  # type: ignore[arg-type]
        )
        if not is_org:
            stmt = stmt.where(UsageEvent.user_id == ctx.user_id)
        cnt, chars, secs = ctx.session.exec(stmt).one()
        return {"events": int(cnt), "chars": int(chars), "seconds": round(float(secs), 2)}

    current = _window(cur_start, now)
    previous = _window(prev_start, cur_start)

    def _pct(cur: float, prev: float) -> float | None:
        if prev == 0:
            return None if cur == 0 else 100.0
        return round(((cur - prev) / prev) * 100.0, 1)

    delta_events_pct = _pct(current["events"], previous["events"])
    delta_chars_pct = _pct(current["chars"], previous["chars"])
    anomalies: list[str] = []
    if delta_chars_pct is not None and abs(delta_chars_pct) >= 50.0:
        direction = "spike" if delta_chars_pct > 0 else "drop"
        anomalies.append(
            f"Character volume {direction} of {delta_chars_pct:+.1f}% vs prior {args.period_days}d"
        )
    if previous["events"] > 0 and current["events"] == 0:
        anomalies.append("Activity dropped to zero in the current period")

    scope = "organization" if is_org else f"user:{ctx.user_id}"
    return ToolResult(
        ok=True,
        summary=(
            f"Period comparison ({scope}, {args.period_days}d vs prior {args.period_days}d): "
            f"{current['events']} vs {previous['events']} events "
            f"({delta_events_pct if delta_events_pct is not None else 0:+.1f}%), "
            f"{len(anomalies)} anomaly(ies)."
        ),
        data={
            "scope": scope,
            "period_days": args.period_days,
            "current": current,
            "previous": previous,
            "delta_pct": {"events": delta_events_pct, "chars": delta_chars_pct},
            "anomalies": anomalies,
        },
        resources=[f"usage_events:{scope}"],
    )


def _get_business_kpis(ctx: ExecutionContext, _args: EmptyInput) -> ToolResult:
    users_total = int(ctx.session.exec(select(func.count()).select_from(User)).one())
    active_users = int(
        ctx.session.exec(
            select(func.count()).select_from(User).where(User.is_active == True)  # noqa: E712
        ).one()
    )
    plan_rows = ctx.session.exec(select(User.plan, func.count()).group_by(User.plan)).all()
    by_plan = {str(p): int(c) for p, c in plan_rows}

    businesses_total = int(ctx.session.exec(select(func.count()).select_from(Business)).one())
    docs_total = int(ctx.session.exec(select(func.count()).select_from(KnowledgeDocument)).one())
    ticket_rows = ctx.session.exec(
        select(SupportTicket.status, func.count()).group_by(SupportTicket.status)
    ).all()
    tickets_by_status = {str(s): int(c) for s, c in ticket_rows}

    voices_mod = int(
        ctx.session.exec(
            select(func.count()).select_from(Voice).where(Voice.status == "moderation")
        ).one()
    )
    pending_approvals = int(
        ctx.session.exec(
            select(func.count()).select_from(AgentApproval).where(AgentApproval.status == "pending")
        ).one()
    )
    failed_webhooks = int(
        ctx.session.exec(
            select(func.count()).select_from(WebhookDelivery).where(WebhookDelivery.ok == False)  # noqa: E712
        ).one()
    )
    runs_total = int(ctx.session.exec(select(func.count()).select_from(AgentRun)).one())

    return ToolResult(
        ok=True,
        summary=(
            f"KPIs: {active_users}/{users_total} active users, {businesses_total} business(es) "
            f"({docs_total} KB docs), tickets={tickets_by_status}, "
            f"{voices_mod} voice(s) in moderation, {pending_approvals} pending approval(s)."
        ),
        data={
            "users": {"total": users_total, "active": active_users, "by_plan": by_plan},
            "businesses": {"total": businesses_total, "knowledge_documents": docs_total},
            "tickets_by_status": tickets_by_status,
            "voices_in_moderation": voices_mod,
            "failed_webhook_deliveries": failed_webhooks,
            "agent_runs_total": runs_total,
            "pending_approvals": pending_approvals,
        },
        resources=["users", "businesses", "support_tickets", "voices", "webhooks", "agent_runs"],
    )


def _generate_executive_report(ctx: ExecutionContext, args: GenerateReportInput) -> ToolResult:
    usage = _get_usage_analytics(ctx, UsageAnalyticsInput(days=args.days))
    period = _compare_usage_periods(ctx, ComparePeriodsInput(period_days=min(args.days, 30)))
    engines = _get_engine_health(ctx, EmptyInput())
    is_org = has_permission(ctx.user_role, "reports:org")
    kpis = _get_business_kpis(ctx, EmptyInput()) if is_org else None

    lines = [
        f"# {args.title}",
        f"Generated: {datetime.now(UTC).strftime('%Y-%m-%d %H:%M UTC')} | Scope: {usage.data['scope']}",
        "",
        "## Usage Summary",
        f"- Events ({args.days}d): {usage.data['totals']['events']}",
        f"- Characters synthesized/processed: {usage.data['totals']['chars']}",
        f"- Spoken audio seconds: {usage.data['totals']['seconds']}s",
        f"- Period-over-period: {period.summary}",
        "",
        "## TTS Engine Health",
        f"- {engines.summary}",
    ]
    if kpis is not None:
        lines.extend(["", "## Organization KPIs", f"- {kpis.summary}"])
    if period.data.get("anomalies"):
        lines.extend(["", "## Detected Anomalies"])
        lines.extend([f"- {a}" for a in period.data["anomalies"]])

    markdown = "\n".join(lines)
    return ToolResult(
        ok=True,
        summary=f"Generated executive report '{args.title}' ({usage.data['scope']}, {args.days}d).",
        data={
            "title": args.title,
            "scope": usage.data["scope"],
            "usage": usage.data,
            "comparison": period.data,
            "engines": engines.data,
            "kpis": kpis.data if kpis else None,
            "markdown": markdown,
        },
        resources=list(
            dict.fromkeys(usage.resources + engines.resources + (kpis.resources if kpis else []))
        ),
    )


def _list_moderation_queue(ctx: ExecutionContext, _args: EmptyInput) -> ToolResult:
    rows = ctx.session.exec(select(Voice).where(Voice.status == "moderation")).all()
    items = []
    for v in rows:
        has_consent = (
            ctx.session.exec(select(Consent).where(Consent.voice_id == v.id)).first() is not None
        )
        items.append(
            {
                "id": v.id,
                "name": v.name,
                "owner_id": v.owner_id,
                "languages": v.languages,
                "has_consent_record": has_consent,
                "created_at": v.created_at.isoformat() if v.created_at else None,
            }
        )
    return ToolResult(
        ok=True,
        summary=f"{len(items)} cloned voice(s) awaiting moderation.",
        data={"voices": items, "count": len(items)},
        resources=["voices:moderation", "consents"],
    )


def _moderate_voice_clone(ctx: ExecutionContext, args: ModerateVoiceInput) -> ToolResult:
    voice = ctx.session.get(Voice, args.voice_id)
    if voice is None:
        return ToolResult(
            ok=False, summary="Voice not found.", error=f"Voice {args.voice_id} not found"
        )
    if args.decision == "approve":
        # Compliance guard: never approve a custom voice that has no consent record
        consent = ctx.session.exec(select(Consent).where(Consent.voice_id == voice.id)).first()
        if not voice.is_preset and consent is None:
            return ToolResult(
                ok=False,
                summary=f"Cannot approve '{voice.name}': missing verified consent record.",
                error="Missing consent record (FR-6)",
            )
        voice.status = "ready"
    else:
        voice.status = "rejected"
        for p in (voice.sample_path, voice.embedding_path):
            if p:
                (storage.root() / p).unlink(missing_ok=True)
        voice.sample_path = None
        voice.embedding_path = None
    ctx.session.add(voice)
    ctx.session.commit()
    ctx.session.refresh(voice)
    emit_event(
        "voice.moderated",
        {"voice_id": voice.id, "status": voice.status, "decision": args.decision},
    )
    return ToolResult(
        ok=True,
        summary=f"Voice '{voice.name}' moderated: {voice.status}.",
        data={"voice_id": voice.id, "status": voice.status},
        resources=[f"voice:{voice.id}"],
    )


def _trigger_voice_training(ctx: ExecutionContext, args: TrainVoiceInput) -> ToolResult:
    voice = ctx.session.get(Voice, args.voice_id)
    if voice is None:
        return ToolResult(ok=False, summary="Voice not found.", error="Voice not found")
    can_any = has_permission(ctx.user_role, "voices:train:any")
    if not can_any and voice.owner_id != ctx.user_id:
        return ToolResult(
            ok=False,
            summary="Not authorized to train another user's voice.",
            error="Forbidden: voice does not belong to requesting user",
        )
    if voice.is_preset:
        return ToolResult(
            ok=False,
            summary="Preset voices do not require acoustic adaptation training.",
            error="Preset voices need no training",
        )
    try:
        job = voice_profile.train_voice(ctx.session, voice.id)
    except ValueError as e:
        return ToolResult(ok=False, summary=str(e), error=str(e))
    emit_event(
        "voice.trained",
        {"voice_id": voice.id, "version": job.version, "features": job.features},
    )
    return ToolResult(
        ok=True,
        summary=f"Trained voice '{voice.name}' to adaptation profile v{job.version}.",
        data={
            "job_id": job.id,
            "voice_id": voice.id,
            "version": job.version,
            "features": job.features,
        },
        resources=[f"voice:{voice.id}", f"voice_training_job:{job.id}"],
    )


def _get_engine_health(_ctx: ExecutionContext, _args: EmptyInput) -> ToolResult:
    statuses = get_registry().engine_status()
    enabled = [e["name"] for e in statuses if e.get("enabled")]
    unhealthy = [e["name"] for e in statuses if e.get("enabled") and not e.get("healthy")]
    return ToolResult(
        ok=True,
        summary=(
            f"TTS engines: {len(enabled)}/{len(statuses)} enabled ({', '.join(enabled) or 'none'})"
            + (f"; degraded: {', '.join(unhealthy)}" if unhealthy else "; all enabled healthy.")
        ),
        data={"engines": statuses, "degraded": unhealthy},
        resources=["tts_engines"],
    )


def _toggle_tts_engine(_ctx: ExecutionContext, args: ToggleEngineInput) -> ToolResult:
    registry = get_registry()
    if registry._engine_by_name(args.engine_name) is None:
        return ToolResult(
            ok=False,
            summary=f"Unknown TTS engine '{args.engine_name}'.",
            error=f"Unknown engine '{args.engine_name}'",
        )
    registry.set_enabled(args.engine_name, args.enabled)
    state = "enabled" if args.enabled else "disabled"
    return ToolResult(
        ok=True,
        summary=f"TTS engine '{args.engine_name}' is now {state}.",
        data={"engine_name": args.engine_name, "enabled": args.enabled},
        resources=[f"tts_engine:{args.engine_name}"],
    )


def _list_webhooks(ctx: ExecutionContext, _args: EmptyInput) -> ToolResult:
    stmt = select(Webhook)
    is_org = has_permission(ctx.user_role, "webhooks:org")
    if not is_org:
        stmt = stmt.where(Webhook.owner_id == ctx.user_id)
    hooks = ctx.session.exec(stmt).all()
    items = []
    total_failed = 0
    for h in hooks:
        failed_count = int(
            ctx.session.exec(
                select(func.count())
                .select_from(WebhookDelivery)
                .where(WebhookDelivery.webhook_id == h.id, WebhookDelivery.ok == False)  # noqa: E712
            ).one()
        )
        total_failed += failed_count
        items.append(
            {
                "id": h.id,
                "url": h.url,
                "events": h.events,
                "is_active": h.is_active,
                "failed_deliveries": failed_count,
            }
        )
    return ToolResult(
        ok=True,
        summary=f"Found {len(items)} webhook subscription(s) ({total_failed} total failed deliveries).",
        data={"webhooks": items, "count": len(items), "total_failed_deliveries": total_failed},
        resources=["webhooks", "webhook_deliveries"],
    )


def _dispatch_webhook_notification(ctx: ExecutionContext, args: DispatchWebhookInput) -> ToolResult:
    hook = ctx.session.get(Webhook, args.webhook_id)
    if hook is None:
        return ToolResult(ok=False, summary="Webhook not found.", error="Webhook not found")
    is_org = has_permission(ctx.user_role, "webhooks:send:org")
    if not is_org and hook.owner_id != ctx.user_id:
        return ToolResult(
            ok=False,
            summary="Not authorized to dispatch notifications to another user's webhook.",
            error="Forbidden webhook",
        )
    if not hook.is_active:
        return ToolResult(ok=False, summary="Webhook is inactive.", error="Webhook is inactive")
    delivery = automation.deliver(
        hook,
        args.event,
        {"agent_run_id": ctx.run_id, "message": args.message, "initiated_by": ctx.user_id},
        session=ctx.session,
    )
    return ToolResult(
        ok=delivery.ok,
        summary=(
            f"Webhook delivery to {hook.url}: HTTP {delivery.status_code}"
            if delivery.ok
            else f"Webhook delivery failed: {delivery.error}"
        ),
        data={
            "delivery_id": delivery.id,
            "webhook_id": hook.id,
            "ok": delivery.ok,
            "status_code": delivery.status_code,
            "error": delivery.error,
        },
        resources=[f"webhook:{hook.id}"],
        error=None if delivery.ok else (delivery.error or "Delivery failed"),
    )


def _search_knowledge_base(ctx: ExecutionContext, args: SearchKnowledgeInput) -> ToolResult:
    biz = ctx.session.exec(select(Business).where(Business.slug == args.business_slug)).first()
    if biz is None or not biz.is_active:
        return ToolResult(
            ok=False,
            summary="Business not found.",
            error=f"Business '{args.business_slug}' not found",
        )
    hits = knowledge.search(ctx.session, biz.id, args.query, top_k=args.top_k)
    return ToolResult(
        ok=True,
        summary=f"Retrieved {len(hits)} knowledge snippet(s) for '{biz.name}'.",
        data={
            "business": biz.slug,
            "hits": [
                {
                    "document_id": h["document_id"],
                    "score": h["score"],
                    "text": h["text"][:500],
                }
                for h in hits
            ],
        },
        resources=[f"knowledge:{biz.slug}"],
    )


def _add_knowledge_document(ctx: ExecutionContext, args: AddKnowledgeDocInput) -> ToolResult:
    biz = ctx.session.exec(select(Business).where(Business.slug == args.business_slug)).first()
    if biz is None or not biz.is_active:
        return ToolResult(
            ok=False,
            summary=f"Business '{args.business_slug}' not found.",
            error=f"Business '{args.business_slug}' not found",
        )
    doc = knowledge.ingest_document(ctx.session, biz.id, args.title, args.content, args.source)
    chunk_count = len(knowledge.split_text(args.content))
    return ToolResult(
        ok=True,
        summary=f"Indexed document '{doc.title}' into '{biz.name}' ({chunk_count} chunk(s)).",
        data={"document_id": doc.id, "business_slug": biz.slug, "chunks": chunk_count},
        resources=[f"knowledge:{biz.slug}", f"knowledge_document:{doc.id}"],
    )


def _delete_knowledge_document(ctx: ExecutionContext, args: DeleteKnowledgeDocInput) -> ToolResult:
    doc = ctx.session.get(KnowledgeDocument, args.document_id)
    if doc is None:
        return ToolResult(ok=False, summary="Document not found.", error="Document not found")
    title = doc.title
    deleted = knowledge.delete_document(ctx.session, args.document_id)
    if not deleted:
        return ToolResult(ok=False, summary="Document could not be deleted.", error="Not found")
    return ToolResult(
        ok=True,
        summary=f"Deleted knowledge document '{title}' and its indexed chunks.",
        data={"document_id": args.document_id, "title": title, "deleted": True},
        resources=[f"knowledge_document:{args.document_id}"],
    )


def _list_businesses_overview(ctx: ExecutionContext, _args: EmptyInput) -> ToolResult:
    businesses = ctx.session.exec(select(Business)).all()
    items = []
    empty_kb = 0
    for b in businesses:
        doc_count = int(
            ctx.session.exec(
                select(func.count())
                .select_from(KnowledgeDocument)
                .where(KnowledgeDocument.business_id == b.id)
            ).one()
        )
        chunk_count = int(
            ctx.session.exec(
                select(func.count())
                .select_from(KnowledgeChunk)
                .where(KnowledgeChunk.business_id == b.id)
            ).one()
        )
        open_tickets = int(
            ctx.session.exec(
                select(func.count())
                .select_from(SupportTicket)
                .where(SupportTicket.business_id == b.id, SupportTicket.status == "open")
            ).one()
        )
        if b.is_active and doc_count == 0:
            empty_kb += 1
        items.append(
            {
                "id": b.id,
                "name": b.name,
                "slug": b.slug,
                "is_active": b.is_active,
                "languages": b.languages,
                "documents": doc_count,
                "chunks": chunk_count,
                "open_tickets": open_tickets,
            }
        )
    return ToolResult(
        ok=True,
        summary=(
            f"{len(items)} business tenant(s) configured"
            + (f" ({empty_kb} active without knowledge docs)." if empty_kb else ".")
        ),
        data={"businesses": items, "count": len(items), "active_without_docs": empty_kb},
        resources=["businesses", "knowledge_documents", "support_tickets"],
    )


def _audit_data_quality(ctx: ExecutionContext, _args: EmptyInput) -> ToolResult:
    is_org = has_permission(ctx.user_role, "data:read:org")
    issues: list[dict] = []

    if is_org:
        # 1. Duplicate document titles per business
        docs = ctx.session.exec(select(KnowledgeDocument)).all()
        title_counts = Counter((d.business_id, d.title.strip().lower()) for d in docs)
        dup_docs = [
            {"business_id": bid, "title": title, "count": cnt}
            for (bid, title), cnt in title_counts.items()
            if cnt > 1
        ]
        if dup_docs:
            issues.append({"kind": "duplicate_knowledge_documents", "items": dup_docs})

        # 2. Active businesses with zero indexed knowledge documents
        businesses = ctx.session.exec(
            select(Business).where(Business.is_active == True)  # noqa: E712
        ).all()
        doc_biz_ids = {d.business_id for d in docs}
        empty_businesses = [
            {"id": b.id, "slug": b.slug, "name": b.name}
            for b in businesses
            if b.id not in doc_biz_ids
        ]
        if empty_businesses:
            issues.append({"kind": "businesses_missing_knowledge", "items": empty_businesses})

        # 3. Custom ready voices missing adaptation profile
        untrained = ctx.session.exec(
            select(Voice).where(
                Voice.is_preset == False,  # noqa: E712
                Voice.status == "ready",
                Voice.profile_version == 0,
            )
        ).all()
        if untrained:
            issues.append(
                {
                    "kind": "untrained_ready_voices",
                    "items": [{"id": v.id, "name": v.name} for v in untrained],
                }
            )

        # 4. Stale preview audio assets (no message link, older than 30d)
        cutoff = datetime.now(UTC) - timedelta(days=30)
        stale_previews = int(
            ctx.session.exec(
                select(func.count())
                .select_from(AudioAsset)
                .where(
                    AudioAsset.message_id.is_(None),  # type: ignore[union-attr]
                    AudioAsset.created_at < cutoff,  # type: ignore[operator]
                )
            ).one()
        )
        if stale_previews > 0:
            issues.append({"kind": "stale_preview_audio_assets", "count": stale_previews})

        # 5. Tickets missing customer email
        no_email_tickets = int(
            ctx.session.exec(
                select(func.count())
                .select_from(SupportTicket)
                .where(SupportTicket.status != "closed", SupportTicket.customer_email == "")
            ).one()
        )
        if no_email_tickets > 0:
            issues.append(
                {"kind": "open_tickets_missing_customer_email", "count": no_email_tickets}
            )

        scope = "organization"
        resources = [
            "knowledge_documents",
            "businesses",
            "voices",
            "audio_assets",
            "support_tickets",
        ]
    else:
        # User-scoped data hygiene check (strictly isolated)
        untrained_own = ctx.session.exec(
            select(Voice).where(
                Voice.owner_id == ctx.user_id,
                Voice.is_preset == False,  # noqa: E712
                Voice.status == "ready",
                Voice.profile_version == 0,
            )
        ).all()
        if untrained_own:
            issues.append(
                {
                    "kind": "untrained_own_voices",
                    "items": [{"id": v.id, "name": v.name} for v in untrained_own],
                }
            )
        empty_convs = 0
        own_convs = ctx.session.exec(
            select(Conversation).where(Conversation.user_id == ctx.user_id)
        ).all()
        for c in own_convs:
            mc = int(
                ctx.session.exec(
                    select(func.count()).select_from(Message).where(Message.conversation_id == c.id)
                ).one()
            )
            if mc == 0:
                empty_convs += 1
        if empty_convs > 0:
            issues.append({"kind": "empty_conversations", "count": empty_convs})
        scope = f"user:{ctx.user_id}"
        resources = [f"voices:{ctx.user_id}", f"conversations:{ctx.user_id}"]

    return ToolResult(
        ok=True,
        summary=f"Data quality audit ({scope}): {len(issues)} issue category(ies) detected.",
        data={"scope": scope, "issue_count": len(issues), "issues": issues},
        resources=resources,
    )


def _get_user_conversations(ctx: ExecutionContext, args: ListConversationsInput) -> ToolResult:
    convs = ctx.session.exec(
        select(Conversation)
        .where(Conversation.user_id == ctx.user_id)
        .order_by(Conversation.updated_at.desc())  # type: ignore[union-attr]
        .limit(args.limit)
    ).all()
    items = []
    for c in convs:
        msg_count = int(
            ctx.session.exec(
                select(func.count()).select_from(Message).where(Message.conversation_id == c.id)
            ).one()
        )
        items.append(
            {
                "id": c.id,
                "title": c.title,
                "default_lang": c.default_lang,
                "messages": msg_count,
                "updated_at": c.updated_at.isoformat() if c.updated_at else None,
            }
        )
    return ToolResult(
        ok=True,
        summary=f"Retrieved {len(items)} recent conversation(s) for your account.",
        data={"conversations": items, "count": len(items)},
        resources=[f"conversations:user:{ctx.user_id}"],
    )


def _summarize_conversation(ctx: ExecutionContext, args: SummarizeConversationInput) -> ToolResult:
    conv = ctx.session.get(Conversation, args.conversation_id)
    if conv is None:
        return ToolResult(
            ok=False, summary="Conversation not found.", error="Conversation not found"
        )
    # Strict ownership: owner always allowed; admin allowed ONLY for business support conversations
    is_support_admin = (
        has_permission(ctx.user_role, "tickets:read") and conv.business_id is not None
    )
    if conv.user_id != ctx.user_id and not is_support_admin:
        return ToolResult(
            ok=False,
            summary="Not authorized to access this conversation.",
            error="Forbidden conversation",
        )
    msgs = ctx.session.exec(
        select(Message)
        .where(Message.conversation_id == conv.id)
        .order_by(Message.created_at.asc())  # type: ignore[union-attr]
        .limit(60)
    ).all()
    if not msgs:
        return ToolResult(
            ok=True,
            summary=f"Conversation '{conv.title}' has no messages yet.",
            data={
                "conversation_id": conv.id,
                "title": conv.title,
                "message_count": 0,
                "summary": "",
            },
            resources=[f"conversation:{conv.id}"],
        )

    transcript = "\n".join(f"{m.role}: {m.text[:300]}" for m in msgs[-20:])
    tokens = 0
    cost = 0.0
    llm_out = draft_text_with_llm(
        system_prompt="Summarize the conversation concisely in 2-4 bullet points capturing user intent, key answers, and open follow-ups.",
        user_prompt=f"Title: {conv.title}\n\nTranscript:\n{transcript}",
    )
    if llm_out is not None:
        summary_text, tokens, cost = llm_out
    else:
        user_turns = [m.text.strip()[:140] for m in msgs if m.role == "user"]
        last_turn = msgs[-1]
        summary_text = (
            f"Conversation '{conv.title}' ({len(msgs)} messages). "
            f"Initial topic: '{user_turns[0] if user_turns else 'n/a'}'. "
            f"Latest turn ({last_turn.role}): '{last_turn.text.strip()[:180]}'."
        )

    return ToolResult(
        ok=True,
        summary=summary_text,
        data={
            "conversation_id": conv.id,
            "title": conv.title,
            "message_count": len(msgs),
            "last_role": msgs[-1].role,
            "summary": summary_text,
        },
        resources=[f"conversation:{conv.id}"],
        tokens_used=tokens,
        cost_usd=cost,
    )


def _draft_customer_response(ctx: ExecutionContext, args: DraftCustomerResponseInput) -> ToolResult:
    biz: Business | None = None
    question = args.customer_question.strip()
    ticket_meta: dict | None = None

    if args.ticket_id:
        if not has_permission(ctx.user_role, "communications:draft:org"):
            return ToolResult(
                ok=False,
                summary="Admin permission required to draft responses from organization support tickets.",
                error="Forbidden: ticket access requires admin role",
            )
        ticket = ctx.session.get(SupportTicket, args.ticket_id)
        if ticket is None:
            return ToolResult(ok=False, summary="Ticket not found.", error="Ticket not found")
        biz = ctx.session.get(Business, ticket.business_id)
        question = question or f"{ticket.subject}\n{ticket.message}"
        ticket_meta = {
            "ticket_id": ticket.id,
            "subject": ticket.subject,
            "customer_email": ticket.customer_email,
            "status": ticket.status,
        }
    elif args.business_slug:
        biz = ctx.session.exec(select(Business).where(Business.slug == args.business_slug)).first()
    else:
        biz = ctx.session.exec(
            select(Business).where(Business.is_active == True).limit(1)  # noqa: E712
        ).first()

    if biz is None:
        return ToolResult(
            ok=False,
            summary="No active business configured to ground the draft response.",
            error="Business not found",
        )
    if not question:
        return ToolResult(
            ok=False,
            summary="Provide either a ticket_id or customer_question to draft a reply.",
            error="Missing question",
        )

    hits = knowledge.search(ctx.session, biz.id, question, top_k=4)
    kb_context = "\n\n".join(f"[{h['document_id'][:8]}] {h['text']}" for h in hits)
    tokens = 0
    cost = 0.0
    llm_out = draft_text_with_llm(
        system_prompt=(
            f"{biz.system_prompt}\n"
            "Draft a concise, polite customer follow-up response grounded ONLY in the KNOWLEDGE snippets. "
            "If the knowledge base does not contain the answer, clearly state what needs human verification."
        ),
        user_prompt=f"CUSTOMER INQUIRY:\n{question}\n\nKNOWLEDGE:\n{kb_context or '(no matching knowledge)'}",
    )
    if llm_out is not None:
        draft, tokens, cost = llm_out
    elif hits:
        draft = (
            f"Thank you for reaching out to {biz.name}. Based on our documented policy "
            f"(ref {hits[0]['document_id'][:8]}): {hits[0]['text'][:320].strip()} "
            "Please let us know if you need any further assistance."
        )
    else:
        draft = (
            f"Thank you for contacting {biz.name}. We have logged your inquiry and a support "
            "specialist will follow up shortly with verified details."
        )

    return ToolResult(
        ok=True,
        summary=f"Prepared grounded customer response draft for '{biz.name}' ({len(hits)} KB match(es)).",
        data={
            "business_slug": biz.slug,
            "ticket": ticket_meta,
            "knowledge_hits": len(hits),
            "source_doc_ids": [h["document_id"] for h in hits],
            "draft_response": draft,
            "sent": False,  # drafting never sends external communications
        },
        resources=[f"knowledge:{biz.slug}"]
        + ([f"support_ticket:{ticket_meta['ticket_id']}"] if ticket_meta else []),
        tokens_used=tokens,
        cost_usd=cost,
    )


def _audit_voice_consents(ctx: ExecutionContext, _args: EmptyInput) -> ToolResult:
    custom_voices = ctx.session.exec(
        select(Voice).where(Voice.is_preset == False)  # noqa: E712
    ).all()
    missing_consent: list[dict] = []
    ready_without_consent: list[dict] = []
    for v in custom_voices:
        consent = ctx.session.exec(select(Consent).where(Consent.voice_id == v.id)).first()
        if consent is None:
            item = {"voice_id": v.id, "name": v.name, "status": v.status}
            missing_consent.append(item)
            if v.status == "ready":
                ready_without_consent.append(item)

    failed_jobs = ctx.session.exec(
        select(VoiceTrainingJob).where(VoiceTrainingJob.status == "failed")
    ).all()

    return ToolResult(
        ok=True,
        summary=(
            f"Audited {len(custom_voices)} custom voice(s): "
            f"{len(missing_consent)} missing consent record(s) "
            f"({len(ready_without_consent)} active/ready violation(s)), "
            f"{len(failed_jobs)} failed training job(s)."
        ),
        data={
            "total_custom_voices": len(custom_voices),
            "missing_consent": missing_consent,
            "ready_without_consent": ready_without_consent,
            "failed_training_jobs": len(failed_jobs),
        },
        resources=["voices:custom", "consents", "voice_training_jobs"],
    )


def _audit_security_events(ctx: ExecutionContext, _args: EmptyInput) -> ToolResult:
    chain = verify_audit_chain(ctx.session)
    denied = ctx.session.exec(
        select(AgentAuditEvent)
        .where(AgentAuditEvent.outcome == "denied")
        .order_by(AgentAuditEvent.seq.desc(), AgentAuditEvent.created_at.desc())  # type: ignore[union-attr]
        .limit(25)
    ).all()
    expired_approvals = int(
        ctx.session.exec(
            select(func.count()).select_from(AgentApproval).where(AgentApproval.status == "expired")
        ).one()
    )
    disabled_users = int(
        ctx.session.exec(
            select(func.count()).select_from(User).where(User.is_active == False)  # noqa: E712
        ).one()
    )
    return ToolResult(
        ok=True,
        summary=(
            f"Audit chain valid={chain['valid']} ({chain['checked']} events checked); "
            f"{len(denied)} recent denied attempt(s); {expired_approvals} expired approval(s)."
        ),
        data={
            "chain": chain,
            "denied_count": len(denied),
            "expired_approvals": expired_approvals,
            "disabled_users": disabled_users,
            "recent_denied": [
                {
                    "id": e.id,
                    "seq": e.seq,
                    "user_id": e.user_id,
                    "agent_slug": e.agent_slug,
                    "action": e.action,
                    "resource": e.resource,
                    "created_at": e.created_at.isoformat() if e.created_at else None,
                }
                for e in denied
            ],
        },
        resources=["agent_audit_events", "agent_approvals", "users"],
    )


def _update_user_account(ctx: ExecutionContext, args: UpdateUserAccountInput) -> ToolResult:
    target = ctx.session.get(User, args.user_id)
    if target is None:
        return ToolResult(ok=False, summary="User not found.", error="User not found")
    if target.id == ctx.user_id and args.is_active is False:
        return ToolResult(
            ok=False,
            summary="Cannot disable your own administrator account.",
            error="Self-disable forbidden",
        )
    if target.id == ctx.user_id and args.role == "user":
        return ToolResult(
            ok=False,
            summary="Cannot demote your own administrator account.",
            error="Self-demotion forbidden",
        )
    changes: dict = {}
    if args.plan is not None and args.plan != target.plan:
        changes["plan"] = {"from": target.plan, "to": args.plan}
        target.plan = args.plan
    if args.role is not None and args.role != target.role:
        changes["role"] = {"from": target.role, "to": args.role}
        target.role = args.role
    if args.is_active is not None and args.is_active != target.is_active:
        changes["is_active"] = {"from": target.is_active, "to": args.is_active}
        target.is_active = args.is_active
    ctx.session.add(target)
    ctx.session.commit()
    ctx.session.refresh(target)
    return ToolResult(
        ok=True,
        summary=f"Updated user {target.email}: {changes or 'no changes'}.",
        data={"user_id": target.id, "email": target.email, "changes": changes},
        resources=[f"user:{target.id}"],
    )


def _cleanup_expired_conversations_now(ctx: ExecutionContext, _args: EmptyInput) -> ToolResult:
    deleted = conversation_cleanup.cleanup_expired_conversations(session=ctx.session)
    return ToolResult(
        ok=True,
        summary=f"Retention cleanup completed: deleted {deleted} expired conversation(s).",
        data={"deleted_conversations": deleted},
        resources=["conversations", "messages", "audio_assets"],
    )


def _get_personal_briefing(ctx: ExecutionContext, _args: EmptyInput) -> ToolResult:
    conv_count = int(
        ctx.session.exec(
            select(func.count())
            .select_from(Conversation)
            .where(Conversation.user_id == ctx.user_id)
        ).one()
    )
    voice_count = int(
        ctx.session.exec(
            select(func.count()).select_from(Voice).where(Voice.owner_id == ctx.user_id)
        ).one()
    )
    pending_own_approvals = int(
        ctx.session.exec(
            select(func.count())
            .select_from(AgentApproval)
            .where(
                AgentApproval.requested_by_user_id == ctx.user_id,
                AgentApproval.status == "pending",
            )
        ).one()
    )
    usage_res = _get_usage_analytics(ctx, UsageAnalyticsInput(days=7))
    data: dict = {
        "user": {"id": ctx.user_id, "role": ctx.user_role, "plan": ctx.user.plan},
        "conversations": conv_count,
        "custom_voices": voice_count,
        "pending_own_approvals": pending_own_approvals,
        "usage_7d": usage_res.data["totals"],
    }
    resources = [f"user:{ctx.user_id}", "conversations", "voices", "usage_events"]
    parts = [
        f"Role: {ctx.user_role} ({ctx.user.plan} plan)",
        f"{conv_count} conversation(s), {voice_count} custom voice(s)",
        f"7d usage: {usage_res.data['totals']['events']} events ({usage_res.data['totals']['chars']} chars)",
    ]
    if ctx.user_role == "admin":
        open_tickets = int(
            ctx.session.exec(
                select(func.count())
                .select_from(SupportTicket)
                .where(SupportTicket.status == "open")
            ).one()
        )
        pending_mod = int(
            ctx.session.exec(
                select(func.count()).select_from(Voice).where(Voice.status == "moderation")
            ).one()
        )
        pending_approvals = int(
            ctx.session.exec(
                select(func.count())
                .select_from(AgentApproval)
                .where(AgentApproval.status == "pending")
            ).one()
        )
        data["admin_summary"] = {
            "open_tickets": open_tickets,
            "pending_voice_moderation": pending_mod,
            "pending_approvals": pending_approvals,
        }
        resources.extend(["support_tickets", "voices:moderation", "agent_approvals"])
        parts.append(
            f"Admin queue: {open_tickets} open ticket(s), {pending_mod} voice(s) to moderate, "
            f"{pending_approvals} pending approval(s)"
        )
    return ToolResult(
        ok=True,
        summary=" | ".join(parts),
        data=data,
        resources=resources,
    )


# ---- Tool Registry ----

TOOL_REGISTRY: dict[str, ToolSpec] = {
    "list_support_tickets": ToolSpec(
        name="list_support_tickets",
        description="List customer support tickets filtered by status (open, escalated, closed, all) with overdue flags.",
        input_schema=ListTicketsInput,
        risk="read",
        allowed_roles=("admin",),
        required_permission="tickets:read",
        handler=_list_support_tickets,
    ),
    "create_support_ticket": ToolSpec(
        name="create_support_ticket",
        description="Create a real customer support ticket for an active business tenant.",
        input_schema=CreateTicketInput,
        risk="write",
        allowed_roles=("user", "admin"),
        required_permission="tickets:create",
        requires_approval=False,
        approval_role="user",
        idempotent=False,
        handler=_create_support_ticket,
    ),
    "update_support_ticket": ToolSpec(
        name="update_support_ticket",
        description="Update the status of a specific customer support ticket (open, escalated, closed).",
        input_schema=UpdateTicketInput,
        risk="write",
        allowed_roles=("admin",),
        required_permission="tickets:write",
        requires_approval=False,
        approval_role="admin",
        handler=_update_support_ticket,
    ),
    "escalate_overdue_tickets": ToolSpec(
        name="escalate_overdue_tickets",
        description="Escalate all open support tickets older than a threshold (hours).",
        input_schema=EscalateOverdueTicketsInput,
        risk="write",
        allowed_roles=("admin",),
        required_permission="tickets:escalate",
        requires_approval=True,
        approval_role="admin",
        handler=_escalate_overdue_tickets,
    ),
    "identify_unanswered_tickets": ToolSpec(
        name="identify_unanswered_tickets",
        description="Identify open or escalated support tickets needing follow-up.",
        input_schema=EmptyInput,
        risk="read",
        allowed_roles=("admin",),
        required_permission="tickets:read",
        handler=_identify_unanswered_tickets,
    ),
    "get_usage_analytics": ToolSpec(
        name="get_usage_analytics",
        description="Analyze TTS/STT/LLM/clone usage events (org-wide for admins, strictly personal for users).",
        input_schema=UsageAnalyticsInput,
        risk="read",
        allowed_roles=("user", "admin"),
        required_permission="analytics:self",
        handler=_get_usage_analytics,
    ),
    "compare_usage_periods": ToolSpec(
        name="compare_usage_periods",
        description="Compare current vs prior period usage metrics and detect spikes or drops.",
        input_schema=ComparePeriodsInput,
        risk="read",
        allowed_roles=("user", "admin"),
        required_permission="analytics:self",
        handler=_compare_usage_periods,
    ),
    "get_business_kpis": ToolSpec(
        name="get_business_kpis",
        description="Aggregate organization KPIs across users, plans, businesses, knowledge docs, tickets, and webhooks.",
        input_schema=EmptyInput,
        risk="read",
        allowed_roles=("admin",),
        required_permission="analytics:org",
        handler=_get_business_kpis,
    ),
    "generate_executive_report": ToolSpec(
        name="generate_executive_report",
        description="Generate a structured management-ready report (JSON + Markdown) from real records.",
        input_schema=GenerateReportInput,
        risk="read",
        allowed_roles=("user", "admin"),
        required_permission="reports:self",
        handler=_generate_executive_report,
    ),
    "list_moderation_queue": ToolSpec(
        name="list_moderation_queue",
        description="List cloned voices awaiting administrator moderation with consent verification status.",
        input_schema=EmptyInput,
        risk="read",
        allowed_roles=("admin",),
        required_permission="voices:moderate",
        handler=_list_moderation_queue,
    ),
    "moderate_voice_clone": ToolSpec(
        name="moderate_voice_clone",
        description="Approve or reject a cloned voice in moderation (high-impact biometric action).",
        input_schema=ModerateVoiceInput,
        risk="execute",
        allowed_roles=("admin",),
        required_permission="voices:moderate",
        requires_approval=True,
        approval_role="admin",
        handler=_moderate_voice_clone,
    ),
    "trigger_voice_training": ToolSpec(
        name="trigger_voice_training",
        description="Train or refresh an acoustic adaptation profile from consented voice samples.",
        input_schema=TrainVoiceInput,
        risk="execute",
        allowed_roles=("user", "admin"),
        required_permission="voices:train:own",
        requires_approval=False,
        approval_role="user",
        idempotent=True,
        handler=_trigger_voice_training,
    ),
    "get_engine_health": ToolSpec(
        name="get_engine_health",
        description="Inspect health, circuit breaker state, and enabled status of TTS engines.",
        input_schema=EmptyInput,
        risk="read",
        allowed_roles=("user", "admin"),
        required_permission="engines:read",
        handler=_get_engine_health,
    ),
    "toggle_tts_engine": ToolSpec(
        name="toggle_tts_engine",
        description="Enable or disable a TTS engine globally.",
        input_schema=ToggleEngineInput,
        risk="execute",
        allowed_roles=("admin",),
        required_permission="engines:manage",
        requires_approval=True,
        approval_role="admin",
        handler=_toggle_tts_engine,
    ),
    "list_webhooks": ToolSpec(
        name="list_webhooks",
        description="List outbound webhook subscriptions and failed delivery counts (role-scoped).",
        input_schema=EmptyInput,
        risk="read",
        allowed_roles=("user", "admin"),
        required_permission="webhooks:own",
        handler=_list_webhooks,
    ),
    "dispatch_webhook_notification": ToolSpec(
        name="dispatch_webhook_notification",
        description="Send a real HMAC-SHA256 signed notification to an authorized webhook endpoint.",
        input_schema=DispatchWebhookInput,
        risk="execute",
        allowed_roles=("user", "admin"),
        required_permission="webhooks:send:own",
        requires_approval=True,
        approval_role="admin",
        idempotent=False,
        handler=_dispatch_webhook_notification,
    ),
    "search_knowledge_base": ToolSpec(
        name="search_knowledge_base",
        description="Search a business tenant's hashed TF-IDF knowledge base.",
        input_schema=SearchKnowledgeInput,
        risk="read",
        allowed_roles=("user", "admin"),
        required_permission="knowledge:read",
        handler=_search_knowledge_base,
    ),
    "add_knowledge_document": ToolSpec(
        name="add_knowledge_document",
        description="Chunk and index a new knowledge document for an active business tenant.",
        input_schema=AddKnowledgeDocInput,
        risk="write",
        allowed_roles=("admin",),
        required_permission="knowledge:write",
        requires_approval=False,
        approval_role="admin",
        idempotent=False,
        handler=_add_knowledge_document,
    ),
    "delete_knowledge_document": ToolSpec(
        name="delete_knowledge_document",
        description="Permanently delete a knowledge document and all its indexed chunks.",
        input_schema=DeleteKnowledgeDocInput,
        risk="execute",
        allowed_roles=("admin",),
        required_permission="knowledge:delete",
        requires_approval=True,
        approval_role="admin",
        handler=_delete_knowledge_document,
    ),
    "list_businesses_overview": ToolSpec(
        name="list_businesses_overview",
        description="List configured business tenants with knowledge document, chunk, and open ticket counts.",
        input_schema=EmptyInput,
        risk="read",
        allowed_roles=("admin",),
        required_permission="data:read:org",
        handler=_list_businesses_overview,
    ),
    "audit_data_quality": ToolSpec(
        name="audit_data_quality",
        description="Detect duplicate KB docs, empty businesses, untrained voices, stale preview audio, and missing metadata.",
        input_schema=EmptyInput,
        risk="read",
        allowed_roles=("user", "admin"),
        required_permission="data:read:self",
        handler=_audit_data_quality,
    ),
    "get_user_conversations": ToolSpec(
        name="get_user_conversations",
        description="List the authenticated user's own conversations and message counts.",
        input_schema=ListConversationsInput,
        risk="read",
        allowed_roles=("user", "admin"),
        required_permission="conversations:self",
        handler=_get_user_conversations,
    ),
    "summarize_conversation": ToolSpec(
        name="summarize_conversation",
        description="Summarize an authorized conversation's message history and open follow-ups.",
        input_schema=SummarizeConversationInput,
        risk="read",
        allowed_roles=("user", "admin"),
        required_permission="conversations:self",
        handler=_summarize_conversation,
    ),
    "draft_customer_response": ToolSpec(
        name="draft_customer_response",
        description="Draft a grounded customer follow-up response using a business's real knowledge base (never sends).",
        input_schema=DraftCustomerResponseInput,
        risk="read",
        allowed_roles=("user", "admin"),
        required_permission="communications:draft:own",
        handler=_draft_customer_response,
    ),
    "audit_voice_consents": ToolSpec(
        name="audit_voice_consents",
        description="Audit custom voices for valid consent records, compliance gaps, and failed voice training jobs.",
        input_schema=EmptyInput,
        risk="read",
        allowed_roles=("admin",),
        required_permission="compliance:audit",
        handler=_audit_voice_consents,
    ),
    "audit_security_events": ToolSpec(
        name="audit_security_events",
        description="Verify agent audit hash-chain integrity and report denied access attempts and expired approvals.",
        input_schema=EmptyInput,
        risk="read",
        allowed_roles=("admin",),
        required_permission="compliance:audit",
        handler=_audit_security_events,
    ),
    "update_user_account": ToolSpec(
        name="update_user_account",
        description="Update a user's plan, role, or active status (high-impact governance action).",
        input_schema=UpdateUserAccountInput,
        risk="execute",
        allowed_roles=("admin",),
        required_permission="users:manage",
        requires_approval=True,
        approval_role="admin",
        handler=_update_user_account,
    ),
    "cleanup_expired_conversations_now": ToolSpec(
        name="cleanup_expired_conversations_now",
        description="Irreversibly delete conversations older than CHAT_RETENTION_DAYS along with their audio.",
        input_schema=EmptyInput,
        risk="execute",
        allowed_roles=("admin",),
        required_permission="retention:cleanup",
        requires_approval=True,
        approval_role="admin",
        handler=_cleanup_expired_conversations_now,
    ),
    "get_personal_briefing": ToolSpec(
        name="get_personal_briefing",
        description="Prepare a role-aware executive briefing for the authenticated user.",
        input_schema=EmptyInput,
        risk="read",
        allowed_roles=("user", "admin"),
        required_permission="briefing:self",
        handler=_get_personal_briefing,
    ),
}
