"""Principal lookup and account lifecycle for an isolated identity-store prototype."""

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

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


def grant_tenant_role(
    conn: Connection, *, membership_id: UUID, role: str, now: datetime
) -> UUID | None:
    """Assign a role through a trusted transaction, invalidating earlier sessions.

    The caller authorizes this write and must commit the entire operation or
    roll back on error. No live route calls this prototype.
    """
    if role not in {"teacher", "tenant_admin"}:
        raise ValueError("not a supported cabinet role")
    if now.utcoffset() is None:
        raise ValueError("now must carry a time zone")
    m, t, u, a = tenant_memberships.c, tenants.c, users.c, tenant_role_assignments.c
    existing = (
        select(a.id)
        .where(a.membership_id == membership_id, a.role == role, a.revoked_at.is_(None))
        .exists()
    )
    eligible_user = (
        select(m.user_id)
        .select_from(tenant_memberships.join(tenants, t.id == m.tenant_id))
        .where(
            m.id == membership_id,
            m.status == "active",
            t.status == "active",
            ~existing,
        )
        .scalar_subquery()
    )
    changed_user = conn.execute(
        update(users)
        .where(u.id == eligible_user, u.status == "active")
        .values(authz_version=u.authz_version + 1)
        .returning(u.id)
    ).scalar_one_or_none()
    if changed_user is None:
        return None

    # The unique active-role index rejects simultaneous duplicate grants even if
    # both requests saw no grant. In that case the caller rolls back the bump too.
    assignment_id = uuid4()
    conn.execute(
        tenant_role_assignments.insert().values(
            id=assignment_id,
            membership_id=membership_id,
            role=role,
            granted_at=now.astimezone(UTC),
        )
    )
    return assignment_id


def set_account_suspended(conn: Connection, *, user_id: UUID, suspended: bool) -> bool:
    """Only allow active↔suspended; never re-enable a disabled/invited account."""
    before, after = ("active", "suspended") if suspended else ("suspended", "active")
    u = users.c
    return (
        conn.execute(
            update(users)
            .where(u.id == user_id, u.status == before)
            .values(status=after, authz_version=u.authz_version + 1)
            .returning(u.id)
        ).scalar_one_or_none()
        is not None
    )
