"""Owner-only policy for the teacher pilot; not a session verifier.

Callers must construct the membership from a verified server-side session
and current persisted membership, not from request fields.
"""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import and_, false
from sqlalchemy.sql.elements import ColumnElement


@dataclass(frozen=True, slots=True)
class TeacherMembership:
    tenant_id: UUID
    user_id: UUID
    role: str
    status: str


def teacher_owned_rows(
    tenant_id: ColumnElement[UUID],
    owner_user_id: ColumnElement[UUID],
    membership: TeacherMembership | None,
) -> ColumnElement[bool]:
    """Restrict a database query to rows owned by an active teacher.

    Missing, inactive, or non-teacher memberships get an empty selection.
    Rows without both ownership fields are never selected. Global catalog
    and separately audited support grants must use different policies.
    """
    if (
        membership is None
        or membership.role != "teacher"
        or membership.status != "active"
        or not isinstance(membership.tenant_id, UUID)
        or not isinstance(membership.user_id, UUID)
    ):
        return false()
    return and_(
        tenant_id == membership.tenant_id,
        owner_user_id == membership.user_id,
    )
