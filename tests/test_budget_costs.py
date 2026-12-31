"""Cost estimation is a billing input, so the rounding is worth pinning.

The avatar step is 93-96% of per-video spend and bills per output second, so
an estimate that rounds the wrong way under-reserves against the daily cap on
exactly the call that matters.
"""

from decimal import Decimal

from castrol_pipeline.common.budget import (
    USD_PER_VIDEO_SECOND_SPEAKING,
    USD_PER_VIDEO_SECOND_STANDARD,
    tts_cost_usd,
    video_cost_usd,
)

AVATAR = "kling/ai-avatar-standard"


class TestVideoCost:
    """What is pinned here is the ROUNDING, not the rate.

    The rate is a provider fact that moves when the provider moves — it went
    from 0.04 to 0.036 on 2026-09-15 — so these read it from the module rather
    than restating it. A test that hardcodes the rate fails on a correct rate
    change and says nothing about the behaviour it was written to protect.
    """

    def test_whole_seconds(self):
        assert video_cost_usd(35, AVATAR) == USD_PER_VIDEO_SECOND_STANDARD * 35

    def test_fractional_seconds_ceil(self):
        # Regression: Decimal floor division truncates toward zero, so the
        # -(-x // 1) idiom returned 34 here and under-reserved by a second.
        assert video_cost_usd(34.2, AVATAR) == USD_PER_VIDEO_SECOND_STANDARD * 35
        assert video_cost_usd(34.0001, AVATAR) == USD_PER_VIDEO_SECOND_STANDARD * 35

    def test_pro_is_double(self):
        assert video_cost_usd(35, "kling/ai-avatar-pro") == video_cost_usd(35, AVATAR) * 2

    def test_the_speaking_model_has_its_own_rate(self):
        assert video_cost_usd(28.6, "muse/video-2-0") == USD_PER_VIDEO_SECOND_SPEAKING * 29
        assert USD_PER_VIDEO_SECOND_SPEAKING < USD_PER_VIDEO_SECOND_STANDARD

    def test_never_under_estimates(self):
        for tenths in range(1, 600):
            seconds = tenths / 10
            assert video_cost_usd(seconds, AVATAR) >= (
                USD_PER_VIDEO_SECOND_STANDARD * Decimal(str(seconds))
            )


class TestTtsCost:
    """The voice provider bills 1 credit per CHARACTER, 100K credits per $5.

    Per character, with no block rounding. An earlier model here ceiled to
    $0.10 per 1000 chars — that figure came from another stack's internal
    credit conversion and overstated TTS by 2x on a real ~450 char script.
    """

    def test_per_character(self):
        assert tts_cost_usd(1000) == Decimal("0.05")
        assert tts_cost_usd(500) == Decimal("0.025")

    def test_does_not_round_to_a_block(self):
        # 1001 chars costs one character more than 1000, not twice as much.
        assert tts_cost_usd(1001) > tts_cost_usd(1000)
        assert tts_cost_usd(1001) < tts_cost_usd(1000) * 2

    def test_empty_is_free(self):
        assert tts_cost_usd(0) == Decimal("0")

    def test_matches_the_measured_per_second_rate(self):
        # The README quotes audio at $0.000886/s of runtime, derived from a
        # 443-char script that produced 25.0s. Keep the two in step.
        assert tts_cost_usd(443) / Decimal("25.0") == Decimal("0.000886")

    def test_is_a_rounding_error_next_to_video(self):
        # A ~450 char script against 25s of avatar: TTS must stay ~2%, not the
        # ~7% the old model implied. If this flips, the cost docs are wrong.
        share = tts_cost_usd(450) / (tts_cost_usd(450) + video_cost_usd(25, AVATAR))
        assert share < Decimal("0.03")
