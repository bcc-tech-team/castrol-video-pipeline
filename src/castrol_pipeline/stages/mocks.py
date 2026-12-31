"""Mock paid stages for the rehearsal: `STAGE_MODE=mock`.

Stub mode fakes all eight stages. This fakes only the three that cost money -
audio, image, video - and leaves prep (bar its spelling call), composite,
checks, publish and deliver REAL. That is the point of a rehearsal: the
client's real export, their real names and addresses on the real card, real
ffmpeg, a real CDN upload - and no provider call, so no spend.

Each mock subclasses the real stage and keeps its `input_hash`, so scheduling,
idempotency and the DAG behave exactly as they will in production. Only `run`
and `poll` are replaced, and neither touches `common/budget.py` or a vendor
key. What they record as `cost_usd` is what the real call WOULD have cost, so
`castrol costs` after a rehearsal is a quote for the real batch.

Failures are injected by `MOCK_FAILURES` (see `parse_failures`), picked per
(job, stage) by a hash, so re-running the rehearsal fails the same jobs.

The guards that stop a rehearsal mixing with a real run live in `dryrun.py`.
"""

from __future__ import annotations

import hashlib
import itertools
import math
import subprocess
import tempfile
import threading
import time
from bisect import bisect_right
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from ..common import budget, db
from ..common.errors import (
    BudgetExhausted,
    StageErrorCode,
    StageFailure,
    VendorOutOfCredits,
    VendorRejected,
    VendorThrottled,
    VendorTimeout,
    VendorUnavailable,
)
from ..common.events import record_event
from ..common.s3 import get_storage, job_key
from ..config import get_settings, speaks_script
from ..prep.script import Language
from . import media
from .base import AssetKind, AsyncSubmission, JobContext, PipelineStage, StageResult
from .real import (
    REAL_STAGES,
    AudioStage,
    ImageStage,
    PrepStage,
    VideoStage,
    _plate_row,
    _spoken_text,
)
from .speaking_video import SpeakingVideo
from .speech_check import Verdict

#: Written to `stage_runs.vendor` by every mock submit. The launch guard looks
#: for it: a real run refuses to start while any row carries it.
MOCK_VENDOR = "mock"

#: Tells two mock tasks of one job in one second apart.
_TASK_NUMBER = itertools.count(1)

#: Measured, not guessed: the real ~80-word script rendered at 27.47s.
WORDS_PER_SECOND = 2.9

MOCKABLE = (PipelineStage.AUDIO, PipelineStage.IMAGE, PipelineStage.VIDEO)
FAILURE_KINDS = ("VENDOR_REJECTED", "VENDOR_TIMEOUT", "TRANSIENT", "BUDGET_EXHAUSTED")


# ---------------------------------------------------------------- failures --


@dataclass(frozen=True)
class FailureRule:
    stage: PipelineStage
    kind: str
    percent: int


def parse_failures(spec: str) -> list[FailureRule]:
    """"image:VENDOR_REJECTED:10,video:VENDOR_TIMEOUT:5" -> rules. Pure.

    Raises on anything it does not understand. A typo that silently meant "no
    failures" would make a rehearsal look cleaner than production will be.
    """
    rules: list[FailureRule] = []
    for part in filter(None, (p.strip() for p in spec.split(","))):
        try:
            stage_s, kind, pct_s = (x.strip() for x in part.split(":"))
            stage, pct = PipelineStage(stage_s), int(pct_s)
        except ValueError:
            raise ValueError(f"MOCK_FAILURES: cannot read {part!r}") from None
        if stage not in MOCKABLE:
            raise ValueError(f"MOCK_FAILURES: {stage} is a real stage in mock mode")
        if kind not in FAILURE_KINDS:
            raise ValueError(f"MOCK_FAILURES: {kind!r} is not one of {FAILURE_KINDS}")
        if not 0 <= pct <= 100:
            raise ValueError(f"MOCK_FAILURES: {pct} is not a percentage")
        rules.append(FailureRule(stage, kind, pct))
    for stage in MOCKABLE:
        total = sum(r.percent for r in rules if r.stage == stage)
        if total > 100:
            raise ValueError(f"MOCK_FAILURES: {stage} adds up to {total}%")
    return rules


def bucket(job_id: str, stage: PipelineStage) -> int:
    """0-99, stable per (job, stage). Pure."""
    digest = hashlib.sha256(f"{job_id}:{stage}".encode()).digest()
    return int.from_bytes(digest[:4], "big") % 100


def failure_for(job_id: str, stage: PipelineStage, rules: list[FailureRule]) -> str | None:
    """Which failure, if any, this job gets at this stage. Pure.

    Rules for one stage stack as consecutive bands, so 10% + 5% on a stage is
    15% of jobs, not two overlapping 10% and 5% slices.
    """
    b, floor = bucket(job_id, stage), 0
    for rule in (r for r in rules if r.stage == stage):
        if floor <= b < floor + rule.percent:
            return rule.kind
        floor += rule.percent
    return None


def _failure(ctx: JobContext, stage: PipelineStage) -> str | None:
    return failure_for(ctx.job_id, stage, parse_failures(get_settings().mock_failures))


def _attempt(ctx: JobContext, stage: PipelineStage) -> int:
    row = db.fetch_one(
        """
        SELECT attempts FROM stage_runs
         WHERE job_id = %(job)s AND stage = %(stage)s
           AND status IN ('claimed', 'running')
         ORDER BY created_at DESC LIMIT 1;
        """,
        {"job": ctx.job_id, "stage": str(stage)},
    )
    return int(row["attempts"]) if row else 1


def _fail_at_submit(ctx: JobContext, stage: PipelineStage) -> None:
    """Failures that happen when the call is made."""
    kind = _failure(ctx, stage)
    if kind == "BUDGET_EXHAUSTED":
        raise BudgetExhausted(f"[mock] {stage}: daily cap reached")
    if kind == "TRANSIENT" and _attempt(ctx, stage) <= 1:
        raise StageFailure(
            f"[mock] {stage}: transient provider error, first attempt only",
            code=StageErrorCode.VENDOR_TIMEOUT,
        )


# ------------------------------------------------- the mock video provider --


def parse_windows(spec: str) -> list[tuple[float, float]]:
    """"300-420,900-960" -> [(300, 420), (900, 960)], seconds. Pure.

    Raises on anything it cannot read, for the same reason `parse_failures`
    does: a typo that meant "no 429s" would make a rehearsal look cleaner than
    production.
    """
    out: list[tuple[float, float]] = []
    for part in filter(None, (p.strip() for p in spec.split(","))):
        try:
            a, b = (float(x) for x in part.split("-"))
        except ValueError:
            raise ValueError(f"cannot read window {part!r}; expected start-end") from None
        if not 0 <= a < b:
            raise ValueError(f"window {part!r} must run forwards from 0 or later")
        out.append((a, b))
    return out


def max_in_any_window(times: list[float], window_s: float) -> int:
    """The most timestamps inside any half-open window of `window_s`. Pure."""
    ts = sorted(times)
    best = 0
    for i, t in enumerate(ts):
        # Everything in [t, t + window_s).
        j = bisect_right(ts, t + window_s - 1e-9)
        best = max(best, j - i)
    return best


class MockVideoProvider:
    """The video provider's request limit, enforced the way the real one does.

    Every request the mock video stage makes - submit and poll - is logged here
    first, and refused with a 429 when it is the 21st in 10 seconds or falls in
    a `MOCK_THROTTLE_WINDOWS` stretch. The log is what lets a rehearsal PROVE
    the pipeline stayed under the limit rather than assume it.

    In memory, per process: the rehearsal runs the cycle in-process and reads
    it back afterwards. The epoch is when this process first used it.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self.epoch = time.time()
            self.requests: list[tuple[float, str, bool]] = []  # (time, kind, refused)

    def elapsed(self, now: float | None = None) -> float:
        return (now or time.time()) - self.epoch

    def request(self, kind: str) -> None:
        """Log one request; raise VendorThrottled if the provider refuses it."""
        s = get_settings()
        now = time.time()
        windows = parse_windows(s.mock_throttle_windows)
        with self._lock:
            since = now - s.provider_window_s
            recent = sum(1 for t, _, _ in self.requests if t > since) + 1
            in_window = any(a <= self.elapsed(now) < b for a, b in windows)
            refused = in_window or recent > s.mock_provider_limit
            self.requests.append((now, kind, refused))
        if refused:
            why = ("throttle window" if in_window
                   else f"{recent} requests in {s.provider_window_s:g}s")
            raise VendorThrottled(f"[mock] video provider 429 on {kind}: {why}")

    def in_windows(self, spec: str, when: float | None = None) -> bool:
        """Is `when` (default now) inside one of the windows in `spec`?"""
        at = self.elapsed(when)
        return any(a <= at < b for a, b in parse_windows(spec))

    def stats(self) -> dict[str, Any]:
        s = get_settings()
        with self._lock:
            rows = list(self.requests)
        return {
            "requests": len(rows),
            "refused": sum(1 for _, _, r in rows if r),
            "max_in_any_window": max_in_any_window([t for t, _, _ in rows], s.provider_window_s),
            "window_s": s.provider_window_s,
        }


#: The one mock video provider for this process.
VIDEO_PROVIDER = MockVideoProvider()


#: How long a mock render that is going to 500 takes to say so.
MOCK_500_AFTER_S = 5


def render_500(task_id: str) -> bool:
    """Does this mock render ATTEMPT fail with a provider-side 500?

    Per attempt - the task id carries its submit time - not per job, so a
    retry can succeed, which is what every one of Batch 1 and 2's did. Every
    render submitted inside a MOCK_OUTAGE_WINDOWS stretch fails.
    """
    s = get_settings()
    submitted = float(task_id.split("-")[2])
    if VIDEO_PROVIDER.in_windows(s.mock_outage_windows, submitted):
        return True
    digest = hashlib.sha256(task_id.encode()).digest()
    return int.from_bytes(digest[:4], "big") % 100 < s.mock_render_500_percent


def _task_id(stage: PipelineStage, ctx: JobContext) -> str:
    # The submit time rides in the id, so a poll needs no state to know how
    # long the "render" has been going.
    return f"mock-{stage}-{int(time.time())}-{ctx.job_id}"


def _age_s(task_id: str) -> float:
    return time.time() - int(task_id.split("-")[2])


def _ffmpeg(cmd: list[str], what: str) -> None:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise StageFailure(
            f"[mock] {what} failed: {proc.stderr.strip()[:500]}",
            code=StageErrorCode.FFMPEG_FAILED,
        )


def mock_audio_seconds(text: str) -> float:
    """How long the real voice would take to say this. Pure."""
    return max(3.0, round(len(text.split()) / WORDS_PER_SECOND, 2))


# ------------------------------------------------------------------ stages --


class MockAudio(AudioStage):
    """A quiet tone as long as the real voiceover would be, as MP3."""

    def run(self, ctx: JobContext) -> StageResult:
        s = get_settings()
        text = _spoken_text(ctx)
        _fail_at_submit(ctx, self.name)
        kind = _failure(ctx, self.name)
        if kind == "VENDOR_REJECTED":
            raise VendorRejected("[mock] audio: provider refused the text")
        if kind == "VENDOR_TIMEOUT":
            raise VendorTimeout("[mock] audio: provider did not answer")

        seconds = mock_audio_seconds(text)
        with tempfile.TemporaryDirectory() as tmp:
            mp3 = Path(tmp) / "audio.mp3"
            _ffmpeg(
                ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
                 "-i", f"sine=frequency=220:duration={seconds}",
                 "-af", "volume=0.08", "-codec:a", "libmp3lame", "-b:a", "128k", str(mp3)],
                "mock audio",
            )
            duration = media.probe_duration_seconds(mp3)
            stored = get_storage().put_file(
                job_key(ctx.job_id, "audio.mp3"), mp3, content_type="audio/mpeg"
            )

        record_event("audio.synthesised", job_id=ctx.job_id, stage=str(self.name),
                     mock=True, chars=len(text), seconds=round(duration, 2))
        return StageResult(
            output_key=stored.key,
            sha256=stored.sha256,
            asset_kind=AssetKind.AUDIO,
            bytes=stored.bytes,
            duration_ms=int(round(duration * 1000)),
            vendor=MOCK_VENDOR,
            model_id=f"mock:{s.tts_model_id}",
            cost_usd=budget.tts_cost_usd(len(text)),
            billed_units=Decimal(len(text)),
        )


class MockImage(ImageStage):
    """Hands back the job's own plate artwork, so the card sits on a real frame."""

    def run(self, ctx: JobContext) -> AsyncSubmission:
        _plate_row(ctx)  # same refusal as the real stage on an inactive plate
        _fail_at_submit(ctx, self.name)
        task_id = _task_id(self.name, ctx)
        record_event("image.submitted", job_id=ctx.job_id, stage=str(self.name),
                     mock=True, vendor_task_id=task_id)
        return AsyncSubmission(
            vendor=MOCK_VENDOR,
            vendor_task_id=task_id,
            model_id=f"mock:{get_settings().image_edit_model_id}",
            params={"mock": True},
            cost_usd=budget.image_cost_usd(),
            billed_units=Decimal(1),
        )

    def poll(self, vendor_task_id: str, ctx: JobContext) -> StageResult | None:
        kind = _failure(ctx, self.name)
        if kind == "VENDOR_TIMEOUT" or _age_s(vendor_task_id) < get_settings().mock_image_seconds:
            return None  # a timeout never answers; the poller's own limit fails it
        if kind == "VENDOR_REJECTED":
            raise VendorRejected("[mock] image: content safety rejected the edit")

        store = get_storage()
        plate = _plate_row(ctx)
        with tempfile.TemporaryDirectory() as tmp:
            local = store.download(str(plate["s3_key"]), Path(tmp) / "image_edit.png")
            width, height = media.probe_dimensions(local)
            stored = store.put_file(
                job_key(ctx.job_id, "image_edit.png"), local, content_type="image/png"
            )
        record_event("image.completed", job_id=ctx.job_id, stage=str(self.name),
                     mock=True, size=f"{width}x{height}")
        return StageResult(
            output_key=stored.key,
            sha256=stored.sha256,
            asset_kind=AssetKind.IMAGE_EDIT,
            bytes=stored.bytes,
            width=width,
            height=height,
            vendor=MOCK_VENDOR,
            model_id=f"mock:{get_settings().image_edit_model_id}",
        )


class MockPrep(PrepStage):
    """The real prep, minus its one paid call: the names stay in English."""

    def _spell(self, ctx: JobContext, lang: Language, slots: dict[str, str]) -> dict[str, str]:
        return slots


class MockSpeaking(SpeakingVideo):
    """The spoken video's two parts, takes and checks, with no provider in them."""

    _vendor = MOCK_VENDOR

    def _recorded(self, model_id: str) -> str:
        return f"mock:{model_id}"

    def _reserve(self, cost: Decimal, seconds: Decimal) -> AbstractContextManager[None]:
        return nullcontext()

    def _link(self, key: str) -> str:
        return key  # nobody fetches it, and local storage has no URLs

    def _need_sample(self, key: str, ctx: JobContext) -> None:
        return None

    def _send(self, ctx: JobContext, image_url: str, voice_url: str, **kw: Any) -> str:
        _fail_at_submit(ctx, PipelineStage.VIDEO)
        VIDEO_PROVIDER.request("submit")
        if VIDEO_PROVIDER.in_windows(get_settings().mock_no_credits_windows):
            raise VendorOutOfCredits("[mock] video provider 402: Credits insufficient")
        return f"{_task_id(PipelineStage.VIDEO, ctx)}-{next(_TASK_NUMBER)}"

    def _result_url(self, task_id: str, ctx: JobContext) -> str | None:
        VIDEO_PROVIDER.request("poll")
        kind = _failure(ctx, PipelineStage.VIDEO)
        if render_500(task_id) and _age_s(task_id) >= MOCK_500_AFTER_S:
            raise VendorUnavailable(
                "[mock] video provider fail: 500 internal error, please try again later")
        if kind == "VENDOR_TIMEOUT" or _age_s(task_id) < get_settings().mock_video_seconds:
            return None
        if kind == "VENDOR_REJECTED":
            raise VendorRejected("[mock] video: provider rejected the render")
        return task_id

    def _fetch(self, url: str, dst: Path, ctx: JobContext, params: dict[str, Any]) -> Path:
        """The edited frame held still over a tone that ends before the picture
        does, as speech does: the mock voice is silent, and silence is trimmed."""
        i = len(ctx.run_state.get("parts") or [])
        store = get_storage()
        image = store.download(ctx.upstream_key(PipelineStage.IMAGE), dst.with_suffix(".png"))
        seconds = params["parts"][i]["seconds"]
        _ffmpeg(
            ["ffmpeg", "-y", "-loglevel", "error", "-loop", "1", "-i", str(image),
             "-f", "lavfi", "-i", f"sine=frequency=220:duration={seconds - 1.4}",
             "-t", str(seconds),
             "-vf", "scale=720:1280,format=yuv420p", "-r", str(media.SPEAKING_FPS),
             "-c:v", "libx264", "-preset", "ultrafast", "-tune", "stillimage",
             "-af", "apad", "-c:a", "aac", "-ar", "48000", str(dst)],
            "mock video part",
        )
        dst.with_suffix(".take").write_text(url)
        return dst

    def _judge(self, video: Path, work: Path, lang: Any, script: str) -> Verdict:
        take = video.with_suffix(".take").read_text()
        digest = hashlib.sha256(f"speech:{take}".encode()).digest()
        bad = int.from_bytes(digest[:4], "big") % 100 < get_settings().mock_bad_speech_percent
        faults = [{"kind": "garbled", "script": "[mock]", "heard": "[mock]"}] if bad else []
        return Verdict(ok=not bad, heard="[mock]", faults=faults)


class MockVideo(VideoStage):
    """The edited frame held still over the audio, at the tier's real size."""

    speaking = MockSpeaking()

    def _refused(self, ctx: JobContext) -> bool:
        """An injected refusal is the main model's; the backup takes the job."""
        return self._model(ctx) == get_settings().video_model_id

    def run(self, ctx: JobContext) -> AsyncSubmission:
        s = get_settings()
        duration_ms = ctx.upstream[str(PipelineStage.AUDIO)].get("duration_ms")
        if not duration_ms:
            raise StageFailure("[mock] audio duration missing",
                               code=StageErrorCode.ASSET_MISSING)
        model_id = self._model(ctx)
        if speaks_script(model_id):
            return self.speaking.submit(
                ctx, model_id, self._params_for(ctx, model_id), dict(ctx.run_state))
        _fail_at_submit(ctx, self.name)
        VIDEO_PROVIDER.request("submit")  # where the real HTTP call would be
        if VIDEO_PROVIDER.in_windows(s.mock_no_credits_windows):
            raise VendorOutOfCredits("[mock] video provider 402: Credits insufficient")
        seconds = Decimal(str(duration_ms)) / 1000
        billed = Decimal(math.ceil(seconds))
        task_id = _task_id(self.name, ctx)
        record_event("video.submitted", job_id=ctx.job_id, stage=str(self.name),
                     mock=True, vendor_task_id=task_id, billed_seconds=float(billed),
                     model_id=model_id, backup=model_id != s.video_model_id)
        return AsyncSubmission(
            vendor=MOCK_VENDOR,
            vendor_task_id=task_id,
            model_id=f"mock:{model_id}",
            params={**self._params_for(ctx, model_id), "mock": True},
            cost_usd=budget.video_cost_usd(float(seconds), model_id),
            billed_seconds=billed,
        )

    def balance_usd(self) -> float:
        """Zero inside a MOCK_NO_CREDITS_WINDOWS stretch, plenty outside it."""
        VIDEO_PROVIDER.request("balance")
        dry = VIDEO_PROVIDER.in_windows(get_settings().mock_no_credits_windows)
        return 0.0 if dry else 10_000.0

    def poll(
        self, vendor_task_id: str, ctx: JobContext
    ) -> StageResult | AsyncSubmission | None:
        s = get_settings()
        model_id = self._model(ctx)
        if speaks_script(model_id):
            return self.speaking.poll(
                vendor_task_id, ctx, model_id, self._params_for(ctx, model_id))
        VIDEO_PROVIDER.request("poll")
        kind = _failure(ctx, self.name)
        if render_500(vendor_task_id) and _age_s(vendor_task_id) >= MOCK_500_AFTER_S:
            # The real ones fail in seconds ("0s render"), not at the end.
            raise VendorUnavailable(
                "[mock] video provider fail: 500 internal error, please try again later"
            )
        if kind == "VENDOR_TIMEOUT" or _age_s(vendor_task_id) < s.mock_video_seconds:
            return None
        if kind == "VENDOR_REJECTED" and self._refused(ctx):
            raise VendorRejected("[mock] video: provider rejected the render")

        # 720x1280 on standard, 1072x1920 on pro: what the real tiers return.
        w, h = (1072, 1920) if s.video_is_pro else (720, 1280)
        store = get_storage()
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            image = store.download(ctx.upstream_key(PipelineStage.IMAGE), work / "frame.png")
            audio = store.download(ctx.upstream_key(PipelineStage.AUDIO), work / "audio.mp3")
            out = work / "video_raw.mp4"
            # -t, not just -shortest: a looped still overshoots the audio by
            # about a second under -shortest alone, and the real model's output
            # is exactly as long as the audio that drives it.
            seconds = media.probe_duration_seconds(audio)
            _ffmpeg(
                ["ffmpeg", "-y", "-loglevel", "error", "-loop", "1", "-i", str(image),
                 "-i", str(audio), "-t", f"{seconds:.3f}",
                 "-vf", f"scale={w}:{h},format=yuv420p", "-r", "25",
                 "-c:v", "libx264", "-preset", "veryfast", "-tune", "stillimage",
                 "-c:a", "aac", "-shortest", str(out)],
                "mock video",
            )
            width, height = media.probe_dimensions(out)
            duration = media.probe_duration_seconds(out)
            stored = store.put_file(
                job_key(ctx.job_id, "video_raw.mp4"), out, content_type="video/mp4"
            )
        record_event("video.completed", job_id=ctx.job_id, stage=str(self.name),
                     mock=True, seconds=round(duration, 2), size=f"{width}x{height}")
        return StageResult(
            output_key=stored.key,
            sha256=stored.sha256,
            asset_kind=AssetKind.VIDEO_RAW,
            bytes=stored.bytes,
            duration_ms=int(round(duration * 1000)),
            width=width,
            height=height,
            vendor=MOCK_VENDOR,
            model_id=f"mock:{self._model(ctx)}",
        )


MOCK_STAGES: dict[PipelineStage, Any] = {
    **REAL_STAGES,
    PipelineStage.PREP: MockPrep(),
    PipelineStage.AUDIO: MockAudio(),
    PipelineStage.IMAGE: MockImage(),
    PipelineStage.VIDEO: MockVideo(),
}
