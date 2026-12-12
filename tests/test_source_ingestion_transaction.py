"""PostgreSQL regression tests for atomic source replacement.

The suite is disabled unless an exact, disposable localhost URL is supplied.
It must never be pointed at Railway or any shared database.
"""
from __future__ import annotations

import asyncio
from hashlib import sha256
import io
import os
from pathlib import Path
import subprocess
import tarfile
from types import SimpleNamespace
import uuid

import fitz
import httpx
import psycopg
from psycopg import sql
import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException, UploadFile
from sqlalchemy import select, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401 - register complete metadata
from app.api.routes import retrieval as retrieval_routes
from app.api.routes import sources as source_routes
from app.db.base import Base
from app.models.entities import (
    Source,
    SourceChunk,
    SourceIngestionRun,
    SourcePage,
    SourceSection,
)
from app.schemas.retrieval import RetrievalRequest
from app.services import embeddings, retrieval
from app.services.source_ingestion import (
    DuplicateSourceFileError,
    SourceIngestionError,
    SourceIngestionService,
)


EXPECTED_URL = (
    "postgresql+asyncpg://ci:ci_test@127.0.0.1:55432/"
    "hist_soc_ingestion_test"
)


def validated_test_database_url() -> str | None:
    raw = os.getenv("INGESTION_TEST_DATABASE_URL")
    if not raw:
        return None
    url = make_url(raw)
    expected = make_url(EXPECTED_URL)
    if url != expected:
        raise RuntimeError(
            "Refusing source-ingestion integration test outside the exact "
            "disposable localhost database"
        )
    return raw


pytestmark = pytest.mark.skipif(
    not os.getenv("INGESTION_TEST_DATABASE_URL"),
    reason="requires the dedicated disposable localhost PostgreSQL database",
)


@pytest_asyncio.fixture
async def database():
    url = validated_test_database_url()
    if url is None:
        pytest.skip("integration database is not configured")

    admin_engine = create_async_engine(url, pool_pre_ping=True)
    schema = f"ingestion_{uuid.uuid4().hex}"
    async with admin_engine.begin() as connection:
        # The URL guard above makes this safe for the disposable local database only.
        await connection.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))

    engine = create_async_engine(
        url,
        pool_pre_ping=True,
        connect_args={"server_settings": {"search_path": f'"{schema}",public'}},
    )
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()
        async with admin_engine.begin() as connection:
            await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
        await admin_engine.dispose()


def pdf_upload(name: str = "replacement.pdf") -> UploadFile:
    document = fitz.open()
    page = document.new_page()
    page.insert_textbox(
        (72, 72, 520, 760),
        "Учебный текст. " * 200,
        fontsize=10,
    )
    payload = document.tobytes()
    document.close()
    return UploadFile(filename=name, file=io.BytesIO(payload))


async def create_active_source(session, tmp_path: Path, suffix: str):
    old_path = tmp_path / f"old-{suffix}.pdf"
    old_path.write_bytes(b"old source bytes")
    source = Source(
        source_key=f"source-{suffix}",
        title="Existing source",
        source_type="textbook",
        status="current",
        file_path=str(old_path),
        file_hash=(suffix * 64)[:64],
        page_count=1,
        has_text_layer=True,
        text_char_count=8,
        availability_status="rag_ready",
        ingestion_status="rag_ready",
        metadata_json={"stable": True},
    )
    session.add(source)
    await session.flush()
    page = SourcePage(
        source_id=source.id,
        page_number_pdf=1,
        text="old page",
        text_hash="old-page",
        char_count=8,
        has_text=True,
        metadata_json={},
    )
    section = SourceSection(
        source_id=source.id,
        toc_level=1,
        title="Old section",
        start_page_pdf=1,
        end_page_pdf=1,
        order_index=0,
        metadata_json={},
    )
    session.add_all([page, section])
    await session.flush()
    chunk = SourceChunk(
        source_id=source.id,
        section_id=section.id,
        chunk_index=0,
        section="Old section",
        page_pdf=1,
        page_pdf_end=1,
        content_type="main_text",
        text="old chunk",
        text_hash="old-chunk",
        char_count=9,
        embedding_status="ready",
        metadata_json={},
    )
    session.add(chunk)
    await session.commit()
    return source, page.id, section.id, chunk.id


@pytest.mark.asyncio
async def test_plain_retry_keeps_index_and_file(database, tmp_path, monkeypatch):
    service = SourceIngestionService()
    storage = tmp_path / "sources"
    service.settings = SimpleNamespace(source_storage_dir=str(storage))
    provider = embeddings.HashEmbeddingProvider()
    monkeypatch.setattr(embeddings, "get_embedding_provider", lambda: provider)
    with fitz.open() as pdf:
        page = pdf.new_page()
        page.insert_textbox((45, 50, 550, 780), "Synthetic lesson on world history.\n" * 30)
        payload = pdf.tobytes()

    async with database() as session:
        source, *_ = await create_active_source(session, tmp_path, "b")
        source_id = source.id
        initial = await service.ingest_pdf(
            session, source_id, UploadFile(filename="book.pdf", file=io.BytesIO(payload)),
            replace=True,
        )
        await embeddings.EmbeddingService().embed_source(session, source_id)
    async with database() as session:
        source = await session.get(Source, source_id)
        path = Path(source.file_path)
        chunks = select(SourceChunk).where(SourceChunk.source_id == source_id)
        first = (await session.scalars(chunks)).one()
        revision = (source.ingested_at, first.id, list(first.embedding))

    async def isolated_session():
        async with database() as session:
            yield session

    app = FastAPI()
    app.include_router(source_routes.router, prefix="/api/v1")
    app.dependency_overrides[source_routes.get_session] = isolated_session
    app.dependency_overrides[source_routes.require_library_admin] = lambda: None
    monkeypatch.setattr(source_routes, "ingestion_service", service)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://ci.local"
    ) as client:
        retry = await client.post(
            f"/api/v1/sources/{source_id}/ingest",
            files={"file": ("renamed.pdf", payload, "application/pdf")},
        )
    assert retry.status_code == 409
    assert retry.json()["detail"]["existing_source_id"] == str(source_id)

    async with database() as session:
        current = await session.get(Source, source_id)
        chunk = (await session.scalars(chunks)).one()
        assert (current.ingested_at, chunk.id, list(chunk.embedding)) == revision
        assert current.ingestion_status == "rag_ready_dev"
        assert Path(current.file_path) == path and path.read_bytes() == payload
        assert list(path.parent.iterdir()) == [path]
        runs = select(SourceIngestionRun).where(SourceIngestionRun.source_id == source_id)
        assert str((await session.scalars(runs)).one().id) == initial["run_id"]


@pytest.mark.asyncio
async def test_replacement_does_not_depend_on_post_commit_read(database, tmp_path, monkeypatch):
    service = SourceIngestionService()
    service.settings = SimpleNamespace(source_storage_dir=str(tmp_path / "sources"))
    async with database() as session:
        source, *_ = await create_active_source(session, tmp_path, "c")
        source_id = source.id
        commit = session.commit
        committed = False

        async def record_commit():
            nonlocal committed
            await commit()
            committed = True

        refresh = session.refresh

        async def reject_late_refresh(*args, **kwargs):
            if committed:
                raise RuntimeError("unavailable after commit")
            return await refresh(*args, **kwargs)

        monkeypatch.setattr(session, "commit", record_commit)
        monkeypatch.setattr(session, "refresh", reject_late_refresh)
        result = await service.ingest_pdf(session, source_id, pdf_upload(), replace=True)
        assert committed

    async with database() as session:
        current = await session.get(Source, source_id)
        assert current.file_hash == result["file_hash"]
        runs = select(SourceIngestionRun).where(SourceIngestionRun.source_id == source_id)
        run = (await session.scalars(runs)).one()
        assert str(run.id) == result["run_id"]
        assert run.status == result["status"] != "failed"
        assert result["completed_at"] == run.completed_at.isoformat()


@pytest.mark.asyncio
async def test_failed_replacement_preserves_active_derivatives(database, tmp_path, monkeypatch):
    async with database() as session:
        source, page_id, section_id, chunk_id = await create_active_source(
            session, tmp_path, "a"
        )
        source_id = source.id
        original = {
            "file_path": source.file_path,
            "file_hash": source.file_hash,
            "availability_status": source.availability_status,
            "ingestion_status": source.ingestion_status,
            "page_count": source.page_count,
            "text_char_count": source.text_char_count,
            "metadata_json": source.metadata_json,
        }

    service = SourceIngestionService()
    service.settings = SimpleNamespace(source_storage_dir=str(tmp_path / "sources"))

    async with database() as session:
        execute = session.execute

        async def fail_after_first_delete(statement, *args, **kwargs):
            result = await execute(statement, *args, **kwargs)
            if statement.is_delete:
                raise RuntimeError("synthetic rebuild failure")
            return result

        monkeypatch.setattr(session, "execute", fail_after_first_delete)
        with pytest.raises(SourceIngestionError, match="synthetic rebuild failure"):
            await service.ingest_pdf(session, source_id, pdf_upload(), replace=True)

    async with database() as session:
        source = await session.get(Source, source_id)
        assert source is not None
        for field, expected in original.items():
            assert getattr(source, field) == expected
        assert set(await session.scalars(
            select(SourcePage.id).where(SourcePage.source_id == source_id)
        )) == {page_id}
        assert set(await session.scalars(
            select(SourceSection.id).where(SourceSection.source_id == source_id)
        )) == {section_id}
        assert set(await session.scalars(
            select(SourceChunk.id).where(SourceChunk.source_id == source_id)
        )) == {chunk_id}
        failed_run = await session.scalar(
            select(SourceIngestionRun)
            .where(SourceIngestionRun.source_id == source_id)
            .order_by(SourceIngestionRun.started_at.desc())
        )
        assert failed_run is not None
        assert failed_run.status == "failed"
        assert failed_run.file_hash != source.file_hash
        assert "synthetic rebuild failure" in (failed_run.error_message or "")


@pytest.mark.asyncio
async def test_failed_first_ingest_marks_source_failed(database, tmp_path, monkeypatch):
    async with database() as session:
        source = Source(
            source_key="first-ingest",
            title="New source",
            source_type="textbook",
            status="current",
            availability_status="metadata_only",
            ingestion_status="file_pending",
            metadata_json={},
        )
        session.add(source)
        await session.commit()
        source_id = source.id

    service = SourceIngestionService()
    service.settings = SimpleNamespace(source_storage_dir=str(tmp_path / "sources"))
    monkeypatch.setattr(
        service.analyzer,
        "inspect",
        lambda _path: (_ for _ in ()).throw(RuntimeError("synthetic inspection failure")),
    )
    async with database() as session:
        with pytest.raises(SourceIngestionError, match="synthetic inspection failure"):
            await service.ingest_pdf(session, source_id, pdf_upload())

    async with database() as session:
        source = await session.get(Source, source_id)
        assert source is not None
        assert source.file_path is None
        assert source.file_hash is None
        assert source.ingestion_status == "failed"
        failed_run = await session.scalar(
            select(SourceIngestionRun).where(SourceIngestionRun.source_id == source_id)
        )
        assert failed_run is not None
        assert failed_run.status == "failed"


@pytest.mark.asyncio
async def test_successful_replacement_switches_all_derivatives(database, tmp_path):
    async with database() as session:
        source, page_id, section_id, chunk_id = await create_active_source(
            session, tmp_path, "b"
        )
        source_id = source.id
        old_hash = source.file_hash

    service = SourceIngestionService()
    service.settings = SimpleNamespace(source_storage_dir=str(tmp_path / "sources"))
    async with database() as session:
        result = await service.ingest_pdf(session, source_id, pdf_upload(), replace=True)
        assert result["status"] == "chunked_embedding_pending"

    async with database() as session:
        source = await session.get(Source, source_id)
        assert source is not None
        assert source.file_hash != old_hash
        assert not await session.get(SourcePage, page_id)
        assert not await session.get(SourceSection, section_id)
        assert not await session.get(SourceChunk, chunk_id)
        assert len(list(await session.scalars(
            select(SourcePage.id).where(SourcePage.source_id == source_id)
        ))) == source.page_count
        assert list(await session.scalars(
            select(SourceChunk.id).where(SourceChunk.source_id == source_id)
        ))


def scan_without_text() -> UploadFile:
    with fitz.open() as document:
        page = document.new_page()
        pixmap = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 32, 32), False)
        pixmap.clear_with(255)
        page.insert_image(page.rect, pixmap=pixmap)
        return UploadFile(filename="scan.pdf", file=io.BytesIO(document.tobytes()))


@pytest.mark.asyncio
async def test_image_only_replacement_keeps_searchable_textbook(database, tmp_path):
    async with database() as session:
        source, page_id, section_id, chunk_id = await create_active_source(
            session, tmp_path, "c"
        )
        source_id = source.id
        old_hash, old_path = source.file_hash, source.file_path

    service = SourceIngestionService()
    service.settings = SimpleNamespace(source_storage_dir=str(tmp_path / "sources"))
    async with database() as session:
        with pytest.raises(SourceIngestionError, match="current textbook was kept"):
            await service.ingest_pdf(session, source_id, scan_without_text(), replace=True)

    async with database() as session:
        source = await session.get(Source, source_id)
        assert (source.file_hash, source.file_path) == (old_hash, old_path)
        assert (source.availability_status, source.ingestion_status) == ("rag_ready", "rag_ready")
        assert Path(old_path).read_bytes() == b"old source bytes"
        assert await session.get(SourcePage, page_id) is not None
        assert await session.get(SourceSection, section_id) is not None
        assert (await session.get(SourceChunk, chunk_id)).text == "old chunk"
        failed_run = await session.scalar(
            select(SourceIngestionRun).where(SourceIngestionRun.source_id == source_id)
        )
        assert (failed_run.status, failed_run.needs_ocr) == ("failed", True)


@pytest.mark.asyncio
async def test_first_image_only_upload_still_waits_for_ocr(database, tmp_path):
    async with database() as session:
        source = Source(
            source_key="first-scan",
            title="New source",
            source_type="textbook",
            status="current",
            availability_status="metadata_only",
            ingestion_status="file_pending",
            metadata_json={},
        )
        session.add(source)
        await session.commit()
        source_id = source.id

    service = SourceIngestionService()
    service.settings = SimpleNamespace(source_storage_dir=str(tmp_path / "sources"))
    async with database() as session:
        result = await service.ingest_pdf(session, source_id, scan_without_text())
        assert (result["status"], result["needs_ocr"]) == ("needs_ocr", True)

    async with database() as session:
        source = await session.get(Source, source_id)
        assert source.availability_status == "needs_ocr"
        assert await session.scalar(select(SourceChunk.id).where(
            SourceChunk.source_id == source_id
        )) is None

@pytest.mark.asyncio
async def test_restored_textbook_matches_file_and_search_results(database, tmp_path, monkeypatch):
    # Guard the source before opening any database or invoking a backup command.
    raw_url = validated_test_database_url()
    assert raw_url is not None
    database_url = make_url(raw_url)
    cli_url = URL.create(
        "postgresql", username=database_url.username, host=database_url.host,
        port=database_url.port, database=database_url.database,
    )
    provider = embeddings.HashEmbeddingProvider()
    monkeypatch.setattr(embeddings, "get_embedding_provider", lambda: provider)
    monkeypatch.setattr(retrieval, "get_embedding_provider", lambda: provider)

    storage = tmp_path / "sources"
    service = SourceIngestionService()
    service.settings = SimpleNamespace(source_storage_dir=str(storage))
    phrase = "The synthetic archive edition survives restoration."
    with fitz.open() as document:
        page = document.new_page()
        page.insert_textbox((45, 50, 550, 780), (phrase + "\n") * 45, fontsize=10)
        document.set_toc([[1, "Restore chapter", 1]])
        pdf = document.tobytes()

    async with database() as session:
        schema = await session.scalar(text("SELECT current_schema()"))
        source = Source(
            title="Synthetic restore textbook",
            source_key="restore-textbook",
            source_type="textbook",
            status="primary",
            is_current=True,
        )
        session.add(source)
        await session.commit()
        source_id = source.id
        await service.ingest_pdf(
            session, source_id, UploadFile(filename="edition.pdf", file=io.BytesIO(pdf))
        )
        await embeddings.EmbeddingService().embed_source(session, source_id)
        original_path = Path(source.file_path)
        assert original_path.read_bytes() == pdf
        request = RetrievalRequest(
            query=phrase, mode="hybrid", source_id=source_id, strict_source=True
        )
        search = retrieval.RetrievalService()
        before = (await search.retrieve(session, request))["hits"]
        assert before
        assert all(hit["page_pdf_start"] == 1 for hit in before)
        assert any(hit["lexical_rank"] and hit["vector_rank"] for hit in before)

    # Back up both editions at the boundary between upload and publication.
    new_phrase = "The replacement contains a chapter about medieval cities."
    with fitz.open() as document:
        page = document.new_page()
        page.insert_textbox((45, 50, 550, 780), (new_phrase + "\n") * 40, fontsize=10)
        candidate = document.tobytes()
    async with database() as session:
        pending = await service.ingest_pdf(
            session, source_id, UploadFile(filename="edition.pdf", file=io.BytesIO(candidate)),
            replace=True,
        )
        assert pending["status"] == "replacement_pending"

    dump = tmp_path / "library.dump"
    archive_path = tmp_path / "sources.tar.gz"
    cli_env = {**os.environ, "PGPASSWORD": "ci_test"}
    subprocess.run(
        [
            "pg_dump", "--dbname", cli_url.render_as_string(), "--schema", schema,
            "--format=custom", "--no-owner", "--no-privileges", "--file", str(dump),
        ],
        check=True, timeout=30, env=cli_env,
    )
    with tarfile.open(archive_path, "w:gz") as archive:
        archive.add(storage, arcname=storage.name)
    storage.rename(tmp_path / "offline-original")
    assert not original_path.exists()

    restore_name = f"ingestion_restore_{uuid.uuid4().hex}"
    restore_url = database_url.set(database=restore_name)
    with psycopg.connect(
        cli_url.render_as_string(), password="ci_test", autocommit=True
    ) as maintenance:
        maintenance.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(restore_name)))
        try:
            restored_cli_url = cli_url.set(database=restore_name)
            with psycopg.connect(restored_cli_url.render_as_string(), password="ci_test") as restored:
                restored.execute("CREATE EXTENSION vector")
            subprocess.run(
                [
                    "pg_restore", "--dbname", restored_cli_url.render_as_string(),
                    "--no-owner", "--no-privileges", "--exit-on-error", str(dump),
                ],
                check=True, timeout=30, env=cli_env,
            )
            with tarfile.open(archive_path, "r:gz") as archive:
                archive.extractall(tmp_path, filter="data")

            engine = create_async_engine(
                restore_url, connect_args={"server_settings": {"search_path": f'"{schema}",public'}}
            )
            try:
                restored_session = async_sessionmaker(engine)
                async with restored_session() as session:
                    restored_source = await session.get(Source, source_id)
                    assert restored_source.file_path == str(original_path)
                    assert sha256(original_path.read_bytes()).hexdigest() == restored_source.file_hash
                    assert original_path.read_bytes() == pdf
                    restored_page = await session.scalar(
                        select(SourcePage).where(SourcePage.source_id == source_id)
                    )
                    assert phrase in restored_page.text
                    after = (await search.retrieve(session, request))["hits"]
                    assert after == before
                    state = await service.status(session, source_id)
                    assert state["pending_run_id"] == pending["run_id"]
                    await embeddings.EmbeddingService().embed_source(
                        session, source_id, replacement_run_id=uuid.UUID(pending["run_id"]),
                    )

                async with restored_session() as session:
                    state = await service.status(session, source_id)
                    assert state["pending_run_id"] is None
                    assert state["file_hash"] == sha256(candidate).hexdigest()
                    assert Path(state["file_path"]).read_bytes() == candidate
                    assert original_path.read_bytes() == pdf
                    updated = request.model_copy(update={"query": new_phrase})
                    hits = (await search.retrieve(session, updated))["hits"]
                    assert hits and all(new_phrase in h["snippet"] for h in hits)
                    assert hits[0]["lexical_rank"] and hits[0]["vector_rank"]
            finally:
                await engine.dispose()
        finally:
            maintenance.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(restore_name)))

def wait_for_both_uploads(service, monkeypatch):
    save = service._save_upload
    both_staged = asyncio.Event()
    staged_count = 0

    async def stage_before_either_updates(upload, path):
        nonlocal staged_count
        result = await save(upload, path)
        staged_count += 1
        if staged_count == 2:
            both_staged.set()
        await asyncio.wait_for(both_staged.wait(), timeout=10)
        return result

    monkeypatch.setattr(service, "_save_upload", stage_before_either_updates)

@pytest.mark.asyncio
@pytest.mark.parametrize("replace", [False, True])
async def test_parallel_uploads_commit_consistent_source(database, tmp_path, monkeypatch, replace):
    async with database() as session:
        source = Source(
            title="Synthetic concurrent textbook",
            source_key="concurrent-textbook",
            source_type="textbook",
            status="primary",
        )
        session.add(source)
        await session.commit()
        source_id = source.id

    service = SourceIngestionService()
    service.settings = SimpleNamespace(source_storage_dir=str(tmp_path / "sources"))
    wait_for_both_uploads(service, monkeypatch)
    editions = {}
    for label in ("alpine", "coastal"):
        phrase = f"This synthetic textbook covers the {label} region."
        with fitz.open() as document:
            page = document.new_page()
            page.insert_textbox((45, 50, 550, 780), (phrase + "\n") * 45, fontsize=10)
            pdf = document.tobytes()
        editions[label] = (phrase, pdf)

    async def upload_edition(label):
        async with database() as session:
            upload = UploadFile(filename=f"{label}.pdf", file=io.BytesIO(editions[label][1]))
            try:
                return await service.ingest_pdf(session, source_id, upload, replace=replace)
            except SourceIngestionError as exc:
                return exc

    async with asyncio.timeout(20):
        results = await asyncio.gather(*(upload_edition(label) for label in editions))
    successes = [r for r in results if isinstance(r, dict)]
    errors = [r for r in results if isinstance(r, SourceIngestionError)]
    if replace:
        assert len(successes) == 2
        assert not errors
    else:
        assert len(successes) == len(errors) == 1
        assert "Source already has another file" in str(errors[0])

    async with database() as session:
        source = await session.get(Source, source_id)
        assert source.file_hash in {r["file_hash"] for r in successes}
        assert source.ingestion_status == "chunked_embedding_pending"
        matching = [(phrase, pdf) for phrase, pdf in editions.values()
                    if sha256(pdf).hexdigest() == source.file_hash]
        assert len(matching) == 1
        phrase, pdf = matching[0]
        assert Path(source.file_path).read_bytes() == pdf
        pages = list(await session.scalars(
            select(SourcePage).where(SourcePage.source_id == source_id)
        ))
        chunks = list(await session.scalars(
            select(SourceChunk).where(SourceChunk.source_id == source_id)
        ))
        assert len(pages) == 1 and phrase in pages[0].text
        assert chunks and all(phrase in chunk.text for chunk in chunks)
        assert all(
            other not in chunk.text for other, _ in editions.values()
            if other != phrase for chunk in chunks
        )
        assert not list(Path(source.file_path).parent.glob(".upload-*.tmp"))

@pytest.mark.asyncio
async def test_parallel_identical_uploads_do_not_create_two_active_copies(
    database, tmp_path, monkeypatch
):
    async with database() as session:
        sources = [
            Source(title=f"Synthetic card {index}", source_type="textbook", status="primary")
            for index in range(2)
        ]
        session.add_all(sources)
        await session.commit()
        source_ids = [source.id for source in sources]

    service = SourceIngestionService()
    service.settings = SimpleNamespace(source_storage_dir=str(tmp_path / "sources"))
    wait_for_both_uploads(service, monkeypatch)
    pdf = pdf_upload().file.read()

    async def upload_copy(source_id):
        async with database() as session:
            upload = UploadFile(filename="same.pdf", file=io.BytesIO(pdf))
            try:
                return await service.ingest_pdf(session, source_id, upload)
            except DuplicateSourceFileError as exc:
                return exc

    async with asyncio.timeout(20):
        results = await asyncio.gather(*(upload_copy(source_id) for source_id in source_ids))
    successes = [r for r in results if isinstance(r, dict)]
    duplicates = [r for r in results if isinstance(r, DuplicateSourceFileError)]
    assert len(successes) == len(duplicates) == 1
    async with database() as session:
        stored = list(await session.scalars(select(Source).where(Source.file_hash.is_not(None))))
        assert len(stored) == 1 and str(stored[0].id) == successes[0]["source_id"]
        assert Path(stored[0].file_path).read_bytes() == pdf
    assert not list((tmp_path / "sources").rglob(".upload-*.tmp"))

@pytest.mark.asyncio
@pytest.mark.parametrize("same_pdf", [False, True])
async def test_indexing_cannot_publish_after_pdf_replacement(database, tmp_path, monkeypatch, same_pdf):
    service = SourceIngestionService()
    service.settings = SimpleNamespace(source_storage_dir=str(tmp_path / "sources"))
    provider = embeddings.HashEmbeddingProvider()
    monkeypatch.setattr(embeddings, "get_embedding_provider", lambda: provider)
    monkeypatch.setattr(retrieval, "get_embedding_provider", lambda: provider)

    def edition(phrase):
        with fitz.open() as document:
            page = document.new_page()
            page.insert_textbox((45, 50, 550, 780), (phrase + "\n") * 45, fontsize=10)
            return document.tobytes()

    old_text = "The old synthetic edition explains coastal towns."
    new_text = old_text if same_pdf else "The new synthetic edition explains alpine towns."
    old_pdf = edition(old_text)
    new_pdf = old_pdf if same_pdf else edition(new_text)

    async with database() as session:
        source = Source(
            title="Synthetic revision textbook", source_key="index-revision",
            source_type="textbook", status="primary",
        )
        session.add(source)
        await session.commit()
        source_id = source.id
        await service.ingest_pdf(
            session, source_id, UploadFile(filename="edition.pdf", file=io.BytesIO(old_pdf))
        )
        await embeddings.EmbeddingService().embed_source(session, source_id)

    started = asyncio.Event()
    release = asyncio.Event()

    class PausedProvider(embeddings.HashEmbeddingProvider):
        async def embed_documents(self, texts):
            started.set()
            await asyncio.wait_for(release.wait(), timeout=12)
            return await super().embed_documents(texts)

    slow = PausedProvider(model="old-run")
    monkeypatch.setattr(embeddings, "get_embedding_provider", lambda: slow)

    async def index_old_revision():
        async with database() as session:
            return await retrieval_routes.embed_source(source_id, force=True, session=session)

    task = asyncio.create_task(index_old_revision())
    try:
        await asyncio.wait_for(started.wait(), timeout=8)
        async with asyncio.timeout(8):
            async with database() as session:
                await service.ingest_pdf(
                    session, source_id,
                    UploadFile(filename="edition.pdf", file=io.BytesIO(new_pdf)), replace=True
                )
        release.set()
        with pytest.raises(HTTPException) as error:
            await asyncio.wait_for(task, timeout=8)
        assert error.value.status_code == 409
        assert "Retry indexing" in error.value.detail
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async with database() as session:
        source = await session.get(Source, source_id)
        # A stale worker cannot overwrite the active index, even when the new
        # candidate has the same bytes and only its run ID distinguishes it.
        assert source.file_hash == sha256(old_pdf).hexdigest()
        assert source.ingestion_status == "rag_ready_dev"
        assert source.metadata_json["embedding_model"] == provider.model
        run = await session.scalar(select(SourceIngestionRun).where(
            SourceIngestionRun.source_id == source_id,
            SourceIngestionRun.status == "replacement_pending",
        ))
        assert run.file_hash == sha256(new_pdf).hexdigest()
        assert run.stored_file_path != source.file_path
        chunks = (await session.scalars(
            select(SourceChunk).where(SourceChunk.source_id == source_id)
        )).all()
        assert chunks and all(c.embedding is not None and c.embedding_status == "ready" for c in chunks)
        assert all(c.embedding_model == provider.model for c in chunks)

    monkeypatch.setattr(embeddings, "get_embedding_provider", lambda: provider)
    async with database() as session:
        result = await retrieval_routes.embed_source(
            source_id, force=False, session=session, replacement_run_id=run.id
        )
        assert result["chunks_ready"] == result["chunks_total"] > 0
        search = retrieval.RetrievalService()
        hit = (await search.retrieve(session, RetrievalRequest(
            query=new_text, mode="hybrid", source_id=source_id, strict_source=True
        )))["hits"][0]
        assert new_text in hit["snippet"] and hit["vector_rank"]
        if not same_pdf:
            assert old_text not in hit["snippet"]
