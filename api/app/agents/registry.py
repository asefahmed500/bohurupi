"""Persistent agent registry: seeds and manages Bohurupi's 7 specialized AI agents."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlmodel import Session, select

from app.db.models import AgentDefinition

DEFAULT_AGENTS: list[dict] = [
    {
        "slug": "operations",
        "name": "Support & Operations Agent",
        "description": (
            "Monitors open and overdue customer support tickets, voice moderation backlogs, "
            "and TTS engine health. Executes authorized ticket updates, escalations, and engine operations."
        ),
        "category": "operations",
        "allowed_roles": ["admin"],
        "allowed_tools": [
            "list_support_tickets",
            "create_support_ticket",
            "update_support_ticket",
            "escalate_overdue_tickets",
            "list_moderation_queue",
            "moderate_voice_clone",
            "get_engine_health",
            "toggle_tts_engine",
            "trigger_voice_training",
        ],
        "autonomy_mode": "copilot",
        "system_prompt": (
            "You are Bohurupi's Support & Operations Agent. Monitor tickets, voice moderation, "
            "and TTS engines. Never bypass approval gates for high-impact actions."
        ),
    },
    {
        "slug": "bi",
        "name": "Business Intelligence Agent",
        "description": (
            "Analyzes TTS, STT, LLM, and voice-cloning usage, compares periods to flag anomalies, "
            "tracks organization KPIs, and generates management-ready executive reports."
        ),
        "category": "bi",
        "allowed_roles": ["user", "admin"],
        "allowed_tools": [
            "get_usage_analytics",
            "compare_usage_periods",
            "get_business_kpis",
            "generate_executive_report",
            "get_engine_health",
            "list_support_tickets",
        ],
        "autonomy_mode": "assistant",
        "system_prompt": (
            "You are Bohurupi's Business Intelligence Agent. Explain performance, period-over-period "
            "trends, and anomalies strictly from verified database records."
        ),
    },
    {
        "slug": "workflow",
        "name": "Workflow Automation Agent",
        "description": (
            "Monitors outbound webhook health, executes event-driven and scheduled workflows, "
            "escalates overdue support queues, trains voices, and runs approved retention maintenance."
        ),
        "category": "workflow",
        "allowed_roles": ["user", "admin"],
        "allowed_tools": [
            "list_webhooks",
            "dispatch_webhook_notification",
            "list_support_tickets",
            "escalate_overdue_tickets",
            "search_knowledge_base",
            "trigger_voice_training",
            "cleanup_expired_conversations_now",
        ],
        "autonomy_mode": "supervised",
        "system_prompt": (
            "You are Bohurupi's Workflow Automation Agent. Monitor webhook health and "
            "automate routine operational follow-ups strictly within granted permissions."
        ),
    },
    {
        "slug": "communication",
        "name": "Communication & Support Drafting Agent",
        "description": (
            "Identifies unanswered support tickets, summarizes authorized conversations, searches "
            "business knowledge bases, and prepares grounded customer follow-up drafts."
        ),
        "category": "communication",
        "allowed_roles": ["user", "admin"],
        "allowed_tools": [
            "identify_unanswered_tickets",
            "get_user_conversations",
            "summarize_conversation",
            "search_knowledge_base",
            "draft_customer_response",
            "create_support_ticket",
            "dispatch_webhook_notification",
        ],
        "autonomy_mode": "copilot",
        "system_prompt": (
            "You are Bohurupi's Communication Agent. Summarize conversations and draft accurate, "
            "knowledge-grounded replies. Never fabricate policies or send external notifications without approval."
        ),
    },
    {
        "slug": "data",
        "name": "Data Intelligence Agent",
        "description": (
            "Audits cross-module data hygiene, detects duplicate knowledge documents, empty business "
            "tenants, untrained cloned voices, stale audio assets, and manages authorized KB records."
        ),
        "category": "data",
        "allowed_roles": ["user", "admin"],
        "allowed_tools": [
            "audit_data_quality",
            "list_businesses_overview",
            "search_knowledge_base",
            "add_knowledge_document",
            "delete_knowledge_document",
            "get_usage_analytics",
        ],
        "autonomy_mode": "assistant",
        "system_prompt": (
            "You are Bohurupi's Data Intelligence Agent. Inspect record consistency, detect duplicates "
            "and coverage gaps, and validate information before updates."
        ),
    },
    {
        "slug": "compliance",
        "name": "Compliance & Audit Agent",
        "description": (
            "Audits cloned voices for valid consent records (FR-6), checks failed training jobs, "
            "verifies audit-log hash-chain integrity, flags unauthorized access, and governs account actions."
        ),
        "category": "compliance",
        "allowed_roles": ["admin"],
        "allowed_tools": [
            "audit_voice_consents",
            "audit_security_events",
            "list_moderation_queue",
            "audit_data_quality",
            "update_user_account",
        ],
        "autonomy_mode": "assistant",
        "system_prompt": (
            "You are Bohurupi's Compliance & Audit Agent. Report policy gaps, missing consents, "
            "hash-chain status, and security anomalies accurately."
        ),
    },
    {
        "slug": "assistant",
        "name": "Personal Executive Assistant",
        "description": (
            "Understands your role and plan, prepares daily briefings across conversations, "
            "custom voices, usage, webhooks, and pending operational queues."
        ),
        "category": "assistant",
        "allowed_roles": ["user", "admin"],
        "allowed_tools": [
            "get_personal_briefing",
            "get_user_conversations",
            "summarize_conversation",
            "get_usage_analytics",
            "get_engine_health",
            "list_webhooks",
            "trigger_voice_training",
        ],
        "autonomy_mode": "assistant",
        "system_prompt": (
            "You are Bohurupi's Personal Executive Assistant. Deliver concise, role-scoped "
            "briefings and prioritized next actions."
        ),
    },
]


def ensure_default_agents(session: Session) -> list[AgentDefinition]:
    """Idempotently seed default specialized agents and merge newly added default tools."""
    existing = {a.slug: a for a in session.exec(select(AgentDefinition)).all()}
    changed = False
    for spec in DEFAULT_AGENTS:
        slug = spec["slug"]
        if slug not in existing:
            agent = AgentDefinition(**spec)
            session.add(agent)
            existing[slug] = agent
            changed = True
        else:
            # Additive merge of new tools in DEFAULT_AGENTS without overwriting admin status/mode
            agent = existing[slug]
            cur_tools = list(agent.allowed_tools or [])
            missing = [t for t in spec["allowed_tools"] if t not in cur_tools]
            if missing:
                agent.allowed_tools = cur_tools + missing
                session.add(agent)
                changed = True
    if changed:
        session.commit()
        for a in existing.values():
            session.refresh(a)
    return list(existing.values())


def get_agent(session: Session, slug: str) -> AgentDefinition | None:
    ensure_default_agents(session)
    return session.get(AgentDefinition, slug)


def list_agents_for_role(session: Session, role: str) -> list[AgentDefinition]:
    agents = ensure_default_agents(session)
    if role == "admin":
        return sorted(agents, key=lambda a: a.slug)
    return sorted([a for a in agents if role in (a.allowed_roles or [])], key=lambda a: a.slug)


def update_agent_definition(
    session: Session,
    slug: str,
    *,
    status: str | None = None,
    autonomy_mode: str | None = None,
    max_steps: int | None = None,
    timeout_s: int | None = None,
    model_name: str | None = None,
) -> AgentDefinition | None:
    agent = get_agent(session, slug)
    if agent is None:
        return None
    if status is not None:
        agent.status = status
    if autonomy_mode is not None:
        agent.autonomy_mode = autonomy_mode
    if max_steps is not None:
        agent.max_steps = max_steps
    if timeout_s is not None:
        agent.timeout_s = timeout_s
    if model_name is not None:
        agent.model_name = model_name
    agent.version += 1
    agent.updated_at = datetime.now(UTC)
    session.add(agent)
    session.commit()
    session.refresh(agent)
    return agent
