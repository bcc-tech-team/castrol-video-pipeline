"""The only path to a paid vendor.

Every outbound paid call goes through `reserve()`. It calls the Postgres
function `reserve_vendor_call()` and refuses on `false`. No stage may reach a
vendor by any other route — this is the only thing between a retry bug and a
real bill.

Fails closed by construction: a vendor with no `vendor_limits` row is denied,
and so is a vendor whose row is disabled or whose cap is spent.
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from contextlib import contextmanager
from decimal import Decimal

from ..config import speaks_script
from .db import fetch_one
from .errors import BudgetExhausted
from .logging import get_logger

log = get_logger(__name__)

#: Budget keys are per logical stage, not per provider account, so one stage
#: looping cannot consume the whole day's spend. These MUST match the `vendor`
#: column in vendor_limits exactly — a name that is not a row there is an
#: unknown vendor, and reserve_vendor_call denies it. That is the correct
#: failure direction, but it fails the whole stage, so keep them in sync.
VENDOR_TTS = "tts"  # voice provider, direct API — billed per 1000 chars, ceiled
VENDOR_IMAGE = "apimart_image"  # gpt-image-2-max — billed per call
VENDOR_VIDEO = "kie_video"  # every video model — billed PER OUTPUT SECOND
VENDOR_TEXT = "apimart_text"  # local-script spellings at prep — billed per token

#: Provider rates in USD, used to turn a stage's known inputs into the
#: reservation. Rates are checked into code rather than config because getting
#: one wrong under-reserves silently; a change should be a reviewed diff.
#: Confirmed against the provider dashboards on 07 Sep 2026; the video rates
#: corrected on 15 Sep 2026.
#:
#: The video rates were 0.04 and 0.08, which over-reserved by 11.1% against the
#: real ones. Safe in direction — a daily cap trips early rather than late — but
#: `job_costs` is what we reconcile against the vendor invoice and what a client
#: quote is built from, and a number that is knowingly 11% wrong in the
#: forgiving direction is still a number nobody can use. `docs/COST_PER_VIDEO.md`
#: holds the full tables.
USD_PER_IMAGE_2K = Decimal("0.014")               # image provider, gpt-image-2 @ 2K
#: The avatar rates rose ~30% in November 2026: 0.036 became 0.05, measured
#: 2026-12-23 from the provider's own `creditsConsumed` (~10 credits a second).
#: Pro was not measured; it is kept at twice standard.
USD_PER_VIDEO_SECOND_SPEAKING = Decimal("0.03")   # muse/video-2-0, 6 credits
USD_PER_VIDEO_SECOND_STANDARD = Decimal("0.05")   # kling/ai-avatar-standard
USD_PER_VIDEO_SECOND_PRO = Decimal("0.10")        # kling/ai-avatar-pro

#: One spelling request, rounded UP from ~400 tokens in and ~150 out. At most
#: one per job, and none for a name, workshop and place already seen.
USD_PER_TEXT_CALL = Decimal("0.005")
#: Transcribing one ~15s part for the speech check, rounded UP.
USD_PER_TRANSCRIPT = Decimal("0.005")

#: The video provider reports its balance in its own credits. It publishes the
#: speaking model as "6 credits ($0.03)" a second, which is 200 per USD. The
#: earlier 207 was derived from a rate that turned out to be slightly low.
VIDEO_CREDITS_PER_USD = Decimal("200")

#: The voice provider bills 1 credit per CHARACTER, 100K credits per $5. Per character,
#: not per block: there is no kilochar rounding to apply. An earlier $0.10 per
#: 1000 chars figure came from another stack's internal credit conversion and
#: overstated TTS by 2x.
USD_PER_TTS_CHAR = Decimal("0.00005")


def reserve(
    vendor: str,
    cost_usd: float | Decimal = 0,
    seconds: float | Decimal = 0,
) -> bool:
    """Atomically reserve one call against today's caps. True if allowed.

    `cost_usd` is the ESTIMATED provider cost of the call about to be made.
    For per-second vendors it must be derived from a probed audio duration —
    `vendor_limits.require_cost_estimate` makes a zero estimate a refusal,
    because a failed probe is exactly when spend runs away unnoticed.
    """
    row = fetch_one(
        "SELECT reserve_vendor_call(%(vendor)s, %(cost_usd)s, %(seconds)s) AS allowed;",
        {
            "vendor": vendor,
            "cost_usd": Decimal(str(cost_usd)),
            "seconds": Decimal(str(seconds)),
        },
    )
    allowed = bool(row and row.get("allowed"))
    log.info(
        "budget.reserve",
        vendor=vendor,
        cost_usd=float(cost_usd),
        seconds=float(seconds),
        allowed=allowed,
    )
    return allowed


@contextmanager
def vendor_call(
    vendor: str,
    cost_usd: float | Decimal = 0,
    seconds: float | Decimal = 0,
) -> Iterator[None]:
    """Guard a vendor call. Raises BudgetExhausted instead of calling out.

    The reservation is taken BEFORE the call and is not released if the call
    fails. That is deliberate: a failed paid call usually still costs money, and
    a budget that refunds on error is a budget a retry loop can walk straight
    through.
    """
    if not reserve(vendor, cost_usd, seconds):
        raise BudgetExhausted(
            f"Daily budget for {vendor} is exhausted, disabled, or unconfigured. "
            "This is a hard stop for the day, not a throttle."
        )
    yield


def video_rate_usd(model_id: str) -> Decimal:
    """USD per output second, from the model id that is actually submitted."""
    if speaks_script(model_id):
        return USD_PER_VIDEO_SECOND_SPEAKING
    return USD_PER_VIDEO_SECOND_PRO if "pro" in model_id.lower() else USD_PER_VIDEO_SECOND_STANDARD


def video_cost_usd(duration_seconds: float, model_id: str) -> Decimal:
    """Estimated cost of one render. Duration ceils to whole seconds.

    Never call this with a duration that was not probed from the actual audio.

    Note `math.ceil`, not the `-(-x // 1)` idiom: Decimal floor division
    TRUNCATES toward zero rather than flooring, so that idiom silently rounds
    34.2s down to 34 and under-reserves on the most expensive step in the
    pipeline. Ints floor and would have been fine; Decimals are not.
    """
    return video_rate_usd(model_id) * Decimal(math.ceil(Decimal(str(duration_seconds))))


def tts_cost_usd(char_count: int) -> Decimal:
    """Estimated TTS cost. Per character, no block rounding.

    Count the characters actually SENT to the provider — the spoken text after
    pronunciation overrides, not the display text. They differ.
    """
    return USD_PER_TTS_CHAR * Decimal(max(0, char_count))


def image_cost_usd(images: int = 1) -> Decimal:
    return USD_PER_IMAGE_2K * Decimal(max(1, images))
