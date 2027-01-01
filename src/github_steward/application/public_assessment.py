"""Check one public pull request once and save the answer."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final, cast
from uuid import UUID, uuid5

from github_steward.application.preparedness import DeterministicPreparednessPipeline
from github_steward.domain.acquisition import (
    API_VERSION,
    PER_PAGE,
    CoherentAnalysisView,
    NormalizedReview,
    PullRequestAnchor,
    RepositoryTarget,
)
from github_steward.domain.canonical import CanonicalEnvelope, Digest
from github_steward.domain.errors import CanonicalizationError
from github_steward.domain.preparedness import (
    RECOGNIZED_SUCCESS_LIKE_CHECK_CONCLUSIONS,
    AcquisitionConfigurationIdentity,
    PreparednessAssessment,
    PreparednessProfile,
    PreparednessReasonCode,
    PreparednessVerdict,
    ProfileReference,
    PullRequestIdentity,
    RequiredCheck,
    RequiredStatus,
)
from github_steward.ports.clock import Clock
from github_steward.ports.github import (
    CoherentAcquisitionFailure,
    CoherentAcquisitionResult,
)
from github_steward.ports.persistence import (
    PreparednessProfileId,
    PreparednessProfileRecord,
    ProcessingUnitOfWork,
)

type EnvelopeFactory = Callable[[object], CanonicalEnvelope]
type UnitOfWorkFactory = Callable[[], ProcessingUnitOfWork]

PROFILE_NAMESPACE: Final = UUID("5a0f8a0e-6e0b-5c5e-9d53-0f1f7a5f6b21")
# The profile's identity is derived from its rules, so its start date must not vary.
PROFILE_EFFECTIVE_FROM: Final = datetime(2026, 1, 1, tzinfo=UTC)

# One check with short lists, and what GitHub allows in an hour without a token.
LEAST_REQUESTS: Final = 19
ANONYMOUS_LIMIT: Final = 60

ANSWERS: Final[Mapping[PreparednessVerdict, str]] = {
    PreparednessVerdict.READY_FOR_HUMAN_REVIEW: "ready",
    PreparednessVerdict.NOT_READY: "not ready",
    PreparednessVerdict.INDETERMINATE: "cannot tell",
}

_R = PreparednessReasonCode
REASON_MEANINGS: Final[Mapping[PreparednessReasonCode, str]] = {
    _R.EVIDENCE_INCOMPLETE: "GitHub's answer was incomplete",
    _R.EVIDENCE_UNSTABLE: "the pull request changed while it was being read",
    _R.EVIDENCE_STALE: "the evidence is too old",
    _R.EVIDENCE_CLOCK_ANOMALY: "the evidence time does not make sense",
    _R.EVIDENCE_PERMISSION_DENIED: "GitHub refused access",
    _R.EVIDENCE_RATE_LIMITED: "GitHub's request limit is reached",
    _R.EVIDENCE_CAP_EXCEEDED: "the pull request is larger than the supported size",
    _R.EVIDENCE_ROUTE_FAILURE: "no public pull request was found under this name",
    _R.EVIDENCE_MALFORMED_RESPONSE: "GitHub's answer had an unexpected shape",
    _R.EVIDENCE_PAGINATION_UNCERTAIN: "not every page of evidence could be confirmed",
    _R.EVIDENCE_TRANSPORT_UNCERTAIN: "the connection to GitHub failed",
    _R.EVIDENCE_TOTAL_COUNT_INCONSISTENT: (
        "GitHub's totals did not match its items; the pull request may have changed "
        "during reading"
    ),
    _R.EVIDENCE_COHERENCE_UNCERTAIN: "the evidence could not be ordered safely",
    _R.EVIDENCE_IDENTITY_MISMATCH: "the pull request read was not the one expected",
    _R.ACQUISITION_CONFIGURATION_MISMATCH: "the rules expect another way of reading",
    _R.PROFILE_REPOSITORY_MISMATCH: "the rules belong to another repository",
    _R.PROFILE_NOT_APPLICABLE: "the rules were not in force at that time",
    _R.CHECK_AMBIGUITY: "a check's result cannot be read one way only",
    _R.WORKFLOW_AMBIGUITY: (
        "a workflow was cancelled or did not pass, but no check shows it, so another "
        "run may have replaced it"
    ),
    _R.STATUS_AMBIGUITY: "a commit status cannot be read one way only",
    _R.REVIEW_AMBIGUITY: "a review's effect cannot be read one way only",
    _R.REQUESTED_REVIEWER_AMBIGUITY: "the requested reviewers are unclear",
    _R.NO_CHECKS_REPORTED: "no check has reported, so nothing shows that it works",
    _R.PR_CLOSED: "the pull request is closed",
    _R.PR_DRAFT: "the pull request is a draft",
    _R.REQUIRED_CHECK_MISSING: "a required check has not reported",
    _R.REQUIRED_CHECK_PENDING: "a required check is still running",
    _R.REQUIRED_CHECK_UNSUCCESSFUL: "a required check did not pass",
    _R.WORKFLOW_NOT_FINISHED: "a workflow has not finished or waits for approval",
    _R.WORKFLOW_FAILED_TO_START: "a workflow failed before any check started",
    _R.REQUIRED_STATUS_MISSING: "a required commit status has not reported",
    _R.REQUIRED_STATUS_PENDING: "a required commit status is pending",
    _R.REQUIRED_STATUS_FAILURE: "a required commit status failed",
    _R.REQUIRED_STATUS_ERROR: "a required commit status had an error",
    _R.CURRENT_HEAD_CHANGES_REQUESTED: "a reviewer asked for changes",
}
# These doubts concern one kind of fact. Any other doubt concerns the whole reading, and
# then nothing that was read is certain.
_DOUBTS_ABOUT_ONE_KIND: Final = frozenset(
    {
        _R.CHECK_AMBIGUITY,
        _R.WORKFLOW_AMBIGUITY,
        _R.STATUS_AMBIGUITY,
        _R.REVIEW_AMBIGUITY,
        _R.NO_CHECKS_REPORTED,
    }
)


@dataclass(frozen=True, slots=True)
class PublicAssessmentResult:
    """One answer, or the reason why the evidence could not be read.

    `certain` names blockers that are known although the answer is `cannot tell`. Only the
    texts for people show it: it is no reason for the answer, so the JSON leaves it out.
    The same goes for the four fields after it. `skipped` counts the checks that only
    count as passed, and `too_many_requests` is set when no wait can ever be enough.
    """

    target: RepositoryTarget
    rules: str
    assessment: PreparednessAssessment | None = None
    assessment_id: str | None = None
    failure: PreparednessReasonCode | None = None
    failure_detail: str | None = None
    retry_at: datetime | None = None
    certain: tuple[PreparednessReasonCode, ...] = ()
    worth_knowing: tuple[str, ...] = ()
    skipped: int = 0
    too_many_requests: int | None = None
    merged: bool = False

    @property
    def answer(self) -> str:
        if self.assessment is None:
            return ANSWERS[PreparednessVerdict.INDETERMINATE]
        return ANSWERS[self.assessment.verdict]

    def as_mapping(self) -> dict[str, object]:
        codes = (
            self.assessment.reason_codes
            if self.assessment is not None
            else (self.failure,)
            if self.failure is not None
            else ()
        )
        output: dict[str, object] = {
            "answer": self.answer,
            "reasons": [
                {"code": code.value, "meaning": REASON_MEANINGS[code]} for code in codes
            ],
            "repository": self.target.full_name,
            "pull_request_number": self.target.pull_number,
            "rules": self.rules,
            "saved": self.assessment is not None,
        }
        if self.assessment is not None:
            summary = cast(Mapping[str, object], self.assessment.evidence_summary)
            output |= {
                "head_sha": self.assessment.identity.head_sha,
                "assessment_id": self.assessment_id,
                "evidence_read_at": self.assessment.evidence_sealed_at.isoformat(),
                "checks": _outcomes(summary["required_checks"], "check_name"),
                "statuses": _outcomes(
                    summary["required_commit_statuses"], "context_key"
                ),
            }
        if self.failure_detail is not None:
            output["detail"] = self.failure_detail
        if self.retry_at is not None:
            output["retry_at"] = self.retry_at.isoformat()
        return output


class PublicPullRequestAssessmentService:
    """Read, judge and save one public pull request.

    Without named requirements the rule is that everything which reported on the
    current commit must have passed. That rule cannot notice a check which never
    reported, because anonymous readers cannot see a repository's required checks.
    """

    def __init__(
        self,
        *,
        pipeline: DeterministicPreparednessPipeline,
        unit_of_work_factory: UnitOfWorkFactory,
        envelope_factory: EnvelopeFactory,
        clock: Clock,
        before_commit: Callable[[], None] = lambda: None,
        signed_in: bool = False,
    ) -> None:
        self._signed_in = signed_in
        self._clock = clock
        self._pipeline = pipeline
        self._unit_of_work_factory = unit_of_work_factory
        self._envelope_factory = envelope_factory
        self._before_commit = before_commit

    def assess(
        self,
        target: RepositoryTarget,
        *,
        required_checks: Sequence[RequiredCheck] = (),
        required_statuses: Sequence[RequiredStatus] = (),
    ) -> PublicAssessmentResult:
        named = bool(required_checks or required_statuses)
        rules = "named requirements" if named else "everything that reported"
        try:
            acquired = self._pipeline.acquire_for_completion(target)
        except CoherentAcquisitionFailure as exc:
            return PublicAssessmentResult(
                target,
                rules,
                failure=exc.reason,
                failure_detail=str(exc),
                retry_at=_retry_at(exc, self._clock.now()),
                too_many_requests=(
                    None if self._signed_in else _more_than_the_limit(exc)
                ),
            )
        except CanonicalizationError:
            return PublicAssessmentResult(
                target,
                rules,
                failure=PreparednessReasonCode.EVIDENCE_MALFORMED_RESPONSE,
            )
        view = acquired.view
        if not named:
            required_checks = [
                RequiredCheck(run.producer_app_id, run.check_name)
                for run in view.check_runs
            ]
            required_statuses = [
                RequiredStatus(status.context) for status in view.commit_statuses
            ]
        # Naming the same requirement twice is not a mistake worth refusing.
        required_checks = tuple(set(required_checks))
        required_statuses = tuple(
            {status.context_key: status for status in required_statuses}.values()
        )
        anchor = view.anchor
        with self._unit_of_work_factory() as unit:
            outcome = self._pipeline.persist_acquired(
                unit=unit,
                acquired=acquired,
                expected_identity=PullRequestIdentity(
                    repository_id=anchor.repository_id,
                    pull_request_id=anchor.pull_request_id,
                    pull_number=anchor.pull_number,
                    head_sha=anchor.head_sha,
                    base_repository_id=anchor.base_repository_id,
                    base_ref=anchor.base_ref,
                    base_sha=anchor.base_sha,
                ),
                profile_reference=self._save_rules(
                    unit, view, required_checks, required_statuses, named=named
                ),
            )
            # From here on the answer can be saved, so it must also be told.
            self._before_commit()
            unit.commit()
        return PublicAssessmentResult(
            target,
            rules,
            assessment=outcome.assessment,
            assessment_id=outcome.assessment_id,
            certain=_certain_blockers(outcome.assessment, anchor),
            worth_knowing=_worth_knowing(outcome.assessment, acquired),
            skipped=_only_skipped(outcome.assessment, view),
            merged=acquired.merged,
        )

    def _save_rules(
        self,
        unit: ProcessingUnitOfWork,
        view: CoherentAnalysisView,
        checks: Sequence[RequiredCheck],
        statuses: Sequence[RequiredStatus],
        *,
        named: bool,
    ) -> ProfileReference:
        """Save the exact rules once; equal rules always get the same identity."""

        def build(profile_id: UUID) -> PreparednessProfile:
            return PreparednessProfile(
                profile_id=profile_id,
                version=1,
                repository_id=view.anchor.repository_id,
                required_checks=tuple(checks),
                required_statuses=tuple(statuses),
                accepted_check_conclusions=tuple(
                    RECOGNIZED_SUCCESS_LIKE_CHECK_CONCLUSIONS
                ),
                block_on_current_head_changes_requested=True,
                acquisition_configuration=AcquisitionConfigurationIdentity(
                    1, Digest(value=view.acquisition_configuration_digest)
                ),
                effective_from=PROFILE_EFFECTIVE_FROM,
                count_workflows=not named,
            )

        rules = self._envelope_factory(build(PROFILE_NAMESPACE).as_mapping()).digest
        profile = build(uuid5(PROFILE_NAMESPACE, rules.value))
        envelope = self._envelope_factory(profile.as_mapping())
        record_id = PreparednessProfileId(str(profile.profile_id))
        if unit.profiles.get(profile_id=record_id, version=1) is None:
            unit.profiles.insert(
                PreparednessProfileRecord(
                    profile_id=record_id,
                    version=1,
                    repository_id=profile.repository_id,
                    effective_from=profile.effective_from,
                    predecessor_profile_id=None,
                    predecessor_profile_version=None,
                    predecessor_digest=None,
                    payload=envelope.payload,
                    digest=envelope.digest,
                )
            )
        return profile.reference(envelope.digest)


def public_configuration_digest(
    envelope_factory: EnvelopeFactory, *, signed_in: bool = False
) -> Digest:
    """Identify how the evidence was read."""

    return envelope_factory(
        {
            # v2 also reads how each workflow stands.
            "schema": "github-steward/public-acquisition-configuration/v2",
            "access": "token" if signed_in else "anonymous",
            "api_version": API_VERSION,
        }
    ).digest


def _whole_reading_in_doubt(assessment: PreparednessAssessment) -> bool:
    return (
        assessment.verdict is PreparednessVerdict.INDETERMINATE
        and not _DOUBTS_ABOUT_ONE_KIND.issuperset(assessment.reason_codes)
    )


def _worth_knowing(
    assessment: PreparednessAssessment | None, acquired: CoherentAcquisitionResult
) -> tuple[str, ...]:
    """Name facts that change no answer, but that a person would want to hear."""

    if assessment is None or _whole_reading_in_doubt(assessment):
        return ()
    view = acquired.view
    summary = cast(Mapping[str, object], assessment.evidence_summary)
    counted = [
        *_outcomes(summary["required_checks"], "check_name"),
        *_outcomes(summary["required_commit_statuses"], "context_key"),
    ]
    facts = []
    if counted and _only_skipped(assessment, view) == len(counted):
        facts.append("all checks that counted were skipped or neutral; none passed")
    if _R.REVIEW_AMBIGUITY not in assessment.reason_codes and _older_objection(view):
        facts.append("a request for changes on an older commit is still open")
    if acquired.conflict and view.anchor.state == "open":
        facts.append("GitHub reports a merge conflict with the target branch")
    return tuple(facts)


def _only_skipped(
    assessment: PreparednessAssessment | None, view: CoherentAnalysisView
) -> int:
    """Count the checks that count as passed although none of that name succeeded."""

    if assessment is None:
        return 0
    summary = cast(Mapping[str, object], assessment.evidence_summary)
    succeeded = {
        (run.producer_app_id, run.check_name)
        for run in view.check_runs
        if run.conclusion == "success"
    }
    return sum(
        item["outcome"] == "SATISFIED"
        and (item["producer_app_id"], item["check_name"]) not in succeeded
        for item in cast(Sequence[Mapping[str, object]], summary["required_checks"])
    )


def _older_objection(view: CoherentAnalysisView) -> bool:
    """Whether somebody's last word, on any commit, is an objection to an older one."""

    dismissed = {review.dismisses_review_id for review in view.reviews}
    words: dict[int, list[NormalizedReview]] = {}
    for review in view.reviews:
        if review.state in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}:
            words.setdefault(review.reviewer_id, []).append(review)
    for own in words.values():
        times = [review.submitted_at for review in own if review.submitted_at]
        if len(times) < len(own):
            continue  # Without every time, nobody knows which was the last.
        last = [review for review in own if review.submitted_at == max(times)]
        if all(
            review.state == "CHANGES_REQUESTED"
            and review.commit_id not in {None, view.anchor.head_sha}
            and review.review_id not in dismissed
            for review in last
        ):
            return True
    return False


def _more_than_the_limit(exc: CoherentAcquisitionFailure) -> int | None:
    """Say how many requests it takes at least, if a whole hour does not allow them."""

    if exc.reason is not PreparednessReasonCode.EVIDENCE_RATE_LIMITED or not exc.anchor:
        return None
    further_pages = sum(
        max(0, length - 1) // PER_PAGE
        for length in (exc.anchor.changed_files, exc.anchor.commit_count)
    )
    needed = LEAST_REQUESTS + 2 * further_pages
    told = exc.rate_limits.limit if exc.rate_limits else None
    return needed if needed > (told or ANONYMOUS_LIMIT) else None


def _certain_blockers(
    assessment: PreparednessAssessment | None, anchor: PullRequestAnchor
) -> tuple[PreparednessReasonCode, ...]:
    """Name a closed or draft pull request that a doubt keeps out of the reasons."""

    if (
        assessment is None
        or assessment.verdict is not PreparednessVerdict.INDETERMINATE
        or _whole_reading_in_doubt(assessment)
    ):
        return ()
    closed = (_R.PR_CLOSED,) if anchor.state == "closed" else ()
    return (*closed, _R.PR_DRAFT) if anchor.draft else closed


def _retry_at(exc: CoherentAcquisitionFailure, now: datetime) -> datetime | None:
    limits = exc.rate_limits
    if exc.reason is not PreparednessReasonCode.EVIDENCE_RATE_LIMITED or limits is None:
        return None
    try:
        # GitHub's short limit names a wait; only the hourly one is over at the reset.
        # Both can be reached at once, and then the later time counts.
        times = []
        if limits.retry_after_seconds is not None:
            times.append(now + timedelta(seconds=limits.retry_after_seconds))
        if limits.reset_epoch is not None and limits.remaining == 0:
            times.append(datetime.fromtimestamp(limits.reset_epoch, UTC))
        return max(times, default=None)
    except (OverflowError, ValueError, OSError):
        return None


def _outcomes(value: object, name: str) -> list[dict[str, object]]:
    items = cast(Sequence[Mapping[str, object]], value)
    return [{"name": item[name], "outcome": item["outcome"]} for item in items]
