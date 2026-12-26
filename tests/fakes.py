import asyncio
import json
import logging
import ssl
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

import httpx
from aiogram.types import BufferedInputFile, InlineKeyboardMarkup
from langchain_core.language_models import BaseChatModel
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from cv_job_match.decisions import AssessedVacancy, VacancyStatus
from cv_job_match.discovery import KnownVacancy, NewVacancy, RunRecord, SourceState
from cv_job_match.evaluation import (
    Assessment,
    DecisionButton,
    PrefilterRejection,
    VacancyKey,
    WaitingVacancy,
)
from cv_job_match.exceptions import HttpRequestError, VacancyNotFoundError
from cv_job_match.http_client import HttpRequest, HttpResponse, PoliteHttpClient
from cv_job_match.profile import ProfileSnapshot
from cv_job_match.tailoring import ApplicationPack, ShortlistedVacancy

logger = logging.getLogger(__name__)


class FakeClock:
    """Clock that always returns the time it was given."""

    def __init__(self, now: datetime) -> None:
        """Create the clock.

        Args:
            now: The time every call returns.
        """
        self.now = now

    def now_utc(self) -> datetime:
        """Return the fixed time.

        Returns:
            The time the clock was created with.
        """
        return self.now


class FakeDependency:
    """Stand-in for a dependency whose interface a later ticket defines."""

    def __init__(self, name: str) -> None:
        """Create the stand-in.

        Args:
            name: Which dependency it stands in for.
        """
        self.name = name


@dataclass
class FakeStoredVacancy:
    """A Vacancy as the fake repository stores it.

    Attributes:
        record: The Vacancy as it was first recorded.
        fields: The latest known list fields, with every Revision applied.
        is_closed: Whether it is a Closed Vacancy.
        assessment: Its Assessment, or ``None`` while it is not assessed.
        rejection: Its Pre-filter rejection, or ``None`` while it is not filtered out.
        status: The Candidate's decision about it, ``new`` until one is made.
        source_id: The Source that recorded it.
        application_pack: Its latest Application Pack, or ``None`` while it has none.
    """

    record: NewVacancy
    fields: dict[str, str | None]
    is_closed: bool = False
    assessment: Assessment | None = None
    rejection: PrefilterRejection | None = None
    status: VacancyStatus = "new"
    source_id: str = ""
    application_pack: ApplicationPack | None = None


class FakeDiscoveryRepository:
    """In-memory storage for every module that saves each Scrape Run at once.

    Loading and saving yield to the event loop, as real database calls do, so
    runs that should not overlap are caught when they do.
    """

    def __init__(self) -> None:
        """Create an empty repository."""
        self.runs: list[RunRecord] = []
        self.vacancies: dict[tuple[str, str], FakeStoredVacancy] = {}
        self.save_error: Exception | None = None

    async def load_state(self, source_id: str, company: str) -> SourceState:
        """Return what is known before a Source is checked.

        Args:
            source_id: The Source to check.
            company: The Source's Company.

        Returns:
            The Source's last successful run, the Company's known Vacancies and
            the IDs listed by the latest successful run of its other Sources.
        """
        await asyncio.sleep(0)
        latest: dict[str, RunRecord] = {
            run.source_id: run
            for run in self.runs
            if run.company == company and run.status != "suspect"
        }
        known = {
            vacancy_id: KnownVacancy(stored.fields, stored.is_closed)
            for (owner, vacancy_id), stored in self.vacancies.items()
            if owner == company
        }
        listed_by_others = frozenset(
            vacancy_id
            for other_id, run in latest.items()
            if other_id != source_id
            for vacancy_id in run.listed_ids
        )
        return SourceState(source_id, company, latest.get(source_id), known, listed_by_others)

    async def load_last_runs(self) -> dict[str, datetime]:
        """Return when each Source last ran.

        Returns:
            Start time of the latest run of any status, by Source id.
        """
        return {run.source_id: run.started_at for run in self.runs}

    def find_stored_vacancy(self, key: VacancyKey) -> FakeStoredVacancy:
        """Return a stored Vacancy.

        Args:
            key: Identity of the Vacancy.

        Returns:
            The stored Vacancy.

        Raises:
            VacancyNotFoundError: If the Vacancy is unknown.
        """
        stored = self.vacancies.get((key.company, key.vacancy_id))
        if stored is None:
            raise VacancyNotFoundError(f"unknown Vacancy {key.vacancy_id} of {key.company}")
        return stored

    async def save_run(self, record: RunRecord) -> None:
        """Save a run and all its changes, or nothing when any change fails.

        Args:
            record: The run to save.

        Raises:
            Exception: The ``save_error``, when one is set.
            VacancyNotFoundError: If a change names an unknown Vacancy.
        """
        await asyncio.sleep(0)
        if self.save_error is not None:
            raise self.save_error
        changed_ids = {revision.vacancy_id for revision in record.revisions}
        for vacancy_id in sorted(changed_ids | record.closed_ids | record.reopened_ids):
            self.find_stored_vacancy(VacancyKey(record.company, vacancy_id))
        self.runs.append(record)
        for vacancy in record.new_vacancies:
            self.vacancies[(record.company, vacancy.vacancy_id)] = FakeStoredVacancy(
                vacancy, dict(vacancy.fields), source_id=record.source_id
            )
        for revision in record.revisions:
            self.vacancies[(record.company, revision.vacancy_id)].fields.update(revision.fields)
        for vacancy_id in record.closed_ids:
            self.vacancies[(record.company, vacancy_id)].is_closed = True
        for vacancy_id in record.reopened_ids:
            self.vacancies[(record.company, vacancy_id)].is_closed = False

    async def load_waiting_vacancies(self) -> list[WaitingVacancy]:
        """Return every Vacancy waiting to be assessed.

        Returns:
            Vacancies that are not Baseline or Closed Vacancies, have no Assessment,
            are not filtered out and have no decision by the Candidate.
        """
        await asyncio.sleep(0)
        return [
            WaitingVacancy(
                VacancyKey(*key),
                stored.source_id,
                dict(stored.fields),
                stored.record.description,
                index,
            )
            for index, (key, stored) in enumerate(self.vacancies.items(), start=1)
            if not stored.record.is_baseline
            and not stored.is_closed
            and stored.assessment is None
            and stored.rejection is None
            and stored.status == "new"
        ]

    async def load_waiting_vacancy(self, key: VacancyKey) -> WaitingVacancy | None:
        """Return one Vacancy if it is waiting to be assessed.

        Args:
            key: Identity of the Vacancy.

        Returns:
            The Vacancy, or ``None`` when it is unknown or not waiting.
        """
        waiting = await self.load_waiting_vacancies()
        return next((vacancy for vacancy in waiting if vacancy.key == key), None)

    async def save_assessment(self, assessment: Assessment) -> None:
        """Store an Assessment with its Vacancy.

        Args:
            assessment: The Assessment to save.
        """
        await asyncio.sleep(0)
        self.find_stored_vacancy(assessment.key).assessment = assessment

    async def save_prefilter_rejection(self, rejection: PrefilterRejection) -> None:
        """Store a Pre-filter rejection with its Vacancy.

        Args:
            rejection: The rejection to save.
        """
        await asyncio.sleep(0)
        self.find_stored_vacancy(rejection.key).rejection = rejection

    async def load_vacancy_key(self, record_id: int) -> VacancyKey | None:
        """Resolve a row ID using the insertion order of the stored Vacancies.

        Args:
            record_id: The Vacancy's one-based row ID.

        Returns:
            The Vacancy key, or ``None`` for a missing Vacancy.
        """
        await asyncio.sleep(0)
        if not 1 <= record_id <= len(self.vacancies):
            return None
        return VacancyKey(*list(self.vacancies)[record_id - 1])

    async def load_status(self, key: VacancyKey) -> VacancyStatus | None:
        """Return the status of one Vacancy.

        Args:
            key: Identity of the Vacancy.

        Returns:
            Its status, or ``None`` when the Vacancy is unknown.
        """
        await asyncio.sleep(0)
        stored = self.vacancies.get((key.company, key.vacancy_id))
        return None if stored is None else stored.status

    async def save_status(self, key: VacancyKey, status: VacancyStatus) -> None:
        """Store the new status of a known Vacancy.

        Args:
            key: Identity of the Vacancy.
            status: Its new status.
        """
        await asyncio.sleep(0)
        self.find_stored_vacancy(key).status = status

    async def load_recent_assessed(self, limit: int) -> list[AssessedVacancy]:
        """Return the most recently Assessed Vacancies, whatever their score.

        Args:
            limit: How many Vacancies to return at most.

        Returns:
            The Vacancies, the most recently assessed first.
        """
        await asyncio.sleep(0)
        assessed = [
            AssessedVacancy(dict(stored.fields), stored.assessment, stored.status)
            for stored in self.vacancies.values()
            if stored.assessment is not None
        ]
        assessed.sort(key=lambda vacancy: vacancy.assessment.assessed_at, reverse=True)
        return assessed[:limit]

    async def load_shortlisted_vacancy(self, key: VacancyKey) -> ShortlistedVacancy | None:
        """Return one Vacancy if it is shortlisted.

        Args:
            key: Identity of the Vacancy.

        Returns:
            The Vacancy, or ``None`` when it is unknown or not shortlisted.
        """
        await asyncio.sleep(0)
        stored = self.vacancies.get((key.company, key.vacancy_id))
        if stored is None or stored.status != "shortlisted":
            return None
        return ShortlistedVacancy(
            key, stored.source_id, dict(stored.fields), stored.record.description
        )

    async def save_application_pack(self, pack: ApplicationPack) -> None:
        """Store Application Pack metadata with its Vacancy.

        Args:
            pack: The metadata to save.
        """
        await asyncio.sleep(0)
        self.find_stored_vacancy(pack.key).application_pack = pack


class FakeProfileRepository:
    """In-memory storage of Profile snapshots, keyed by version."""

    def __init__(self) -> None:
        """Create an empty repository."""
        self.snapshots: dict[str, ProfileSnapshot] = {}

    async def save_snapshot(self, snapshot: ProfileSnapshot) -> bool:
        """Save a snapshot unless its version is already stored.

        Args:
            snapshot: The Profile version to save.

        Returns:
            Whether the snapshot was saved.
        """
        await asyncio.sleep(0)
        if snapshot.version in self.snapshots:
            return False
        self.snapshots[snapshot.version] = snapshot
        return True


class FakeNotifier:
    """Notifier that keeps every message and file it is asked to send, and the buttons."""

    def __init__(self, fail_on: str | None = None) -> None:
        """Create the notifier with no messages.

        Args:
            fail_on: Text that makes a send fail when the message contains it, if any.
        """
        self.messages: list[str] = []
        self.buttons: list[tuple[DecisionButton, ...]] = []
        self.documents: list[tuple[str, bytes]] = []
        self.fail_on = fail_on

    async def send_message(self, text: str, buttons: Sequence[DecisionButton] = ()) -> None:
        """Keep the message and its buttons, or fail when it contains ``fail_on``.

        Args:
            text: The message text.
            buttons: Buttons shown under the message, if any.

        Raises:
            ConnectionError: When the message contains ``fail_on``.
        """
        if self.fail_on is not None and self.fail_on in text:
            raise ConnectionError("notifier is down")
        self.messages.append(text)
        self.buttons.append(tuple(buttons))

    async def send_document(self, file_name: str, content: bytes) -> None:
        """Keep the file.

        Args:
            file_name: The name the file is shown with.
            content: The file's bytes.
        """
        self.documents.append((file_name, content))


class FakeTelegramBot:
    """Telegram bot that keeps the arguments of every message and file it is asked to send."""

    def __init__(self) -> None:
        """Create the bot with nothing sent."""
        self.messages: list[dict[str, object]] = []
        self.documents: list[dict[str, object]] = []

    async def send_message(
        self, chat_id: int, text: str, reply_markup: InlineKeyboardMarkup | None = None
    ) -> None:
        """Keep the message.

        Args:
            chat_id: The chat to send to.
            text: The message text.
            reply_markup: Buttons under the message, if any.
        """
        self.messages.append({"chat_id": chat_id, "text": text, "reply_markup": reply_markup})

    async def send_document(self, chat_id: int, document: BufferedInputFile) -> None:
        """Keep the file.

        Args:
            chat_id: The chat to send to.
            document: The file.
        """
        self.documents.append({"chat_id": chat_id, "document": document})


class FakeChatModel(GenericFakeChatModel):
    """LangChain fake chat model with canned answers or errors that accepts tools."""

    def _generate(
        self, messages: list[BaseMessage], *args: object, **kwargs: object
    ) -> ChatResult:
        """Return the next canned answer, or raise it when it is an error.

        Args:
            messages: The prompt messages.
            *args: Generation options of the real model.
            **kwargs: Generation options of the real model.

        Returns:
            The canned answer.

        Raises:
            Exception: The canned error.
        """
        answer = next(self.messages)
        if isinstance(answer, Exception):
            raise answer
        message = answer if isinstance(answer, AIMessage) else AIMessage(content=answer)
        return ChatResult(generations=[ChatGeneration(message=message)])

    def bind_tools(self, tools: object, **kwargs: object) -> BaseChatModel:
        """Ignore the tools, since the canned messages already hold the tool calls.

        Args:
            tools: Tools the real model would be bound to.
            **kwargs: Binding options of the real model.

        Returns:
            The same model.
        """
        return self


def build_tool_call_message(tool_name: str, args: Mapping[str, object]) -> AIMessage:
    """Build a canned model answer that calls one structured output tool.

    Args:
        tool_name: Name of the tool, that is of the output schema.
        args: Arguments of the tool call.

    Returns:
        The answer with one tool call.
    """
    return AIMessage(
        content="", tool_calls=[{"name": tool_name, "args": dict(args), "id": "call-1"}]
    )


def build_assessment_message(**args: object) -> AIMessage:
    """Build a canned model answer that calls the Assessment tool.

    Args:
        **args: Arguments of the Assessment result.

    Returns:
        The answer with one tool call.
    """
    return build_tool_call_message("AssessmentResult", args)


def build_tailoring_message(**args: object) -> AIMessage:
    """Build a canned model answer that calls the Tailoring tool.

    Args:
        **args: Arguments of the Tailoring result.

    Returns:
        The answer with one tool call.
    """
    return build_tool_call_message("TailoringResult", args)


def build_fake_chat_model(*answers: AIMessage | str | Exception) -> FakeChatModel:
    """Create a fake chat model with canned answers in order.

    Args:
        *answers: A message to return, or an error to raise, per call.

    Returns:
        The fake chat model.
    """
    return FakeChatModel(messages=iter(answers))


CannedAnswer = HttpResponse | Exception


class FakeTransportFactory:
    """Builds fake httpx transports and logs every request they receive."""

    def __init__(
        self,
        error: Exception | None = None,
        redirect_to: str | None = None,
        *,
        outcomes: Sequence[CannedAnswer] = (),
    ) -> None:
        """Create the factory.

        Args:
            error: Error to raise when no outcomes remain.
            redirect_to: Redirect target if no outcome or error is available.
            outcomes: Responses and errors in request order across all transports.
        """
        self.error = error
        self.outcomes = iter(outcomes)
        self.redirect_to = redirect_to
        self.sent: list[tuple[httpx.Request, ssl.SSLContext]] = []
        self.created: list[FakeTransport] = []

    def create_transport(self, context: ssl.SSLContext) -> "FakeTransport":
        """Build a transport bound to a TLS context.

        Args:
            context: TLS context the real transport would verify with.

        Returns:
            A fake transport that logs into this factory.
        """
        transport = FakeTransport(self, context)
        self.created.append(transport)
        return transport


class FakeTransport(httpx.AsyncBaseTransport):
    """HTTPX transport that consumes the factory's shared sequence of outcomes."""

    def __init__(self, factory: FakeTransportFactory, context: ssl.SSLContext) -> None:
        """Create the transport.

        Args:
            factory: Factory that keeps the request log.
            context: TLS context the transport was built with.
        """
        self.factory = factory
        self.context = context
        self.closed = False

    async def aclose(self) -> None:
        """Record that the client closed this transport."""
        self.closed = True

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        """Log the request and answer it.

        Args:
            request: The outgoing request.

        Returns:
            The next canned response, a redirect or the default ``200 ok``.

        Raises:
            Exception: The next canned error, if any.
        """
        self.factory.sent.append((request, self.context))
        outcome = next(self.factory.outcomes, self.factory.error)
        if isinstance(outcome, Exception):
            logger.debug("Simulating transport failure: %s", type(outcome).__name__)
            raise outcome
        if outcome is not None:
            return httpx.Response(outcome.status_code, text=outcome.text, request=request)
        if self.factory.redirect_to is not None:
            return httpx.Response(
                302, headers={"Location": self.factory.redirect_to}, request=request
            )
        return httpx.Response(200, text="ok", request=request)


class FakeTimer:
    """Monotonic clock and sleep that advance only when waited on."""

    def __init__(self, now: float = 100.0) -> None:
        """Create the timer.

        Args:
            now: Starting monotonic time.
        """
        self.now = now
        self.waits: list[float] = []

    def read_clock(self) -> float:
        """Return the current fake monotonic time.

        Returns:
            The fake time in seconds.
        """
        return self.now

    async def wait_seconds(self, seconds: float) -> None:
        """Record a wait and move the clock forward by it.

        Args:
            seconds: How long the caller waits.
        """
        self.waits.append(seconds)
        self.now += seconds


def build_polite_client(
    transports: FakeTransportFactory, timer: FakeTimer, **options: object
) -> PoliteHttpClient:
    """Build a production client with fake transport and time.

    Args:
        transports: Factory that supplies outcomes and records requests.
        timer: Clock that records waits without sleeping.
        **options: Additional client settings.

    Returns:
        An isolated client for the test.
    """
    return PoliteHttpClient(
        create_transport=transports.create_transport,
        read_clock=timer.read_clock,
        wait_seconds=timer.wait_seconds,
        **options,
    )


class FakeHttpClient:
    """HTTP client with canned responses or errors per URL and a request log."""

    def __init__(self, responses: Mapping[str, CannedAnswer | list[CannedAnswer]]) -> None:
        """Create the client.

        Args:
            responses: What each URL answers with: a response, or an error to
                raise. A list answers successive requests to the URL in order.
        """
        self.responses = {
            url: list(answer) if isinstance(answer, list) else answer
            for url, answer in responses.items()
        }
        self.requests: list[HttpRequest] = []

    async def send_request(self, request: HttpRequest) -> HttpResponse:
        """Log the request and return its canned answer.

        Args:
            request: The request to send.

        Returns:
            The canned response for the request's URL.

        Raises:
            HttpRequestError: If the URL has no canned answer left.
            Exception: The canned error for the URL.
        """
        self.requests.append(request)
        answer = self.responses.get(request.url)
        if isinstance(answer, list):
            answer = answer.pop(0) if answer else None
        if answer is None:
            raise HttpRequestError(f"no canned response for {request.url}")
        if isinstance(answer, Exception):
            raise answer
        return answer


def build_json_response(payload: object, status_code: int = 200) -> HttpResponse:
    """Build a canned JSON response.

    Args:
        payload: Value to serialize as the body.
        status_code: HTTP status code.

    Returns:
        The response.
    """
    return HttpResponse(status_code=status_code, text=json.dumps(payload))


def build_html_response(body: str, status_code: int = 200) -> HttpResponse:
    """Build a canned HTML response.

    Args:
        body: Markup inside ``<body>``.
        status_code: HTTP status code.

    Returns:
        The response.
    """
    return HttpResponse(status_code=status_code, text=f"<html><body>{body}</body></html>")


class FakeSleep:
    """Sleep that returns at once and cancels the caller after a number of calls."""

    def __init__(self, stop_after: int) -> None:
        """Create the sleep.

        Args:
            stop_after: The call that raises ``CancelledError``.
        """
        self.stop_after = stop_after
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        """Record the delay, and cancel on the ``stop_after`` call.

        Args:
            delay: The requested delay in seconds.

        Raises:
            CancelledError: On the ``stop_after`` call.
        """
        self.delays.append(delay)
        if len(self.delays) >= self.stop_after:
            raise asyncio.CancelledError
