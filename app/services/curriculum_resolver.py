from __future__ import annotations

import re
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.catalog import Curriculum, CurriculumUnit, GradeLevel, Subject, Topic


class CurriculumResolutionError(RuntimeError):
    pass


def _norm(text: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", text.casefold().replace("ё", "е")))


def verified_lesson_focus(*, subject, grade, level, title) -> dict[str, str] | None:
    """Only vetted curricular links; do not broaden title matching or change level."""
    if (
        (str(subject).upper(), grade, level) == ("SOCIAL_STUDIES", 10, "basic")
        and _norm(title or "") == "социальные институты"
    ):
        return {
            "title": "Социальные институты",
            "curriculum_topic": "Общество как система. Человек в системе социальных взаимодействий",
        }
    return None


def same_topic_title(left: str, right: str) -> bool:
    return bool(_norm(left)) and _norm(left) == _norm(right)


def _match_rank(query: str, title: str, aliases: list) -> int:
    labels = {_norm(title), *(_norm(alias) for alias in aliases if isinstance(alias, str))}
    if query in labels:
        return 2
    # Allow an unambiguous multiword heading, but not a shared word, a
    # substring inside a word, or reordered/spread-out tokens.
    if " " in query and any(label.startswith(query + " ") for label in labels):
        return 1
    return 0


class CurriculumResolver:
    async def resolve_topic(
        self,
        session: AsyncSession,
        *,
        topic_id: uuid.UUID | None = None,
        topic_text: str | None = None,
        subject: str | None = None,
        grade: int | None = None,
        level: str | None = None,
    ) -> Topic:
        if topic_id:
            topic = await session.scalar(select(Topic).where(Topic.id == topic_id))
            if topic is None:
                raise CurriculumResolutionError("В каталоге нет темы с указанным идентификатором.")
            return topic

        query = _norm(topic_text or "")
        if not query:
            raise CurriculumResolutionError("Уточните тему: напишите её название.")

        stmt = (
            select(Topic, Subject.name, GradeLevel.grade, Curriculum.level, Curriculum.version)
            .join(CurriculumUnit, Topic.unit_id == CurriculumUnit.id)
            .join(Curriculum, CurriculumUnit.curriculum_id == Curriculum.id)
            .join(Subject, Curriculum.subject_id == Subject.id)
            .join(GradeLevel, Curriculum.grade_level_id == GradeLevel.id)
            .where(Curriculum.status == "current")
        )

        if subject:
            stmt = stmt.where(func.lower(Subject.code) == subject.lower())
        if grade is not None:
            stmt = stmt.where(GradeLevel.grade == grade)
        if level:
            stmt = stmt.where(Curriculum.level == level)

        matches = []
        best_rank = 0
        for topic, subject_name, topic_grade, topic_level, version in await session.execute(stmt):
            rank = _match_rank(query, topic.title, topic.aliases or [])
            if not rank or rank < best_rank:
                continue
            if rank > best_rank:
                matches.clear()
                best_rank = rank
            matches.append((topic, subject_name, topic_grade, topic_level, version))

        label = f"«{topic_text.strip()[:160]}»"
        if not matches:
            scope = f" для {grade}-го класса" if grade is not None else ""
            raise CurriculumResolutionError(
                f"Не нашёл в выбранной программе{scope} тему {label}. "
                "Уточните её название, например по оглавлению учебника. "
                "Другую тему вместо неё не подставляю."
            )
        if len(matches) > 1:
            levels = {"basic": "базовый", "advanced": "углублённый"}
            options = sorted({
                f"«{t.title[:120]}» ({s}, {g} кл., {levels.get(l, l)}, {v})"
                for t, s, g, l, v in matches
            })
            displayed = "; ".join(options[:3])
            if len(options) > 3:
                displayed += "; …"
            raise CurriculumResolutionError(
                f"В каталоге несколько карточек для темы {label}: {displayed}. "
                "Уточните полное название, класс или уровень программы."
            )

        return matches[0][0]
