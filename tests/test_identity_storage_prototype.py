"""Verify the standalone schema against synthetic records only."""

import os
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, event, inspect, select
from sqlalchemy.exc import IntegrityError

from app.models.identity_storage_prototype import (
    identity_metadata,
    sessions,
    tenant_memberships,
    tenants,
    users,
)

USER_A, USER_B, TENANT_A, TENANT_B, MEMBER_A, MEMBER_B = (UUID(int=n) for n in range(1, 7))
NOW = datetime(2030, 1, 1, tzinfo=UTC)
LATER = NOW + timedelta(hours=1)
POSTGRES_TEST_URL = "postgresql+psycopg://ci:ci_test@127.0.0.1:55432/hist_soc_identity_test"
PG_REQUESTED = os.getenv("IDENTITY_STORAGE_TEST_POSTGRES") == "1"
BACKENDS = ["sqlite", "postgres"] if PG_REQUESTED else ["sqlite"]


@pytest.fixture(params=BACKENDS)
def storage(request):
    engine = create_engine(POSTGRES_TEST_URL if request.param == "postgres" else "sqlite://")
    if request.param == "sqlite":

        @event.listens_for(engine, "connect")
        def set_foreign_keys(dbapi_connection, _):
            dbapi_connection.execute("PRAGMA foreign_keys=ON")

    try:
        # A separate database is started by the test operator. Do not touch an existing schema.
        with engine.begin() as conn:
            assert not inspect(conn).get_table_names(), "identity storage needs an empty test DB"
            identity_metadata.create_all(conn)
            conn.execute(
                users.insert(),
                [
                    {
                        "id": user,
                        "display_name": label,
                        "status": "active",
                        "authz_version": 1,
                        "created_at": NOW,
                    }
                    for user, label in [(USER_A, "Teacher A"), (USER_B, "Teacher B")]
                ],
            )
            conn.execute(
                tenants.insert(),
                [
                    {
                        "id": tenant,
                        "tenant_type": "personal",
                        "name": label,
                        "status": "active",
                        "created_at": NOW,
                    }
                    for tenant, label in [(TENANT_A, "Cabinet A"), (TENANT_B, "Cabinet B")]
                ],
            )
            conn.execute(
                tenant_memberships.insert(),
                [
                    {
                        "id": member,
                        "tenant_id": tenant,
                        "user_id": user,
                        "status": "active",
                        "created_at": NOW,
                    }
                    for member, tenant, user in [
                        (MEMBER_A, TENANT_A, USER_A),
                        (MEMBER_B, TENANT_B, USER_B),
                    ]
                ],
            )
            # Roll back fixture tables and rows when a check finishes.
            with conn.begin_nested():
                yield conn
            conn.rollback()
            # SQLite may create tables outside a transaction in legacy driver mode.
        if request.param == "sqlite":
            identity_metadata.drop_all(engine)
    finally:
        engine.dispose()


def add_session(conn, *, user=USER_A, tenant=TENANT_A, label=b"synthetic A", **changes):
    values = {
        "id": uuid4(),
        "tenant_id": tenant,
        "user_id": user,
        "token_digest": sha256(label).digest(),
        "authz_version": 1,
        "issued_at": NOW,
        "expires_at": LATER,
    }
    values.update(changes)
    conn.execute(sessions.insert().values(**values))
    return values["id"]


def test_each_session_round_trips_with_its_membership(storage):
    a = add_session(storage)
    b = add_session(storage, user=USER_B, tenant=TENANT_B, label=b"synthetic B")
    result = {row.id: row.user_id for row in storage.execute(select(sessions.c.id, sessions.c.user_id))}
    assert result == {a: USER_A, b: USER_B}
    assert {column.name for column in sessions.c if column.name.startswith("token")} == {
        "token_digest"
    }


def test_session_requires_an_existing_tenant_user_pair(storage):
    with pytest.raises(IntegrityError), storage.begin_nested():
        add_session(storage, user=USER_A, tenant=TENANT_B)


def test_one_membership_per_cabinet_user_pair(storage):
    with pytest.raises(IntegrityError), storage.begin_nested():
        storage.execute(
            tenant_memberships.insert().values(
                id=uuid4(), tenant_id=TENANT_A, user_id=USER_A, status="active", created_at=NOW
            )
        )


def test_digests_are_unique_between_sessions(storage):
    add_session(storage)
    with pytest.raises(IntegrityError), storage.begin_nested():
        add_session(storage, user=USER_B, tenant=TENANT_B)


@pytest.mark.parametrize(
    "changes", [{"token_digest": b"short"}, {"expires_at": NOW}, {"authz_version": 0}]
)
def test_invalid_session_metadata_is_rejected(storage, changes):
    with pytest.raises(IntegrityError), storage.begin_nested():
        add_session(storage, **changes)


def test_membership_revocation_preserves_the_reference(storage):
    add_session(storage)
    with pytest.raises(IntegrityError), storage.begin_nested():
        storage.execute(tenant_memberships.delete().where(tenant_memberships.c.id == MEMBER_A))
    storage.execute(
        tenant_memberships.update()
        .where(tenant_memberships.c.id == MEMBER_A)
        .values(status="revoked")
    )
    assert (
        storage.scalar(
            select(tenant_memberships.c.status).where(tenant_memberships.c.id == MEMBER_A)
        )
        == "revoked"
    )
    assert storage.scalar(select(sessions.c.user_id)) == USER_A
