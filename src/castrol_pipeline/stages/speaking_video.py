"""A video the model speaks itself: two parts, each checked before it is used.

One run of the video stage, several vendor tasks:

    part 1 -> words right? -> part 2, continuing it -> words right, join clean?
      ^            | no                 ^                     | no
      +---- again -+                    +------- again -------+

A part whose words are wrong is made again, on its own, up to
`speech_max_takes`. After that the run fails as SPEECH_CHECK_FAILED, which is
terminal and holds the video for a person: a garbled one never reaches a
mechanic. Where the run has got to lives on its row (`AsyncSubmission.state`),
so a provider error at part 2 does not pay for part 1 again.

Checking a part means a download, a transcription and a text model, ~15s. Done
inside `poll` it would stop the tick loop for two hours over a 500-video batch,
so it runs on a few threads and the poll after it is done picks up the answer.
"""

from __future__ import annotations

import tempfile
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import AbstractContextManager
from decimal import Decimal
from pathlib import Path
from typing import Any

from ..common import budget, hashing, pacing
from ..common.errors import AssetMissing, StageErrorCode, StageFailure
from ..common.events import record_event
from ..common.logging import get_logger
from ..common.s3 import get_storage, job_key
from ..config import get_settings
from ..prep.script import get_language
from . import join, media, speech_check, vendors
from .base import AssetKind, AsyncSubmission, JobContext, PipelineStage, StageResult

log = get_logger(__name__)

#: Kept after the last word: a beat before part 2, and at the end of the video.
PAUSE_S = 0.35
TAIL_S = 1.0


class SpeakingVideo:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pool: ThreadPoolExecutor | None = None
        #: vendor task id -> the check of what it produced. Lost on a restart,
        #: which costs one repeated check (~$0.01), never a repeated render.
        self._checks: dict[str, Future[dict[str, Any]]] = {}

    # ------------------------------------------------------------ submit --

    def submit(
        self, ctx: JobContext, model_id: str, params: dict[str, Any], state: dict[str, Any]
    ) -> AsyncSubmission:
        """Send the next part this run is missing."""
        done: list[dict[str, Any]] = list(state.get("parts") or [])
        i = len(done)
        part = params["parts"][i]
        self._need_sample(params["voice_sample"], ctx)
        seconds = Decimal(part["seconds"])
        cost = budget.video_cost_usd(float(seconds), model_id)
        with self._reserve(cost, seconds):
            task_id = self._send(
                ctx,
                self._link(ctx.upstream_key(PipelineStage.IMAGE)),
                self._link(params["voice_sample"]),
                model_id=model_id,
                prompt=part["prompt"],
                seconds=part["seconds"],
                previous_url=self._link(done[-1]["key"]) if done else None,
            )
        # A take the provider FINISHED was charged, good or bad. The one just
        # sent is added on top; if it fails it is refunded and not carried on.
        spent = Decimal(str(state.get("spent_usd") or 0))
        spent_s = Decimal(str(state.get("spent_s") or 0))
        takes = [*(state.get("takes") or []), 0, 0][:2]
        record_event(
            "video.submitted",
            job_id=ctx.job_id,
            stage=str(PipelineStage.VIDEO),
            vendor_task_id=task_id,
            model_id=model_id,
            part=i + 1,
            take=takes[i] + 1,
            backup=False,
            billed_seconds=float(seconds),
            cost_usd=float(cost),
            note="3-9 minutes",
        )
        return AsyncSubmission(
            vendor=self._vendor,
            vendor_task_id=task_id,
            model_id=self._recorded(model_id),
            params=params,
            cost_usd=spent + cost,
            billed_seconds=spent_s + seconds,
            state={"parts": done, "takes": takes,
                   "spent_usd": str(spent), "spent_s": str(spent_s)},
        )

    # -------------------------------------------------------------- poll --

    def poll(
        self, task_id: str, ctx: JobContext, model_id: str, params: dict[str, Any]
    ) -> StageResult | AsyncSubmission | None:
        with self._lock:
            check = self._checks.get(task_id)
        if check is None:
            url = self._result_url(task_id, ctx)
            if url is not None:
                with self._lock:
                    self._checks[task_id] = self._threads().submit(
                        self._finish_part, url, ctx, params)
            return None
        if not check.done():
            return None
        try:
            got = check.result()
        except BaseException as exc:
            self._forget(task_id)
            code = getattr(exc, "code", None)
            if code in (StageErrorCode.VENDOR_UNAVAILABLE, StageErrorCode.INTERNAL):
                # The transcriber or the text model is down or talking
                # nonsense, not the render, which is made and paid for. Ask
                # again next time; the overdue clock still bounds it.
                log.warning("video.check_unavailable", error=str(exc)[:300])
                return None
            raise

        state = dict(ctx.run_state)
        done = list(state.get("parts") or [])
        i = len(done)
        part = params["parts"][i]
        takes = [*(state.get("takes") or []), 0, 0][:2]
        takes[i] += 1
        state |= {
            "takes": takes,
            "spent_usd": str(Decimal(str(state.get("spent_usd") or 0))
                             + budget.video_cost_usd(part["seconds"], model_id)),
            "spent_s": str(Decimal(str(state.get("spent_s") or 0)) + part["seconds"]),
        }
        if got["faults"]:
            if takes[i] >= get_settings().speech_max_takes:
                self._forget(task_id)
                raise StageFailure(
                    f"part {i + 1} was still wrong after {takes[i]} takes: "
                    f"{got['faults']} | heard: {got['heard']}"[:1900],
                    code=StageErrorCode.SPEECH_CHECK_FAILED,
                )
        else:
            done.append({k: got[k] for k in ("key", "sha256", "keep_s", "heard")}
                        | {"seconds": part["seconds"]})
            state["parts"] = done
        if len(done) == len(params["parts"]):
            self._forget(task_id)
            return self._result(got, done, takes, model_id)

        # The next request to the provider needs its own slot. Without one, the
        # answer above is kept and this is asked again on the next poll.
        gate = pacing.limiter_for(PipelineStage.VIDEO)
        if gate is not None and not gate.acquire(get_settings().provider_slot_wait_s):
            return None
        nxt = self.submit(ctx, model_id, params, state)
        self._forget(task_id)
        return nxt

    def _finish_part(
        self, url: str, ctx: JobContext, params: dict[str, Any]
    ) -> dict[str, Any]:
        """Fetch a finished part, check it, and keep it if it is good."""
        done = list(ctx.run_state.get("parts") or [])
        i = len(done)
        lang = get_language(ctx.language)
        store = get_storage()
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            raw = self._fetch(url, work / f"part{i + 1}.mp4", ctx, params)
            verdict = self._judge(raw, work, lang, params["parts"][i]["script"])
            faults = list(verdict.faults)
            end = media.speech_end_seconds(raw)
            whole = media.probe_duration_seconds(raw)
            if i == 0:
                keep = min(end + PAUSE_S, whole)
                kept = media.trim_part(raw, work / "kept.mp4", seconds=keep)
            else:
                keep, kept = min(end + TAIL_S, whole), raw
                before = store.download(str(done[-1]["key"]), work / "before.mp4")
                joint = join.plan_files(before, raw)
                if joint.jumped:
                    faults.append({"kind": "jump", "moved_px": round(joint.moved_px),
                                   "mismatch_pct": round(joint.mismatch * 100, 1)})
            out: dict[str, Any] = {"faults": faults, "heard": verdict.heard, "keep_s": keep}
            record_event(
                "video.part_checked",
                job_id=ctx.job_id,
                stage=str(PipelineStage.VIDEO),
                level="warning" if faults else "info",
                part=i + 1,
                faults=faults,
                heard=verdict.heard,
            )
            if faults:
                return out
            width, height = media.probe_dimensions(kept)
            stored = store.put_file(
                job_key(ctx.job_id, f"video_part{i + 1}.mp4"), kept, content_type="video/mp4")
        return out | {"key": stored.key, "sha256": stored.sha256, "bytes": stored.bytes,
                      "width": width, "height": height}

    def _result(
        self, last: dict[str, Any], done: list[dict[str, Any]], takes: list[int], model_id: str
    ) -> StageResult:
        # What the client is billed on is what was rendered for him: the good
        # take of each part, whole. Takes made again are ours to pay for.
        seconds = sum(int(p["seconds"]) for p in done)
        return StageResult(
            output_key=last["key"],
            # Both parts, so a new part 1 under the same part 2 re-burns the card.
            sha256=hashing.canonical_hash([p["sha256"] for p in done]),
            asset_kind=AssetKind.VIDEO_RAW,
            bytes=last["bytes"],
            duration_ms=seconds * 1000,
            width=last["width"],
            height=last["height"],
            vendor=self._vendor,
            model_id=self._recorded(model_id),
            meta={"parts": done, "takes": takes},
        )

    # ----------------------------------------------- what a mock replaces --

    _vendor = budget.VENDOR_VIDEO

    def _reserve(self, cost: Decimal, seconds: Decimal) -> AbstractContextManager[None]:
        return budget.vendor_call(budget.VENDOR_VIDEO, cost_usd=cost, seconds=seconds)

    def _link(self, key: str) -> str:
        return get_storage().presigned_get_url(key)

    def _need_sample(self, key: str, ctx: JobContext) -> None:
        if not get_storage().exists(key):
            # A presigned URL to nothing is a valid URL, and the provider would
            # be the one to find out - as a refusal that reads like the job's.
            raise AssetMissing(
                f"No voice sample at {key}. Register one: castrol "
                f"register-voice-sample --language {ctx.language} --file x.wav"
            )

    def _recorded(self, model_id: str) -> str:
        return model_id

    def _send(self, ctx: JobContext, image_url: str, voice_url: str, **kw: Any) -> str:
        return vendors.speaking_submit(image_url, voice_url, **kw)

    def _result_url(self, task_id: str, ctx: JobContext) -> str | None:
        return vendors.video_poll(task_id)

    def _fetch(self, url: str, dst: Path, ctx: JobContext, params: dict[str, Any]) -> Path:
        return vendors.download(url, dst)

    def _judge(self, video: Path, work: Path, lang: Any, script: str) -> speech_check.Verdict:
        return speech_check.check(video, work, lang, script)

    # ----------------------------------------------------------- threads --

    def _threads(self) -> ThreadPoolExecutor:
        """Call with the lock held."""
        if self._pool is None:
            self._pool = ThreadPoolExecutor(
                get_settings().speech_check_workers, thread_name_prefix="speech-check")
        return self._pool

    def _forget(self, task_id: str) -> None:
        with self._lock:
            self._checks.pop(task_id, None)
