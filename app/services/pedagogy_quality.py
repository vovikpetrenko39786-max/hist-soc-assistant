import re

from app.schemas.generation import LessonArtifact
from app.services.lesson_delivery import delivery_checks
from app.services.quality_gate import LessonQualityGate


def source_checks(artifact: dict, manifest: list[dict]):
    allowed = {
        str(item.get("chunk_id")): item
        for item in manifest
        if item.get("chunk_id") and (item.get("source_id") or item.get("source_key") or item.get("url"))
    }
    refs = artifact.get("source_references", []) or []
    invalid = [
        ref for ref in refs
        if not isinstance(ref, dict) or not ref.get("chunk_id")
        or str(ref.get("chunk_id")) not in allowed
    ]
    mismatches = []
    for ref in refs:
        if not isinstance(ref, dict) or not ref.get("chunk_id"):
            continue
        src = allowed.get(str(ref.get("chunk_id")))
        if not src:
            continue
        for field in ("source_id", "title", "url"):
            if ref.get(field) is not None and src.get(field) is not None and ref[field] != src[field]:
                mismatches.append((str(ref["chunk_id"]), field))
        for field in ("page_pdf_start","page_pdf_end","page_print_start","page_print_end"):
            if src.get(field) is not None and ref.get(field) != src[field]:
                mismatches.append((str(ref["chunk_id"]), field))
    return [
        {"code":"source_subset","passed":not invalid,"severity":"error","message":"Все ссылки подтверждены retrieval manifest." if not invalid else f"Неподтверждённых ссылок: {len(invalid)}."},
        {"code":"page_grounding","passed":not mismatches,"severity":"error","message":"Страницы подтверждены retrieval manifest." if not mismatches else f"Расхождения страниц: {mismatches[:5]}"},
    ]


def _practice_check(lesson: LessonArtifact) -> dict:
    def normalized(text: str) -> str:
        return " ".join(re.findall(r"[^\W_]+", text.casefold().replace("ё", "е")))

    tasks = [task for step in lesson.timeline for task in step.practice_tasks]
    placeholders = (
        "дать задание", "дает задание", "дает задачу", "предлагает задание",
        "организует задание", "ответ проверяется по смыслу",
        "проверить по смыслу", "оценивается по полноте", "ответ зависит от",
    )
    complete = bool(tasks)
    for task in tasks:
        prompt, answer = normalized(task.prompt), normalized(task.expected_answer)
        if (
            not prompt or not answer or prompt == answer
            or answer in {"ответ", "указан правильный ответ", "ответы могут различаться"}
            or any(text.startswith(placeholders) for text in (prompt, answer))
        ):
            complete = False
    return {
        "code": "lesson_ready_practice", "passed": complete, "severity": "error",
        "message": (
            "Есть задание для ученика и конкретный ответ для учителя." if complete else
            "В конспекте нужно готовое задание и конкретный ответ, а не указание дать задание."
        ),
    }


class PedagogyQualityGate:
    def evaluate(self, artifact_type, teacher, student, topic_card, manifest, *, require_sources=False, oge17_ready=None, require_delivery=False, board_ready=None):
        if artifact_type == "lesson":
            payload = dict(teacher); payload.pop("artifact_type", None)
            lesson = LessonArtifact.model_validate(payload)
            report = LessonQualityGate().evaluate(lesson, topic_card or {}, manifest)
            practice = _practice_check(lesson)
            report["checks"].append(practice)
            if require_delivery:
                report["checks"].extend(delivery_checks(lesson))
            report["passed"] = report["passed"] and all(
                c["passed"] for c in report["checks"] if c["severity"] == "error"
            )
            score = round(100 * sum(c["passed"] for c in report["checks"]) / len(report["checks"]))
            report["score"] = min(report["score"], score) if not report["passed"] else report["score"]
            return report
        checks = source_checks(teacher, manifest)
        def add(code, passed, message): checks.append({"code":code,"passed":bool(passed),"severity":"error","message":message})
        verified_manifest = [
            item for item in manifest
            if item.get("chunk_id") and (item.get("source_id") or item.get("source_key") or item.get("url"))
        ]
        if require_sources:
            add(
                "required_sources",
                bool(verified_manifest),
                (
                    "Запрос требует подтверждённые источники."
                    if verified_manifest
                    else "Запрос требует подтверждённые источники, но source_manifest пуст."
                ),
            )

        if artifact_type == "assessment":
            if board_ready is not None:
                add("board_assessment_ready", board_ready,
                    "Для самостоятельной без раздатки нужны короткое задание на анализ, "
                    "два разных подтверждения из доступного учебного текста, ключ и время на сдачу.")
            if oge17_ready is not None:
                add("oge17_ready", oge17_ready, (
                    "ОГЭ №17: проверена структура условия и ключа 2/1/0."
                    if oge17_ready else
                    "ОГЭ №17: нужны конкретная ситуация из источника, запрос двух объяснений и два разных обоснованных примера для ключа."
                ))
            tasks = teacher.get("tasks", []); points = sum(int(x.get("points", 0)) for x in tasks)
            add("has_tasks", bool(tasks), "Есть задания.")
            add("points_match", points == teacher.get("max_points"), f"Сумма баллов {points}; максимум {teacher.get('max_points')}.")
            add("teacher_has_keys", all(x.get("answer") is not None for x in tasks), "Учительская версия содержит ответы.")
            if student: add("student_no_keys", all(x.get("answer") is None and x.get("criteria") is None for x in student.get("tasks", [])), "Версия ученика не содержит ключей.")
        elif artifact_type == "worksheet":
            tasks = [x for s in teacher.get("sections", []) for x in s.get("tasks", [])]
            add("has_tasks", bool(tasks), "Есть задания.")
            if student:
                st = [x for s in student.get("sections", []) for x in s.get("tasks", [])]
                add("student_no_keys", all(x.get("answer") is None for x in st), "Версия ученика не содержит ответов.")
        elif artifact_type == "homework":
            add("time_defined", int(teacher.get("estimated_minutes", 0)) > 0, "Время определено.")
            add("success_criteria", bool(teacher.get("success_criteria")), "Есть критерии успеха.")
            if student: add("student_no_teacher_note", student.get("teacher_note") is None, "В student version нет служебной заметки.")
        elif artifact_type == "informational":
            answer = str(teacher.get("answer") or "").strip()
            refs = teacher.get("source_references") or []

            add(
                "informational_answer",
                bool(answer),
                "Есть содержательный информационно-аналитический ответ.",
            )

            if verified_manifest:
                add(
                    "retrieved_sources",
                    True,
                    "Для ответа получены источники из source_manifest.",
                )
                add(
                    "source_references",
                    bool(refs),
                    "Ответ содержит ссылки на использованные источники.",
                )

                allowed_titles = {
                    str(x.get("title") or x.get("source_title") or "").strip()
                    for x in manifest
                    if x.get("title") or x.get("source_title")
                }
                used_titles = {
                    str(x.get("title") or x.get("source_title") or "").strip()
                    for x in refs
                    if x.get("title") or x.get("source_title")
                }

                if used_titles and allowed_titles:
                    add(
                        "grounded_references",
                        used_titles.issubset(allowed_titles),
                        "Ссылки informational-ответа принадлежат source_manifest.",
                    )

                project_sources = any(
                    "проект" in str(x.get("title") or "").lower()
                    or "project" in str(x.get("status") or "").lower()
                    for x in manifest
                )
                if project_sources:
                    add(
                        "project_status_disclosed",
                        "проект" in answer.lower(),
                        "Проектный статус документов явно отражён в ответе.",
                    )
            else:
                add(
                    "no_fake_sources",
                    not refs,
                    "При отсутствии retrieval ответ не создаёт фиктивные ссылки.",
                )

        elif artifact_type == "idea_enhancement":
            labels = {x.get("label") for x in teacher.get("options", [])}
            add("preserves_core", bool(teacher.get("preserve_core")), "Ядро идеи сохраняется.")
            add("three_options", {"minimal","optimal","bold"}.issubset(labels), "Есть три уровня реализации.")
            add("recommended_option", teacher.get("recommended_option") in labels, "Есть рекомендуемый вариант.")
        errors = [x for x in checks if not x["passed"] and x["severity"] == "error"]
        score = round(100 * sum(1 for x in checks if x["passed"]) / max(1, len(checks)))
        return {"passed":not errors,"score":score,"checks":checks,"warnings":[]}
