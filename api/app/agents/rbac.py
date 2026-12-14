"""Role-based access control (RBAC) matrix and autonomy ceilings for Bohurupi agents.

Derived directly from Bohurupi's real authorization model:
- Roles: `user` and `admin` (stored in `User.role`, verified from DB per request).
- Plans: `free`, `pro`, `studio` (stored in `User.plan`, governs quotas & rate tiers).

Security is enforced strictly server-side outside the language model.
"""

from __future__ import annotations

from typing import Literal

from app.db.models import AgentApproval, User

RoleName = Literal["user", "admin"]
AutonomyLevel = Literal["assistant", "copilot", "supervised", "autonomous"]

VALID_ROLES: tuple[str, ...] = ("user", "admin")

AUTONOMY_RANK: dict[str, int] = {
    "assistant": 0,
    "copilot": 1,
    "supervised": 2,
    "autonomous": 3,
}

_USER_PERMS: frozenset[str] = frozenset(
    {
        "analytics:self",
        "conversations:self",
        "voices:read",
        "voices:train:own",
        "engines:read",
        "webhooks:own",
        "webhooks:send:own",
        "knowledge:read",
        "tickets:create",
        "briefing:self",
        "communications:draft:own",
        "approvals:decide:own",
        "rules:own",
        "reports:self",
        "data:read:self",
    }
)

_ADMIN_PERMS: frozenset[str] = _USER_PERMS | frozenset(
    {
        "analytics:org",
        "tickets:read",
        "tickets:write",
        "tickets:escalate",
        "voices:moderate",
        "voices:train:any",
        "engines:manage",
        "webhooks:org",
        "webhooks:send:org",
        "knowledge:write",
        "knowledge:delete",
        "communications:draft:org",
        "data:read:org",
        "compliance:audit",
        "users:manage",
        "retention:cleanup",
        "agents:manage",
        "approvals:decide:admin",
        "rules:org",
        "reports:org",
        "audit:verify",
        "memory:org",
    }
)

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "user": _USER_PERMS,
    "admin": _ADMIN_PERMS,
}

ROLE_MAX_AUTONOMY: dict[str, AutonomyLevel] = {
    "user": "copilot",
    "admin": "autonomous",
}

PLAN_RUN_RATE_PER_MIN: dict[str, int] = {
    "free": 15,
    "pro": 45,
    "studio": 120,
}


def permissions_for_role(role: str) -> frozenset[str]:
    return ROLE_PERMISSIONS.get(role, frozenset())


def has_permission(role: str, permission: str) -> bool:
    return permission in permissions_for_role(role)


def max_autonomy_for_role(role: str) -> AutonomyLevel:
    return ROLE_MAX_AUTONOMY.get(role, "assistant")


def rate_limit_for_user(user: User) -> int:
    if user.role == "admin":
        return 200
    return PLAN_RUN_RATE_PER_MIN.get(user.plan, 15)


def resolve_autonomy_mode(
    requested: str | None,
    agent_default: str,
    user_role: str,
) -> AutonomyLevel:
    """Resolve effective autonomy mode while strictly enforcing role ceiling.

    If a user explicitly requests a mode above their role's ceiling, deny it.
    If no explicit mode was requested, clamp the agent default to the role ceiling.
    """
    ceiling = max_autonomy_for_role(user_role)
    ceiling_rank = AUTONOMY_RANK[ceiling]

    if requested is not None:
        if requested not in AUTONOMY_RANK:
            raise ValueError(f"Invalid autonomy mode '{requested}'")
        if AUTONOMY_RANK[requested] > ceiling_rank:
            raise PermissionError(
                f"Role '{user_role}' cannot execute in '{requested}' mode "
                f"(maximum allowed: '{ceiling}')"
            )
        return requested  # type: ignore[return-value]

    default_mode = agent_default if agent_default in AUTONOMY_RANK else "copilot"
    if AUTONOMY_RANK[default_mode] > ceiling_rank:
        return ceiling
    return default_mode  # type: ignore[return-value]


def can_decide_approval(decider: User, approval: AgentApproval) -> bool:
    """Server-side authorization check for approving/rejecting an approval gate.

    - `admin` required_role: ONLY an active admin may decide.
    - `user` / `requester` required_role: ONLY the requesting user themselves or an active admin.
    """
    if not decider.is_active:
        return False
    if decider.role == "admin":
        return True
    if approval.required_role == "admin":
        return False
    return decider.id == approval.requested_by_user_id


def can_view_approval(user: User, approval: AgentApproval) -> bool:
    if user.role == "admin":
        return True
    return approval.requested_by_user_id == user.id


def describe_role_capabilities(user: User) -> dict:
    return {
        "role": user.role,
        "plan": user.plan,
        "max_autonomy": max_autonomy_for_role(user.role),
        "runs_per_minute_limit": rate_limit_for_user(user),
        "permissions": sorted(permissions_for_role(user.role)),
    }
