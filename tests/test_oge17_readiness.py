import pytest

from app.schemas.pedagogy import AssessmentSpec
from app.services.oge17_readiness import prepare_oge17


@pytest.mark.parametrize("defect", [None, "definition", "empty_situation", "repeat", "vague", "wrong_total"])
def test_scoped_oge17_structure(defect):
    task = {
        "points": 2,
        "instruction": "Объясните два преимущества портала для жителя.",
        "student_data": "Можно подать заявление из дома и увидеть дату его регистрации.",
        "oge17_explanations": [
            {"source_phrase": "подать заявление из дома", "benefit": "не нужно ехать в учреждение"},
            {"source_phrase": "увидеть дату его регистрации", "benefit": "можно убедиться в регистрации заявления"},
        ],
    }
    manifest = [{"chunk_id": "test", "snippet": task["student_data"]}]
    total = 2
    if defect == "definition":
        task["instruction"] = "Дайте определение и назовите два признака."
    if defect == "empty_situation":
        task["student_data"] = " "
    if defect == "repeat":
        task["oge17_explanations"][1] = task["oge17_explanations"][0]
    if defect == "vague":
        task["oge17_explanations"][1]["benefit"] = "Это очень удобно."
    if defect == "wrong_total":
        total = 3
    teacher = {"tasks": [task], "max_points": total}
    result, passed = prepare_oge17({"teacher": teacher, "student": teacher}, manifest,
                                   AssessmentSpec(task_count=1, max_points=2, oge17=True))
    assert passed is (defect is None)
    assert "oge17_explanations" not in result["student"]["tasks"][0]
    if passed:
        assert "не нужно ехать в учреждение" in result["teacher"]["tasks"][0]["answer"]
        assert result["student"]["tasks"][0]["answer"] is None
