"""AT-LIB-002. The active edition survives until every candidate vector is ready."""
import asyncio
from hashlib import sha256
import io
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import fitz
import httpx
import pytest
from fastapi import FastAPI, UploadFile
from sqlalchemy import select

from app.api import deps
from app.api.routes import retrieval as retrieval_routes, sources as source_routes
from app.models.entities import Source, SourceChunk, SourceIngestionRun, SourcePage, SourceSection
from app.schemas.retrieval import RetrievalRequest
from app.services import embeddings, retrieval
from app.services.source_ingestion import SourceIngestionService
from test_source_ingestion_transaction import database as database


def edition(phrase):
    with fitz.open() as pdf:
        for number in (1, 2):
            page = pdf.new_page()
            page.insert_textbox((45, 50, 550, 780), f"{phrase} Chapter {number}.\n" * 10)
        pdf.set_toc([[1, f"{phrase} {number}", number] for number in (1, 2)])
        return pdf.tobytes()


async def active_snapshot(database, source_id, phrase, pdf):
    """Read from a fresh session, including while the candidate is being embedded."""
    async with database() as session:
        source = await session.get(Source, source_id, with_for_update={"nowait": True})
        assert source.file_hash == sha256(pdf).hexdigest()
        assert Path(source.file_path).read_bytes() == pdf
        assert source.ingestion_status == source.availability_status == "rag_ready_dev"
        snapshot = [source.file_path, source.ingested_at, source.metadata_json]
        for model in (SourcePage, SourceSection, SourceChunk):
            rows = (await session.scalars(
                select(model).where(model.source_id == source_id).order_by(model.id)
            )).all()
            assert len(rows) == 2
            for row in rows:
                assert phrase in (row.title if model is SourceSection else row.text)
                snapshot.append(row.id)
                if model is SourceChunk:
                    assert row.embedding_status == "ready" and row.embedding is not None
                    snapshot.append(tuple(row.embedding))
        request = RetrievalRequest(
            query=phrase, mode="hybrid", source_id=source_id, strict_source=True
        )
        hits = (await retrieval.RetrievalService().retrieve(session, request))["hits"]
        assert len(hits) == 2
        assert all(phrase in h["snippet"] and h["vector_rank"] and h["lexical_rank"] for h in hits)
        return snapshot


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [
    "success", "outage", "nonfinite", "zero", "underflow", "wrong_size", "corrupt", "rollback",
])
async def test_indexed_replacement(database, tmp_path, monkeypatch, outcome):
    service = SourceIngestionService()
    service.settings = SimpleNamespace(source_storage_dir=str(tmp_path))
    provider = embeddings.HashEmbeddingProvider()
    monkeypatch.setattr(embeddings, "get_embedding_provider", lambda: provider)
    monkeypatch.setattr(retrieval, "get_embedding_provider", lambda: provider)
    monkeypatch.setattr(embeddings.settings, "embedding_batch_size", 1)
    old, new = "Ancient coastal settlements", "Medieval mountain castles"
    original, candidate = edition(old), edition(new)

    async with database() as session:
        source = Source(title="History", source_type="textbook", status="primary")
        session.add(source)
        await session.commit()
        source_id = source.id
        await service.ingest_pdf(
            session, source_id, UploadFile(filename="book.pdf", file=io.BytesIO(original))
        )
        await embeddings.EmbeddingService().embed_source(session, source_id)
    before = await active_snapshot(database, source_id, old, original)
    async with database() as session:
        result = await service.ingest_pdf(
            session, source_id, UploadFile(filename="book.pdf", file=io.BytesIO(candidate)),
            replace=True,
        )
        assert result["status"] == "replacement_pending"
        assert result["file_hash"] == sha256(candidate).hexdigest()
        assert result["active_file_hash"] == sha256(original).hexdigest()
        run_id = UUID(result["run_id"])
    async with database() as session:
        run = await session.get(SourceIngestionRun, run_id)
        assert run.status == "replacement_pending"
        assert run.file_hash == sha256(candidate).hexdigest()
        assert Path(run.stored_file_path).read_bytes() == candidate
        path = Path(run.stored_file_path)
    assert await active_snapshot(database, source_id, old, original) == before

    paused, resume = asyncio.Event(), asyncio.Event()
    embed = provider.embed_documents

    async def pause_second_batch(texts):
        assert new in texts[0]
        vectors = await embed(texts)
        if "Chapter 2" in texts[0]:
            paused.set()
            await asyncio.wait_for(resume.wait(), timeout=12)
            if outcome == "outage":
                raise embeddings.EmbeddingError("simulated provider outage")
            if outcome == "nonfinite":
                vectors[0][0] = float("nan")
            if outcome == "zero":
                vectors[0] = [0.0] * provider.dim
            if outcome == "underflow":
                vectors[0] = [1e-60] * provider.dim
            if outcome == "wrong_size":
                vectors[0].pop()
        return vectors

    async def index_candidate():
        async with database() as session:
            return await embeddings.EmbeddingService().embed_source(session, source_id)

    monkeypatch.setattr(provider, "embed_documents", pause_second_batch)
    task = asyncio.create_task(index_candidate())
    try:
        await asyncio.wait_for(paused.wait(), timeout=8)
        assert await active_snapshot(database, source_id, old, original) == before
        if outcome == "corrupt":
            path.write_bytes(b"synthetic file changed after vector preparation started")
        if outcome == "rollback":
            install = SourceIngestionService.install_pdf

            async def fail_at_switch(session, *args):
                await install(session, *args)
                await session.flush()
                raise RuntimeError("synthetic transaction failure")

            monkeypatch.setattr(SourceIngestionService, "install_pdf", fail_at_switch)
        resume.set()
        if outcome == "success":
            result = await asyncio.wait_for(task, timeout=8)
            assert result["chunks_ready"] == result["chunks_total"] == 2
            await active_snapshot(database, source_id, new, candidate)
        else:
            with pytest.raises(embeddings.EmbeddingError):
                await asyncio.wait_for(task, timeout=8)
            assert await active_snapshot(database, source_id, old, original) == before
            async with database() as session:
                failed = await session.get(SourceIngestionRun, run_id)
                assert failed.status == "failed" and failed.completed_at and failed.error_message
                assert "simulated provider outage" not in failed.error_message
    finally:
        resume.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_newer_candidate_wins_and_search_never_combines_editions(
    database, tmp_path, monkeypatch,
):
    service = SourceIngestionService()
    service.settings = SimpleNamespace(source_storage_dir=str(tmp_path))
    index = embeddings.EmbeddingService()
    provider = embeddings.HashEmbeddingProvider()
    monkeypatch.setattr(embeddings, "get_embedding_provider", lambda: provider)
    monkeypatch.setattr(retrieval, "get_embedding_provider", lambda: provider)
    old, second, third = "Old harbor", "Second edition", "New harbor"
    first_pdf, latest_pdf = edition(old), edition(third)
    async with database() as session:
        source = Source(title="History", source_type="textbook", status="primary")
        session.add(source)
        await session.commit()
        sid = source.id

    async def upload(pdf):
        async with database() as session:
            result = await service.ingest_pdf(
                session, sid, UploadFile(filename="book.pdf", file=io.BytesIO(pdf)), replace=True
            )
            return UUID(result["run_id"])

    async def publish(run_id=None):
        async with database() as session:
            await index.embed_source(session, sid, replacement_run_id=run_id)

    await upload(first_pdf)
    await publish()
    before = await active_snapshot(database, sid, old, first_pdf)
    b = await upload(edition(second))
    embed = provider.embed_documents
    latest = []

    # Upload C while the worker is preparing B without holding the source lock.
    async def supersede(texts):
        if not latest:
            latest.append(await asyncio.wait_for(upload(latest_pdf), timeout=5))
        return await embed(texts)

    monkeypatch.setattr(provider, "embed_documents", supersede)
    with pytest.raises(embeddings.EmbeddingRevisionChanged):
        await publish(b)
    with pytest.raises(embeddings.EmbeddingRevisionChanged):
        await publish(b)
    assert await active_snapshot(database, sid, old, first_pdf) == before
    async with database() as session:
        assert (await session.get(SourceIngestionRun, b)).status == "superseded"
        assert (await session.get(SourceIngestionRun, latest[0])).status == "replacement_pending"

    # Place the successful switch exactly between lexical and vector queries.
    query = provider.embed_query

    async def switch_during_search(text):
        await publish(latest[0])
        return await query(text)

    monkeypatch.setattr(provider, "embed_query", switch_during_search)
    async with database() as session:
        request = RetrievalRequest(query=old, mode="hybrid", source_id=sid, strict_source=True)
        with pytest.raises(retrieval.RetrievalError, match="changed during search"):
            await retrieval.RetrievalService().retrieve(session, request)
    monkeypatch.setattr(provider, "embed_query", query)
    await active_snapshot(database, sid, third, latest_pdf)
    async with database() as session:
        assert (await session.get(SourceIngestionRun, latest[0])).status == "rag_ready_dev"


@pytest.mark.asyncio
async def test_http_publish_only_the_requested_upload(database, tmp_path, monkeypatch):
    async def isolated_session():
        async with database() as session:
            yield session

    key = "test-only-book-administrator"
    monkeypatch.setattr(deps, "get_settings", lambda: SimpleNamespace(admin_api_key=key))
    monkeypatch.setattr(source_routes.ingestion_service, "settings",
                        SimpleNamespace(source_storage_dir=str(tmp_path)))
    provider = embeddings.HashEmbeddingProvider()
    monkeypatch.setattr(embeddings, "get_embedding_provider", lambda: provider)
    app = FastAPI()
    app.dependency_overrides[deps.get_session] = isolated_session
    app.include_router(source_routes.router)
    app.include_router(retrieval_routes.router)
    async with database() as session:
        source = Source(title="History", source_type="textbook", status="primary")
        session.add(source)
        await session.commit()
        sid = source.id
    upload = f"/sources/{sid}/ingest"
    status = f"/sources/{sid}/ingestion-status"
    embed = f"/retrieval/sources/{sid}/embed"
    original, candidate = edition("Ancient towns"), edition("Medieval cities")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://ci.local",
        headers={"X-Admin-Key": key},
    ) as client:
        assert (await client.get(status)).json()["latest_run"] is None
        initial = await client.post(upload, files={"file": ("book.pdf", original)})
        assert initial.json()["status"] == "chunked_embedding_pending"
        assert (await client.post(embed)).json()["source_status"] == "rag_ready_dev"
        result = await client.post(upload, params={"replace": True},
                                   files={"file": ("book.pdf", candidate)})
        assert result.json()["active_file_hash"] == sha256(original).hexdigest()
        run_id = result.json()["run_id"]
        # A subsequent invalid upload must neither publish nor hide the pending run.
        bad = await client.post(upload, params={"replace": True},
                                files={"file": ("broken.pdf", b"invalid")})
        assert bad.status_code == 400
        state = (await client.get(status)).json()
        assert state["latest_run"]["status"] == "failed"
        assert state["pending_run_id"] == run_id
        assert state["file_hash"] == sha256(original).hexdigest()
        assert (await client.post(embed)).status_code == 409
        wrong = {"replacement_run_id": initial.json()["run_id"]}
        assert (await client.post(embed, params=wrong)).status_code == 409
        correct = {"replacement_run_id": run_id}
        assert (await client.post(embed, params=correct)).status_code == 200
        assert (await client.post(embed, params=correct)).status_code == 409
        state = (await client.get(status)).json()
        assert state["file_hash"] == sha256(candidate).hexdigest()
        assert state["pending_run_id"] is None
        assert state["ingestion_status"] == "rag_ready_dev"


@pytest.mark.asyncio
async def test_test_provider_cannot_downgrade_index(database, tmp_path, monkeypatch):
    class SyntheticProductionProvider(embeddings.HashEmbeddingProvider):
        production_quality = True

    provider = SyntheticProductionProvider(model="fake-production")
    monkeypatch.setattr(embeddings, "get_embedding_provider", lambda: provider)
    service = SourceIngestionService()
    service.settings = SimpleNamespace(source_storage_dir=str(tmp_path))
    index = embeddings.EmbeddingService()
    async with database() as session:
        source = Source(title="History", source_type="textbook", status="primary")
        session.add(source)
        await session.commit()
        sid = source.id
        await service.ingest_pdf(
            session, sid, UploadFile(filename="a.pdf", file=io.BytesIO(edition("Ancient towns")))
        )
        await index.embed_source(session, sid)
        before = source.file_hash
        await service.ingest_pdf(
            session, sid, UploadFile(filename="b.pdf", file=io.BytesIO(edition("Medieval cities"))),
            replace=True,
        )
    provider = embeddings.HashEmbeddingProvider()
    # Refuse both the pending replacement and an explicit reindex of the retained edition.
    for force in (False, True):
        async with database() as session:
            with pytest.raises(embeddings.EmbeddingError, match="production vectors"):
                await index.embed_source(session, sid, force=force)
    async with database() as session:
        source = await session.get(Source, sid)
        assert source.file_hash == before and source.ingestion_status == "rag_ready"
        assert source.metadata_json["embedding_model"] == "fake-production"
