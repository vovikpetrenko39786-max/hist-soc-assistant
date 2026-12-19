"""Opt-in real assistant + catalog + DOCX regression, using a disposable PG schema."""
import asyncio
import io
import json
import os
import uuid
from contextlib import asynccontextmanager

import pytest
from docx import Document
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.deps import get_session
from app.db.base import Base
from app.main import app
from app.models.catalog import Topic, TopicSource
from app.models.entities import GenerationRun, Source, SourceChunk
from app.services import output_service, pedagogy_generation
from app.services.curriculum_resolver import CurriculumResolutionError, CurriculumResolver
from app.services.pedagogy_provider import TemplatePedagogyProvider
from scripts import import_official_curricula

PG_URL = os.getenv("TOPIC_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not PG_URL, reason="requires disposable PostgreSQL with pgvector")


@asynccontextmanager
async def curriculum_test_db(tmp_path, monkeypatch):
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
        yield sessions
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f'DROP SCHEMA "{name}" CASCADE'))
        await admin.dispose()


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

        weak = await client.post("/api/v1/assistant", json=payload(exact))
        weak.raise_for_status()
        assert weak.json()["status"] == "failed"
        weak_item, = weak.json()["results"]
        assert weak_item["status"] == "quality_failed" and not weak_item["files"]
        assert any("конкретный ответ" in w for w in weak.json()["warnings"])
        assert not list(tmp_path.iterdir())
        render = await client.post("/api/v1/outputs/render", json={
            "generation_run_id": weak_item["run_id"], "audience": "teacher", "formats": ["docx"]
        })
        assert render.status_code == 400
        assert "has not passed quality" in render.json()["detail"]

        prompt = "Аня положила 1000 рублей на вклад. Что банк должен вернуть по окончании срока?"
        key = "1000 рублей и проценты по условиям вклада."
        generate = TemplatePedagogyProvider.generate

        async def sample_with_task(self, context):
            bundle = await generate(self, context)
            bundle["teacher"]["timeline"][3]["practice_tasks"] = [
                {"prompt": prompt, "expected_answer": key}
            ]
            return bundle

        monkeypatch.setattr(TemplatePedagogyProvider, "generate", sample_with_task)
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
        assert "Задание: " + prompt in [p.text for p in doc.paragraphs]
        assert "Ожидаемый ответ: " + key in [p.text for p in doc.paragraphs]
        return weak_item["run_id"], artifact["run_id"]

    async def run():
        async with curriculum_test_db(tmp_path, monkeypatch) as sessions:
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test.invalid"
            ) as client:
                weak_id, run_id = await verify(client)
            async with sessions() as session:
                assert await session.get(GenerationRun, uuid.UUID(weak_id)) is not None
                run, title = (await session.execute(
                    select(GenerationRun, Topic.title)
                    .outerjoin(Topic, GenerationRun.topic_id == Topic.id)
                    .where(GenerationRun.id == uuid.UUID(run_id))
                )).one()
                assert await session.scalar(
                    select(func.count()).select_from(GenerationRun)
                ) == 2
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

    asyncio.run(run())


@pytest.mark.parametrize("case", ["ordinary", "template", "grounded", "changed", "stale"])
def test_digital_state_reuses_seeded_source_and_separates_word_versions(tmp_path, monkeypatch, case):
    subject, topic = "SOCIAL_STUDIES", "Цифровое государство"
    key = "SYNTHETIC_OGE17_PUBLIC_FIXTURE"
    snippet = (
        "Цифровое государство. В учебной ситуации житель подаёт заявление "
        "через портал района и видит дату его регистрации не выходя из дома. "
        "Для тех, кто не пользуется интернетом, приём в учреждении сохраняется."
    )
    dated = "видит дату его регистрации"
    revised = "получает уведомление об ответе"
    if case in {"changed", "stale"}:
        snippet = snippet.replace(dated, revised)
    must_fail = case in {"template", "stale"}
    exam = "" if case == "ordinary" else " в формате ОГЭ №17"
    request = {
        "message": f"9 класс, обществознание, {topic}. "
        f"Сделай проверочную{exam}: 1 задание, максимум 2 балла. "
        "Две версии для учителя и ученика, в Word.",
        "allow_web_fallback": False,
    }

    class SyntheticProvider(TemplatePedagogyProvider):
        def _assessment(self, context):
            bundle = super()._assessment(context)
            hit, = [x for x in context["source_manifest"] if x["source_key"] == key]
            task, = bundle["teacher"]["tasks"]
            task.update(
                instruction="Объясните два преимущества портала для жителя.",
                student_data=hit["snippet"],
                oge17_explanations=[
                    {"source_phrase": "подаёт заявление через портал района",
                     "benefit": "не нужно ехать в учреждение"},
                    {"source_phrase": revised if case == "changed" else dated,
                     "benefit": ("можно узнать об ответе без звонка" if case == "changed"
                                 else "можно убедиться, что заявление зарегистрировано")},
                ],
            )
            return bundle

    if case in {"grounded", "changed", "stale"}:
        monkeypatch.setattr(pedagogy_generation, "TemplatePedagogyProvider", SyntheticProvider)

    def text_from_docx(content):
        doc = Document(io.BytesIO(content))
        return "\n".join(
            [p.text for p in doc.paragraphs]
            + [cell.text for table in doc.tables for row in table.rows for cell in row.cells]
        )

    async def verify():
        async with curriculum_test_db(tmp_path, monkeypatch) as sessions:
            async with sessions() as session:
                card = await CurriculumResolver().resolve_topic(
                    session, topic_text=topic, subject=subject, grade=9, level="basic"
                )
                source = Source(
                    source_key=key, title="Учебный пример: районный портал",
                    source_type="textbook", status="primary", origin="synthetic_test",
                    subject=subject, grade=9, level="basic", has_text_layer=True, page_count=1,
                )
                session.add(source)
                await session.flush()
                session.add_all([
                    TopicSource(topic_id=card.id, source_id=source.id, source_role="textbook"),
                    SourceChunk(
                        source_id=source.id, chunk_index=0, text=snippet,
                        page_pdf=1, page_pdf_end=1, page_print=7, page_print_end=7,
                    ),
                ])
                await session.commit()

            run_ids, file_ids = set(), set()
            for _ in range(2):
                # New HTTP client, no cookies, no previous response, no re-upload.
                # This is public catalog reuse; neither client is a teacher cabinet.
                async with AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://test.invalid"
                ) as client:
                    response = await client.post("/api/v1/assistant", json=request)
                    response.raise_for_status()
                    payload = response.json()
                    item, = payload["results"]
                    assert payload["plan"]["oge17"] is (case != "ordinary")
                    if must_fail:
                        assert item["status"] == "quality_failed"
                        assert item["files"] == []
                        render = await client.post("/api/v1/outputs/render", json={
                            "generation_run_id": item["run_id"], "audience": "teacher",
                            "formats": ["docx"],
                        })
                        assert render.status_code == 400
                        async with sessions() as session:
                            run = await session.get(GenerationRun, uuid.UUID(item["run_id"]))
                            hit, = [x for x in run.source_manifest if x["source_key"] == key]
                            assert (revised if case == "stale" else dated) in hit["snippet"]
                        continue
                    assert payload["status"] == "completed", item["warnings"]
                    assert item["status"] == "generated"
                    assert payload["plan"]["assessment_task_count"] == 1
                    assert payload["plan"]["assessment_max_points"] == 2
                    run_ids.add(item["run_id"])
                    assert len(item["files"]) == 2
                    assert {file["audience"] for file in item["files"]} == {"student", "teacher"}
                    docs = {}
                    for file in item["files"]:
                        file_ids.add(file["export_id"])
                        download = await client.get(file["download_path"])
                        download.raise_for_status()
                        docs[file["audience"]] = text_from_docx(download.content)

                async with sessions() as session:
                    run = await session.get(GenerationRun, uuid.UUID(item["run_id"]))
                    hit, = [x for x in run.source_manifest if x["source_key"] == key]
                    assert hit["page_print_start"] == 7
                    assert (revised if case == "changed" else dated) in hit["snippet"]
                    teacher, = run.output_json["teacher"]["tasks"]
                    student, = run.output_json["student"]["tasks"]
                    assert teacher["instruction"] == student["instruction"]
                    assert teacher["points"] == student["points"] == 2
                    assert student["answer"] is None and student["criteria"] is None
                    if case != "ordinary":
                        assert "oge17_explanations" not in student
                        assert snippet in docs["student"]
                        assert all(f"{points} {word}" in docs["teacher"] for points, word in
                                   ((2, "балла"), (1, "балл"), (0, "баллов")))
                        if case == "changed":
                            assert dated not in docs["teacher"] and revised in teacher["answer"]
                    assert teacher["answer"] in docs["teacher"]
                    assert teacher["criteria"] in docs["teacher"]
                    assert teacher["answer"] not in docs["student"]
                    assert teacher["criteria"] not in docs["student"]
                    assert all(topic in doc for doc in docs.values())
            assert len(run_ids) == (0 if must_fail else 2)
            assert len(file_ids) == (0 if must_fail else 4)

    asyncio.run(verify())


def test_basic_social_institutions_preserves_focus_and_defaults_to_docx(tmp_path, monkeypatch):
    focus = "Социальные институты"
    broad = "Общество как система. Человек в системе социальных взаимодействий"
    prompt = "Закрылась одна школа, детей перевели в соседнюю. Исчез ли институт образования?"
    key = "Нет. Закрылась организация, но роли учителя и ученика и правила обучения сохранились."
    message = (
        "10 класс, обществознание, базовый уровень, весь класс. "
        "Сделай конспект на 45 минут по теме „Социальные институты“."
    )
    generate = TemplatePedagogyProvider.generate
    use_correct_title = False

    async def synthetic_provider(self, context):
        assert context["topic_card"]["topic"]["title"] == broad
        assert context["lesson_focus"] == {"title": focus, "curriculum_topic": broad}
        bundle = await generate(self, context)
        if use_correct_title:
            bundle["teacher"]["title"] = focus
        bundle["teacher"]["timeline"][3]["practice_tasks"] = [
            {"prompt": prompt, "expected_answer": key}
        ]
        return bundle

    async def run():
        nonlocal use_correct_title
        monkeypatch.setattr(TemplatePedagogyProvider, "generate", synthetic_provider)
        async with curriculum_test_db(tmp_path, monkeypatch) as sessions, AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test.invalid"
        ) as client:
            payload = {"message": message, "allow_web_fallback": False}
            wrong = await client.post("/api/v1/assistant", json=payload)
            wrong.raise_for_status()
            item, = wrong.json()["results"]
            assert item["status"] == "quality_failed", item["warnings"]
            assert not item["files"] and not list(tmp_path.iterdir())
            assert any(focus in w for w in wrong.json()["warnings"])

            use_correct_title = True
            ready = await client.post("/api/v1/assistant", json=payload)
            ready.raise_for_status()
            data = ready.json()
            assert data["plan"]["topic"] == focus
            assert data["plan"]["formats"] == ["docx"]
            assert data["plan"]["duration_minutes"] == 45
            item, = data["results"]
            assert item["status"] == "generated", item["warnings"]
            file, = item["files"]
            output = await client.get(file["download_path"])
            output.raise_for_status()
            doc = Document(io.BytesIO(output.content))
            assert doc.paragraphs[0].text == focus
            assert "Задание: " + prompt in [p.text for p in doc.paragraphs]
            assert "Ожидаемый ответ: " + key in [p.text for p in doc.paragraphs]
            async with sessions() as session:
                run = await session.get(GenerationRun, uuid.UUID(item["run_id"]))
                card = await session.get(Topic, run.topic_id)
                assert card.title == broad
                assert run.output_json["teacher"]["title"] == focus

            text_only = await client.post("/api/v1/assistant", json={
                **payload, "message": message + " Только текстом.", "default_formats": ["pdf"]
            })
            text_only.raise_for_status()
            assert text_only.json()["plan"]["formats"] == []
            assert text_only.json()["status"] == "completed"
            assert all(not x["files"] for x in text_only.json()["results"])

    asyncio.run(run())


def test_substitute_lesson_requires_readable_script_and_timed_writing(tmp_path, monkeypatch):
    focus = "Социальные институты"
    transition = "Теперь вернёмся к нашей закрытой школе."
    note = "Школа — организация. Образование — социальный институт."
    question = "Что сохранилось, когда школу закрыли?"
    answer = "Сохранились роли учителей и учеников и правила обучения."
    generate = TemplatePedagogyProvider.generate
    condition = "outline"

    def stage(minutes, name, phase, speech, talk, *, bridge="", notebook=(), write=0, tasks=()):
        return {
            "minutes": minutes, "stage": name,
            "teacher_action": "Попросите сравнить ситуацию с выводом класса.",
            "student_action": "Обсуждают пример, называют конкретное действие и поясняют свою мысль.",
            "evidence_of_learning": "Ученик называет роли или правила, которые сохранились.",
            "practice_tasks": list(tasks),
            "delivery": {
                "phase": phase, "narration": speech, "transition": bridge,
                "speaking_minutes": talk, "notebook_lines": list(notebook),
                "writing_minutes": write, "interaction_minutes": minutes - talk - write,
            },
        }

    async def fixture(self, context):
        assert context["require_lesson_delivery"] is True
        bundle = await generate(self, context)
        task = {"prompt": question, "expected_answer": answer}
        teacher = bundle["teacher"]
        teacher.update(title=focus, notebook=[], timeline=[
            stage(3, "Начало", "activity", "Представьте, что нашу школу закрыли.", 1),
            stage(10, "Роли и правила", "explanation",
                  "Ученик приходит на урок не случайно: есть расписание, учитель и правила проверки. "
                  "Такие устойчивые правила и роли помогают обществу учить детей из года в год.",
                  1, notebook=("Роли и правила сохраняются дольше отдельных организаций.",), write=2),
            stage(10, "Институт и организация", "explanation",
                  "Школа — конкретная организация. У неё есть адрес и сотрудники. "
                  "А социальный институт — это устойчивый способ, которым общество решает общую задачу. "
                  "Другие школы продолжат учить детей.",
                  1, bridge=transition, notebook=(note,), write=2),
            stage(17, "Проверка на другом примере", "activity",
                  "Закрылся один рынок. Обсудите в парах, что при этом не исчезло.", 1,
                  tasks=({"prompt": "Почему закрытие рынка не отменяет торговлю?",
                          "expected_answer": "Другие площадки продолжают обмен, сохраняются роли и правила."},)),
            stage(5, "Итог", "conclusion", "Вернёмся к вопросу в начале урока.", 1, tasks=(task,)),
        ])
        if condition == "outline":
            for step in teacher["timeline"]:
                step.pop("delivery")
        elif condition == "writing":
            plan = teacher["timeline"][2]["delivery"]
            plan["notebook_lines"] = ["Слишком длинная запись для урока. " * 8]
        elif condition == "duration":
            teacher["duration_minutes"] = 46
            teacher["timeline"][0]["minutes"] = 4
            teacher["timeline"][0]["delivery"]["interaction_minutes"] += 1
        elif condition == "no_conclusion":
            teacher["timeline"][-1]["delivery"]["phase"] = "activity"
        return bundle

    async def run():
        nonlocal condition
        monkeypatch.setattr(TemplatePedagogyProvider, "generate", fixture)
        async with curriculum_test_db(tmp_path, monkeypatch), AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test.invalid"
        ) as client:
            payload = {"message": (
                f"10 класс, обществознание, базовый уровень. Сделай конспект на 45 минут "
                f"по теме «{focus}» для учителя на замену."
            ), "allow_web_fallback": False}
            for condition in ("outline", "writing", "duration", "no_conclusion"):
                response = await client.post("/api/v1/assistant", json=payload)
                response.raise_for_status()
                item, = response.json()["results"]
                assert item["status"] == "quality_failed", (condition, item["warnings"])
                assert not item["files"] and not list(tmp_path.iterdir())
            condition = "ready"
            response = await client.post("/api/v1/assistant", json=payload)
            response.raise_for_status()
            item, = response.json()["results"]
            assert item["status"] == "generated", item["warnings"]
            file, = item["files"]
            download = await client.get(file["download_path"])
            download.raise_for_status()
            doc = Document(io.BytesIO(download.content))
            lines = [p.text for p in doc.paragraphs]
            assert lines.index("Переход: " + transition) < lines.index(note)
            assert "Речь: 1 мин. | Запись: 2 мин. | Работа и обсуждение: 7 мин." in lines
            assert "Задание: " + question in lines and "Ожидаемый ответ: " + answer in lines

    asyncio.run(run())


def test_board_assessment_without_handouts_uses_textbook_evidence(tmp_path, monkeypatch):
    subject = "HISTORY"
    topic = "Авторитарные и тоталитарные режимы. Фашизм и нацизм"
    locator = "§6. Два вымышленных государства"
    key = "SYNTHETIC_BOARD_HISTORY"
    fact_a = "власти запретили все оппозиционные партии"
    fact_b = "чиновники утверждали школьные программы и содержание газет"
    instruction = (
        "Сравните, что контролировала власть в двух вымышленных государствах. "
        "Сделайте вывод в одном предложении и обоснуйте его двумя фактами из текста. "
        "Поясните, как каждый факт подтверждает вывод."
    )
    conclusion = "Во втором государстве контроль выходил за пределы политики."
    outcome = "template"
    original = TemplatePedagogyProvider.generate

    async def fixture(self, context):
        assert context["board_limit_minutes"] == 40
        assert any(hit["source_key"] == key for hit in context["source_manifest"]), context["source_manifest"]
        result = await original(self, context)
        if outcome == "template":
            return result
        teacher = result["teacher"]
        teacher["time_minutes"] = 40
        teacher["tasks"][0].update(instruction=instruction, student_data=None)
        teacher["board_plan"] = {
            "source_locator": locator,
            "conclusion": conclusion,
            "evidence": [
                {"source_phrase": fact_a, "reasoning": "В первом случае власти ограничили политическую конкуренцию."},
                {"source_phrase": fact_b, "reasoning": "Во втором контроль коснулся образования и информации."},
            ],
            "explain_minutes": 4, "read_minutes": 10, "write_minutes": 23, "collect_minutes": 3,
        }
        if outcome == "lookup":
            teacher["tasks"][0]["instruction"] = "Выпишите определения из учебника."
        elif outcome == "unsupported":
            teacher["board_plan"]["evidence"][1]["source_phrase"] = "совет утвердил все религиозные обряды"
        elif outcome == "overrun":
            teacher["board_plan"]["write_minutes"] = 25
            teacher["time_minutes"] = 42
        return result

    async def run():
        nonlocal outcome
        monkeypatch.setattr(TemplatePedagogyProvider, "generate", fixture)
        async with curriculum_test_db(tmp_path, monkeypatch) as sessions, AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test.invalid"
        ) as client:
            async with sessions() as session:
                card = await CurriculumResolver().resolve_topic(
                    session, topic_text=topic, subject=subject, grade=10, level="basic"
                )
                source = Source(source_key=key, title="Условный учебный текст",
                                source_type="textbook", status="primary", origin="synthetic_test",
                                subject=subject, grade=10, level="basic", has_text_layer=True, page_count=1)
                session.add(source)
                await session.flush()
                session.add_all([
                    TopicSource(topic_id=card.id, source_id=source.id, source_role="textbook"),
                    SourceChunk(source_id=source.id, chunk_index=0, section=locator,
                                text=f"{topic}. В государстве А {fact_a}. В государстве Б {fact_b}.", page_pdf=1),
                ])
                await session.commit()

            payload = {"message": (
                f"10 класс, история, базовый уровень. Тема: «{topic}». "
                "Самостоятельная работа на 40 минут по §6: учебник и тетрадь, без раздатки."
            ), "default_formats": ["docx"], "allow_web_fallback": False}
            for outcome in ("template", "lookup", "unsupported", "overrun", "ready"):
                response = await client.post("/api/v1/assistant", json=payload)
                response.raise_for_status()
                result = response.json()
                assert result["plan"]["board_only"] and not result["plan"]["formats"]
                item, = result["results"]
                assert not item["files"] and not list(tmp_path.iterdir())
                if outcome != "ready":
                    assert item["status"] == "quality_failed", (outcome, item)
                    assert item.get("teacher_key") is None
                else:
                    assert item["status"] == "generated", item
                    assert instruction in item["board_instruction"] and locator in item["board_instruction"]
                    assert conclusion not in item["board_instruction"]
                    assert "40 мин." in item["teacher_key"] and "До 3 баллов" in item["teacher_key"]
                    assert fact_a in item["teacher_key"] and fact_b in item["teacher_key"]
                    async with sessions() as session:
                        record = await session.get(GenerationRun, uuid.UUID(item["run_id"]))
                        assert "board_plan" not in record.output_json["student"]
                        assert record.output_json["student"]["tasks"][0]["answer"] is None
            pupil = await client.post("/api/v1/assistant", json={
                **payload, "message": payload["message"] + " Только для ученика."
            })
            pupil.raise_for_status()
            item, = pupil.json()["results"]
            assert item["status"] == "generated" and instruction in item["board_instruction"]
            assert item.get("teacher_key") is None

    asyncio.run(run())
