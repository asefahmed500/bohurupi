"""SQLModel tables (PRD §2.7)."""

import uuid
from datetime import UTC, datetime
from typing import Any, Optional

from sqlalchemy import JSON, Column
from sqlmodel import Field, Relationship, SQLModel


def _uuid() -> str:
    return uuid.uuid4().hex


def _now() -> datetime:
    return datetime.now(UTC)


class User(SQLModel, table=True):
    id: str = Field(default_factory=_uuid, primary_key=True)
    email: str = Field(index=True, unique=True)
    password_hash: str | None = None  # null for OAuth-only accounts
    name: str = ""
    role: str = "user"  # user | admin
    plan: str = "free"  # free | pro | studio
    stripe_customer_id: str | None = None
    is_active: bool = True
    created_at: datetime = Field(default_factory=_now)

    conversations: list["Conversation"] = Relationship(back_populates="user")
    voices: list["Voice"] = Relationship(back_populates="owner")
    settings_row: Optional["Setting"] = Relationship(back_populates="user")


class Conversation(SQLModel, table=True):
    id: str = Field(default_factory=_uuid, primary_key=True)
    user_id: str = Field(foreign_key="user.id", index=True)
    business_id: str | None = Field(foreign_key="business.id", index=True, default=None)
    title: str = "New conversation"
    default_lang: str = "auto"  # "auto" or ISO code
    default_voice_id: str = ""
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)

    user: User = Relationship(back_populates="conversations")
    messages: list["Message"] = Relationship(back_populates="conversation")


class Message(SQLModel, table=True):
    id: str = Field(default_factory=_uuid, primary_key=True)
    conversation_id: str = Field(foreign_key="conversation.id", index=True)
    role: str  # user | assistant | system
    text: str = ""
    lang: str = ""  # detected/used language (ISO code)
    translations: dict[str, Any] | None = Field(
        default=None, sa_column=Column(JSON)
    )  # {lang: translated_text}
    created_at: datetime = Field(default_factory=_now)

    conversation: Conversation = Relationship(back_populates="messages")
    audio: list["AudioAsset"] = Relationship(back_populates="message")


class AudioAsset(SQLModel, table=True):
    id: str = Field(default_factory=_uuid, primary_key=True)
    message_id: str | None = Field(foreign_key="message.id", index=True)
    user_id: str | None = Field(foreign_key="user.id", index=True, default=None)
    voice_id: str = ""
    lang: str = ""
    engine: str = ""
    path: str = ""  # relative to STORAGE_PATH
    duration: float = 0.0  # seconds
    sample_rate: int = 0
    watermark_id: str | None = None
    created_at: datetime = Field(default_factory=_now)

    message: Message | None = Relationship(back_populates="audio")


class Voice(SQLModel, table=True):
    id: str = Field(default_factory=_uuid, primary_key=True)
    owner_id: str | None = Field(foreign_key="user.id", index=True, default=None)
    name: str
    engine: str = ""  # kokoro | edge | xtts | mms | ...
    native_voice_id: str = ""  # engine-specific id (e.g. "bn-BD-NabanitaNeural")
    languages: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    gender: str | None = None
    styles: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    clonable: bool = False
    is_preset: bool = False
    status: str = "ready"  # ready | pending | moderation | rejected
    sample_path: str | None = None  # cloned sample (encrypted at rest)
    embedding_path: str | None = None
    profile_path: str | None = None  # learned voice-adaptation profile
    profile_version: int = 0
    created_at: datetime = Field(default_factory=_now)

    owner: User | None = Relationship(back_populates="voices")
    consents: list["Consent"] = Relationship(back_populates="voice")


class Consent(SQLModel, table=True):
    id: str = Field(default_factory=_uuid, primary_key=True)
    voice_id: str = Field(foreign_key="voice.id", index=True)
    user_id: str = Field(foreign_key="user.id", index=True)
    phrase_text: str = ""
    phrase_audio_path: str = ""
    accepted_at: datetime = Field(default_factory=_now)
    ip: str = ""

    voice: Voice = Relationship(back_populates="consents")


class Setting(SQLModel, table=True):
    user_id: str = Field(foreign_key="user.id", primary_key=True)
    theme: str = "system"  # light | dark | system
    default_lang: str = "auto"
    default_voice_id: str = ""
    speed: float = 1.0
    auto_play: bool = True
    captions: bool = True
    engine_pref: str = "quality"  # quality | fast | coverage

    user: User = Relationship(back_populates="settings_row")


class UsageEvent(SQLModel, table=True):
    id: str = Field(default_factory=_uuid, primary_key=True)
    user_id: str = Field(foreign_key="user.id", index=True)
    type: str  # tts | stt | llm | clone
    chars: int = 0
    seconds: float = 0.0
    created_at: datetime = Field(default_factory=_now, index=True)


class EngineState(SQLModel, table=True):
    """Admin enable/disable per TTS engine — survives restarts (FR-9)."""

    name: str = Field(primary_key=True)
    enabled: bool = True


class Business(SQLModel, table=True):
    """Tenant for the customer-support agent (one business, many conversations)."""

    id: str = Field(default_factory=_uuid, primary_key=True)
    name: str
    slug: str = Field(index=True, unique=True)
    system_prompt: str = "You are a concise, helpful customer-support agent."
    languages: list[str] = Field(default_factory=lambda: ["en"], sa_column=Column(JSON))
    is_active: bool = True
    created_at: datetime = Field(default_factory=_now)

    documents: list["KnowledgeDocument"] = Relationship(back_populates="business")
    tickets: list["SupportTicket"] = Relationship(back_populates="business")


class KnowledgeDocument(SQLModel, table=True):
    id: str = Field(default_factory=_uuid, primary_key=True)
    business_id: str = Field(foreign_key="business.id", index=True)
    title: str
    source: str = ""
    content: str
    created_at: datetime = Field(default_factory=_now)

    business: Business = Relationship(back_populates="documents")
    chunks: list["KnowledgeChunk"] = Relationship(back_populates="document")


class KnowledgeChunk(SQLModel, table=True):
    id: str = Field(default_factory=_uuid, primary_key=True)
    document_id: str = Field(foreign_key="knowledgedocument.id", index=True)
    business_id: str = Field(foreign_key="business.id", index=True)
    text: str
    # hashed TF-IDF bag-of-words: {token: weight} — real lexical retrieval
    embedding: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))

    document: KnowledgeDocument = Relationship(back_populates="chunks")


class SupportTicket(SQLModel, table=True):
    id: str = Field(default_factory=_uuid, primary_key=True)
    business_id: str = Field(foreign_key="business.id", index=True)
    conversation_id: str | None = Field(default=None, foreign_key="conversation.id", index=True)
    customer_email: str = ""
    subject: str
    message: str
    status: str = "open"  # open | escalated | closed
    created_at: datetime = Field(default_factory=_now)

    business: Business = Relationship(back_populates="tickets")


class VoiceTrainingJob(SQLModel, table=True):
    id: str = Field(default_factory=_uuid, primary_key=True)
    voice_id: str = Field(foreign_key="voice.id", index=True)
    status: str = "queued"  # queued | running | ready | failed
    version: int = 1
    profile_path: str | None = None
    features: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON))
    error: str | None = None
    created_at: datetime = Field(default_factory=_now)
    finished_at: datetime | None = None


class Webhook(SQLModel, table=True):
    """Outbound automation: signed HTTP callback on real app events."""

    id: str = Field(default_factory=_uuid, primary_key=True)
    owner_id: str = Field(foreign_key="user.id", index=True)
    url: str
    events: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    secret: str
    is_active: bool = True
    created_at: datetime = Field(default_factory=_now)


class WebhookDelivery(SQLModel, table=True):
    id: str = Field(default_factory=_uuid, primary_key=True)
    webhook_id: str = Field(foreign_key="webhook.id", index=True)
    event: str
    status_code: int | None = None
    ok: bool = False
    error: str | None = None
    created_at: datetime = Field(default_factory=_now)


# ---- AI Agent Platform tables ----


class AgentDefinition(SQLModel, table=True):
    """Persistent, versioned definition for each specialized AI agent."""

    slug: str = Field(primary_key=True)
    name: str
    description: str
    category: str  # operations | bi | workflow | communication | data | compliance | assistant
    version: int = 1
    system_prompt: str = ""
    allowed_roles: list[str] = Field(
        default_factory=lambda: ["user", "admin"], sa_column=Column(JSON)
    )
    allowed_tools: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    autonomy_mode: str = "copilot"  # assistant | copilot | supervised | autonomous
    status: str = "active"  # active | paused | disabled
    max_steps: int = 8
    timeout_s: int = 60
    model_name: str = ""
    config: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    updated_at: datetime = Field(default_factory=_now)
    created_at: datetime = Field(default_factory=_now)


class AgentRun(SQLModel, table=True):
    """Durable execution record for a single-agent or orchestrated multi-agent run."""

    id: str = Field(default_factory=_uuid, primary_key=True)
    agent_slug: str = Field(index=True)  # specific slug or "orchestrator"
    parent_run_id: str | None = Field(default=None, index=True)
    user_id: str = Field(foreign_key="user.id", index=True)
    user_role: str = "user"
    autonomy_mode: str = "copilot"
    goal: str
    understood_intent: str = ""
    status: str = "queued"  # queued | running | waiting_approval | completed | failed | cancelled
    plan: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON))
    accessed_resources: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    actions_taken: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON))
    shared_context: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    result_summary: str = ""
    result_data: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    error: str | None = None
    model_used: str = ""
    tokens_used: int = 0
    cost_usd: float = 0.0
    retry_count: int = 0
    idempotency_key: str | None = Field(default=None, index=True)
    started_at: datetime | None = None
    finished_at: datetime | None = None
    created_at: datetime = Field(default_factory=_now, index=True)


class AgentStep(SQLModel, table=True):
    """Execution trace step (plan, tool_call, delegation, handoff, approval_gate, synthesis)."""

    id: str = Field(default_factory=_uuid, primary_key=True)
    run_id: str = Field(foreign_key="agentrun.id", index=True)
    step_index: int = 0
    step_type: str  # plan | tool_call | delegation | handoff | approval_gate | synthesis
    agent_slug: str
    tool_name: str | None = None
    input_data: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    output_data: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    status: str = "completed"  # pending | running | waiting_approval | completed | failed | denied
    error: str | None = None
    duration_ms: int = 0
    created_at: datetime = Field(default_factory=_now)


class AgentApproval(SQLModel, table=True):
    """Human-in-the-loop approval gate for sensitive or copilot-mode operations."""

    id: str = Field(default_factory=_uuid, primary_key=True)
    run_id: str = Field(foreign_key="agentrun.id", index=True)
    step_id: str | None = Field(default=None, foreign_key="agentstep.id", index=True)
    agent_slug: str
    tool_name: str
    action_summary: str
    arguments: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    requested_by_user_id: str = Field(foreign_key="user.id", index=True)
    required_role: str = "admin"  # admin (mandatory gate) | requester (mode confirmation)
    status: str = "pending"  # pending | approved | rejected | expired | cancelled
    decided_by_user_id: str | None = Field(default=None, foreign_key="user.id")
    decision_note: str = ""
    expires_at: datetime = Field(default_factory=_now)
    decided_at: datetime | None = None
    created_at: datetime = Field(default_factory=_now, index=True)


class AgentMemory(SQLModel, table=True):
    """Scoped short-term and long-term memory with strict owner/scope isolation."""

    id: str = Field(default_factory=_uuid, primary_key=True)
    scope: str = "user"  # user | agent | org
    owner_id: str = Field(index=True)  # user.id for user scope, agent_slug for agent, "org" for org
    agent_slug: str = Field(index=True)
    key: str = Field(index=True)
    value: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    expires_at: datetime | None = None
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)


class AgentAutomationRule(SQLModel, table=True):
    """Event-driven or scheduled autonomous workflow rule."""

    id: str = Field(default_factory=_uuid, primary_key=True)
    name: str
    agent_slug: str = Field(index=True)
    trigger_type: str = "event"  # event | schedule | manual
    trigger_config: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    goal_template: str
    autonomy_mode: str = "supervised"
    owner_id: str = Field(foreign_key="user.id", index=True)
    is_active: bool = True
    last_run_at: datetime | None = None
    created_at: datetime = Field(default_factory=_now)


class AgentAuditEvent(SQLModel, table=True):
    """Tamper-evident, hash-chained audit trail for every agent action and access check."""

    id: str = Field(default_factory=_uuid, primary_key=True)
    seq: int = Field(default=0, index=True, unique=True)
    run_id: str | None = Field(default=None, index=True)
    user_id: str = Field(index=True)
    user_role: str = "user"
    agent_slug: str = Field(index=True)
    # run.started | tool.called | tool.denied | approval.requested | approval.decided | ...
    action: str
    resource: str = ""
    outcome: str = "allowed"  # allowed | denied | pending_approval | executed | failed
    details: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    prev_hash: str = ""
    event_hash: str = Field(default="", index=True)
    created_at: datetime = Field(default_factory=_now, index=True)
