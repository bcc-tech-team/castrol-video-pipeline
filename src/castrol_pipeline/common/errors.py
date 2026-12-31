"""Stage and intake error taxonomy.

Intake rejections (`RejectCode`) are terminal by design: a rejected row is
never repaired in-pipeline, because a repaired row is a row whose output nobody
can explain. Stage errors (`StageErrorCode`) are the retryable half, with two
deliberate exceptions marked below.
"""

from __future__ import annotations

from enum import StrEnum


class RejectCode(StrEnum):
    """Intake rejection reasons. Stable strings — they are stored in the DB."""

    NOT_APPROVED = "NOT_APPROVED"
    FACE_COUNT_NOT_1 = "FACE_COUNT_NOT_1"
    BAD_MIME = "BAD_MIME"
    IMAGE_TOO_SMALL = "IMAGE_TOO_SMALL"
    BAD_PHONE = "BAD_PHONE"
    NAME_TOO_LONG = "NAME_TOO_LONG"
    WORKSHOP_TOO_LONG = "WORKSHOP_TOO_LONG"
    BAD_ADDRESS = "BAD_ADDRESS"
    GENDER_UNSUPPORTED = "GENDER_UNSUPPORTED"
    UNKNOWN_BACKGROUND = "UNKNOWN_BACKGROUND"
    UNKNOWN_OUTFIT = "UNKNOWN_OUTFIT"
    TEST_ROW = "TEST_ROW"
    FETCH_FAILED = "FETCH_FAILED"
    MISSING_FIELD = "MISSING_FIELD"
    #: The export named a language that is not in prep/script.py:LANGUAGES.
    #: Never defaulted to Hindi - that would ship the wrong language silently.
    LANGUAGE_UNSUPPORTED = "LANGUAGE_UNSUPPORTED"


class StageErrorCode(StrEnum):
    VENDOR_TIMEOUT = "VENDOR_TIMEOUT"
    VENDOR_REJECTED = "VENDOR_REJECTED"
    #: The provider failed on ITS side ("500 internal error, please try again
    #: later") - not a verdict on our inputs, so a later attempt can succeed.
    VENDOR_UNAVAILABLE = "VENDOR_UNAVAILABLE"
    #: The provider said "too many requests" (HTTP 429, or 429 in the body).
    #: Not a failure of the run at all: the orchestrator puts the run back
    #: WITHOUT spending an attempt and closes that provider's limiter for a
    #: few seconds. It never fails a run and never reaches `retry_delay_for`.
    VENDOR_THROTTLED = "VENDOR_THROTTLED"
    #: The provider account has no credits left (402 / "Credits insufficient").
    #: Like a throttle it never fails a run: the run goes back without
    #: spending an attempt and every submit to that provider pauses until the
    #: balance covers the queue again (common/health.py).
    VENDOR_OUT_OF_CREDITS = "VENDOR_OUT_OF_CREDITS"
    BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"
    ASSET_MISSING = "ASSET_MISSING"
    FFMPEG_FAILED = "FFMPEG_FAILED"
    CHECK_FAILED = "CHECK_FAILED"
    DELIVERY_NOT_ACCEPTED = "DELIVERY_NOT_ACCEPTED"
    #: The job's language still has placeholder copy. Terminal, and it stops
    #: holding by itself: approval is in the prep hash (invariant 34), so the
    #: day the client's script lands, these jobs reschedule.
    SCRIPT_NOT_APPROVED = "SCRIPT_NOT_APPROVED"
    #: The video model said the script wrongly in every take it was given.
    #: Terminal and NOT handed to the backup model: the video is held for a
    #: person, who corrects a spelling and retries it.
    SPEECH_CHECK_FAILED = "SPEECH_CHECK_FAILED"
    INTERNAL = "INTERNAL"


#: Codes that must not be retried, read by `orchestrator.retry_delay_for`.
#:
#: BUDGET_EXHAUSTED is a hard stop for the day, not a throttle - retrying it is
#: precisely the bug the budget guard exists to stop.
#:
#: VENDOR_REJECTED means the provider looked at these exact inputs and said no,
#: so the next attempt sends the same bytes to the same filter and gets the same
#: answer. Invariant 18 and the comment in `vendors.py:image_poll` both said so
#: from the start; the policy just never implemented it, and the 2026-09-22
#: rehearsal measured the consequence - all 57 injected content-safety
#: rejections carried `attempts = 3`. The wasted money is small because failed
#: calls are refunded (invariant 24), but `vendor_usage` is deliberately NOT
#: refund-adjusted, so each rejection burned three reservations against the
#: daily cap instead of one. A person overrides this with
#: `castrol run <ref> --retry` (invariant 34), which is the decision that
#: retrying a rejection actually requires.
#:
#: DELIVERY_NOT_ACCEPTED is deliberately NOT here. See invariant 14: the client
#: webhook has no failure channel, `webhook_accepted()` fails CLOSED on anything
#: it cannot read, and the retry re-POSTing an identical {phone, videoLink} is
#: the entire point - the client stores it idempotently, and a missed delivery
#: is a video a mechanic never gets.
#:
#: VENDOR_UNAVAILABLE is deliberately NOT here either. Until 2026-10-23 a
#: provider-side 5xx on a finished task was raised as VENDOR_REJECTED, so a
#: provider outage read as a verdict on our inputs: Batch 1 lost 188 of 297
#: renders to "500 internal error, please try again later" in three bursts,
#: every one terminal, and the panel told the client each PHOTO had been
#: rejected. The provider's own message says to try again; the retry policy now
#: does, on its own long budget (`orchestrator.unavailable_delay`), and once
#: that is spent the failure releases itself later up to a lifetime cap
#: (`orchestrator.failure_decision`, invariant 34).
TERMINAL_STAGE_ERRORS: frozenset[StageErrorCode] = frozenset(
    {
        StageErrorCode.BUDGET_EXHAUSTED,
        StageErrorCode.VENDOR_REJECTED,
        StageErrorCode.SCRIPT_NOT_APPROVED,
        StageErrorCode.SPEECH_CHECK_FAILED,
    }
)


class PipelineError(Exception):
    """Base for errors that carry a taxonomy code."""

    code: StageErrorCode = StageErrorCode.INTERNAL

    def __init__(self, message: str, *, code: StageErrorCode | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code

    @property
    def is_terminal(self) -> bool:
        return self.code in TERMINAL_STAGE_ERRORS


class StageFailure(PipelineError):
    """A stage failed. The orchestrator decides whether it retries."""


class BudgetExhausted(PipelineError):
    code = StageErrorCode.BUDGET_EXHAUSTED


class VendorRejected(PipelineError):
    code = StageErrorCode.VENDOR_REJECTED


class VendorTimeout(PipelineError):
    code = StageErrorCode.VENDOR_TIMEOUT


class VendorUnavailable(PipelineError):
    code = StageErrorCode.VENDOR_UNAVAILABLE


class VendorThrottled(PipelineError):
    """A 429. The request was refused before it was looked at, so nothing
    landed and nothing was billed - which is what makes it safe to send again
    (invariant 13 is about a submit that MAY have landed; this one did not)."""

    code = StageErrorCode.VENDOR_THROTTLED


class VendorOutOfCredits(PipelineError):
    """The account cannot pay for this call. Refused before anything was made."""

    code = StageErrorCode.VENDOR_OUT_OF_CREDITS


class AssetMissing(PipelineError):
    code = StageErrorCode.ASSET_MISSING
