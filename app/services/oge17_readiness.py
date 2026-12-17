"""Structural and literal-source gate; not factual validation or learner grading."""
import re
from copy import deepcopy

from app.schemas.pedagogy import Oge17Explanation

CRITERIA = (
    "2 балла: два разных верных объяснения. "
    "1 балл: одно верное объяснение (повтор не считается вторым). "
    "0 баллов: нет верных объяснений. Одно «это удобно» без пояснения не засчитывается."
)


def _norm(text):
    return " ".join(re.findall(r"[^\W_]+", str(text or "").casefold().replace("ё", "е")))


def _in_text(phrase, text):
    return f" {phrase} " in f" {text} "


def prepare_oge17(bundle, manifest, spec):
    bundle = deepcopy(bundle)
    teacher, student = bundle["teacher"], bundle.get("student")
    tasks = teacher.get("tasks", [])
    snippets = [_norm(hit.get("snippet")) for hit in manifest if hit.get("chunk_id")]
    ready = (len(tasks) == spec.task_count and spec.max_points == 2 * spec.task_count
             and teacher.get("max_points") == spec.max_points)
    for task in tasks:
        instruction = _norm(task.get("instruction"))
        situation = _norm(task.get("student_data"))
        try:
            a, b = [Oge17Explanation.model_validate(x) for x in task.get("oge17_explanations", [])]
        except (TypeError, ValueError):
            ready = False
            continue
        phrases = [_norm(x.source_phrase) for x in (a, b)]
        benefits = [_norm(x.benefit) for x in (a, b)]
        ready = ready and (
            task.get("points") == 2
            and instruction.startswith(("объясните ", "поясните ", "обоснуйте "))
            and any(_in_text(x, instruction) for x in ("два", "две", "двух", "2"))
            and all(len(x.split()) >= 3 for x in phrases + benefits)
            and not any(_in_text(x, y) for x, y in (phrases, phrases[::-1], benefits, benefits[::-1]))
            and all(x not in {"это очень удобно", "это более удобно", "это просто удобно"} for x in benefits)
            and all(not _in_text(p, b) and not _in_text(b, p) for p, b in zip(phrases, benefits))
            and all(_in_text(x, situation) and any(_in_text(x, s) for s in snippets) for x in phrases)
        )
        task["answer"] = "\n".join(f"{i}. {x.source_phrase.strip()} → {x.benefit.strip()}"
                                   for i, x in enumerate((a, b), 1))
        task["criteria"] = CRITERIA

    teacher["grading_scale"] = {}
    if student is not None:
        # Keep student fields identical, but regenerate from teacher to avoid
        # stale text or the structured key leaking into the student payload.
        bundle["student"] = deepcopy(teacher)
        bundle["student"]["common_errors_to_watch"] = []
        for task in bundle["student"]["tasks"]:
            task["answer"] = task["criteria"] = None
            task.pop("oge17_explanations", None)
    return bundle, bool(ready)
