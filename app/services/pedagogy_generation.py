from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.entities import GenerationRun
from app.schemas.pedagogy import PedagogyGenerationRequest
from app.schemas.retrieval import RetrievalRequest
from app.services.board_assessment import prepare_board_assessment
from app.services.catalog import CurriculumCatalogService
from app.services.curriculum_resolver import (
    CurriculumResolver,
    same_topic_title,
    verified_lesson_focus,
)
from app.services.generation_context import GroundedContextBuilder
from app.services.lesson_delivery import requests_substitute_lesson
from app.services.oge17_readiness import prepare_oge17
from app.services.pedagogy_provider import HttpPedagogyProvider, TemplatePedagogyProvider
from app.services.pedagogy_quality import PedagogyQualityGate
from app.services.retrieval import RetrievalService
from app.services.web_knowledge import WebKnowledgeService
from app.services.openai_pedagogy import OpenAIResponsesPedagogyProvider

settings = get_settings()



def _requires_explicit_sources(request) -> bool:
    """
    Source requirement safety net.

    A request is source-strict when:
    1) strict_source=True was explicitly set by the router/API; or
    2) the natural-language request clearly requires authoritative sources.

    This deliberately does NOT make every informational request strict.
    """
    if bool(getattr(request, "strict_source", False)):
        return True

    text = str(getattr(request, "request_text", "") or "").lower().replace("ё", "е")

    source_context = any(
        marker in text
        for marker in (
            "фипи",
            "официальн",
            "источник",
            "документ",
            "материал",
            "библиотек",
            "кодификатор",
            "спецификац",
            "демоверс",
        )
    )

    strict_instruction = any(
        marker in text
        for marker in (
            "только официаль",
            "используй только",
            "использовать только",
            "только по фипи",
            "строго по фипи",
            "строго по источ",
            "только из библиотек",
            "не добавляй",
            "не придумывай",
            "без предположений",
        )
    )

    return source_context and strict_instruction


class PedagogyGenerationError(RuntimeError):
    pass


class PedagogyGenerationService:
    def __init__(self):
        self.resolver = CurriculumResolver()
        self.catalog = CurriculumCatalogService()
        self.retrieval = RetrievalService()
        self.context_builder = GroundedContextBuilder()
        self.quality_gate = PedagogyQualityGate()
        self.web = WebKnowledgeService()

    def _provider(self):
        p = settings.generation_provider.lower().strip()
        if p == "template": return TemplatePedagogyProvider()
        if p == "http": return HttpPedagogyProvider()
        if p == "openai_responses": return OpenAIResponsesPedagogyProvider()
        raise PedagogyGenerationError(f"Unsupported generation provider: {p}")

    async def generate(self, session: AsyncSession, request: PedagogyGenerationRequest) -> dict:
        topic = None; topic_card = None; retrieval = {"hits": [], "warnings": []}
        require_sources = _requires_explicit_sources(request)
        focus = None
        if request.artifact_type == "lesson" and not request.topic_id:
            focus = verified_lesson_focus(
                subject=request.subject, grade=request.grade, level=request.level,
                title=request.topic,
            )
        if request.artifact_type not in {"idea_enhancement", "informational"}:
            topic = await self.resolver.resolve_topic(
                session, topic_id=request.topic_id,
                topic_text=focus["curriculum_topic"] if focus else request.topic,
                subject=request.subject, grade=request.grade, level=request.level,
            )
            topic_card = await self.catalog.get_topic_card(session, topic.id)
            if not topic_card: raise PedagogyGenerationError("Resolved topic has no Topic Card")
            retrieval = await self.retrieval.retrieve(session, RetrievalRequest(
                query=request.topic or topic.title,
                mode=request.retrieval_mode,
                subject=topic_card["subject"]["code"], grade=topic_card["grade"],
                level=topic_card["curriculum"]["level"], topic_id=topic.id,
                source_key=request.source_key, strict_source=request.strict_source,
                top_k=request.retrieval_top_k, candidate_k=max(20, request.retrieval_top_k * 5),
            ))

            # Library-first fallback: retry retrieval with the full user request.
            if (
                request.knowledge_policy == "library_first"
                and request.request_text
                and not (retrieval.get("hits") or [])
            ):
                retrieval = await self.retrieval.retrieve(
                    session,
                    RetrievalRequest(
                        query=request.request_text,
                        subject=request.subject,
                        grade=request.grade,
                        level=request.level,
                        mode="hybrid",
                        top_k=8,
                        source_key=request.source_key,
                        strict_source=request.strict_source,
                    ),
                )

        # IDEA/informational library-first fallback.
        # Informational requests may be routed as idea_enhancement,
        # so they skip the topic-based retrieval block above.
        if (
            request.artifact_type == "idea_enhancement"
            and request.knowledge_policy == "library_first"
            and request.request_text
            and not (retrieval.get("hits") or [])
        ):
            retrieval = await self.retrieval.retrieve(
                session,
                RetrievalRequest(
                    query=request.request_text,
                    subject=request.subject,
                    grade=request.grade,
                    level=request.level,
                    mode="hybrid",
                    top_k=8,
                    source_key=request.source_key,
                    strict_source=request.strict_source,
                ),
            )

        web_query = request.request_text.strip() or (request.topic or (topic.title if topic else ""))
        web_retrieval = await self.web.controlled_fallback(
            session,
            query=web_query,
            policy=request.knowledge_policy,
            subject=(topic_card["subject"]["code"] if topic_card else request.subject),
            topic_id=(topic.id if topic else None),
            local_retrieval=retrieval,
            request_text=request.request_text,
            allow_web_fallback=request.allow_web_fallback,
            strict_source=request.strict_source,
            dry_run=request.dry_run,
            save_run=request.save_run,
        )

        context = self.context_builder.build(
            request, topic_card, retrieval, web_retrieval=web_retrieval
        )
        if request.artifact_type == "assessment" and request.assessment and request.assessment.board_only:
            context["board_limit_minutes"] = min(request.duration_minutes or 40, 40)
        if focus:
            context["lesson_focus"] = focus
        require_delivery = request.artifact_type == "lesson" and requests_substitute_lesson(request.request_text)
        if require_delivery:
            context["require_lesson_delivery"] = True
        prompt_hash = self.context_builder.prompt_hash(context)

        if request.dry_run:
            run_id = None
            if request.save_run:
                run = GenerationRun(
                    task_type=request.artifact_type, topic_id=topic.id if topic else None,
                    provider="none", model="none", prompt_hash=prompt_hash,
                    request_json=request.model_dump(mode="json"), context_json=context,
                    source_manifest=context["source_manifest"], output_json={}, quality_report={},
                    status="dry_run", dry_run=True,
                )
                session.add(run); await session.commit(); await session.refresh(run); run_id = run.id
            return {
                "status":"dry_run","artifact_type":request.artifact_type,"topic_card":topic_card,
                "retrieval":retrieval,"web_retrieval":web_retrieval,"generation_context":context,"teacher_artifact":None,
                "student_artifact":None,"quality":None,"run_id":run_id,
            }

        provider = self._provider()

        provider_context = context
        if request.artifact_type == "informational":
            # Transitional adapter:
            # keep the proven provider schema internally, while exposing a
            # dedicated informational artifact to the rest of the system.
            provider_context = dict(context)
            provider_context["artifact_type"] = "idea_enhancement"

        bundle = await provider.generate(provider_context)

        if request.artifact_type == "informational":
            raw_teacher = bundle.get("teacher") or {}

            answer = str(
                raw_teacher.get("recommended_result")
                or raw_teacher.get("original_idea")
                or request.request_text
                or ""
            ).strip()

            source_refs = raw_teacher.get("source_references") or []

            status_note = None
            if "проект" in answer.lower():
                status_note = (
                    "В ответе учтён проектный статус использованных документов."
                )

            bundle = {
                "teacher": {
                    "artifact_type": "informational",
                    "title": raw_teacher.get("title")
                    or "Информационно-аналитическая справка",
                    "answer": answer,
                    "key_points": [],
                    "status_note": status_note,
                    "practical_takeaways": [],
                    "source_references": source_refs,
                },
                "student": None,
            }
        if request.artifact_type == "assessment" and request.assessment and request.assessment.oge17:
            bundle, oge17_ready = prepare_oge17(bundle, context["source_manifest"], request.assessment)
        else:
            oge17_ready = None

        board_ready = None
        if "board_limit_minutes" in context:
            bundle, board_ready = prepare_board_assessment(
                bundle, context["source_manifest"], context["board_limit_minutes"]
            )
        quality = self.quality_gate.evaluate(
            request.artifact_type, bundle["teacher"], bundle.get("student"),
            topic_card, context["source_manifest"],
            require_sources=require_sources, oge17_ready=oge17_ready, require_delivery=require_delivery,
            board_ready=board_ready,
        )

        if require_delivery:
            correct_time = bundle["teacher"].get("duration_minutes") == request.duration_minutes
            quality["checks"].append({
                "code": "lesson_requested_duration", "passed": correct_time, "severity": "error",
                "message": f"Конспект должен занимать запрошенные {request.duration_minutes} минут.",
            })
            if not correct_time:
                quality["passed"] = False
                quality["score"] = min(quality["score"], round(
                    100 * sum(c["passed"] for c in quality["checks"]) / len(quality["checks"])
                ))

        if focus:
            correct_title = same_topic_title(bundle["teacher"]["title"], focus["title"])
            quality["checks"].append({
                "code": "lesson_title_focus", "passed": correct_title, "severity": "error",
                "message": (
                    "Тема урока сохранена." if correct_title else
                    f"Вместо запрошенной темы «{focus['title']}» получен другой заголовок."
                ),
            })
            quality["passed"] = quality["passed"] and correct_title

        run_id = None
        if request.save_run:
            run = GenerationRun(
                task_type=request.artifact_type, topic_id=topic.id if topic else None,
                provider=provider.name, model=provider.model, prompt_hash=prompt_hash,
                request_json=request.model_dump(mode="json"), context_json=context,
                source_manifest=context["source_manifest"], output_json=bundle,
                quality_report=quality, status="generated" if quality["passed"] else "quality_failed",
                dry_run=False,
            )
            session.add(run); await session.commit(); await session.refresh(run); run_id = run.id

        teacher_out = bundle["teacher"] if request.audience in {"teacher","both"} else None
        student_out = bundle.get("student") if request.audience in {"student","both"} else None
        return {
            "status":"generated" if quality["passed"] else "quality_failed",
            "artifact_type":request.artifact_type,"topic_card":topic_card,"retrieval":retrieval,
            "generation_context":context,"teacher_artifact":teacher_out,"student_artifact":student_out,
            "quality":quality,"run_id":run_id,
        }
