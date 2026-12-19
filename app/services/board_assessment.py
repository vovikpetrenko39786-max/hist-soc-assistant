"""A text-only worksheet-free assignment with a teacher-only checking key."""
from copy import deepcopy
import re

from app.schemas.pedagogy import BoardAssessmentPlan

CRITERIA = (
    "До 3 баллов: 1 за обоснованный вывод, по 1 за каждое из двух разных "
    "подтверждений с пояснением связи. Повтор и цитата без пояснения не засчитываются."
)


def _words(text):
    return re.findall(r"[^\W_]+", str(text or "").casefold().replace("ё", "е"))


def _normal(text):
    return " ".join(_words(text))


def prepare_board_assessment(bundle, manifest, limit):
    bundle = deepcopy(bundle)
    teacher, student = bundle["teacher"], bundle.get("student")
    tasks = teacher.get("tasks") or []
    if student:
        student.pop("board_plan", None)
    if len(tasks) != 1:
        return bundle, False
    task, = tasks
    try:
        plan = BoardAssessmentPlan.model_validate(teacher.get("board_plan"))
        first, second = plan.evidence
    except (ValueError, TypeError):
        return bundle, False

    instruction = _normal(task.get("instruction"))
    locator = _normal(plan.source_locator)
    snippets = [
        _normal(x.get("snippet")) for x in manifest
        if x.get("chunk_id") and _normal(x.get("section")) == locator
    ]
    phrases = [_normal(item.source_phrase) for item in (first, second)]
    time = plan.explain_minutes + plan.read_minutes + plan.write_minutes + plan.collect_minutes
    valid = (
        0 < time <= limit and time == teacher.get("time_minutes")
        and plan.explain_minutes <= 5 and plan.collect_minutes <= 5
        and teacher.get("max_points") == task.get("points") == 3 and not task.get("student_data")
        and len(task["instruction"]) <= 550 and 10 <= len(_words(instruction)) <= 55
        and instruction.startswith(("сравните ", "обоснуйте ", "объясните ", "сделайте вывод "))
        and "вывод" in instruction and re.search(r"\b(?:два|двумя|двух|две|2)\b", instruction)
        and 2 <= len(_words(plan.source_locator)) <= 20
        and 5 <= len(_words(plan.conclusion)) <= 45
        and all(4 <= len(_words(item.reasoning)) <= 35 for item in (first, second))
        and _normal(first.reasoning) != _normal(second.reasoning)
        and not (phrases[0] in phrases[1] or phrases[1] in phrases[0])
        and all(3 <= len(_words(p)) <= 20 and any(f" {p} " in f" {s} " for s in snippets) for p in phrases)
    )
    if valid:
        task["answer"] = "\n".join([
            "Вывод: " + plan.conclusion,
            *[f"{i}. {item.source_phrase} → {item.reasoning}" for i, item in enumerate(plan.evidence, 1)],
        ])
        task["criteria"] = CRITERIA
        teacher["grading_scale"] = {}
        teacher["instructions"] = f"Учебник: {plan.source_locator}. Ответ пишите в тетради."
        bundle["student"] = {
            k: teacher[k] for k in ("artifact_type", "title", "grade", "subject",
                                    "assessment_type", "time_minutes", "instructions", "max_points")
        }
        bundle["student"]["tasks"] = [{"number": 1, "instruction": task["instruction"],
                                       "points": 3, "answer": None, "criteria": None}]
    return bundle, bool(valid)


def board_result(artifact, audience):
    task, = artifact["tasks"]
    board = f"{artifact['instructions']}\n{task['instruction']}"
    if audience == "student":
        return board, None
    plan = BoardAssessmentPlan.model_validate(artifact["board_plan"])
    key = (
        f"{artifact['time_minutes']} мин.: объяснение {plan.explain_minutes}, "
        f"чтение {plan.read_minutes}, запись {plan.write_minutes}, сдача {plan.collect_minutes}.\n"
        f"{task['answer']}\n{task['criteria']}"
    )
    return board, key
