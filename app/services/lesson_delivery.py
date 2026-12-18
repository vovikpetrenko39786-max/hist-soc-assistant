"""Conservative time budget for explicit substitute-ready lessons, not a pedagogy score."""
import re

SPEAKING_WORDS_PER_MINUTE = 95
WRITING_WORDS_PER_MINUTE = 10


def requests_substitute_lesson(message: str) -> bool:
    return bool(re.search(
        r"\b(?:учител\w*|преподавател\w*)\s+на\s+замен[уе]\b|\bдля\s+замещающего\s+учителя\b",
        message.casefold(),
    ))


def _words(text):
    return len(re.findall(r"[^\W_]+", text))


def delivery_checks(lesson):
    steps = lesson.timeline
    plans = [step.delivery for step in steps if step.delivery is not None]
    explanations = [p for p in plans if p.phase == "explanation"]

    def check(code, valid, message):
        return {"code": code, "passed": bool(valid), "severity": "error", "message": message}

    return [
        check("lesson_delivery_script",
              len(plans) == len(steps) and len(explanations) >= 2
              and all(_words(p.narration) >= 15 for p in explanations)
              and all(_words(p.transition) >= 4 for p in explanations[1:]),
              "Для учителя на замену нужны два блока готовой речи и явный переход между ними."),
        check("lesson_delivery_budget",
              bool(plans) and len(plans) == len(steps) and all(
                  p.speaking_minutes + p.writing_minutes + p.interaction_minutes == step.minutes
                  and _words(p.narration + " " + p.transition) <= SPEAKING_WORDS_PER_MINUTE * p.speaking_minutes
                  and bool(_words(p.narration + " " + p.transition)) == bool(p.speaking_minutes)
                  and all(_words(line) > 0 for line in p.notebook_lines)
                  and _words(" ".join(p.notebook_lines)) <= WRITING_WORDS_PER_MINUTE * p.writing_minutes
                  and bool(p.notebook_lines) == bool(p.writing_minutes)
                  for p, step in zip(plans, steps)
              ) and any(p.notebook_lines for p in explanations) and not lesson.notebook,
              "Речь, точные записи в тетрадь и работа класса должны помещаться в отдельное время каждого этапа."),
        check("lesson_delivery_conclusion",
              bool(steps) and bool(plans) and steps[-1].delivery is not None
              and sum(p.phase == "conclusion" for p in plans) == 1
              and plans[-1].phase == "conclusion"
              and steps[-1].minutes >= 5 and plans[-1].interaction_minutes > 0
              and any(
                  _words(t.prompt) >= 4 and _words(t.expected_answer) >= 4
                  for t in steps[-1].practice_tasks
              ),
              "Оставьте в конце не менее пяти минут на итог с вопросом ученикам и готовым ответом."),
    ]
