import pytest

from app.schemas.generation import LessonArtifact
from app.services.pedagogy_quality import _practice_check


def lesson(tasks):
    return LessonArtifact.model_validate({
        "title": "Социальные институты", "grade": 10, "subject": "SOCIAL_STUDIES",
        "duration_minutes": 45, "goal": "Различать организацию и социальный институт",
        "measurable_outcomes": [], "key_concepts": [],
        "timeline": [{
            "minutes": 45, "stage": "Урок", "teacher_action": "Даёт задачу",
            "student_action": "Отвечают", "practice_tasks": tasks,
        }],
    })


@pytest.mark.parametrize(("prompt", "answer"), [
    ("Даёт задачу на применение", "Система образования осталась."),
    ("Продолжает ли существовать система образования?", "Ответ проверяется по смыслу темы."),
    ("Продолжает ли существовать система образования?", "   "),
    ("Продолжает ли существовать система образования?", "продолжает ли существовать система образования"),
])
def test_placeholder_practice_is_a_blocking_error(prompt, answer):
    result = _practice_check(lesson([{"prompt": prompt, "expected_answer": answer}]))
    assert result["severity"] == "error"
    assert not result["passed"]


def test_no_explicit_task_cannot_be_replaced_by_teacher_action():
    assert not _practice_check(lesson([]))["passed"]


def test_concrete_prompt_and_answer_pass_structure_check():
    task = {
        "prompt": "Школу закрыли, детей перевели в соседнюю. Исчез ли институт образования?",
        "expected_answer": "Нет. Закрылась одна организация; обучение продолжается.",
    }
    assert _practice_check(lesson([task]))["passed"]
    assert not _practice_check(lesson([task, {**task, "expected_answer": "Ответ"}]))["passed"]
