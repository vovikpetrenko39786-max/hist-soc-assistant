import asyncio
from unittest.mock import AsyncMock

import pytest

from app.models.catalog import Topic
from app.services.curriculum_resolver import CurriculumResolutionError, CurriculumResolver


def resolve(query, *topics):
    session = AsyncMock()
    session.execute.return_value = [
        (topic, "Обществознание", 10, "advanced", "test") for topic in topics
    ]
    return asyncio.run(
        CurriculumResolver().resolve_topic(session, topic_text=query, grade=10)
    )


def test_does_not_choose_topic_on_shared_word_only():
    unrelated = Topic(title="Финансовые институты", aliases=[])
    for query in ("социальные институты", "институты", "институт"):
        with pytest.raises(CurriculumResolutionError, match="Уточните.*учебника"):
            resolve(query, unrelated)


def test_same_heading_can_be_written_with_different_punctuation():
    exact = Topic(title="Денежный оборот", aliases=[])
    other = Topic(title="Денежный оборот: простые примеры", aliases=[])
    assert resolve("«ДЕНЕЖНЫЙ — оборот»", other, exact) is exact
    assert resolve("денежный оборот", other) is other


def test_accepts_registered_alias_and_yo_normalization():
    topic = Topic(title="Кредитование", aliases=["Расчёты с банком"])
    assert resolve("расчеты с банком", topic) is topic


def test_ambiguous_partial_match_does_not_pick_one_or_depend_on_row_order():
    first = Topic(title="Социальные институты: семья", aliases=[])
    second = Topic(title="Социальные институты: образование", aliases=[])
    for ordered in ((first, second), (second, first)):
        with pytest.raises(CurriculumResolutionError, match="несколько карточек") as error:
            resolve("социальные институты", *ordered)
        assert first.title in str(error.value)
        assert second.title in str(error.value)


def test_conflicting_title_and_alias_require_clarification():
    first = Topic(title="Социальные институты", aliases=[])
    second = Topic(title="Институт семьи", aliases=["Социальные институты"])
    with pytest.raises(CurriculumResolutionError, match="несколько карточек"):
        resolve("социальные институты", first, second)
