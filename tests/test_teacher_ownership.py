from uuid import UUID

import pytest
from sqlalchemy import Column, Integer, MetaData, Table, Uuid, create_engine, select

from app.core.teacher_ownership import TeacherMembership, teacher_owned_rows

TENANT_A, TENANT_B, USER_A, USER_B = (UUID(int=n) for n in range(1, 5))


@pytest.fixture
def drafts():
    engine = create_engine("sqlite://")
    metadata = MetaData()
    table = Table(
        "synthetic_drafts",
        metadata,
        Column("id", Integer, primary_key=True),
        Column("tenant_id", Uuid),
        Column("owner_user_id", Uuid),
    )
    try:
        with engine.begin() as conn:
            metadata.create_all(conn)
            conn.execute(
                table.insert(),
                [
                    {"id": 1, "tenant_id": TENANT_A, "owner_user_id": USER_A},
                    {"id": 2, "tenant_id": TENANT_B, "owner_user_id": USER_B},
                    {"id": 3, "tenant_id": TENANT_A, "owner_user_id": USER_B},
                    {"id": 4, "tenant_id": TENANT_B, "owner_user_id": USER_A},
                    {"id": 5, "tenant_id": TENANT_A, "owner_user_id": None},
                    {"id": 6, "tenant_id": None, "owner_user_id": USER_A},
                ],
            )
            yield conn, table
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("membership", "allowed"),
    [
        (TeacherMembership(TENANT_A, USER_A, "teacher", "active"), [1]),
        (TeacherMembership(TENANT_B, USER_B, "teacher", "active"), [2]),
        (TeacherMembership(TENANT_A, USER_A, "teacher", "suspended"), []),
        (TeacherMembership(TENANT_A, USER_A, "tenant_admin", "active"), []),
        (TeacherMembership(TENANT_A, USER_A, "platform_admin", "active"), []),
        (None, []),
    ],
)
def test_teacher_scope_only_selects_owned_drafts(drafts, membership, allowed):
    conn, table = drafts
    scope = teacher_owned_rows(table.c.tenant_id, table.c.owner_user_id, membership)
    result = conn.scalars(select(table.c.id).where(scope).order_by(table.c.id)).all()
    assert result == allowed
