"""Pre-filter waiting Vacancies, assess them and report the results to the Candidate."""

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Literal, Protocol

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from cv_job_match.constants import (
    ASSESSMENT_INSTRUCTIONS,
    DECISION_BUTTON_LABELS,
    TELEGRAM_MESSAGE_LIMIT,
    TITLE_FIELD,
)
from cv_job_match.exceptions import (
    DependencyNotConfiguredError,
    InvalidAssessmentError,
    RepositoryNotConfiguredError,
)
from cv_job_match.prefilter import find_prefilter_reason
from cv_job_match.profile import ProfileSnapshot
from cv_job_match.utils.clock import Clock

logger = logging.getLogger(__name__)

Decision = Literal["shortlisted", "applied", "dismissed"]


@dataclass(frozen=True)
class VacancyKey:
    """Identity of one Vacancy.

    Attributes:
        company: The Vacancy's Company.
        vacancy_id: The site's own ID for the Vacancy.
    """

    company: str
    vacancy_id: str


@dataclass(frozen=True)
class WaitingVacancy:
    """A saved Vacancy that is waiting to be assessed.

    Attributes:
        key: Identity of the Vacancy.
        source_id: ID of the Source that first recorded the Vacancy.
        fields: The latest known list fields, such as ``title`` and ``url``.
        description: The full description, or ``None`` when the Source has none.
        record_id: Stored row ID for buttons that cannot fit the site's ID.
    """

    key: VacancyKey
    source_id: str
    fields: Mapping[str, str | None]
    description: str | None
    record_id: int | None = None


class AssessmentResult(BaseModel):
    """The structured output the chat model must return.

    Attributes:
        score: How well the Vacancy fits, from 0 to 100.
        verdict: Whether to apply, maybe apply, or skip.
        strengths: The Candidate's strengths that match the Vacancy.
        gaps: What the Vacancy asks for that the Candidate lacks.
        exclusions: The Candidate's exclusions the Vacancy triggers.
    """

    score: Annotated[int, Field(ge=0, le=100)]
    verdict: Literal["apply", "maybe", "skip"]
    strengths: list[str] = Field(default_factory=list)
    gaps: list[str] = Field(default_factory=list)
    exclusions: list[str] = Field(default_factory=list)


@dataclass(frozen=True)
class Assessment:
    """An AI judgement of how well a Vacancy fits the Candidate Profile.

    Attributes:
        key: Identity of the assessed Vacancy.
        result: Score, verdict, strengths, gaps and exclusions.
        profile_version: Version hash of the Profile it was made against.
        assessed_at: When it was made.
    """

    key: VacancyKey
    result: AssessmentResult
    profile_version: str
    assessed_at: datetime


@dataclass(frozen=True)
class PrefilterRejection:
    """A Vacancy the Pre-filter filtered out, so it never reaches the AI.

    Attributes:
        key: Identity of the filtered-out Vacancy.
        reason: Which rule rejected it and why.
        profile_version: Version hash of the Profile whose rules were applied.
        filtered_at: When it was filtered out.
    """

    key: VacancyKey
    reason: str
    profile_version: str
    filtered_at: datetime


class EvaluationRepository(Protocol):
    """Storage of the Vacancies waiting to be assessed, their Assessments and rejections."""

    async def load_waiting_vacancies(self) -> list[WaitingVacancy]:
        """Load every Vacancy waiting to be assessed.

        Returns:
            Saved Vacancies that are not Baseline or Closed Vacancies, have no
            Assessment, were not filtered out by the Pre-filter and have no
            decision by the Candidate.
        """
        ...

    async def load_waiting_vacancy(self, key: VacancyKey) -> WaitingVacancy | None:
        """Load one Vacancy if it is waiting to be assessed.

        Args:
            key: Identity of the Vacancy.

        Returns:
            The Vacancy, or ``None`` when it is unknown or not waiting.
        """
        ...

    async def save_assessment(self, assessment: Assessment) -> None:
        """Save an Assessment, so its Vacancy no longer waits.

        Args:
            assessment: The Assessment to save.
        """
        ...

    async def save_prefilter_rejection(self, rejection: PrefilterRejection) -> None:
        """Save a Pre-filter rejection, so its Vacancy no longer waits.

        Args:
            rejection: The rejection to save.
        """
        ...


@dataclass(frozen=True)
class DecisionButton:
    """A message button that moves a Vacancy to the status the Candidate chooses.

    Attributes:
        label: The button text.
        decision: The status the button moves the Vacancy to.
        key: Identity of the Vacancy.
        record_id: Optional compact reference to the stored Vacancy.
    """

    label: str
    decision: Decision
    key: VacancyKey
    record_id: int | None = None


class Notifier(Protocol):
    """Sends messages to the Candidate."""

    async def send_message(self, text: str, buttons: Sequence[DecisionButton] = ()) -> None:
        """Send one message to the Candidate.

        Args:
            text: The message text.
            buttons: Buttons shown under the message, if any.
        """
        ...

    async def send_document(self, file_name: str, content: bytes) -> None:
        """Send one file to the Candidate.

        Args:
            file_name: The name the file is shown with.
            content: The file's bytes.
        """
        ...


class Evaluation:
    """Assess waiting Vacancies and report matches, low scores and Pre-filter rejections."""

    def __init__(
        self,
        profile: ProfileSnapshot,
        repository: EvaluationRepository | None,
        llm: BaseChatModel | None,
        notifier: Notifier | None,
        clock: Clock,
    ) -> None:
        """Create the Evaluation module.

        Args:
            profile: The Candidate Profile loaded at startup.
            repository: Storage of waiting Vacancies and Assessments, if any.
            llm: Chat model that makes Assessments, if configured.
            notifier: Sends messages to the Candidate, if any.
            clock: Source of the current time.
        """
        self.profile = profile
        self.repository = repository
        self.llm = llm
        self.notifier = notifier
        self.clock = clock

    async def evaluate_waiting(self) -> list[Assessment]:
        """Pre-filter and assess every Vacancy waiting to be assessed.

        A Vacancy the Pre-filter rejects is saved as filtered out and makes no
        AI call. A failed AI call or invalid structured output is logged, and the
        Vacancy keeps waiting for the next tick. Send separate lists of Pre-filter
        rejections and scores below the Profile's threshold, omitting empty lists.

        Returns:
            The Assessments saved in this call.

        Raises:
            RepositoryNotConfiguredError: If the app has no Evaluation repository.
            DependencyNotConfiguredError: If the app has no chat model or notifier.
        """
        repository, _, notifier = self.require_dependencies()
        waiting = await repository.load_waiting_vacancies()
        logger.info("Evaluating %d waiting Vacancies", len(waiting))
        assessments = []
        filtered_out = []
        below_threshold = []
        threshold = self.profile.criteria.score_threshold
        for vacancy in waiting:
            outcome = await self.assess_waiting_vacancy(vacancy)
            if isinstance(outcome, PrefilterRejection):
                filtered_out.append(f"{get_vacancy_title(vacancy)} — {outcome.reason}")
            elif isinstance(outcome, Assessment):
                assessments.append(outcome)
                if outcome.result.score < threshold:
                    below_threshold.append(format_low_score_entry(vacancy, outcome.result))
        if filtered_out:
            await send_evaluation_report(notifier, filtered_out, "Pre-filter")
        if below_threshold:
            await send_evaluation_report(
                notifier,
                below_threshold,
                "low score",
                heading=f"Vacancies below the score threshold of {threshold}",
            )
        return assessments

    async def evaluate_vacancy(self, key: VacancyKey) -> Assessment | None:
        """Assess one Vacancy if it is waiting to be assessed.

        Args:
            key: Identity of the Vacancy.

        Returns:
            The saved Assessment, or ``None`` when the Vacancy is not waiting,
            the Pre-filter rejected it or its Assessment failed.

        Raises:
            RepositoryNotConfiguredError: If the app has no Evaluation repository.
            DependencyNotConfiguredError: If the app has no chat model or notifier.
        """
        repository, _, _ = self.require_dependencies()
        vacancy = await repository.load_waiting_vacancy(key)
        if vacancy is None:
            logger.info("Vacancy %s of %s is not waiting", key.vacancy_id, key.company)
            return None
        outcome = await self.assess_waiting_vacancy(vacancy)
        return outcome if isinstance(outcome, Assessment) else None

    async def assess_waiting_vacancy(
        self, vacancy: WaitingVacancy
    ) -> Assessment | PrefilterRejection | None:
        """Pre-filter and assess one waiting Vacancy, save the outcome and send a good match.

        Args:
            vacancy: The waiting Vacancy.

        Returns:
            The saved Assessment or Pre-filter rejection, or ``None`` if the
            AI call or its output failed.

        Raises:
            RepositoryNotConfiguredError: If the app has no Evaluation repository.
            DependencyNotConfiguredError: If the app has no chat model or notifier.
        """
        repository, llm, notifier = self.require_dependencies()
        key = vacancy.key
        reason = find_prefilter_reason(self.profile.criteria.prefilter, vacancy.fields)
        if reason is not None:
            rejection = PrefilterRejection(key, reason, self.profile.version, self.clock.now_utc())
            await repository.save_prefilter_rejection(rejection)
            logger.info("Filtered out Vacancy %s of %s: %s", key.vacancy_id, key.company, reason)
            return rejection
        try:
            result = await request_assessment(llm, self.profile, vacancy)
        except Exception as error:
            logger.warning(
                "Assessment of Vacancy %s of %s failed, it keeps waiting: %s",
                key.vacancy_id,
                key.company,
                error,
                exc_info=True,
            )
            return None
        assessment = Assessment(key, result, self.profile.version, self.clock.now_utc())
        await repository.save_assessment(assessment)
        logger.info(
            "Assessed Vacancy %s of %s: score %d, verdict %s",
            key.vacancy_id,
            key.company,
            result.score,
            result.verdict,
        )
        logger.debug("Assessment of Vacancy %s: %s", key.vacancy_id, result.model_dump())
        if result.score >= self.profile.criteria.score_threshold:
            await send_assessment_message(notifier, vacancy, result)
        return assessment

    def require_dependencies(self) -> tuple[EvaluationRepository, BaseChatModel, Notifier]:
        """Return the dependencies the app may have been built without.

        Returns:
            The repository, the chat model and the notifier.

        Raises:
            RepositoryNotConfiguredError: If the app has no Evaluation repository.
            DependencyNotConfiguredError: If the app has no chat model or notifier.
        """
        if self.repository is None:
            logger.error("Evaluation has no repository")
            raise RepositoryNotConfiguredError("Evaluation needs a repository")
        for dependency, name in ((self.llm, "chat model"), (self.notifier, "notifier")):
            if dependency is None:
                logger.error("Evaluation has no %s", name)
                raise DependencyNotConfiguredError(f"Evaluation needs a {name}")
        return self.repository, self.llm, self.notifier


def get_vacancy_title(vacancy: WaitingVacancy) -> str:
    """Get the title for a report without substituting an ID for missing text.

    Args:
        vacancy: The Vacancy to display.

    Returns:
        Its trimmed title or a placeholder when no title is available.
    """
    return (vacancy.fields.get(TITLE_FIELD) or "").strip() or "Untitled Vacancy"


def format_low_score_entry(vacancy: WaitingVacancy, result: AssessmentResult) -> str:
    """Describe one Vacancy that scored below the threshold.

    Args:
        vacancy: The assessed Vacancy.
        result: Its Assessment result.

    Returns:
        The title, link or IDs, score, verdict and any exclusions and gaps.
    """
    url = (vacancy.fields.get("url") or "").strip()
    lines = [
        get_vacancy_title(vacancy),
        url or f"Vacancy ID: {vacancy.key.vacancy_id} · Source ID: {vacancy.source_id}",
        f"Score {result.score}, verdict: {result.verdict}",
    ]
    if result.exclusions:
        lines.append(f"Exclusions: {join_items(result.exclusions)}")
    if result.gaps:
        lines.append(f"Gaps: {join_items(result.gaps)}")
    return "\n".join(lines)


def build_report_messages(entries: Sequence[str], heading: str = "") -> list[str]:
    """Split the report into as few messages as possible, preferring whole Vacancies.

    Args:
        entries: Formatted Vacancies from this batch.
        heading: Optional heading for the first message.

    Returns:
        Text messages in delivery order, each within Telegram's limit.
    """
    prefix = f"{heading}\n\n" if heading else ""
    text = prefix + "\n\n".join(entries)
    limit = TELEGRAM_MESSAGE_LIMIT
    messages = []
    start = 0
    while len(text) - start > limit:
        # Leave enough space in the remaining messages without splitting off the heading.
        remaining_messages = (len(text) - start - 1) // limit
        earliest = len(text) - remaining_messages * limit
        end = start + limit
        for separator in ("\n\n", "\n", " "):
            minimum = max(len(prefix), start + 1, earliest - len(separator))
            boundary = text.rfind(separator, minimum, end + len(separator))
            if boundary != -1:
                end = boundary
                break
        messages.append(text[start:end])
        start = end
        while start < len(text) and text[start].isspace():
            start += 1
    if start < len(text):
        messages.append(text[start:])
    return messages


async def send_evaluation_report(
    notifier: Notifier, entries: Sequence[str], name: str, *, heading: str = ""
) -> None:
    """Send one Evaluation report as text, logging each failed send independently.

    Args:
        notifier: Sends messages to the Candidate.
        entries: Formatted Vacancies from this batch.
        name: Report name for logging.
        heading: Optional heading for the first message.
    """
    messages = build_report_messages(entries, heading)
    for part, text in enumerate(messages, start=1):
        try:
            await notifier.send_message(text)
        except Exception:
            logger.exception(
                "Could not send the %s report part %d of %d", name, part, len(messages)
            )
            continue
        logger.info("Sent %s report part %d of %d", name, part, len(messages))


async def send_assessment_message(
    notifier: Notifier, vacancy: WaitingVacancy, result: AssessmentResult
) -> None:
    """Send a good match to the Candidate, logging a failed send instead of raising it.

    The Assessment is already saved, so a failed send is not retried and the
    tick goes on with the next Vacancy.

    Args:
        notifier: Sends messages to the Candidate.
        vacancy: The assessed Vacancy.
        result: Its Assessment result.
    """
    key = vacancy.key
    try:
        await notifier.send_message(
            format_assessment_message(vacancy, result),
            build_decision_buttons(key, vacancy.record_id),
        )
    except Exception as error:
        logger.error(
            "Assessed Vacancy %s of %s, but the message was not sent: %s",
            key.vacancy_id,
            key.company,
            error,
            exc_info=True,
        )
        return
    logger.info("Sent Vacancy %s of %s to the Candidate", key.vacancy_id, key.company)


async def request_assessment(
    llm: BaseChatModel, profile: ProfileSnapshot, vacancy: WaitingVacancy
) -> AssessmentResult:
    """Ask the chat model for an Assessment with structured output.

    Args:
        llm: The chat model.
        profile: The Candidate Profile.
        vacancy: The Vacancy to assess.

    Returns:
        The validated Assessment result.

    Raises:
        InvalidAssessmentError: If the model returns no structured output.
        Exception: Whatever the chat model or output validation raises.
    """
    model = llm.with_structured_output(AssessmentResult, method="function_calling")
    messages = [
        SystemMessage(build_profile_prompt(profile)),
        HumanMessage(build_vacancy_prompt(vacancy.key, vacancy.fields, vacancy.description)),
    ]
    logger.debug("Requesting Assessment of Vacancy %s", vacancy.key.vacancy_id)
    result = await model.ainvoke(messages)
    if not isinstance(result, AssessmentResult):
        logger.error("Chat model returned no Assessment: %r", result)
        raise InvalidAssessmentError(f"chat model returned no Assessment: {result!r}")
    return result


def build_profile_prompt(profile: ProfileSnapshot) -> str:
    """Build the system prompt that describes the Candidate.

    Args:
        profile: The Candidate Profile.

    Returns:
        The assessment instructions with the resume and criteria.
    """
    criteria = profile.criteria
    return ASSESSMENT_INSTRUCTIONS.format(
        resume=profile.resume,
        preferences=join_items(criteria.preferences),
        excluded_roles=join_items(criteria.excluded_roles),
        strengths=join_items(criteria.strengths),
        weaknesses=join_items(criteria.weaknesses),
    )


def build_vacancy_prompt(
    key: VacancyKey, fields: Mapping[str, str | None], description: str | None
) -> str:
    """Build the user prompt that describes a Vacancy.

    Args:
        key: Identity of the Vacancy.
        fields: Its list fields, such as ``title`` and ``url``.
        description: Its full description, or ``None`` when it has none.

    Returns:
        The Company, list fields and description of the Vacancy.
    """
    lines = [f"Company: {key.company}"]
    lines += [f"{name}: {value}" for name, value in fields.items() if value is not None]
    lines.append(f"\nDescription:\n{description or 'none'}")
    return "\n".join(lines)


def format_assessment_message(vacancy: WaitingVacancy, result: AssessmentResult) -> str:
    """Build the message that tells the Candidate about a good match.

    Args:
        vacancy: The assessed Vacancy.
        result: Its Assessment result.

    Returns:
        Company, title, link, score, verdict and short reasons.
    """
    title = vacancy.fields.get(TITLE_FIELD) or vacancy.key.vacancy_id
    return "\n".join(
        [
            f"{vacancy.key.company}: {title}",
            vacancy.fields.get("url") or "no link",
            f"Score {result.score}, verdict: {result.verdict}",
            f"Strengths: {join_items(result.strengths)}",
            f"Gaps: {join_items(result.gaps)}",
            f"Exclusions: {join_items(result.exclusions)}",
        ]
    )


def build_decision_buttons(
    key: VacancyKey, record_id: int | None = None
) -> tuple[DecisionButton, ...]:
    """Build the buttons to shortlist, mark as applied and dismiss a Vacancy.

    Args:
        key: Identity of the Vacancy.
        record_id: Optional compact reference to the stored Vacancy.

    Returns:
        One button per decision.
    """
    return tuple(
        DecisionButton(label, decision, key, record_id)
        for decision, label in DECISION_BUTTON_LABELS.items()
    )


def join_items(items: list[str]) -> str:
    """Join a list of short texts for a prompt or message.

    Args:
        items: The texts.

    Returns:
        The texts separated by semicolons, or ``none`` for an empty list.
    """
    return "; ".join(items) or "none"
