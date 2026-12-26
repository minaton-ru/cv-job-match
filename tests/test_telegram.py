import pytest
from aiogram.types import BufferedInputFile, InlineKeyboardMarkup

from cv_job_match.bot.telegram import (
    StoredVacancyCallback,
    TelegramNotifier,
    VacancyCallback,
    parse_vacancy_callback,
)
from cv_job_match.decisions import Decisions
from cv_job_match.discovery import NewVacancy
from cv_job_match.evaluation import (
    AssessmentResult,
    VacancyKey,
    build_decision_buttons,
    send_assessment_message,
)
from cv_job_match.sources import SourcesConfig
from tests.fakes import FakeDiscoveryRepository, FakeStoredVacancy, FakeTelegramBot

CHAT_ID = 42
SOURCES = SourcesConfig.model_validate(
    {
        "sources": [
            {"id": "alpha-backend", "company": "Alpha Corp", "technique": "json_endpoint"},
            {"id": "alpha-data", "company": "Alpha Corp", "technique": "html_css"},
        ]
    }
)


def build_notifier(bot: FakeTelegramBot) -> TelegramNotifier:
    return TelegramNotifier(bot, CHAT_ID, SOURCES)


async def test_telegram_notifier_sends_message_with_decision_buttons() -> None:
    bot = FakeTelegramBot()
    key = VacancyKey("Alpha Corp", "v1")

    await build_notifier(bot).send_message("New Vacancy", build_decision_buttons(key))

    call = bot.messages[0]
    markup = call["reply_markup"]
    assert isinstance(markup, InlineKeyboardMarkup)
    [buttons] = markup.inline_keyboard
    assert (call["chat_id"], call["text"]) == (CHAT_ID, "New Vacancy")
    assert [button.text for button in buttons] == ["Shortlist", "Mark applied", "Dismiss"]
    parsed = [
        parse_vacancy_callback(VacancyCallback.unpack(button.callback_data), SOURCES)
        for button in buttons
    ]
    assert parsed == [("shortlisted", key), ("applied", key), ("dismissed", key)]


@pytest.mark.parametrize("site_id", ["v1", "/jobs/" + "a" * 80, "job:42"])
async def test_assessment_keeps_link_in_text_and_preserves_every_decision(site_id: str) -> None:
    bot = FakeTelegramBot()
    repository = FakeDiscoveryRepository()
    url = "https://public.example/jobs/42?ref=chat&lang=en"
    fields = {"url": url, "title": "Engineer"}
    repository.vacancies[("Alpha Corp", site_id)] = FakeStoredVacancy(
        NewVacancy(site_id, fields, None, False), dict(fields)
    )
    [vacancy] = await repository.load_waiting_vacancies()

    await send_assessment_message(
        build_notifier(bot), vacancy, AssessmentResult(score=90, verdict="apply")
    )

    [message] = bot.messages
    markup = message["reply_markup"]
    assert isinstance(markup, InlineKeyboardMarkup)
    [buttons] = markup.inline_keyboard
    assert message["text"].splitlines().count(url) == 1
    decisions = Decisions(repository)
    callback_type = VacancyCallback if site_id == "v1" else StoredVacancyCallback
    assert [button.text for button in buttons] == ["Shortlist", "Mark applied", "Dismiss"]
    for button, decision in zip(buttons, ("shortlisted", "applied", "dismissed"), strict=True):
        assert button.url is None
        assert len(button.callback_data.encode()) <= 64
        callback = callback_type.unpack(button.callback_data)
        stored_key = None
        if isinstance(callback, StoredVacancyCallback):
            stored_key = await decisions.resolve_vacancy_key(callback.record_id)
        assert parse_vacancy_callback(callback, SOURCES, stored_key) == (decision, vacancy.key)


def test_stored_button_rejects_missing_or_mismatched_vacancy() -> None:
    callback = StoredVacancyCallback(decision="applied", source_id="alpha-backend", record_id=1)
    assert parse_vacancy_callback(callback, SOURCES) is None
    assert parse_vacancy_callback(callback, SOURCES, VacancyKey("Other", "v1")) is None


async def test_telegram_notifier_sends_document_as_file() -> None:
    bot = FakeTelegramBot()

    await build_notifier(bot).send_document("resume.pdf", b"%PDF")

    document = bot.documents[0]["document"]
    assert isinstance(document, BufferedInputFile)
    assert (document.filename, document.data) == ("resume.pdf", b"%PDF")


def test_parse_vacancy_callback_returns_none_for_unknown_source() -> None:
    callback = VacancyCallback(decision="dismissed", source_id="removed-source", vacancy_id="v1")

    assert parse_vacancy_callback(callback, SOURCES) is None
