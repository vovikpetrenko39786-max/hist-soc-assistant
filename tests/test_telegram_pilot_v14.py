from telegram_bot.modes import BUTTON_PREFIXES
from telegram_bot.texts import START_TEXT


def test_start_text_mentions_pilot_and_feedback():
    assert "тестовая версия 1.0" in START_TEXT
    assert "Ошибка / отзыв" in START_TEXT


def test_core_buttons_exist():
    expected = {
        "📚 Создать урок",
        "📝 Проверочная",
        "📄 Рабочий лист",
        "🏠 Домашнее задание",
        "🎓 ОГЭ / ЕГЭ",
        "🔎 Найти в библиотеке",
        "💡 Улучшить идею",
    }
    assert expected.issubset(set(BUTTON_PREFIXES))


def test_assessment_button_forces_two_versions():
    assert "двух версиях" in BUTTON_PREFIXES["📝 Проверочная"]


def test_exam_button_requests_official_fipi():
    assert "ФИПИ" in BUTTON_PREFIXES["🎓 ОГЭ / ЕГЭ"]


def test_board_instruction_and_key_are_separate_and_key_requires_private_chat():
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from telegram_bot.main import send_workflow_result

    async def verify():
        payload = {"results": [{
            "board_instruction": "Короткое условие.",
            "teacher_key": "Служебный ключ.",
            "files": [],
        }]}
        for chat_type in ("group", "private"):
            message = SimpleNamespace(chat=SimpleNamespace(type=chat_type), answer=AsyncMock(),
                                      answer_document=AsyncMock())
            await send_workflow_result(message, payload, SimpleNamespace(update_data=AsyncMock()))
            lines = [call.args[0] for call in message.answer.await_args_list]
            assert lines[1] == "Для доски\n\nКороткое условие."
            assert ("Только для учителя\n\nСлужебный ключ." in lines) == (chat_type == "private")
            message.answer_document.assert_not_awaited()

    asyncio.run(verify())
