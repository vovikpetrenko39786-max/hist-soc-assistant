"""Opt-in real assistant + catalog + DOCX regression, using a disposable PG schema."""
import asyncio
import io
import json
import os
import uuid

import pytest
from docx import Document
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.deps import get_session
from app.db.base import Base
from app.main import app
from app.models.catalog import Topic
from app.models.entities import GenerationRun
from app.services import output_service, pedagogy_generation
from app.services.curriculum_resolver import CurriculumResolutionError, CurriculumResolver
from scripts import import_official_curricula

PG_URL = os.getenv("TOPIC_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not PG_URL, reason="requires disposable PostgreSQL with pgvector")


def test_assistant_never_exports_another_curriculum_topic(tmp_path, monkeypatch):
    requested = "социальные институты"
    exact = "Финансовые институты"

    async def verify(client):
        def payload(topic):
            return {
                "message": f"10 класс, обществознание, {topic}. "
                "Сделай полноценный урок на 45 минут в Word.",
                "allow_web_fallback": False,
            }

        preview = await client.post("/api/v1/assistant/preview", json=payload(requested))
        preview.raise_for_status()
        assert preview.json()["topic"] == requested
        assert preview.json()["subject"] == "SOCIAL_STUDIES"
        assert preview.json()["grade"] == 10
        assert preview.json()["duration_minutes"] == 45

        rejected = await client.post("/api/v1/assistant", json=payload(requested))
        rejected.raise_for_status()
        refused = rejected.json()
        assert refused["status"] == "planned", refused["results"][0]["warnings"]
        assert "Уточните" in refused["summary"]
        assert requested in refused["summary"]
        assert "10" in refused["summary"]
        item, = refused["results"]
        assert item["status"] == "needs_topic_clarification"
        assert not item["files"] and not item["run_id"]
        assert not list(tmp_path.iterdir())

        accepted = await client.post("/api/v1/assistant", json=payload(exact))
        accepted.raise_for_status()
        ready = accepted.json()
        assert ready["status"] == "completed", ready["results"][0]["warnings"]
        assert ready["plan"]["topic"].casefold() == exact.casefold()
        artifact, = ready["results"]
        assert artifact["status"] == "generated"
        file, = artifact["files"]
        assert file["file_format"] == "docx"
        exported = await client.get(file["download_path"])
        exported.raise_for_status()
        doc = Document(io.BytesIO(exported.content))
        assert exact in doc.paragraphs[0].text
        return artifact["run_id"]

    async def run():
        name = f"topic_test_{uuid.uuid4().hex}"
        admin = create_async_engine(PG_URL)
        async with admin.begin() as conn:
            await conn.execute(text(f'CREATE SCHEMA "{name}"'))
        engine = create_async_engine(
            PG_URL,
            connect_args={"server_settings": {"search_path": f"{name},public"}},
            json_serializer=lambda obj: json.dumps(obj, ensure_ascii=False, default=str),
        )
        sessions = async_sessionmaker(engine, expire_on_commit=False)

        async def test_session():
            async with sessions() as session:
                yield session

        monkeypatch.setitem(app.dependency_overrides, get_session, test_session)
        monkeypatch.setattr(import_official_curricula, "SessionLocal", sessions)
        monkeypatch.setattr(output_service.settings, "output_storage_dir", str(tmp_path))
        monkeypatch.setattr(pedagogy_generation.settings, "generation_provider", "template")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            await import_official_curricula.import_dataset(import_official_curricula.DEFAULT_DATASET)
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test.invalid"
            ) as client:
                run_id = await verify(client)
            async with sessions() as session:
                run, title = (await session.execute(
                    select(GenerationRun, Topic.title)
                    .outerjoin(Topic, GenerationRun.topic_id == Topic.id)
                )).one()
                assert run.id == uuid.UUID(run_id)
                assert title == run.output_json["teacher"]["title"] == exact
                resolver = CurriculumResolver()
                other_grade = await resolver.resolve_topic(
                    session, topic_text=requested, subject="SOCIAL_STUDIES",
                    grade=11, level="advanced",
                )
                assert other_grade.title.startswith("Социальные институты:")
                with pytest.raises(CurriculumResolutionError):
                    await resolver.resolve_topic(
                        session, topic_text=exact, subject="SOCIAL_STUDIES",
                        grade=10, level="basic",
                    )
        finally:
            await engine.dispose()
            async with admin.begin() as conn:
                await conn.execute(text(f'DROP SCHEMA "{name}" CASCADE'))
            await admin.dispose()

    asyncio.run(run())
