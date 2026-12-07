from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from sqlalchemy import Column, Integer, MetaData, String, Table, Uuid, create_engine, select

from app.core.teacher_ownership import TeacherMembership
from app.core.teacher_session_scope import VerifiedTeacherSession, teacher_rows_for_session

TENANT_A, TENANT_B, USER_A, USER_B = (UUID(int=n) for n in range(1, 5))
NOW = datetime(2030, 1, 1, tzinfo=UTC)
SESSION_A = VerifiedTeacherSession(USER_A, TENANT_A, NOW + timedelta(hours=1))
SESSION_B = VerifiedTeacherSession(USER_B, TENANT_B, NOW + timedelta(hours=1))


@pytest.fixture
def classroom():
    engine = create_engine("sqlite://")
    meta = MetaData()
    memberships = Table(
        "memberships",
        meta,
        Column("tenant_id", Uuid, primary_key=True),
        Column("user_id", Uuid, primary_key=True),
        Column("role", String, nullable=False),
        Column("status", String, nullable=False),
    )
    drafts = Table(
        "drafts",
        meta,
        Column("id", Integer, primary_key=True),
        Column("tenant_id", Uuid, nullable=False),
        Column("owner_user_id", Uuid, nullable=False),
    )
    try:
        with engine.begin() as conn:
            meta.create_all(conn)
            conn.execute(
                memberships.insert(),
                [
                    {"tenant_id": tenant, "user_id": user, "role": "teacher", "status": "active"}
                    for tenant, user in [(TENANT_A, USER_A), (TENANT_B, USER_B)]
                ],
            )
            conn.execute(
                drafts.insert(),
                [
                    {"id": 1, "tenant_id": TENANT_A, "owner_user_id": USER_A},
                    {"id": 2, "tenant_id": TENANT_B, "owner_user_id": USER_B},
                ],
            )

            async def current_membership(tenant_id, user_id):
                row = conn.execute(
                    select(memberships).where(
                        memberships.c.tenant_id == tenant_id, memberships.c.user_id == user_id
                    )
                ).mappings().one_or_none()
                return TeacherMembership(**row) if row is not None else None

            async def list_drafts(session, *, lookup=current_membership):
                predicate = await teacher_rows_for_session(
                    drafts.c.tenant_id, drafts.c.owner_user_id, session, lookup, now=NOW
                )
                return list(conn.scalars(select(drafts.c.id).where(predicate)))

            yield conn, memberships, list_drafts
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_two_verified_teacher_sessions_see_only_their_own_drafts(classroom):
    _, _, list_drafts = classroom
    assert await list_drafts(SESSION_A) == [1]
    assert await list_drafts(SESSION_B) == [2]
    assert await list_drafts(SESSION_A) == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["suspended", "role_changed", "removed"])
async def test_current_membership_applies_without_new_session(classroom, change):
    conn, memberships, list_drafts = classroom
    assert await list_drafts(SESSION_A) == [1]
    is_a = memberships.c.user_id == USER_A
    if change == "removed":
        conn.execute(memberships.delete().where(is_a))
    else:
        changes = {"role": "content_editor"} if change == "role_changed" else {"status": change}
        conn.execute(memberships.update().where(is_a).values(**changes))
    assert await list_drafts(SESSION_A) == []
    assert await list_drafts(SESSION_B) == [2]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "session",
    [
        None,
        VerifiedTeacherSession(USER_A, TENANT_A, NOW),
        VerifiedTeacherSession(USER_A, TENANT_A, NOW - timedelta(seconds=1)),
        VerifiedTeacherSession(USER_A, TENANT_A, NOW.replace(tzinfo=None)),
    ],
)
async def test_missing_or_unusable_session_never_reads_membership(classroom, session):
    _, _, list_drafts = classroom

    async def lookup_not_expected(*_):
        pytest.fail("unusable session must not load a membership")

    assert await list_drafts(session, lookup=lookup_not_expected) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "record",
    [
        TeacherMembership(TENANT_B, USER_A, "teacher", "active"),
        TeacherMembership(TENANT_A, USER_B, "teacher", "active"),
    ],
)
async def test_lookup_record_must_match_both_session_fields(classroom, record):
    _, _, list_drafts = classroom

    async def inconsistent_lookup(*_):
        return record

    assert await list_drafts(SESSION_A, lookup=inconsistent_lookup) == []


@pytest.mark.asyncio
async def test_lookup_failure_propagates_without_running_an_unscoped_query(classroom):
    _, _, list_drafts = classroom

    async def failed_lookup(*_):
        raise RuntimeError("synthetic membership storage failure")

    with pytest.raises(RuntimeError, match="synthetic membership storage failure"):
        await list_drafts(SESSION_A, lookup=failed_lookup)
