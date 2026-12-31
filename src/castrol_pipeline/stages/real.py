"""The real stages. Same protocol as the stubs, real providers, real spend.

Ported from `spikes/prototype.py` once it produced videos a human accepted. The
prototype proved the calls; this puts them under the orchestrator so that every
run is claimed, budgeted, hashed, persisted and logged.

What changes versus the prototype, and why:

  * **Both paid remote stages are async.** The prototype blocked on a poll loop.
    Here they submit, record the vendor task id, and release; the poller
    reconciles. Beyond throughput, this is a correctness fix — a submitted run
    sits in `running`, and the stuck-claim reaper only touches `claimed`. A
    synchronous stage that outlived STAGE_CLAIM_TIMEOUT_S would be reaped and
    re-run while the first call was still in flight, and billed twice.

  * **Every paid call goes through `budget.vendor_call`.** Nothing here reaches
    a vendor by any other route.

  * **Our S3 copy is the system of record.** Provider result URLs have an
    unmeasured TTL and are downloaded immediately.

  * **Idempotency is by `input_hash`**, which covers model ids and prompt and
    template versions — so changing a model id regenerates, and re-running
    after a crash at video does not repay for image and audio.
"""

from __future__ import annotations

import json
import math
import tempfile
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from ..common import budget, db, hashing
from ..common.errors import AssetMissing, StageErrorCode, StageFailure
from ..common.events import record_event
from ..common.logging import get_logger
from ..common.s3 import cdn_url, delivery_key, get_storage, job_key, voice_sample_key
from ..config import get_settings, speaks_script
from ..prep import spoken_forms
from ..prep.normalise import expand_for_speech
from ..prep.script import (
    Language,
    current_version,
    fill_local_script,
    fill_script,
    get_language,
    split_script,
)
from . import join, media, vendors
from .base import (
    AssetKind,
    AsyncSubmission,
    JobContext,
    PipelineStage,
    StageResult,
)
from .speaking_video import SpeakingVideo

log = get_logger(__name__)


# ---------------------------------------------------------------- helpers --


def _plate_row(ctx: JobContext) -> dict[str, Any]:
    """The frozen plate for this job.

    `active` is checked here as well as at selection: an unapproved plate must
    never reach a paid call, and plate approval can be revoked between the two.
    """
    if not ctx.plate_id:
        raise AssetMissing("Job has no plate_id; prep should not have passed.")
    row = db.fetch_one(
        "SELECT id, s3_key, sha256, active, uniform_ref_key, uniform_ref_sha256 "
        "  FROM plates WHERE id = %(id)s;",
        {"id": ctx.plate_id},
    )
    if row is None:
        raise AssetMissing(f"No plate {ctx.plate_id}")
    if not row["active"]:
        raise AssetMissing(
            f"Plate {ctx.plate_id} is not active. An unapproved plate must never "
            "reach a paid call."
        )
    return row


def _asset(ctx: JobContext, kind: AssetKind) -> dict[str, Any]:
    row = db.fetch_one(
        """
        SELECT s3_key, sha256, bytes, duration_ms, width, height
          FROM assets
         WHERE job_id = %(job_id)s AND kind = %(kind)s
         ORDER BY created_at DESC LIMIT 1;
        """,
        {"job_id": ctx.job_id, "kind": str(kind)},
    )
    if row is None:
        raise AssetMissing(f"Job {ctx.job_id} has no {kind} asset")
    return row


def _spoken_text(ctx: JobContext) -> str:
    prep = ctx.upstream.get(str(PipelineStage.PREP), {})
    text = (prep.get("meta") or {}).get("spoken_text")
    if not text:
        raise StageFailure(
            "prep produced no spoken_text — the audio stage was scheduled "
            "before prep succeeded.",
            code=StageErrorCode.ASSET_MISSING,
        )
    return str(text)


def _card_fields(ctx: JobContext) -> dict[str, str]:
    """What is printed on the card.

    The FULL address as submitted, not the spoken form — the card is read, so
    the landmark is useful there; the voiceover says only the last segment.
    Phone is card-only and never spoken.

    The phone is `card_phone_e164` — the export's `mechanic_phone_number`, his
    business contact. It is NOT `phone_e164`, which is `whatsapp_number`: the
    delivery key we POST back and the number the client relays on. They are two
    different numbers doing two different jobs (client, 2026-09-08), and this
    function read the wrong one until 2026-09-15, so every card printed the
    mechanic's WhatsApp number burned into a public video.

    The fallback to `phone_e164` covers rows seeded by hand from a source with
    only one number - `seed-job` takes a single `--phone` - where the two are
    the same number and there is nothing to get wrong.
    """
    row = db.fetch_one(
        "SELECT address_raw, phone_e164, card_phone_e164 FROM submissions"
        " WHERE id = %(id)s;",
        {"id": ctx.submission_id},
    )
    phone = (
        (row or {}).get("card_phone_e164")
        or (row or {}).get("phone_e164")
        or ctx.phone_e164
    )
    return media.card_payload(
        name=ctx.user_name,
        workshop=ctx.workshop_name,
        address=(row or {}).get("address_raw") or ctx.spoken_place,
        # The card shows the local 10-digit form, not E.164.
        phone=str(phone).removeprefix("+91"),
    )


# ------------------------------------------------------------ [prep] ------


class PrepStage:
    """Fill the script, resolve the spoken locality.

    Fills it twice when the video model speaks for itself: `spoken_text` for
    the recorded voice, as always, and `local_script` for the video model, with
    every word in the language's own script. The second needs the name, workshop
    and place spelled that way, which is a small paid call the first time each
    is seen (`prep/spoken_forms.py`).
    """

    name = PipelineStage.PREP
    is_async = False

    def input_hash(self, ctx: JobContext) -> str:
        s = get_settings()
        lang = get_language(ctx.language)
        return hashing.prep_hash(
            ctx.raw,
            current_version(lang.code),
            s.normalise_rules_version,
            language=lang.code,
            script_approved=lang.approved,
        )

    def run(self, ctx: JobContext) -> StageResult:
        lang = get_language(ctx.language)
        # Placeholder copy never reaches a mechanic. Terminal, and it lifts by
        # itself: approval is in the hash above, so the release that flips
        # `approved` moves it and the failure stops holding (invariant 34).
        if not lang.approved and not get_settings().allow_placeholder_scripts:
            raise StageFailure(
                f"The {lang.name} script is a placeholder awaiting the client's "
                "copy. Set ALLOW_PLACEHOLDER_SCRIPTS=true only for a test render "
                "by hand, never on the worker.",
                code=StageErrorCode.SCRIPT_NOT_APPROVED,
            )
        # The voice says the area, not the whole postal address. Resolved at
        # intake or seed time and carried on the context - deriving it again
        # here would be a second implementation, free to drift from the first.
        spoken_place = ctx.spoken_place
        filled = fill_script(
            version=current_version(lang.code),
            name=ctx.user_name,
            workshop=ctx.workshop_name,
            locality=spoken_place,
            language=lang.code,
        )
        local_script = self._local_script(ctx, lang)
        record_event(
            "prep.script_filled",
            job_id=ctx.job_id,
            stage=str(self.name),
            chars=len(filled.spoken_text),
            script_version=filled.version,
            language=lang.code,
            script_approved=lang.approved,
        )
        return StageResult(
            meta={
                "spoken_text": filled.spoken_text,
                "display_text": filled.display_text,
                "local_script": local_script,
                "script_version": filled.version,
                "spoken_place": spoken_place,
                "language": lang.code,
                "script_approved": lang.approved,
            }
        )

    def _local_script(self, ctx: JobContext, lang: Language) -> str | None:
        """What the video model will say, or None when it is not to say anything."""
        if not get_settings().video_speaks_script or lang.local is None:
            return None
        slots = self._spell(ctx, lang, {
            "name": ctx.user_name,
            "workshop": ctx.workshop_name,
            "place": ctx.spoken_place,
        })
        return fill_local_script(lang.code, **slots)

    def _spell(self, ctx: JobContext, lang: Language, slots: dict[str, str]) -> dict[str, str]:
        # Abbreviations and PIN codes first, by the same rules the recorded
        # voice follows, so both voices say an address the same way.
        return spoken_forms.resolve(
            lang,
            {k: expand_for_speech(v, language=lang.code) for k, v in slots.items()},
            job_id=ctx.job_id,
        )

    def poll(self, vendor_task_id: str, ctx: JobContext) -> StageResult | None:
        return None


# ----------------------------------------------------------- [A] audio ----


class AudioStage:
    """Voice provider TTS. Synchronous — the API returns bytes on the call.

    Safe to keep synchronous: it returns in seconds, well inside
    STAGE_CLAIM_TIMEOUT_S, so the reaper cannot double-charge it.
    """

    name = PipelineStage.AUDIO
    is_async = False

    def input_hash(self, ctx: JobContext) -> str:
        s = get_settings()
        return hashing.audio_hash(
            _spoken_text(ctx),
            ctx.voice_id,
            s.tts_model_id,
            tts_language=get_language(ctx.language).tts_language,
        )

    def run(self, ctx: JobContext) -> StageResult:
        s = get_settings()
        text = _spoken_text(ctx)
        tts_language = get_language(ctx.language).tts_language
        cost = budget.tts_cost_usd(len(text))

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            with budget.vendor_call(budget.VENDOR_TTS, cost_usd=cost):
                raw = vendors.voice_tts(
                    text,
                    voice_id=ctx.voice_id,
                    model_id=s.tts_model_id,
                    dst=work / "audio_raw.wav",
                    language=tts_language,
                )

            # MP3 is mandatory before the avatar step. "Audio size is too large"
            # is a BYTE limit, not a duration limit — a 37s WAV has failed while
            # a 53s WAV succeeded. pcm_f32le is ~176 KB/s.
            mp3 = media.to_mp3(raw, work / "audio.mp3")
            duration = media.probe_duration_seconds(mp3)
            stored = get_storage().put_file(
                job_key(ctx.job_id, "audio.mp3"), mp3, content_type="audio/mpeg"
            )

        record_event(
            "audio.synthesised",
            job_id=ctx.job_id,
            stage=str(self.name),
            chars=len(text),
            seconds=round(duration, 2),
            bytes=stored.bytes,
            cost_usd=float(cost),
        )
        if duration > 60:
            record_event(
                "audio.unusually_long",
                job_id=ctx.job_id,
                stage=str(self.name),
                level="warning",
                seconds=round(duration, 2),
                note="longest proven video-provider render is 39s",
            )

        return StageResult(
            output_key=stored.key,
            sha256=stored.sha256,
            asset_kind=AssetKind.AUDIO,
            bytes=stored.bytes,
            duration_ms=int(round(duration * 1000)),
            vendor=budget.VENDOR_TTS,
            model_id=s.tts_model_id,
            cost_usd=cost,
            billed_units=Decimal(len(text)),
        )

    def poll(self, vendor_task_id: str, ctx: JobContext) -> StageResult | None:
        return None


# ----------------------------------------------------------- [B] image ----


class ImageStage:
    """Image provider person replacement on the plate. Async: submit and release."""

    name = PipelineStage.IMAGE
    is_async = True

    def input_hash(self, ctx: JobContext) -> str:
        s = get_settings()
        plate = _plate_row(ctx)
        photo = _asset(ctx, AssetKind.SOURCE_PHOTO)
        return hashing.image_hash(
            str(plate["sha256"] or ""),
            str(photo["sha256"]),
            s.image_prompt_version,
            s.image_edit_model_id,
            uniform_ref_sha256=str(plate["uniform_ref_sha256"] or ""),
        )

    def run(self, ctx: JobContext) -> AsyncSubmission:
        s = get_settings()
        store = get_storage()
        plate = _plate_row(ctx)
        photo = _asset(ctx, AssetKind.SOURCE_PHOTO)

        # The image provider fetches inputs BY URL. Presigned, not CDN: these are working
        # artefacts and must stay private and short-lived.
        plate_url = store.presigned_get_url(str(plate["s3_key"]))
        photo_url = store.presigned_get_url(str(photo["s3_key"]))
        # Third input, and only if this plate has one: a flat shot of the
        # uniform on a plain background, so the garment's fabric and printed
        # marks are copied rather than reconstructed off a figure that is
        # being redrawn. Optional per combination - a plate registered without
        # one submits the two images it always did.
        uniform_ref_url = (
            store.presigned_get_url(str(plate["uniform_ref_key"]))
            if plate["uniform_ref_key"]
            else None
        )

        cost = budget.image_cost_usd()
        with budget.vendor_call(budget.VENDOR_IMAGE, cost_usd=cost):
            task_id = vendors.image_submit(
                plate_url,
                photo_url,
                model_id=s.image_edit_model_id,
                uniform_ref_url=uniform_ref_url,
            )

        record_event(
            "image.submitted",
            job_id=ctx.job_id,
            stage=str(self.name),
            vendor_task_id=task_id,
            model_id=s.image_edit_model_id,
            cost_usd=float(cost),
            uniform_ref=bool(uniform_ref_url),
            note="avg ~83s, worst observed 644s",
        )
        return AsyncSubmission(
            vendor=budget.VENDOR_IMAGE,
            vendor_task_id=task_id,
            model_id=s.image_edit_model_id,
            params={
                "resolution": s.image_edit_resolution,
                "size": "9:16",
                # Which prompt this attempt got, recorded per attempt: it is the
                # difference between two references and three.
                "uniform_ref": bool(uniform_ref_url),
            },
            cost_usd=cost,
            billed_units=Decimal(1),
        )

    def poll(self, vendor_task_id: str, ctx: JobContext) -> StageResult | None:
        url = vendors.image_poll(vendor_task_id)
        if url is None:
            return None

        with tempfile.TemporaryDirectory() as tmp:
            local = vendors.download(
                url, Path(tmp) / "image_edit.png", expect_image=True
            )
            width, height = _image_size(local)
            stored = get_storage().put_file(
                job_key(ctx.job_id, "image_edit.png"), local, content_type="image/png"
            )

        record_event(
            "image.completed",
            job_id=ctx.job_id,
            stage=str(self.name),
            vendor_task_id=vendor_task_id,
            bytes=stored.bytes,
            size=f"{width}x{height}",
        )
        return StageResult(
            output_key=stored.key,
            sha256=stored.sha256,
            asset_kind=AssetKind.IMAGE_EDIT,
            bytes=stored.bytes,
            width=width,
            height=height,
            vendor=budget.VENDOR_IMAGE,
            model_id=get_settings().image_edit_model_id,
        )


def _image_size(path: Path) -> tuple[int, int]:
    from PIL import Image

    with Image.open(path) as im:
        return im.size


# ----------------------------------------------------------- [C] video ----


class VideoStage:
    """The video. Async, and nearly all of the bill. TWO ways to make one:

      * the SPEAKING model (`video_model_id`, muse) makes the voice and the
        lips together, from the local script and a sample of the voice. In TWO
        parts, the second continuing the first: in one 29s take it garbles,
        skips and repeats words. `speaking_video.py` holds that half
      * the AVATAR model (kling) lip-syncs the recording from the audio stage

    The second is also the backup for the first. When the speaking model has
    refused a job, or used up its retries on it, `_model` answers with the
    backup - so the input_hash moves, the failure stops holding (invariant 34)
    and the job is rescheduled on the other model with nothing done by hand.
    That is why the audio stage still runs on every job: its length is how long
    a take to ask the speaking model for, and its recording is what the backup
    needs.
    """

    name = PipelineStage.VIDEO
    is_async = True
    speaking = SpeakingVideo()

    @staticmethod
    def _local_script(ctx: JobContext) -> str | None:
        meta = ctx.upstream.get(str(PipelineStage.PREP), {}).get("meta") or {}
        return meta.get("local_script") or None

    def _model(self, ctx: JobContext) -> str:
        """Which model makes this job's video."""
        s = get_settings()
        if not s.video_speaks_script or not s.video_backup_model_id:
            return s.video_model_id
        if self._local_script(ctx) is None:
            # Nothing it may say: the language has no local script, or prep ran
            # before the speaking model was switched on.
            return s.video_backup_model_id
        if self._hash(ctx, s.video_model_id) in ctx.failed_video_inputs:
            return s.video_backup_model_id
        return s.video_model_id

    def _speaking_params(self, ctx: JobContext) -> dict[str, Any]:
        script = self._local_script(ctx)
        if script is None:
            raise StageFailure(
                "prep left no local script for the video model to speak, and "
                "VIDEO_BACKUP_MODEL_ID is empty. Re-run prep on this job.",
                code=StageErrorCode.ASSET_MISSING,
            )
        lang = get_language(ctx.language)
        parts = split_script(lang.code, script)
        audio_ms = ctx.upstream[str(PipelineStage.AUDIO)].get("duration_ms") or 0
        prompts = (vendors.SPEAKING_PROMPT, vendors.CONTINUE_PROMPT)
        return {
            "voice_sample": voice_sample_key(lang.code, get_settings().voice_sample_version),
            "parts": [
                {"prompt": p.format(language=lang.name, script=words), "script": words,
                 "seconds": n}
                for p, words, n in zip(
                    prompts, parts, vendors.speaking_seconds(audio_ms / 1000, parts), strict=True)
            ],
        }

    def _params_for(self, ctx: JobContext, model_id: str) -> dict[str, Any]:
        if speaks_script(model_id):
            return self._speaking_params(ctx)
        return self._params(model_id)

    def _hash(self, ctx: JobContext, model_id: str) -> str:
        return hashing.video_hash(
            ctx.upstream_sha(PipelineStage.IMAGE),
            ctx.upstream_sha(PipelineStage.AUDIO),
            model_id,
            self._params_for(ctx, model_id),
        )

    def _params(self, model_id: str) -> dict[str, Any]:
        """The AVATAR model's inputs: all that changes its output, so its hash.

        The prompt goes in as TEXT, not as a version string. A version string
        is a thing you can forget to bump: edit the wording, leave the version,
        and every existing job silently skips regeneration and ships the old
        motion. Hashing the text removes that failure mode — there is nothing
        to remember.

        The cost of that is real and worth stating: editing AVATAR_PROMPT
        re-runs the video stage on every job that has not completed, at
        full price per output second. Completed jobs are never rescheduled.
        """
        return {
            # Redundant with model_id, which is hashed separately — kept so
            # `stage_runs.params` says what rate an attempt was billed at
            # without a lookup.
            "pro": "pro" in model_id.lower(),
            "prompt": vendors.AVATAR_PROMPT,
        }

    def input_hash(self, ctx: JobContext) -> str:
        return self._hash(ctx, self._model(ctx))

    def run(self, ctx: JobContext) -> AsyncSubmission:
        s = get_settings()
        store = get_storage()
        model_id = self._model(ctx)

        duration_ms = ctx.upstream[str(PipelineStage.AUDIO)].get("duration_ms")
        if not duration_ms:
            # Never reserve without a probed duration. The model's fallback_duration
            # is 5s, so a missed probe bills 5s for a 35s video and the daily
            # cap never notices. vendor_limits.require_cost_estimate refuses a
            # zero reservation for exactly this reason; fail here, louder.
            raise StageFailure(
                "Audio duration is missing, so the video cost cannot be "
                "estimated. Refusing to submit — an unpriced call on the only "
                "expensive step is how a budget cap gets bypassed.",
                code=StageErrorCode.ASSET_MISSING,
            )

        params = self._params_for(ctx, model_id)
        if speaks_script(model_id):
            return self.speaking.submit(ctx, model_id, params, dict(ctx.run_state))

        seconds = Decimal(str(duration_ms)) / 1000
        billed = Decimal(math.ceil(seconds))
        cost = budget.video_cost_usd(float(seconds), model_id)
        image_url = store.presigned_get_url(ctx.upstream_key(PipelineStage.IMAGE))
        audio_url = store.presigned_get_url(ctx.upstream_key(PipelineStage.AUDIO))

        with budget.vendor_call(
            budget.VENDOR_VIDEO, cost_usd=cost, seconds=billed
        ):
            task_id = vendors.video_submit(
                image_url, audio_url, model_id=model_id, prompt=params["prompt"]
            )

        record_event(
            "video.submitted",
            job_id=ctx.job_id,
            stage=str(self.name),
            vendor_task_id=task_id,
            model_id=model_id,
            backup=model_id != s.video_model_id,
            billed_seconds=float(billed),
            cost_usd=float(cost),
            note="8-20 minutes",
        )
        return AsyncSubmission(
            vendor=budget.VENDOR_VIDEO,
            vendor_task_id=task_id,
            model_id=model_id,
            params=params,
            cost_usd=cost,
            billed_seconds=billed,
        )

    def balance_usd(self) -> float:
        """The account balance in USD - one paced request, made by the caller."""
        return vendors.video_balance_usd()

    def poll(
        self, vendor_task_id: str, ctx: JobContext
    ) -> StageResult | AsyncSubmission | None:
        model_id = self._model(ctx)
        if speaks_script(model_id):
            return self.speaking.poll(
                vendor_task_id, ctx, model_id, self._params_for(ctx, model_id))

        url = vendors.video_poll(vendor_task_id)
        if url is None:
            return None

        with tempfile.TemporaryDirectory() as tmp:
            local = vendors.download(url, Path(tmp) / "video_raw.mp4")
            width, height = media.probe_dimensions(local)
            duration = media.probe_duration_seconds(local)
            stored = get_storage().put_file(
                job_key(ctx.job_id, "video_raw.mp4"), local, content_type="video/mp4"
            )

        record_event(
            "video.completed",
            job_id=ctx.job_id,
            stage=str(self.name),
            vendor_task_id=vendor_task_id,
            seconds=round(duration, 2),
            size=f"{width}x{height}",
            bytes=stored.bytes,
        )
        return StageResult(
            output_key=stored.key,
            sha256=stored.sha256,
            asset_kind=AssetKind.VIDEO_RAW,
            bytes=stored.bytes,
            duration_ms=int(round(duration * 1000)),
            width=width,
            height=height,
            vendor=budget.VENDOR_VIDEO,
            model_id=model_id,
        )


# ------------------------------------------------------- [D] composite ----


class CompositeStage:
    """Render the card and burn it in. Local, deterministic, free.

    Free is the point: a card revision is an ffmpeg re-encode of an artefact we
    already have, so the client can iterate on the lower-third without
    regenerating a single paid second.
    """

    name = PipelineStage.COMPOSITE
    is_async = False

    def input_hash(self, ctx: JobContext) -> str:
        return hashing.composite_hash(
            ctx.upstream_sha(PipelineStage.VIDEO),
            _card_fields(ctx),
            get_settings().card_template_version,
        )

    def run(self, ctx: JobContext) -> StageResult:
        store = get_storage()
        fields = _card_fields(ctx)

        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            parts = (ctx.upstream[str(PipelineStage.VIDEO)].get("meta") or {}).get("parts")
            if parts:
                one, two = (store.download(str(p["key"]), work / f"part{i}.mp4")
                            for i, p in enumerate(parts, 1))
                width, height = media.probe_dimensions(one)
                card = media.render_card(fields, width, height, work / "card.png")
                keep = round(float(parts[1]["keep_s"]) * media.SPEAKING_FPS)
                final = media.composite_parts(
                    join.joined(one, two, part2_frames=keep), one, two, card,
                    work / "final.mp4", size=(width, height),
                    part2_seconds=keep / media.SPEAKING_FPS,
                )
            else:
                source = store.download(
                    ctx.upstream_key(PipelineStage.VIDEO), work / "video_raw.mp4"
                )
                width, height = media.probe_dimensions(source)
                card = media.render_card(fields, width, height, work / "card.png")
                final = media.composite(source, card, work / "final.mp4")
            duration = media.probe_duration_seconds(final)

            card_stored = store.put_file(
                job_key(ctx.job_id, "card.png"), card, content_type="image/png"
            )
            stored = store.put_file(
                job_key(ctx.job_id, "final.mp4"), final, content_type="video/mp4"
            )

        record_event(
            "composite.rendered",
            job_id=ctx.job_id,
            stage=str(self.name),
            card_key=card_stored.key,
            seconds=round(duration, 2),
            bytes=stored.bytes,
            template_version=get_settings().card_template_version,
        )
        return StageResult(
            output_key=stored.key,
            sha256=stored.sha256,
            asset_kind=AssetKind.VIDEO_FINAL,
            bytes=stored.bytes,
            duration_ms=int(round(duration * 1000)),
            width=width,
            height=height,
            meta={"card_key": card_stored.key, "card_sha256": card_stored.sha256},
        )

    def poll(self, vendor_task_id: str, ctx: JobContext) -> StageResult | None:
        return None


# ---------------------------------------------------------- [checks] -----


class ChecksStage:
    """Machine validation. Written regardless of outcome, non-blocking.

    Non-blocking is a deliberate release decision, not an oversight: we do not
    yet have enough real outputs to set a threshold that would not reject good
    videos. The results are recorded so that threshold can be set from data.
    """

    name = PipelineStage.CHECKS
    is_async = False

    def input_hash(self, ctx: JobContext) -> str:
        return hashing.canonical_hash(
            {"stage": "checks", "final": ctx.upstream_sha(PipelineStage.COMPOSITE)}
        )

    def run(self, ctx: JobContext) -> StageResult:
        final = ctx.upstream[str(PipelineStage.COMPOSITE)]
        audio_ms = ctx.upstream[str(PipelineStage.AUDIO)].get("duration_ms") or 0
        parts = (ctx.upstream[str(PipelineStage.VIDEO)].get("meta") or {}).get("parts")
        if parts:
            # A spoken video keeps its own pace, so it is held to its two parts:
            # shorter than they are means the join lost something.
            audio_ms = round(sum(float(p["keep_s"]) for p in parts) * 1000)
        final_ms = final.get("duration_ms") or 0
        drift_ms = abs(final_ms - audio_ms)

        checks = [
            {
                # The avatar model is driven by the audio, so a final video that
                # is not the length of the audio means a truncated render.
                "check_name": "duration_matches_audio",
                "passed": audio_ms > 0 and drift_ms <= 1500,
                "score": drift_ms / 1000 if audio_ms else None,
                "details": {"audio_ms": audio_ms, "final_ms": final_ms},
            },
            {
                "check_name": "is_vertical_9x16",
                "passed": bool(final.get("height")) and
                          final.get("height", 0) > final.get("width", 0),
                "details": {"width": final.get("width"), "height": final.get("height")},
            },
            {
                # A composite that lost most of its bitrate means the re-encode
                # fell back to defaults. 200 KB/s is well under any real output.
                "check_name": "bitrate_plausible",
                "passed": final_ms > 0
                          and (final.get("bytes", 0) / (final_ms / 1000)) > 200_000,
                "score": round(final.get("bytes", 0) / max(final_ms / 1000, 1)),
                "details": {"bytes": final.get("bytes"), "ms": final_ms},
            },
        ]

        failed = [c["check_name"] for c in checks if not c["passed"]]
        if failed:
            record_event(
                "checks.failed",
                job_id=ctx.job_id,
                stage=str(self.name),
                level="warning",
                failed=failed,
                note="non-blocking this release; delivery proceeds",
            )
        else:
            record_event("checks.passed", job_id=ctx.job_id, stage=str(self.name))

        return StageResult(meta={"checks": checks, "failed": failed})

    def poll(self, vendor_task_id: str, ctx: JobContext) -> StageResult | None:
        return None


# --------------------------------------------------------- [publish] -----


class PublishStage:
    """Copy the final video to its delivery key and mint the CDN URL.

    A copy, not a move. The two live under different lifetimes on purpose: the
    delivered object expires at 180 days to satisfy the client's 6-month link,
    while the working artefact under `jobs/` never expires. Expiring the link
    must not destroy the evidence of how the video was made.

    The URL is plain CloudFront over an unguessable key, never presigned —
    SigV4 caps expiry at 7 days and the link must live 6 months. It stops
    working because the object is DELETED on schedule.
    """

    name = PipelineStage.PUBLISH
    is_async = False

    def input_hash(self, ctx: JobContext) -> str:
        return hashing.publish_hash(ctx.upstream_sha(PipelineStage.COMPOSITE))

    def run(self, ctx: JobContext) -> StageResult:
        source_key = ctx.upstream_key(PipelineStage.COMPOSITE)
        source_sha = ctx.upstream_sha(PipelineStage.COMPOSITE)

        key = delivery_key()
        stored = get_storage().copy(source_key, key)
        url = cdn_url(key)

        record_event(
            "publish.copied",
            job_id=ctx.job_id,
            stage=str(self.name),
            source_key=source_key,
            delivery_key=key,
            cdn_url=url,
            bytes=stored.bytes,
        )
        return StageResult(
            output_key=key,
            # The bytes are identical to the composite output, so carry its
            # digest rather than the empty one a server-side copy returns.
            sha256=source_sha,
            asset_kind=AssetKind.VIDEO_FINAL,
            bytes=stored.bytes,
            cdn_url=url,
            meta={"cdn_url": url, "source_key": source_key},
        )

    def poll(self, vendor_task_id: str, ctx: JobContext) -> StageResult | None:
        return None


# --------------------------------------------------------- [deliver] -----


def webhook_phone(phone_e164: str) -> str:
    """The delivery phone in the CLIENT's shape: the bare 10-digit number.

    We store E.164 (`+919773128990`), but the client's webhook spec, re-sent on
    2026-10-06, posts `"phone": "8355837844"` - and that is also exactly how
    their own export and Batch 1 CSV spell `whatsapp_number`. The client relays
    on this value, so `+91...` is a key that may match no mechanic: their
    endpoint would still answer `success: "true"` and save it, and the video
    would silently never go out. Sending their own spelling back is the only
    form we know matches.

    Only the POST changes. Storage, `deliver_hash` and the `deliveries` row stay
    E.164, so nothing re-delivers because of this.
    """
    digits = "".join(ch for ch in phone_e164 if ch.isdigit())
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    if len(digits) != 10:
        # normalise_phone only ever stores +91 and ten digits; anything else
        # means the row did not come through intake. Refuse rather than guess.
        raise StageFailure(
            f"Delivery phone is not a 10-digit Indian mobile: {phone_e164!r}",
            code=StageErrorCode.INTERNAL,
        )
    return digits


def webhook_accepted(status_code: int, body_text: str) -> tuple[bool, str]:
    """Did the client's webhook actually take the video?

    Invariant 14 applies here too, not only to the vendor gateways: the client
    answers HTTP 200 and puts the verdict in the BODY. Trusting the status code
    records a delivery that never happened, and there is no failure channel to
    catch it later - the client is told nothing, and the mechanic simply never
    receives a video nobody knows is missing.

    Note `success` arrives as the STRING "true", not a boolean.

    Fails CLOSED on anything unreadable. The cost of being wrong that way is a
    retry POSTing an identical {phone, videoLink} - the same link to the same
    number, which the client stores idempotently. The cost of failing open is a
    video silently lost, so the asymmetry is not close. A 200 carrying a body
    we cannot parse is also exactly the shape invariant 2 warns about: a
    permissions failure wearing a success status.
    """
    if status_code >= 400:
        return False, f"HTTP {status_code}: {body_text[:200]}"

    try:
        body = json.loads(body_text)
    except ValueError:
        return False, f"HTTP {status_code} but body was not JSON: {body_text[:200]}"

    if not isinstance(body, dict):
        return False, f"HTTP {status_code} but body was {type(body).__name__}, not an object"

    raw = body.get("success")
    if raw is None:
        return False, f"HTTP {status_code} but body has no `success` field: {body_text[:200]}"

    ok = raw is True or (isinstance(raw, str) and raw.strip().lower() == "true")
    if ok:
        return True, ""
    return False, f"HTTP {status_code} but success={raw!r}: {str(body.get('message'))[:200]}"



class DeliverStage:
    """POST {phone, videoLink} to the client webhook.

    The one irreversible, outward-facing action in the pipeline: the client
    relays it to a real mechanic over WhatsApp. It is OFF by default and logs
    what it would have sent — DELIVERY_ENABLED=true is a deliberate act.
    """

    name = PipelineStage.DELIVER
    is_async = False

    def _url(self, ctx: JobContext) -> str:
        published = ctx.upstream.get(str(PipelineStage.PUBLISH), {})
        url = published.get("cdn_url") or (published.get("meta") or {}).get("cdn_url")
        if not url:
            raise StageFailure(
                "No CDN URL from publish; refusing to deliver.",
                code=StageErrorCode.ASSET_MISSING,
            )
        return str(url)

    def input_hash(self, ctx: JobContext) -> str:
        return hashing.deliver_hash(self._url(ctx), ctx.phone_e164)

    def run(self, ctx: JobContext) -> StageResult:
        s = get_settings()
        url = self._url(ctx)
        payload = {"phone": webhook_phone(ctx.phone_e164), "videoLink": url}

        if not s.delivery_enabled:
            record_event(
                "deliver.suppressed",
                job_id=ctx.job_id,
                stage=str(self.name),
                level="warning",
                cdn_url=url,
                phone=ctx.phone_e164,
                note="DELIVERY_ENABLED is false; nothing was sent to the client",
            )
            return StageResult(
                cdn_url=url,
                meta={"cdn_url": url, "dry_run": True, "payload": payload},
            )

        headers = {"Content-Type": "application/json"}
        if s.client_webhook_api_key:
            headers["apikey"] = s.client_webhook_api_key

        with httpx.Client(timeout=30.0) as c:
            r = c.post(s.require("client_webhook_url"), json=payload, headers=headers)

        accepted, why = webhook_accepted(r.status_code, r.text)

        record_event(
            "deliver.posted",
            job_id=ctx.job_id,
            stage=str(self.name),
            level="info" if accepted else "error",
            status_code=r.status_code,
            accepted=accepted,
            reason=why or None,
            cdn_url=url,
            phone=ctx.phone_e164,
        )
        if not accepted:
            # Its own code, and NOT a terminal one. This used to be
            # VENDOR_REJECTED, which was wrong twice over: the panel translated
            # it as "the photo was rejected by content checks" on a failure that
            # has nothing to do with the photo, and once VENDOR_REJECTED became
            # terminal it would have stopped the retry that invariant 14 is
            # built on - the client stores an identical {phone, videoLink}
            # idempotently, so re-POSTing is cheap and a missed delivery is a
            # video the mechanic never gets.
            raise StageFailure(
                f"client webhook did not accept the video - {why}",
                code=StageErrorCode.DELIVERY_NOT_ACCEPTED,
            )

        return StageResult(
            cdn_url=url,
            meta={
                "cdn_url": url,
                "response_code": r.status_code,
                "response_body": r.text[:1000],
                "accepted": True,
            },
        )

    def poll(self, vendor_task_id: str, ctx: JobContext) -> StageResult | None:
        return None


REAL_STAGES: dict[PipelineStage, Any] = {
    PipelineStage.PREP: PrepStage(),
    PipelineStage.AUDIO: AudioStage(),
    PipelineStage.IMAGE: ImageStage(),
    PipelineStage.VIDEO: VideoStage(),
    PipelineStage.COMPOSITE: CompositeStage(),
    PipelineStage.CHECKS: ChecksStage(),
    PipelineStage.PUBLISH: PublishStage(),
    PipelineStage.DELIVER: DeliverStage(),
}
