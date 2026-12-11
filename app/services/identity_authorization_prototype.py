"""Principal lookup and role revocation for an isolated identity-store prototype."""

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import and_, select, update
from sqlalchemy.engine import Connection

from app.models.identity_storage_prototype import (
    sessions,
    tenant_memberships,
    tenant_role_assignments,
    tenants,
    users,
)


@dataclass(frozen=True)
class StoredPrincipal:
    user_id: UUID
    tenant_id: UUID
    membership_id: UUID
    tenant_roles: frozenset[str]


def current_session_roles(*, token_digest: bytes, now: datetime):
    """Build the role query so protected rows can be read in the same SQL statement."""
    if now.utcoffset() is None:
        raise ValueError("now must carry a time zone")
    if len(token_digest) != 32:
        raise ValueError("invalid digest length")
    now = now.astimezone(UTC)

    s, m, u, t, a = (
        sessions.c,
        tenant_memberships.c,
        users.c,
        tenants.c,
        tenant_role_assignments.c,
    )
    joins = (
        sessions.join(tenant_memberships, and_(s.tenant_id == m.tenant_id, s.user_id == m.user_id))
        .join(users, u.id == m.user_id)
        .join(tenants, t.id == m.tenant_id)
        .join(tenant_role_assignments, a.membership_id == m.id)
    )
    return (
        select(s.user_id, s.tenant_id, m.id.label("membership_id"), a.role)
        .select_from(joins)
        .where(
            s.token_digest == token_digest,
            s.issued_at <= now,
            s.expires_at > now,
            s.revoked_at.is_(None),
            s.authz_version == u.authz_version,
            u.status == "active",
            m.status == "active",
            t.status == "active",
            a.granted_at <= now,
            a.revoked_at.is_(None),
        )
    )


def lookup_stored_principal(
    conn: Connection, *, token_digest: bytes, now: datetime
) -> StoredPrincipal | None:
    """Resolve a current session in one statement; never cache the result across requests."""
    if len(token_digest) != 32:
        return None
    rows = conn.execute(current_session_roles(token_digest=token_digest, now=now)).all()
    if not rows:
        return None
    return StoredPrincipal(rows[0][0], rows[0][1], rows[0][2], frozenset(r[3] for r in rows))


def revoke_tenant_role(conn: Connection, *, assignment_id: UUID, now: datetime) -> bool:
    """Trusted prototype operation; caller owns the transaction and authorizes the write."""
    if now.utcoffset() is None:
        raise ValueError("now must carry a time zone")
    now = now.astimezone(UTC)
    a, m, u = tenant_role_assignments.c, tenant_memberships.c, users.c
    member_id = conn.execute(
        update(tenant_role_assignments)
        .where(a.id == assignment_id, a.revoked_at.is_(None), a.granted_at <= now)
        .values(revoked_at=now)
        .returning(a.membership_id)
    ).scalar_one_or_none()
    if member_id is None:
        return False
    conn.execute(
        update(users)
        .where(u.id == select(m.user_id).where(m.id == member_id).scalar_subquery())
        .values(authz_version=u.authz_version + 1)
    )
    return True
