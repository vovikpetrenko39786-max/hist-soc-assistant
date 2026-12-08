"""Exercise teacher authorization over HTTP without exposing an application route."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

import pytest
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from httpx import ASGITransport, AsyncClient
from sqlalchemy import Column, Integer, MetaData, String, Table, Uuid, create_engine, select

from app.core.teacher_ownership import TeacherMembership
from app.core.teacher_session_scope import VerifiedTeacherSession, teacher_rows_for_session

TENANT_A, TENANT_B, USER_A, USER_B = (UUID(int=n) for n in range(1, 5))
NOW = datetime(2030, 1, 1, tzinfo=UTC)
ROUTE = "/_test/teacher/drafts"
COOKIE = "fixture_session"


@dataclass
class SessionFixture:
    app: FastAPI
    sessions: dict[str, VerifiedTeacherSession]
    set_membership: Callable[[str], None]
    fail_lookup: bool = False


@pytest.fixture
def endpoint():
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
        Column("title", String, nullable=False),
    )
    meta.create_all(engine)
    expires = NOW + timedelta(hours=1)
    sessions = {
        "fixture-a": VerifiedTeacherSession(USER_A, TENANT_A, expires),
        "fixture-b": VerifiedTeacherSession(USER_B, TENANT_B, expires),
        "fixture-expired": VerifiedTeacherSession(USER_A, TENANT_A, NOW),
    }
    app = FastAPI()

    def set_membership(status):
        with engine.begin() as conn:
            conn.execute(
                memberships.update().where(memberships.c.user_id == USER_A).values(status=status)
            )

    fixture = SessionFixture(app, sessions, set_membership)
    with engine.begin() as conn:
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
                {"id": 1, "tenant_id": TENANT_A, "owner_user_id": USER_A, "title": "Урок A"},
                {"id": 2, "tenant_id": TENANT_B, "owner_user_id": USER_B, "title": "Урок B"},
                {"id": 3, "tenant_id": TENANT_A, "owner_user_id": USER_B, "title": "Другой автор"},
                {
                    "id": 4,
                    "tenant_id": TENANT_B,
                    "owner_user_id": USER_A,
                    "title": "Другой кабинет",
                },
            ],
        )

    async def verified_session(request: Request) -> VerifiedTeacherSession:
        session = fixture.sessions.get(request.cookies.get(COOKIE, ""))
        if session is None or session.expires_at <= NOW:
            raise HTTPException(status_code=401, headers={"Cache-Control": "private, no-store"})
        return session

    @app.get(ROUTE)
    async def list_drafts(
        response: Response, session: Annotated[VerifiedTeacherSession, Depends(verified_session)]
    ):
        response.headers["Cache-Control"] = "private, no-store"
        with engine.begin() as conn:

            async def current_membership(tenant_id, user_id):
                if fixture.fail_lookup:
                    raise RuntimeError("synthetic storage unavailable")
                row = (
                    conn.execute(
                        select(memberships).where(
                            memberships.c.tenant_id == tenant_id, memberships.c.user_id == user_id
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                return TeacherMembership(**row) if row is not None else None

            predicate = await teacher_rows_for_session(
                drafts.c.tenant_id, drafts.c.owner_user_id, session, current_membership, now=NOW
            )
            return list(conn.scalars(select(drafts.c.title).where(predicate)))

    try:
        yield fixture
    finally:
        engine.dispose()


def client(endpoint, session_key=None):
    return AsyncClient(
        transport=ASGITransport(app=endpoint.app, raise_app_exceptions=False),
        base_url="https://test.invalid",
        cookies={COOKIE: session_key} if session_key else None,
    )


@pytest.mark.asyncio
async def test_two_browser_sessions_remain_isolated(endpoint):
    async with client(endpoint, "fixture-a") as a, client(endpoint, "fixture-b") as b:
        for browser, title in [(a, "Урок A"), (b, "Урок B"), (a, "Урок A")]:
            result = await browser.get(ROUTE)
            assert result.status_code == 200
            assert result.json() == [title]
            assert result.headers["cache-control"] == "private, no-store"


@pytest.mark.asyncio
async def test_suspension_applies_to_the_next_http_request(endpoint):
    async with client(endpoint, "fixture-a") as a, client(endpoint, "fixture-b") as b:
        assert (await a.get(ROUTE)).json() == ["Урок A"]
        endpoint.set_membership("suspended")
        blocked = await a.get(ROUTE)
        assert blocked.status_code == 200
        assert blocked.json() == []
        assert (await b.get(ROUTE)).json() == ["Урок B"]


@pytest.mark.asyncio
@pytest.mark.parametrize("session_key", [None, "fixture-expired"])
async def test_unavailable_session_gets_no_data(endpoint, session_key):
    async with client(endpoint, session_key) as browser:
        result = await browser.get(ROUTE)
        assert result.status_code == 401
        assert result.headers["cache-control"] == "private, no-store"


@pytest.mark.asyncio
async def test_membership_storage_error_aborts_http_read(endpoint):
    endpoint.fail_lookup = True
    async with client(endpoint, "fixture-a") as browser:
        result = await browser.get(ROUTE)
        assert result.status_code == 500
        assert result.text == "Internal Server Error"
