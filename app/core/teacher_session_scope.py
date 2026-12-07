"""Translate a verified server session into the teacher query policy.

No token parsing, identity provider, or production route is enabled here.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy.sql.elements import ColumnElement

from app.core.teacher_ownership import TeacherMembership, teacher_owned_rows


@dataclass(frozen=True, slots=True)
class VerifiedTeacherSession:
    """Trusted values from a server-side session adapter, never request fields."""

    user_id: UUID
    tenant_id: UUID
    expires_at: datetime


MembershipLookup = Callable[[UUID, UUID], Awaitable[TeacherMembership | None]]


async def teacher_rows_for_session(
    row_tenant_id: ColumnElement[UUID],
    row_owner_user_id: ColumnElement[UUID],
    session: VerifiedTeacherSession | None,
    lookup_membership: MembershipLookup,
    *,
    now: datetime,
) -> ColumnElement[bool]:
    """Build a teacher predicate using the current persisted membership.

    The caller must validate the server session (including revocation) and
    verify active user/tenant status, and use one unit of work for the lookup
    and protected read.
    Storage errors propagate; callers must not fall back to an unscoped read.
    This is request-time authorization, not a substitute for database RLS.
    """
    membership = None
    if (
        session is not None
        and isinstance(session.user_id, UUID)
        and isinstance(session.tenant_id, UUID)
        and session.expires_at.utcoffset() is not None
        and now.utcoffset() is not None
        and session.expires_at > now
    ):
        current = await lookup_membership(session.tenant_id, session.user_id)
        if (
            current is not None
            and current.tenant_id == session.tenant_id
            and current.user_id == session.user_id
        ):
            membership = current
    return teacher_owned_rows(row_tenant_id, row_owner_user_id, membership)
