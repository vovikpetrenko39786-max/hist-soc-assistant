"""Exercise the library write routes in-process without storage or a database."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from app.api import deps
from app.api.routes import admin_library, retrieval, sources

KEY = "synthetic-only-library-access-key-1928374650"
SOURCE_ID = uuid4()
FILES = {"file": ("sample.pdf", b"test-only", "application/pdf")}
WRITES = [
    (f"/sources/{SOURCE_ID}/ingest?replace=true", {"files": FILES}),
    (f"/retrieval/sources/{SOURCE_ID}/embed?force=true", {}),
    ("/admin/library/books", {"files": FILES, "data": {"title": "Sample", "auto_embed": "false"}}),
]


@pytest.fixture
def library(monkeypatch):
    settings = SimpleNamespace(admin_api_key=KEY)
    monkeypatch.setattr(deps, "get_settings", lambda: settings)
    monkeypatch.setattr(admin_library, "settings", settings)
    session = SimpleNamespace(
        scalar=AsyncMock(return_value=None), add=Mock(), commit=AsyncMock(), refresh=AsyncMock()
    )
    app = FastAPI()
    app.dependency_overrides[deps.get_session] = lambda: session
    for api in (admin_library, sources, retrieval):
        app.include_router(api.router, prefix="/api/v1")
    ingest = AsyncMock(return_value={
        "source_id": str(SOURCE_ID), "source_key": "sample", "title": "Sample",
        "run_id": str(uuid4()), "status": "replacement_pending",
    })
    embed = AsyncMock(return_value={
        "source_id": str(SOURCE_ID), "provider": "hash", "model": "sample", "dim": 3,
        "chunks_total": 1, "chunks_embedded": 1, "chunks_ready": 1,
        "source_status": "rag_ready_dev", "production_quality": False,
    })
    monkeypatch.setattr(admin_library.ingestion, "ingest_pdf", ingest)
    monkeypatch.setattr(sources.ingestion_service, "ingest_pdf", ingest)
    monkeypatch.setattr(retrieval.embedding_service, "embed_source", embed)
    return app, settings, session, ingest, embed


@pytest.mark.asyncio
@pytest.mark.parametrize("configured,supplied,status", [
    (None, KEY, 503), ("", KEY, 503), ("  ", KEY, 503),
    (KEY, None, 401), (KEY, "", 401), (KEY, "incorrect", 401),
])
async def test_library_writes_require_admin(library, configured, supplied, status):
    app, settings, session, ingest, embed = library
    settings.admin_api_key = configured
    headers = {} if supplied is None else {"X-Admin-Key": supplied}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://ci.local/api/v1"
    ) as client:
        for path, kwargs in WRITES:
            response = await client.post(path, headers=headers, **kwargs)
            assert response.status_code == status, path
            assert KEY not in response.text
    session.scalar.assert_not_awaited()
    session.add.assert_not_called()
    session.commit.assert_not_awaited()
    ingest.assert_not_awaited()
    embed.assert_not_awaited()


@pytest.mark.asyncio
async def test_admin_can_write_library(library):
    app, _, session, ingest, embed = library
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://ci.local/api/v1",
        headers={"X-Admin-Key": KEY},
    ) as client:
        for path, kwargs in WRITES:
            response = await client.post(path, **kwargs)
            assert response.status_code == 200, path
    assert ingest.await_count == 2
    assert ingest.await_args_list[0].kwargs["replace"] is True
    embed.assert_awaited_once_with(
        session, SOURCE_ID, force=True, replacement_run_id=None, require_replacement_id=True,
    )
    session.commit.assert_awaited_once()
