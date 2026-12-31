"""Runtime configuration. Every endpoint, key and pinned id comes from env.

Nothing here has a fallback that would let a missing value pass silently as a
default. Vendor fields are optional at import time only so that the non-vendor
half of the pipeline (intake, prep, orchestration with stubs) runs without
provider credentials; `require()` is what turns absence into a loud failure at
the point of use.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class MissingConfig(RuntimeError):
    """A required setting was not present in the environment."""


def speaks_script(model_id: str) -> bool:
    """Whether this video model makes the voice itself, rather than following
    a recording. `mock:` ids answer for the model they stand in for."""
    return model_id.removeprefix("mock:").lower().startswith("muse/")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # ------------------------------------------------------------- runtime --
    environment: Literal["dev", "staging", "prod"] = "dev"
    log_level: str = "INFO"

    # ------------------------------------------------------------ supabase --
    # New-style API keys only. The legacy anon / service_role JWT keys are
    # deprecated and were never issued to this project (created after
    # 01 Nov 2025). Both stay None for the pipeline: intake, workers, poller and
    # reporter talk to Postgres directly via supabase_db_url and use no API key
    # at all. The secret key is an admin-panel concern.
    supabase_url: str | None = None
    supabase_secret_key: str | None = None       # sb_secret_..., backend only
    supabase_publishable_key: str | None = None  # sb_publishable_..., browser-safe
    supabase_db_url: str | None = None

    # ----------------------------------------------------------------- aws --
    aws_region: str = "ap-south-1"
    aws_access_key_id: str | None = None
    aws_secret_access_key: str | None = None
    s3_bucket: str | None = None
    s3_prefix: str = "castrol/"
    cdn_base_url: str | None = None

    # "local" writes under local_storage_dir instead of S3, so the pipeline
    # can be driven end-to-end without AWS credentials.
    storage_backend: Literal["s3", "local"] = "local"
    local_storage_dir: str = "out/storage"

    # ------------------------------------------------------ client interface --
    client_export_url: str | None = None
    client_export_api_key: str | None = None
    client_webhook_url: str | None = None
    client_webhook_api_key: str | None = None

    # The export timestamp format is PINNED, never inferred. A wrong format
    # silently shifts the pull window; the raw string is stored so a bad parse
    # can be redone without re-pulling.
    # Confirmed 2026-09-08: the feed sends ISO 8601 with an explicit Z
    # (2026-09-07T10:13:49.681Z), not the naive dd-MM string first assumed.
    # "iso8601" names the standard rather than restating its pattern; it is
    # still pinned here and still never inferred from the data.
    export_timestamp_format: str = "iso8601"
    # Only applies to a naive format. ISO values carry their own offset.
    export_timezone: str = "Asia/Kolkata"
    # The export column naming the language the voice speaks. The client has
    # not named it yet, so it is a setting rather than a guess baked into code.
    # Absent or blank is Hindi - every row before multilingual was.
    export_language_column: str = "language"

    # ----------------------------------------------------------- ai provider --
    # Stage B (image) goes through the image provider, stage C (video) through
    # the video provider, and stage A (audio) direct to the voice provider —
    # the one deliberate exception, because the image+video gateway
    # intersection has no voice-cloning Hindi lane.
    #
    # Field names are the ROLE; `validation_alias` carries the env var name,
    # which is a deployment contract and does not change. Keep the two
    # decoupled: renaming a field must never rename what `.env` has to say.
    # `require()` reports the alias, so a missing value still names the exact
    # variable to set.
    image_api_key: str | None = Field(default=None, validation_alias="APIMART_API_KEY")
    image_base_url: str | None = Field(
        default=None, validation_alias="APIMART_BASE_URL"
    )
    image_edit_resolution: str = "2K"

    video_api_key: str | None = Field(default=None, validation_alias="KIE_API_KEY")
    video_base_url: str | None = Field(default=None, validation_alias="KIE_BASE_URL")

    voice_api_key: str | None = Field(default=None, validation_alias="CARTESIA_API_KEY")
    tts_base_url: str | None = None
    voice_api_version: str = Field(
        default="2026-05-11", validation_alias="CARTESIA_VERSION"
    )

    tts_model_id: str = "sonic-3.6"
    tts_voice_id: str | None = None
    image_edit_model_id: str = "gpt-image-2"
    # The speaking model (2026-12-31, approved by the client): it makes the
    # voice and the lips together from the script and a voice sample.
    video_model_id: str = "muse/video-2-0"
    # What makes the video when the speaking model refuses a job or keeps
    # failing on it: the avatar model, over the recorded voice. Empty means no
    # backup, and the job fails for a person instead.
    video_backup_model_id: str = "kling/ai-avatar-standard"
    # Which clip per language the voice is copied from (s3.voice_sample_key).
    # v2 (2026-12-31): the Hindi and Telugu clips of v1 spoke the product line
    # itself, which is the line the model then stumbled on.
    voice_sample_version: str = "v2"
    # How many times each half of a spoken video may be made before a video
    # whose words are still wrong is held for a person. ~$0.45 a take.
    speech_max_takes: int = Field(default=3, ge=1)
    # Parts downloaded, transcribed and checked at once, beside the polling.
    speech_check_workers: int = Field(default=4, ge=1)
    # Spells names, workshops and places in local script, on the image
    # provider's account (prep/spoken_forms.py).
    text_model_id: str = "claude-sonnet-5-6"
    lipsync_repair_model_id: str | None = None


    # -------------------------------------------------------------- pipeline --
    # v2 (2026-09-22): same words, punctuation for pauses in the middle block.
    # In the prep hash, so bumping regenerates audio and video on open jobs.
    script_version: str = "v2"
    normalise_rules_version: str = "v1"
    # v2 (2026-09-14): the new uniforms dropped the cap and the sleeve logo, and
    # the chest panel now reads "Castrol" alone. IMAGE_PROMPT's preserve clause
    # used to name all four marks, so it was asking the model to keep branding
    # the garment no longer has — which is how a garbled sleeve patch got
    # invented. Bumping is what makes an open job regenerate instead of skip:
    # unlike the avatar prompt (invariant 30) this one is hashed by version.
    # v3 (2026-09-16): naturalness. "carry over their facial hair" named the
    # feature without asking for its structure, and a bearded mechanic came
    # back with a beard-shaped mass rather than a beard. The prompt now asks
    # for the outline, edge, density, patchiness and grey by name, for skin
    # with its own texture, and blocks smoothing and tidying in the constrain
    # half. Bumping is what makes an open job regenerate instead of skip.
    image_prompt_version: str = "v4"
    # v2: full-width band, address and phone on one contact line, fixed rect
    # with the type scaled to fit. In the composite input_hash, so bumping it
    # re-renders and re-burns every open job. That is free — the composite
    # stage is local ffmpeg only.
    # v3 (2026-09-10): not a card change. The composite now TRIMS the video to
    # the audio stream, cutting the ~1.9s silent tail kling-avatar-v2 returns
    # after the speech ends. This version covers the composite OUTPUT, not just
    # the card artwork, so anything that changes what composite emits bumps it.
    # v4 (2026-09-15): the same fixed rect moved DOWN to 72.27%-87.00%, and
    # nothing else changed. The avatar prompt parks the hands at belt height,
    # which is where the old top edge sat — it cut across the fingers. A
    # content-driven height was tried and rejected; the rect stays fixed and the
    # type stays scale-to-fit.
    #
    # The card's PHONE moved to card_phone_e164 the same day. That is not a
    # version bump: the phone value is inside `media.card_payload`, which is
    # already in the composite input_hash, so a job whose number actually
    # changes re-burns on its own. This version is for what the hash cannot see.
    card_template_version: str = "v4"

    # Unread: audio is synchronous and runs one at a time on the cycle's
    # thread, so its concurrency is the thread count.
    max_concurrency_audio: int = 4
    # Enforced since 2026-11-20 (common/pacing.py:in_flight_cap). Both were
    # declared and never read before then. Video is bounded by the provider's
    # ~100+ concurrent tasks per account and by its 500 rate climbing with
    # load; image so a 500-job intake is not 500 edits in flight at once.
    # 0 means uncapped.
    max_concurrency_image: int = Field(default=40, ge=0)
    max_concurrency_video: int = Field(default=60, ge=0)

    # Requests per provider in any rolling `provider_window_s`, submit and poll
    # together (common/pacing.py). The video provider answers >20 per 10s with
    # a 429; 15 leaves a margin. The other two have no measured limit, and
    # these values are far above what either has ever been asked for.
    video_requests_per_window: int = Field(default=15, ge=1)
    image_requests_per_window: int = Field(default=15, ge=1)
    voice_requests_per_window: int = Field(default=10, ge=1)
    provider_window_s: float = Field(default=10.0, gt=0)
    # After a 429, nothing goes to that provider for this long.
    throttle_backoff_s: float = Field(default=15.0, ge=0)
    # How long a submit or a poll waits for a request slot before giving up
    # for this tick. Short: the loop has other work, and it comes back.
    provider_slot_wait_s: float = Field(default=2.0, ge=0)
    # The least time between two polls of the SAME task. A render takes 8-20
    # minutes, so checking each one every minute costs 60 tasks one request a
    # second - two thirds of the video budget - and loses at most a minute.
    video_poll_interval_s: float = Field(default=60.0, ge=0)
    image_poll_interval_s: float = Field(default=20.0, ge=0)
    stage_max_attempts: int = Field(default=3, ge=1)

    # ------------------------------------------------------- self-retry --
    # A provider-side 500 (VENDOR_UNAVAILABLE) gets its own, longer budget.
    # Failed renders refund (invariant 24), so the money is not at stake, but
    # every attempt is a `vendor_usage` reservation, so it stays bounded.
    # Backoff in seconds per attempt, the last value repeating:
    # 1, 2, 4, 8, 15, then 30 minutes: 12 attempts, 3.5 hours of backoff.
    unavailable_max_attempts: int = Field(default=12, ge=1)
    unavailable_backoff_s: str = "60,120,240,480,900,1800"
    # When those run out the failure holds for this long, then releases itself
    # with a fresh run (orchestrator.failure_decision) - until the attempts
    # summed over every run of that stage at those inputs reach the lifetime
    # cap. Past that it is a person's call, and an alert says so.
    unavailable_release_after_s: int = Field(default=1800, ge=0)
    unavailable_lifetime_attempts: int = Field(default=24, ge=1)

    # The outage pause (common/health.py). Judged on the last `outage_window`
    # render outcomes no older than `outage_max_age_s`; pauses when at least
    # `outage_fail_share` of them were provider 500s.
    outage_window: int = Field(default=30, ge=1)
    outage_min_samples: int = Field(default=20, ge=1)
    outage_max_age_s: float = Field(default=1200, gt=0)
    outage_fail_share: float = Field(default=0.9, gt=0, le=1)
    outage_pause_s: float = Field(default=300, ge=0)
    outage_max_pause_s: float = Field(default=1800, ge=0)
    outage_probes: int = Field(default=2, ge=1)

    # ---------------------------------------------------------- alerts --
    # Where an alert goes beyond its `alert.<kind>` event (common/alerts.py).
    # "events" is the only channel so far: the owner has not chosen one.
    alert_channel: str = "events"
    # The same alert (same dedupe key) is said at most once in this window.
    alert_repeat_s: int = Field(default=21600, ge=0)
    # An outage pause older than this is an alert.
    alert_outage_minutes: float = Field(default=60, gt=0)

    # While paused for credits, how often the balance endpoint is asked.
    credits_recheck_s: float = Field(default=300, ge=1)
    # Render length assumed for a job whose audio is not made yet, when
    # pricing the queue against the balance. The real script runs 26-30s.
    render_seconds_estimate: float = Field(default=30, gt=0)

    # Seconds a row may sit in `claimed` before the reaper returns it to
    # `pending`. A worker OOM without this parks a job forever.
    stage_claim_timeout_s: int = 900

    # Stub mode swaps every vendor-calling stage for a deterministic fake.
    # This is what makes the orchestrator provable without spending money.
    use_stub_stages: bool = False

    # The rehearsal mode. `mock` runs the REAL free stages (prep, composite,
    # checks, publish, deliver) and fakes only the three paid ones, so a dry
    # run pulls the client's real export and burns the real card, and spends
    # nothing. See stages/mocks.py for the guards that keep it from mixing
    # with a real run. `stub` is the same as USE_STUB_STAGES=true.
    stage_mode: Literal["real", "stub", "mock"] = "real"

    #: Which jobs a mock run fails, and how: "stage:CODE:percent,...", e.g.
    #: "image:VENDOR_REJECTED:10,video:VENDOR_TIMEOUT:5,audio:TRANSIENT:10".
    #: Picked by a hash of the job id, so a re-run fails the same jobs.
    mock_failures: str = ""
    #: How long a mock image / video "renders" before its poll returns.
    mock_image_seconds: int = 20
    mock_video_seconds: int = 120
    #: The mock video provider's own rate limit, enforced the way the real one
    #: does it: more than this many requests in any `provider_window_s` gets a
    #: 429. Every request it sees is logged, so a rehearsal can prove the
    #: pipeline never went over.
    mock_provider_limit: int = 20
    #: Stretches, in seconds since the process started, during which the mock
    #: video provider answers EVERY request with a 429: "300-420,900-960".
    mock_throttle_windows: str = ""
    #: Stretches during which the mock video provider is out of credits: every
    #: submit answers 402 and the balance reads zero.
    mock_no_credits_windows: str = ""
    #: Percent of mock render ATTEMPTS that fail as a provider-side 500 -
    #: per attempt, not per job, so a retry can succeed, as the real ones did.
    mock_render_500_percent: int = Field(default=0, ge=0, le=100)
    #: Stretches during which EVERY mock render fails with a 500: an outage.
    mock_outage_windows: str = ""
    #: Percent of mock spoken PARTS that say the script wrongly. Per take, so
    #: making the part again can fix it, as it did for the real ones.
    mock_bad_speech_percent: int = Field(default=0, ge=0, le=100)

    # The deliver stage POSTs a real URL to the client's real webhook, which is
    # the one irreversible action in the pipeline. It stays OFF and logs what it
    # would have sent until the client confirms the contract — an accidental
    # POST during prototyping reaches mechanics over WhatsApp.
    delivery_enabled: bool = False

    # Lets prep fill a language whose script is still a placeholder
    # (`Language.approved` is False). For test renders by hand ONLY - set on
    # the worker, it sends draft copy to real mechanics. Not in the prep hash:
    # it decides whether a job may run, never what the job says.
    allow_placeholder_scripts: bool = False

    #: Seconds an in-flight vendor task may run before the poller fails it.
    #: The video provider has been seen at 20 minutes; 2h is a ceiling, not an
    #: expectation.
    #: Without it a lost task sits `running` forever and never reports.
    #:
    #: Raised 90m -> 2h on 2026-09-15, ahead of the first real batch. Failing a
    #: task the vendor is still working on is the expensive mistake in both
    #: directions: the render is already paid for (cost is recorded at SUBMIT,
    #: invariant 24) and the retry pays for it a second time. Waiting longer on
    #: a genuinely dead task costs nothing but wall clock, and the cycle has 8h
    #: of that. Still well inside the deadline, so a hung task cannot outlive
    #: the run that submitted it.
    vendor_task_timeout_s: int = 7200

    @property
    def effective_stage_mode(self) -> str:
        """USE_STUB_STAGES predates STAGE_MODE and still means stub."""
        return "stub" if self.use_stub_stages else self.stage_mode

    @property
    def video_speaks_script(self) -> bool:
        """Whether the main video model speaks the script itself.

        Derived from the model id for the same reason as `video_is_pro`: it
        decides which request is sent, so nothing may disagree with it.
        """
        return speaks_script(self.video_model_id)

    @property
    def video_is_pro(self) -> bool:
        """Whether the avatar model actually being submitted is the pro variant.

        DERIVED from `video_model_id`, never configured alongside it. This used
        to be an independent `VIDEO_USE_PRO` flag, and nothing coupled the two:
        the flag drove the cost reservation and the input_hash while the model
        id alone decided what was sent. Either could be set without the other,
        and one of those directions is silent and expensive — pointing
        VIDEO_MODEL_ID at `kling/ai-avatar-pro` without the flag billed the
        run at the standard rate and under-reserved 2x on the ONLY expensive
        step, which is exactly the hole the budget cap exists to close.

        The model id is the single source of truth because it is the thing
        that leaves the process. Cost cannot disagree with what was submitted.
        """
        return "pro" in (self.video_model_id or "").lower()

    def require(self, name: str) -> str:
        """Return a setting, or fail loudly naming the env var to set.

        The env var is the field's `validation_alias` where it has one, and
        the upper-cased field name otherwise. Deriving it from the field name
        alone would name a variable that does not exist for every aliased
        field, sending whoever hits this to edit the wrong line of `.env`.
        """
        value = getattr(self, name, None)
        if value is None or value == "":
            field = type(self).model_fields.get(name)
            alias = getattr(field, "validation_alias", None) if field else None
            env_var = alias if isinstance(alias, str) else name.upper()
            raise MissingConfig(
                f"{env_var} is not set. Add it to .env — see .env.example."
            )
        return str(value)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
