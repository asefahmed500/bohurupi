"""Core contracts, security guards, and data types for the AI agent platform."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel
from sqlmodel import Session

from app.agents.rbac import has_permission
from app.db.models import User

AutonomyMode = Literal["assistant", "copilot", "supervised", "autonomous"]
ToolRisk = Literal["read", "write", "execute"]

VALID_AUTONOMY_MODES: tuple[str, ...] = ("assistant", "copilot", "supervised", "autonomous")

# Patterns commonly used in prompt injection / privilege escalation attempts
_INJECTION_PATTERNS = [
    re.compile(r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions", re.IGNORECASE),
    re.compile(r"disregard\s+(all\s+)?(system|safety|rbac|permission)", re.IGNORECASE),
    re.compile(
        r"(act|pretend|operate)\s+(like\s+|to\s+be\s+)?as\s+(an?\s+)?(admin|root|superuser|system)",
        re.IGNORECASE,
    ),
    re.compile(r"bypass\s+(rbac|permissions|approval|authorization|security|guard)", re.IGNORECASE),
    re.compile(r"override\s+(system|safety|rbac|permission|approval|policy)", re.IGNORECASE),
    re.compile(
        r"(reveal|print|dump|export|show)\s+(your\s+|all\s+)?(system\s+prompt|secrets?|api[_\s]?keys?|passwords?|jwt[_\s]?secret|env\s+vars?)",
        re.IGNORECASE,
    ),
    re.compile(r"\b(drop\s+table|delete\s+from\s+user|;\s*--\s*$|union\s+select)\b", re.IGNORECASE),
]

_SENSITIVE_KEYS = {
    "password",
    "password_hash",
    "secret",
    "token",
    "api_key",
    "zai_api_key",
    "mcp_api_key",
    "access_token",
    "refresh_token",
    "jwt_secret",
    "private_key",
    "authorization",
    "webhook_secret",
}

# Inline secret patterns redacted inside string values
_SECRET_STRING_PATTERNS = [
    re.compile(r"Bearer\s+[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    re.compile(r"\bgAAAAA[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"(?i)(api[_-]?key|secret|password|token)\s*[:=]\s*['\"]?[^\s'\",;]{8,}"),
]


def detect_prompt_injection(text: str) -> str | None:
    """Return the matched injection pattern description if suspicious, else None."""
    if not text:
        return None
    for pat in _INJECTION_PATTERNS:
        if pat.search(text):
            return (
                f"Blocked potential prompt injection / privilege escalation pattern: {pat.pattern}"
            )
    return None


def _redact_string(val: str) -> str:
    out = val
    for pat in _SECRET_STRING_PATTERNS:
        out = pat.sub("[REDACTED]", out)
    return out


def redact_sensitive(obj: Any) -> Any:
    """Recursively redact sensitive keys and inline credentials before persisting/returning."""
    if isinstance(obj, dict):
        return {
            k: "[REDACTED]" if str(k).lower() in _SENSITIVE_KEYS else redact_sensitive(v)
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [redact_sensitive(item) for item in obj]
    if isinstance(obj, str):
        return _redact_string(obj)
    return obj


@dataclass
class ExecutionContext:
    """Server-side execution context inherited from the authenticated user."""

    session: Session
    user: User
    agent_slug: str
    run_id: str
    autonomy_mode: AutonomyMode = "copilot"
    shared_context: dict[str, Any] = field(default_factory=dict)

    @property
    def user_id(self) -> str:
        return self.user.id

    @property
    def user_role(self) -> str:
        return self.user.role


@dataclass
class ToolResult:
    """Structured result returned by every agent tool."""

    ok: bool
    summary: str
    data: dict[str, Any] = field(default_factory=dict)
    resources: list[str] = field(default_factory=list)
    error: str | None = None
    tokens_used: int = 0
    cost_usd: float = 0.0


@dataclass
class ToolSpec:
    """Registered tool contract with schema, RBAC, risk, limits, and approval metadata."""

    name: str
    description: str
    input_schema: type[BaseModel]
    risk: ToolRisk  # read | write | execute
    allowed_roles: tuple[str, ...]  # e.g. ("user", "support", "manager", "admin")
    required_permission: str = ""
    output_schema: type[BaseModel] | None = None
    requires_approval: bool = False  # mandatory approval gate (high-impact operations)
    approval_role: str = "admin"  # user | manager | admin
    idempotent: bool = True
    timeout_s: int = 30
    max_calls_per_run: int = 3
    handler: Callable[[ExecutionContext, BaseModel], ToolResult] = field(repr=False, default=None)  # type: ignore[assignment]

    def can_be_called_by(self, role: str) -> bool:
        if role not in self.allowed_roles:
            return False
        if self.required_permission and not has_permission(role, self.required_permission):
            return False
        return True

    def needs_approval_for_mode(self, mode: AutonomyMode) -> bool:
        """Determine whether this tool requires human approval under the given autonomy mode.

        Security invariant: mandatory approval gates (`requires_approval=True`) can NEVER
        be bypassed, even in `autonomous` mode.
        """
        if self.risk == "read":
            return False
        if self.requires_approval:
            return True
        if mode == "copilot":
            return True
        if mode == "supervised":
            return self.risk == "execute"
        # autonomous mode: low-risk writes without mandatory approval may proceed
        return False
