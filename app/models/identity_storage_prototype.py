"""Isolated identity-storage prototype. No runtime or Alembic imports this metadata."""

from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    String,
    Table,
    UniqueConstraint,
    Uuid,
)

identity_metadata = MetaData()

users = Table(
    "users",
    identity_metadata,
    Column("id", Uuid, primary_key=True),
    Column("display_name", String(200), nullable=False),
    Column("status", String(20), nullable=False),
    Column("authz_version", Integer, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    CheckConstraint(
        "status IN ('invited','active','suspended','disabled')", name="ck_users_status"
    ),
    CheckConstraint("authz_version >= 1", name="ck_users_authz_version"),
)

tenants = Table(
    "tenants",
    identity_metadata,
    Column("id", Uuid, primary_key=True),
    Column("tenant_type", String(20), nullable=False),
    Column("name", String(200), nullable=False),
    Column("status", String(20), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    CheckConstraint("tenant_type IN ('personal','organization')", name="ck_tenants_type"),
    CheckConstraint("status IN ('active','suspended','disabled')", name="ck_tenants_status"),
)

tenant_memberships = Table(
    "tenant_memberships",
    identity_metadata,
    Column("id", Uuid, primary_key=True),
    Column("tenant_id", Uuid, ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False),
    Column("user_id", Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False),
    Column("status", String(20), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    UniqueConstraint("tenant_id", "user_id", name="uq_memberships_tenant_user"),
    CheckConstraint(
        "status IN ('invited','active','suspended','revoked')", name="ck_memberships_status"
    ),
)
Index("ix_memberships_user", tenant_memberships.c.user_id)

sessions = Table(
    "sessions",
    identity_metadata,
    Column("id", Uuid, primary_key=True),
    Column("tenant_id", Uuid, nullable=False),
    Column("user_id", Uuid, nullable=False),
    Column("token_digest", LargeBinary(32), nullable=False),
    Column("authz_version", Integer, nullable=False),
    Column("issued_at", DateTime(timezone=True), nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Column("revoked_at", DateTime(timezone=True)),
    ForeignKeyConstraint(
        ["tenant_id", "user_id"],
        ["tenant_memberships.tenant_id", "tenant_memberships.user_id"],
        name="fk_sessions_current_membership_pair",
        ondelete="RESTRICT",
    ),
    UniqueConstraint("token_digest", name="uq_sessions_token_digest"),
    CheckConstraint("length(token_digest) = 32", name="ck_sessions_digest_size"),
    CheckConstraint("authz_version >= 1", name="ck_sessions_authz_version"),
    CheckConstraint("expires_at > issued_at", name="ck_sessions_lifetime"),
    CheckConstraint("revoked_at IS NULL OR revoked_at >= issued_at", name="ck_sessions_revocation"),
)
Index("ix_sessions_membership", sessions.c.tenant_id, sessions.c.user_id)
Index("ix_sessions_user", sessions.c.user_id)

tenant_role_assignments = Table(
    "tenant_role_assignments",
    identity_metadata,
    Column("id", Uuid, primary_key=True),
    Column(
        "membership_id",
        Uuid,
        ForeignKey("tenant_memberships.id", ondelete="RESTRICT"),
        nullable=False,
    ),
    Column("role", String(20), nullable=False),
    Column("granted_at", DateTime(timezone=True), nullable=False),
    Column("revoked_at", DateTime(timezone=True)),
    CheckConstraint("role IN ('teacher','tenant_admin')", name="ck_tenant_role"),
    CheckConstraint("revoked_at IS NULL OR revoked_at >= granted_at", name="ck_role_revocation"),
)
Index(
    "uq_current_membership_role",
    tenant_role_assignments.c.membership_id,
    tenant_role_assignments.c.role,
    unique=True,
    sqlite_where=tenant_role_assignments.c.revoked_at.is_(None),
    postgresql_where=tenant_role_assignments.c.revoked_at.is_(None),
)
