"""Verify the standalone schema against synthetic records only."""

import os
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, HTTPException, Request, Response
from httpx import ASGITransport, AsyncClient
from sqlalchemy import (
    Column,
    Integer,
    MetaData,
    String,
    Table,
    Uuid,
    and_,
    create_engine,
    event,
    inspect,
    select,
)
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.models.identity_storage_prototype import (
    identity_metadata,
    sessions,
    tenant_memberships,
    tenant_role_assignments,
    tenants,
    users,
)
from app.services.identity_authorization_prototype import (
    current_session_roles,
    grant_tenant_role,
    lookup_stored_principal,
    revoke_tenant_role,
    set_account_suspended,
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
    result = {
        row.id: row.user_id for row in storage.execute(select(sessions.c.id, sessions.c.user_id))
    }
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


def grant_role(conn, *, member=MEMBER_A, role="teacher", **changes):
    values = {"id": uuid4(), "membership_id": member, "role": role, "granted_at": NOW}
    values.update(changes)
    conn.execute(tenant_role_assignments.insert().values(**values))
    return values["id"]


def resolve(conn, *, label=b"synthetic A", now=NOW):
    return lookup_stored_principal(conn, token_digest=sha256(label).digest(), now=now)


def test_lookup_uses_roles_in_its_own_cabinet(storage):
    add_session(storage)
    add_session(storage, user=USER_B, tenant=TENANT_B, label=b"synthetic B")
    grant_role(storage)
    grant_role(storage, member=MEMBER_B, role="tenant_admin")
    a = resolve(storage)
    b = resolve(storage, label=b"synthetic B")
    assert a and (a.user_id, a.tenant_id, a.membership_id, a.tenant_roles) == (
        USER_A,
        TENANT_A,
        MEMBER_A,
        {"teacher"},
    )
    assert b and (b.user_id, b.tenant_id, b.membership_id, b.tenant_roles) == (
        USER_B,
        TENANT_B,
        MEMBER_B,
        {"tenant_admin"},
    )
    assert resolve(storage, label=b"unknown") is None


def test_lookup_supports_multiple_current_roles(storage):
    add_session(storage)
    assert resolve(storage) is None
    grant_role(storage)
    grant_role(storage, role="tenant_admin")
    assert resolve(storage).tenant_roles == {"teacher", "tenant_admin"}


@pytest.mark.parametrize("role", ["content_editor", "platform_admin", "unrecognized"])
def test_platform_or_unknown_role_cannot_be_assigned_to_cabinet(storage, role):
    with pytest.raises(IntegrityError), storage.begin_nested():
        grant_role(storage, role=role)


def test_role_history_keeps_only_one_live_assignment(storage):
    grant_role(storage, revoked_at=NOW)
    grant_role(storage)
    with pytest.raises(IntegrityError), storage.begin_nested():
        grant_role(storage)


@pytest.mark.parametrize(
    ("table", "row_id", "changes"),
    [
        (users, USER_A, {"status": "suspended"}),
        (users, USER_A, {"authz_version": 2}),
        (tenants, TENANT_A, {"status": "suspended"}),
        (tenant_memberships, MEMBER_A, {"status": "revoked"}),
    ],
    ids=["account-block", "version-change", "cabinet-block", "membership-revoked"],
)
def test_current_status_changes_take_effect_on_next_read(storage, table, row_id, changes):
    add_session(storage)
    grant_role(storage)
    assert resolve(storage)
    storage.execute(table.update().where(table.c.id == row_id).values(**changes))
    assert resolve(storage) is None


def test_session_time_boundaries_and_revocation(storage):
    session_id = add_session(storage)
    grant_role(storage)
    assert resolve(storage, now=NOW - timedelta(seconds=1)) is None
    assert resolve(storage, now=NOW)
    assert resolve(storage, now=LATER) is None
    storage.execute(sessions.update().where(sessions.c.id == session_id).values(revoked_at=NOW))
    assert resolve(storage) is None


def test_future_role_is_not_current(storage):
    add_session(storage)
    grant_role(storage, granted_at=LATER)
    assert resolve(storage) is None


def test_revoking_and_regranting_does_not_restore_old_session(storage):
    add_session(storage)
    add_session(storage, user=USER_B, tenant=TENANT_B, label=b"synthetic B")
    grant_role(storage, member=MEMBER_B)
    teacher_grant = grant_role(storage)
    grant_role(storage, role="tenant_admin")
    assert resolve(storage).tenant_roles == {"teacher", "tenant_admin"}
    assert revoke_tenant_role(storage, assignment_id=teacher_grant, now=NOW)
    assert not revoke_tenant_role(storage, assignment_id=teacher_grant, now=NOW)
    assert resolve(storage) is None
    assert resolve(storage, label=b"synthetic B").tenant_roles == {"teacher"}
    add_session(storage, label=b"fresh", authz_version=2)
    assert resolve(storage, label=b"fresh").tenant_roles == {"tenant_admin"}
    grant_role(storage)
    assert resolve(storage) is None


def test_one_account_can_have_different_roles_in_two_cabinets(storage):
    other_membership = uuid4()
    storage.execute(
        tenant_memberships.insert().values(
            id=other_membership, tenant_id=TENANT_B, user_id=USER_A, status="active", created_at=NOW
        )
    )
    grant_role(storage)
    grant_role(storage, member=other_membership, role="tenant_admin")
    add_session(storage)
    add_session(storage, tenant=TENANT_B, label=b"A in cabinet B")
    assert resolve(storage).tenant_roles == {"teacher"}
    assert resolve(storage, label=b"A in cabinet B").tenant_roles == {"tenant_admin"}


def test_rollback_restores_role_and_account_version_together(storage):
    add_session(storage)
    role = grant_role(storage)
    with storage.begin_nested() as transaction:
        assert revoke_tenant_role(storage, assignment_id=role, now=NOW)
        assert resolve(storage) is None
        transaction.rollback()
    assert resolve(storage).tenant_roles == {"teacher"}
    assert storage.scalar(select(users.c.authz_version).where(users.c.id == USER_A)) == 1


STORED_ROUTE = "/_test/stored-identity/drafts"
FIXTURE_COOKIE = "test_stored_session"
PRIVATE_HEADERS = {"Cache-Control": "private, no-store"}


@pytest.fixture
def stored_route(storage):
    """Compose the prototype query with an ownership restriction in an ASGI-only app."""
    drafts = Table(
        "fixture_drafts",
        MetaData(),
        Column("id", Integer, primary_key=True),
        Column("tenant_id", Uuid, nullable=False),
        Column("owner_user_id", Uuid, nullable=False),
        Column("title", String, nullable=False),
    )
    drafts.create(storage)
    storage.execute(
        drafts.insert(),
        [
            {"id": 1, "tenant_id": TENANT_A, "owner_user_id": USER_A, "title": "Урок A"},
            {"id": 2, "tenant_id": TENANT_B, "owner_user_id": USER_B, "title": "Урок B"},
            {"id": 3, "tenant_id": TENANT_A, "owner_user_id": USER_B, "title": "Другой автор"},
            {"id": 4, "tenant_id": TENANT_B, "owner_user_id": USER_A, "title": "Другой кабинет"},
        ],
    )
    for member in [MEMBER_A, MEMBER_B]:
        grant_role(storage, member=member)
    add_session(storage)
    add_session(storage, user=USER_B, tenant=TENANT_B, label=b"synthetic B")
    app = FastAPI()

    @app.get(STORED_ROUTE)
    async def own_drafts(request: Request, response: Response):
        credential = request.cookies.get(FIXTURE_COOKIE)
        if not credential:
            raise HTTPException(401, headers=PRIVATE_HEADERS)
        actor = current_session_roles(
            token_digest=sha256(credential.encode()).digest(), now=NOW
        ).subquery()
        # A non-teacher cannot fetch draft rows. The left join still distinguishes
        # an authorized teacher with no drafts from a request with no access.
        statement = (
            select(actor.c.role, drafts.c.title)
            .select_from(
                actor.outerjoin(
                    drafts,
                    and_(
                        actor.c.role == "teacher",
                        drafts.c.tenant_id == actor.c.tenant_id,
                        drafts.c.owner_user_id == actor.c.user_id,
                    ),
                )
            )
            .order_by(drafts.c.id)
        )
        try:
            rows = storage.execute(statement).all()
        except SQLAlchemyError:
            raise HTTPException(503, headers=PRIVATE_HEADERS) from None
        if not rows:
            raise HTTPException(401, headers=PRIVATE_HEADERS)
        if not any(row.role == "teacher" for row in rows):
            raise HTTPException(403, headers=PRIVATE_HEADERS)
        response.headers.update(PRIVATE_HEADERS)
        return [row.title for row in rows if row.title is not None]

    return app, drafts


def stored_client(stored_route, label=None):
    return AsyncClient(
        transport=ASGITransport(app=stored_route[0]),
        base_url="https://test.invalid",
        cookies={FIXTURE_COOKIE: label} if label else None,
    )


@pytest.mark.asyncio
async def test_stored_route_two_cabinets_and_empty_results(stored_route, storage):
    async with (
        stored_client(stored_route, "synthetic A") as a,
        stored_client(stored_route, "synthetic B") as b,
    ):
        for client, expected in [(a, ["Урок A"]), (b, ["Урок B"]), (a, ["Урок A"])]:
            result = await client.get(STORED_ROUTE)
            assert result.status_code == 200 and result.json() == expected
            assert result.headers["cache-control"] == "private, no-store"
        drafts = stored_route[1]
        storage.execute(drafts.delete().where(drafts.c.id == 1))
        empty = await a.get(STORED_ROUTE)
        assert empty.status_code == 200 and empty.json() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["account", "cabinet", "role", "session"])
async def test_stored_route_observes_next_request_after_change(stored_route, storage, change):
    async with (
        stored_client(stored_route, "synthetic A") as a,
        stored_client(stored_route, "synthetic B") as b,
    ):
        assert (await a.get(STORED_ROUTE)).json() == ["Урок A"]
        if change == "role":
            role_id = storage.scalar(
                select(tenant_role_assignments.c.id).where(
                    tenant_role_assignments.c.membership_id == MEMBER_A
                )
            )
            assert revoke_tenant_role(storage, assignment_id=role_id, now=NOW)
            grant_role(storage)
        elif change == "account":
            storage.execute(users.update().where(users.c.id == USER_A).values(status="suspended"))
        elif change == "cabinet":
            storage.execute(
                tenants.update().where(tenants.c.id == TENANT_A).values(status="disabled")
            )
        else:
            storage.execute(
                sessions.update().where(sessions.c.user_id == USER_A).values(revoked_at=NOW)
            )
        blocked = await a.get(STORED_ROUTE)
        assert blocked.status_code == 401
        assert blocked.headers["cache-control"] == "private, no-store"
        assert (await b.get(STORED_ROUTE)).json() == ["Урок B"]


@pytest.mark.asyncio
async def test_stored_route_admin_is_not_implicit_teacher(stored_route, storage):
    grant_role(storage, role="tenant_admin")
    role = storage.scalar(
        select(tenant_role_assignments.c.id).where(
            tenant_role_assignments.c.membership_id == MEMBER_A,
            tenant_role_assignments.c.role == "teacher",
        )
    )
    assert revoke_tenant_role(storage, assignment_id=role, now=NOW)
    add_session(storage, label=b"admin only", authz_version=2)
    async with stored_client(stored_route, "admin only") as client:
        rejected = await client.get(STORED_ROUTE)
    assert rejected.status_code == 403
    assert rejected.headers["cache-control"] == "private, no-store"


@pytest.mark.asyncio
@pytest.mark.parametrize("label", [None, "not issued"])
async def test_stored_route_needs_active_stored_session(stored_route, label):
    async with stored_client(stored_route, label) as client:
        rejected = await client.get(STORED_ROUTE)
    assert rejected.status_code == 401
    assert rejected.headers["cache-control"] == "private, no-store"


@pytest.mark.asyncio
async def test_stored_route_does_not_send_data_if_database_query_fails(stored_route, storage):
    with storage.begin_nested() as failed_statement:
        stored_route[1].drop(storage)
        async with stored_client(stored_route, "synthetic A") as client:
            failed = await client.get(STORED_ROUTE)
        failed_statement.rollback()
    assert failed.status_code == 503
    assert failed.json() == {"detail": "Service Unavailable"}
    assert failed.headers["cache-control"] == "private, no-store"


def test_new_role_never_elevates_an_earlier_session(storage):
    grant_role(storage)
    add_session(storage)
    grant_role(storage, member=MEMBER_B)
    add_session(storage, user=USER_B, tenant=TENANT_B, label=b"synthetic B")
    assert resolve(storage).tenant_roles == {"teacher"}

    assignment_id = grant_tenant_role(storage, membership_id=MEMBER_A, role="tenant_admin", now=NOW)
    assert assignment_id is not None
    assert resolve(storage) is None
    assert resolve(storage, label=b"synthetic B").tenant_roles == {"teacher"}
    assert grant_tenant_role(storage, membership_id=MEMBER_A, role="tenant_admin", now=NOW) is None

    add_session(storage, label=b"fresh after grant", authz_version=2)
    assert resolve(storage, label=b"fresh after grant").tenant_roles == {"teacher", "tenant_admin"}


@pytest.mark.parametrize(
    ("table", "row_id", "state"),
    [
        (users, USER_A, "suspended"),
        (tenants, TENANT_A, "disabled"),
        (tenant_memberships, MEMBER_A, "revoked"),
    ],
    ids=["account", "cabinet", "membership"],
)
def test_role_grant_requires_the_active_cabinet_relationship(storage, table, row_id, state):
    storage.execute(table.update().where(table.c.id == row_id).values(status=state))
    assert grant_tenant_role(storage, membership_id=MEMBER_A, role="teacher", now=NOW) is None
    assert storage.scalar(select(tenant_role_assignments.c.id)) is None
    assert storage.scalar(select(users.c.authz_version).where(users.c.id == USER_A)) == 1


def test_grant_and_version_bump_roll_back_together(storage):
    grant_role(storage)
    add_session(storage)
    with storage.begin_nested() as transaction:
        assert grant_tenant_role(storage, membership_id=MEMBER_A, role="tenant_admin", now=NOW)
        assert resolve(storage) is None
        transaction.rollback()
    assert resolve(storage).tenant_roles == {"teacher"}


def test_explicit_regrant_keeps_the_revocation_record(storage):
    assignment = grant_tenant_role(storage, membership_id=MEMBER_A, role="teacher", now=NOW)
    add_session(storage, authz_version=2)
    assert resolve(storage)
    assert revoke_tenant_role(storage, assignment_id=assignment, now=NOW)
    regrant = grant_tenant_role(storage, membership_id=MEMBER_A, role="teacher", now=NOW)
    assert regrant is not None and regrant != assignment
    assert (
        storage.scalar(
            select(tenant_role_assignments.c.revoked_at).where(
                tenant_role_assignments.c.id == assignment
            )
        )
        is not None
    )
    assert resolve(storage) is None
    add_session(storage, label=b"after regrant", authz_version=4)
    assert resolve(storage, label=b"after regrant").tenant_roles == {"teacher"}


@pytest.mark.parametrize("state", ["invited", "disabled"])
def test_suspend_switch_cannot_enable_other_account_states(storage, state):
    storage.execute(users.update().where(users.c.id == USER_A).values(status=state))
    assert not set_account_suspended(storage, user_id=USER_A, suspended=False)
    assert not set_account_suspended(storage, user_id=USER_A, suspended=True)
    assert storage.scalar(select(users.c.status).where(users.c.id == USER_A)) == state


@pytest.mark.asyncio
async def test_stored_route_old_session_stays_closed_after_reactivation(stored_route, storage):
    async with (
        stored_client(stored_route, "synthetic A") as a,
        stored_client(stored_route, "synthetic B") as b,
        stored_client(stored_route, "fresh A") as fresh,
    ):
        assert (await a.get(STORED_ROUTE)).json() == ["Урок A"]
        assert set_account_suspended(storage, user_id=USER_A, suspended=True)
        assert not set_account_suspended(storage, user_id=USER_A, suspended=True)
        assert (await a.get(STORED_ROUTE)).status_code == 401
        assert set_account_suspended(storage, user_id=USER_A, suspended=False)
        assert not set_account_suspended(storage, user_id=USER_A, suspended=False)
        assert (await a.get(STORED_ROUTE)).status_code == 401
        assert (await b.get(STORED_ROUTE)).json() == ["Урок B"]
        add_session(storage, label=b"fresh A", authz_version=3)
        assert (await fresh.get(STORED_ROUTE)).json() == ["Урок A"]
