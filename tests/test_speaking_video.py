"""The video model that speaks the script itself, and the backup behind it.

What must hold: it is never handed our recording to lip-sync (its lips drift
against one); it speaks in two parts, because in one it garbles the product
line; a part said wrongly is made again and never shipped; and a job it refuses
ends up on the avatar model with nobody doing anything.
"""

from __future__ import annotations

import time
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from castrol_pipeline import orchestrator
from castrol_pipeline.common import budget
from castrol_pipeline.common.errors import (
    AssetMissing,
    StageErrorCode,
    StageFailure,
    VendorUnavailable,
)
from castrol_pipeline.config import get_settings, speaks_script
from castrol_pipeline.prep import spoken_forms
from castrol_pipeline.prep.script import (
    LANGUAGES,
    ScriptError,
    fill_local_script,
    get_language,
    split_script,
)
from castrol_pipeline.stages import join, media, real, speech_check, vendors
from castrol_pipeline.stages import speaking_video as sv
from castrol_pipeline.stages.base import AsyncSubmission, JobContext

MUSE = "muse/video-2-0"
BRAND = "Castrol Magnatec Full Synthetic Premium Oil"
KLING = "kling/ai-avatar-standard"
ONE = "मैं हूँ राजू, शेट्टी मोटर्स से।"
TWO = "इसी वेयर से बचाने के लिए, मैं रेकमेंड करता हूँ, Castrol."
HINDI = f"{ONE} {TWO}"


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "video_model_id", MUSE)
    monkeypatch.setattr(s, "video_backup_model_id", KLING)
    monkeypatch.setattr(s, "voice_sample_version", "v1")
    return s


def _ctx(
    *, local: str | None = HINDI, ms: int = 28_600, failed=(), language="hi", state=None
) -> JobContext:
    return JobContext(
        job_id="j1", submission_id="s1", script_version="v2", voice_id="v",
        language=language, user_name="Raju", workshop_name="Shetty Motors",
        spoken_place="Andheri", failed_video_inputs=frozenset(failed), run_state=state or {},
        upstream={
            "prep": {"meta": {"spoken_text": "Mai hoon Raju", "local_script": local}},
            "audio": {"sha256": "a", "output_key": "k/audio.mp3", "duration_ms": ms},
            "image": {"sha256": "i", "output_key": "k/image.png"},
        },
    )


# --------------------------------------------------------- the local script --


@pytest.mark.parametrize("lang", LANGUAGES, ids=lambda x: x.code)
class TestEveryLocalScript:
    def test_only_the_brand_is_latin(self, lang):
        assert lang.local is not None
        text = lang.local.template.format(name="", workshop="", place="")
        assert text.count(BRAND) == 1
        text = text.replace(BRAND, "")
        assert not [c for c in text if c.isascii() and c.isalnum()]
        lo, hi = lang.local.block
        assert all(lo <= ord(c) <= hi or c in " ,.-।\u200c\u200d" for c in text)

    def test_it_splits_right_before_the_product_line(self, lang):
        script = fill_local_script(lang.code, name="NNN", workshop="WWW", place="PPP")
        one, two = split_script(lang.code, script)
        assert f"{one} {two}" == script
        assert "NNN" in one and "WWW" in one and BRAND in two and "PPP" in two
        assert one[-1] in ".।"
        # Neither half long enough to be the 29s take that goes wrong.
        assert 0.3 < len(one) / len(script) < 0.7

    def test_it_says_all_three_slots_once(self, lang):
        text = fill_local_script(lang.code, name="NNN", workshop="WWW", place="PPP")
        assert [text.count(x) for x in ("NNN", "WWW", "PPP")] == [1, 1, 1]

    def test_it_cannot_end_the_quoted_line_early(self, lang):
        assert '"' not in lang.local.template


def test_a_script_without_its_cut_is_refused():
    with pytest.raises(ScriptError, match="exactly once"):
        split_script("hi", ONE)


# ------------------------------------------------------------- the spellings --


class TestSpellings:
    local = get_language("te").local

    def test_a_good_one_is_accepted(self):
        assert spoken_forms.is_local("గన్నవరం, విజయవాడలో", self.local, "Gannavaram, Vijayawada")
        assert spoken_forms.is_local("సిన్-థె-టిక్", self.local, "Synthetic")

    @pytest.mark.parametrize("bad", [
        "", None, "Gannavaram", "గన్నవరం 8", 'గన్న"వరం', "गन्नवरम", "...", "గ" * 500,
    ])
    def test_anything_else_is_refused(self, bad):
        assert not spoken_forms.is_local(bad, self.local, "Gannavaram")

    def test_the_reply_may_be_fenced_or_nonsense(self):
        assert spoken_forms.parse_reply('```json\n{"name": "రాజు"}\n```') == {"name": "రాజు"}
        assert spoken_forms.parse_reply("sorry") == {}
        assert spoken_forms.parse_reply("{oops}") == {}

    def test_the_prompt_asks_for_the_case_ending_where_there_is_one(self):
        p = spoken_forms.build_prompt(get_language("te"), {"name": "Raju", "place": "Guntur"})
        assert "లో" in p and "Guntur" in p and "- name: the plain form" in p
        assert "- workshop" not in p

    def test_a_number_is_asked_for_in_the_language_itself(self):
        # "Sector 10" came back as टेन and "Sector 16" as सोलह in one batch.
        p = spoken_forms.build_prompt(get_language("hi"), {"place": "Sector 10, Noida"})
        assert "the Hindi number word, never the English one" in p
        assert '"A1" is said "A One"' in p

    @pytest.fixture
    def table(self, monkeypatch):
        rows: dict[tuple[str, str], str] = {}
        monkeypatch.setattr(spoken_forms, "known", lambda lang, values: {
            k: rows[(k, spoken_forms.lookup_key(v))] for k, v in values.items()
            if (k, spoken_forms.lookup_key(v)) in rows})
        monkeypatch.setattr(
            spoken_forms, "save",
            lambda lang, kind, src, spoken, person: rows.setdefault(
                (kind, spoken_forms.lookup_key(src)), spoken))
        monkeypatch.setattr(budget, "vendor_call", lambda *a, **k: nullcontext())
        self.events: list[str] = []
        monkeypatch.setattr(spoken_forms, "record_event",
                            lambda event, **k: self.events.append(event))
        return rows

    def test_a_known_spelling_costs_nothing(self, table, monkeypatch):
        table[("name", "raju")] = "రాజు"
        monkeypatch.setattr(vendors, "text_complete", lambda *a, **k: pytest.fail("paid"))
        out = spoken_forms.resolve(get_language("te"), {"name": " RAJU "}, job_id="j")
        assert out == {"name": "రాజు"}

    def test_a_bad_answer_is_asked_again_then_spoken_from_english(self, table, monkeypatch):
        asked = []
        monkeypatch.setattr(vendors, "text_complete",
                            lambda *a, **k: asked.append(1) or '{"name": "Raju"}')
        out = spoken_forms.resolve(get_language("te"), {"name": 'Raju "Bhai"'}, job_id="j")
        assert out == {"name": "Raju Bhai"}
        assert len(asked) == 2 and self.events == ["prep.spoken_form_unusable"]
        assert not table

    def test_the_provider_being_down_is_not_a_bad_answer(self, table, monkeypatch):
        def down(*a, **k):
            raise VendorUnavailable("down")
        monkeypatch.setattr(vendors, "text_complete", down)
        with pytest.raises(VendorUnavailable):
            spoken_forms.resolve(get_language("te"), {"name": "Raju"}, job_id="j")


# ------------------------------------------------------------ what is asked --


class TestTheRequest:
    def test_the_prompts_speak_and_never_copy(self):
        parts = real.VideoStage()._params_for(_ctx(), MUSE)["parts"]
        for part, words in zip(parts, (ONE, TWO), strict=True):
            p = part["prompt"]
            assert f'word for word: "{words}"' in p and "Hindi" in p
            assert "copy the audio" not in p.lower() and "in sync with" not in p.lower()
        assert "Continue the previous video" in parts[1]["prompt"]

    def test_each_part_gets_its_share_of_the_time_and_a_second(self):
        assert vendors.speaking_seconds(28.0, ("x" * 50, "x" * 50)) == [15, 15]
        assert vendors.speaking_seconds(20.0, ("x" * 30, "x" * 70)) == [7, 15]
        assert vendors.speaking_seconds(1.0, ("x", "x")) == [4, 4]
        assert vendors.speaking_seconds(90.0, ("x", "x")) == [30, 30]

    def test_a_missing_sample_stops_before_anything_is_paid(self, studio):
        studio.sample = False
        with pytest.raises(AssetMissing, match="register-voice-sample"):
            real.VideoStage().run(_ctx())
        assert not studio.sent and not studio.reserved

    def test_the_backup_gets_the_recording_at_its_own_price(self, studio):
        stage = real.VideoStage()
        failed = stage.input_hash(_ctx())
        out = stage.run(_ctx(failed=[failed]))
        assert studio.avatar[0][1].endswith("audio.mp3") and not studio.sent
        assert out.model_id == KLING and out.cost_usd == budget.video_cost_usd(28.6, KLING)
        assert out.state is None


# ----------------------------------------------------- two parts, each right --


class _Studio:
    """The provider, the store and the speech check, all in memory."""

    def __init__(self):
        self.sample = True
        self.sent: list[dict] = []
        self.reserved: list = []
        self.avatar = None
        #: Faults for each finished take, in order. Empty list is a good take.
        self.takes: list = []
        self.moved = 3.0

    def exists(self, key):
        return self.sample

    def presigned_get_url(self, key):
        return f"https://s3/{key}"

    def put_file(self, key, path, content_type=None):
        return SimpleNamespace(key=key, sha256=f"sha{len(self.sent)}", bytes=9)

    def download(self, key, dst):
        return dst


@pytest.fixture
def studio(monkeypatch):
    st = _Studio()
    monkeypatch.setattr(real, "get_storage", lambda: st)
    monkeypatch.setattr(sv, "get_storage", lambda: st)
    monkeypatch.setattr(real, "record_event", lambda *a, **k: None)
    monkeypatch.setattr(sv, "record_event", lambda *a, **k: None)

    def reserve(vendor, cost_usd=0, seconds=0):
        st.reserved.append((vendor, cost_usd, seconds))
        return nullcontext()

    monkeypatch.setattr(budget, "vendor_call", reserve)

    def speak(image, voice, **kw):
        st.sent.append({"image": image, "voice": voice, **kw})
        return f"task{len(st.sent)}"

    monkeypatch.setattr(vendors, "speaking_submit", speak)
    monkeypatch.setattr(vendors, "video_submit",
                        lambda *a, **k: setattr(st, "avatar", (a, k)) or "t2")
    monkeypatch.setattr(vendors, "video_poll", lambda task: f"https://kie/{task}")
    monkeypatch.setattr(vendors, "download", lambda url, dst: dst)

    def judge(video, work, lang, script):
        faults = st.takes.pop(0)
        if isinstance(faults, Exception):
            raise faults
        return speech_check.Verdict(ok=not faults, heard="heard", faults=faults)

    monkeypatch.setattr(speech_check, "check", judge)
    monkeypatch.setattr(media, "speech_end_seconds", lambda p: 13.0)
    monkeypatch.setattr(media, "probe_duration_seconds", lambda p: 15.0)
    monkeypatch.setattr(media, "probe_dimensions", lambda p: (720, 1280))
    monkeypatch.setattr(media, "trim_part", lambda src, dst, seconds: dst)
    monkeypatch.setattr(join, "plan_files",
                        lambda a, b: SimpleNamespace(
                            moved_px=st.moved, mismatch=0.0, jumped=st.moved > join.MAX_MOVE_PX))
    return st


BAD = [{"kind": "garbled", "script": "रेकमेंड", "heard": "रेकन"}]


def _drive(stage, first, *, polls=30):
    """Poll a run the way the orchestrator does, until it stops being a task."""
    now, log = first, [first]
    for _ in range(polls):
        out = stage.poll(now.vendor_task_id, _ctx(state=now.state))
        if out is None:
            time.sleep(0.01)  # its check is on another thread
            continue
        log.append(out)
        if not isinstance(out, AsyncSubmission):
            return log
        now = out
    pytest.fail("never finished")


@pytest.fixture
def stage(monkeypatch):
    st = real.VideoStage()
    monkeypatch.setattr(st, "speaking", sv.SpeakingVideo())
    return st


class TestTwoParts:
    def test_two_good_parts_make_a_video(self, stage, studio):
        studio.takes = [[], []]
        first, second, result = _drive(stage, stage.run(_ctx()))
        assert studio.sent[0]["previous_url"] is None
        assert studio.sent[1]["previous_url"].endswith("video_part1.mp4")
        assert all(s["voice"].endswith("voice-samples/hi_v1.wav") for s in studio.sent)
        secs = [s["seconds"] for s in studio.sent]
        assert [p["seconds"] for p in result.meta["parts"]] == secs
        assert result.duration_ms == sum(secs) * 1000
        assert second.cost_usd == budget.video_cost_usd(sum(secs), MUSE)
        # A beat before part 2, a second after the last word.
        assert [p["keep_s"] for p in result.meta["parts"]] == [13.35, 14.0]

    def test_only_the_wrong_part_is_made_again_and_it_is_paid_for(self, stage, studio):
        studio.takes = [[], BAD, []]
        *subs, result = _drive(stage, stage.run(_ctx()))
        assert [bool(s["previous_url"]) for s in studio.sent] == [False, True, True]
        a, b = studio.sent[0]["seconds"], studio.sent[1]["seconds"]
        assert subs[-1].cost_usd == budget.video_cost_usd(a + 2 * b, MUSE)
        assert subs[-1].billed_seconds == a + 2 * b
        # The client pays for his video, not for our second try.
        assert result.duration_ms == (a + b) * 1000 and result.meta["takes"] == [1, 2]

    def test_a_part_that_stays_wrong_holds_the_video(self, stage, studio):
        studio.takes = [BAD, BAD, BAD]
        with pytest.raises(StageFailure) as exc:
            _drive(stage, stage.run(_ctx()))
        assert exc.value.code == StageErrorCode.SPEECH_CHECK_FAILED
        assert exc.value.is_terminal and "रेकन" in str(exc.value)
        assert len(studio.sent) == 3
        # Held for a person, not handed to the backup model.
        assert exc.value.code not in orchestrator.VIDEO_BACKUP_CODES

    def test_hands_somewhere_else_is_a_wrong_part_2(self, stage, studio):
        studio.takes = [[], [], []]
        studio.moved = join.MAX_MOVE_PX + 1
        now = stage.run(_ctx())
        while len(studio.sent) < 3:
            out = stage.poll(now.vendor_task_id, _ctx(state=now.state))
            now = out or now
            time.sleep(0.01)
        studio.moved = 3.0
        assert now.state["takes"] == [1, 1] and len(now.state["parts"]) == 1

    def test_a_retry_after_a_provider_error_keeps_part_1(self, stage, studio):
        studio.takes = [[]]
        now = stage.run(_ctx())
        while not now.state["parts"]:
            now = stage.poll(now.vendor_task_id, _ctx(state=now.state)) or now
            time.sleep(0.01)
        again = stage.run(_ctx(state=now.state))
        assert studio.sent[-1]["previous_url"].endswith("video_part1.mp4")
        # The failed task was refunded: it is not counted twice.
        assert again.cost_usd == now.cost_usd

    def test_the_transcriber_being_down_does_not_cost_a_render(self, stage, studio):
        studio.takes = [VendorUnavailable("down"), StageFailure("nonsense"), [], []]
        _drive(stage, stage.run(_ctx()))
        assert len(studio.sent) == 2


# --------------------------------------------------------- the speech check --


class TestTheSpeechCheck:
    def test_an_answer_that_is_not_a_verdict_is_never_a_pass(self):
        for reply in ("", "looks fine", "{}", '{"faults": "none"}', '{"faults": ["x"]}'):
            with pytest.raises(StageFailure):
                speech_check.read_faults(reply)
        assert speech_check.read_faults('```json\n{"faults": []}\n```') == []
        assert speech_check.read_faults('{"faults": [{"kind": "skipped"}]}')

    @pytest.mark.parametrize(("listens", "ok", "count"), [
        ([True], True, 1), ([False, True], True, 2), ([False, False], False, 2),
    ])
    def test_it_listens_twice_before_calling_a_part_wrong(self, monkeypatch, listens, ok, count):
        left = list(listens)
        monkeypatch.setattr(media, "speech_mp3", lambda v, out: out)
        monkeypatch.setattr(speech_check, "_listen",
                            lambda *a: speech_check.Verdict(left.pop(0), "h", []))
        out = speech_check.check(Path("a.mp4"), Path("."), get_language("te"), TWO)
        assert out.ok is ok and len(listens) - len(left) == count

    def test_it_sees_the_script_and_what_was_heard(self):
        p = speech_check.build_prompt(get_language("hi"), TWO, "रेकन करता हूँ")
        assert TWO in p and "रेकन करता हूँ" in p and "Hindi script" in p


# ----------------------------------------------------------------- the join --


class TestTheJoin:
    @staticmethod
    def _scene(dx=0, squeeze=1.0):
        rng = np.random.default_rng(3)
        img = cv2.GaussianBlur(rng.integers(0, 255, (320, 180, 3), np.uint8), (0, 0), 3)
        cv2.rectangle(img, (60 + dx, 120), (120 + dx, 260), (30, 120, 20), -1)
        m = np.float32([[squeeze, 0, 90 * (1 - squeeze)], [0, 1, 0]])
        return cv2.warpAffine(img, m, (180, 320), borderMode=cv2.BORDER_REPLICATE)

    def test_the_first_frame_of_part_2_lands_on_the_last_of_part_1(self):
        last, first = self._scene(), self._scene(squeeze=0.988)
        j = join.plan(last, first)
        before = np.abs(last.astype(int) - first).mean()
        after = np.abs(j.part1(last).astype(int) - j.part2(first, 0)).mean()
        assert after < before * 0.6

    def test_part_2_is_left_alone_once_it_has_relaxed(self):
        j = join.plan(self._scene(), self._scene(squeeze=0.988))
        frame = self._scene(dx=4)
        assert np.array_equal(j.part2(frame, join.RELAX_FRAMES), frame)

    def test_a_still_man_measures_as_still(self):
        j = join.plan(self._scene(), self._scene())
        assert j.moved_px < 2 and j.mismatch == 0 and not j.jumped

    @pytest.mark.parametrize(("moved", "share", "jumped"), [
        (34.4, 0.038, True), (31.7, 0.034, True), (60.0, 0.0, True), (13.5, 0.006, False),
    ])
    def test_a_short_jump_that_cannot_be_bent_is_still_a_jump(self, moved, share, jumped):
        # The first two are real joins with melting hands that distance passed.
        left = np.zeros((100, 100, 3), np.float32)
        left.reshape(-1, 3)[: round(share * 10_000)] = 200
        j = join.Join(np.eye(2, 3), np.dstack([np.full((100, 100), moved), np.zeros((100, 100))]),
                      left)
        assert j.jumped is jumped


# --------------------------------------------------------------- the backup --


class TestTheBackup:
    stage = real.VideoStage()

    def test_a_refused_job_moves_to_the_backup_and_is_released(self):
        first = self.stage.input_hash(_ctx())
        after = _ctx(failed=[first])
        assert self.stage._model(after) == KLING
        latest = {"status": "failed", "input_hash": first, "finished_at": None,
                  "error_code": str(StageErrorCode.VENDOR_REJECTED)}
        assert orchestrator.failure_holds(latest, first)
        assert not orchestrator.failure_holds(latest, self.stage.input_hash(after))

    def test_the_backup_failing_too_is_final(self):
        first = self.stage.input_hash(_ctx())
        second = self.stage.input_hash(_ctx(failed=[first]))
        both = _ctx(failed=[first, second])
        assert self.stage.input_hash(both) == second
        assert orchestrator.failure_holds(
            {"status": "failed", "input_hash": second, "finished_at": None,
             "error_code": str(StageErrorCode.VENDOR_REJECTED)},
            self.stage.input_hash(both))

    def test_a_failure_at_other_inputs_does_not_count(self):
        # A corrected spelling is a new question for the main model.
        old = self.stage.input_hash(_ctx(local=f"पुराना। {TWO}"))
        assert self.stage._model(_ctx(failed=[old])) == MUSE

    def test_a_job_with_nothing_to_speak_uses_the_backup(self):
        assert self.stage._model(_ctx(local=None)) == KLING

    def test_no_backup_configured_means_the_job_fails(self, settings, monkeypatch):
        monkeypatch.setattr(settings, "video_backup_model_id", "")
        first = self.stage.input_hash(_ctx())
        assert self.stage._model(_ctx(failed=[first])) == MUSE

    def test_the_avatar_model_as_main_needs_no_local_script(self, settings, monkeypatch):
        monkeypatch.setattr(settings, "video_model_id", KLING)
        assert self.stage._model(_ctx(local=None)) == KLING
        assert real.PrepStage()._local_script(_ctx(), get_language("hi")) is None

    def test_prep_writes_the_local_script_beside_the_recorded_one(self, monkeypatch):
        monkeypatch.setattr(real, "record_event", lambda *a, **k: None)
        monkeypatch.setattr(spoken_forms, "resolve", lambda lang, slots, *, job_id: {
            "name": "राजू", "workshop": "शेट्टी मोटर्स", "place": "अंधेरी"})
        meta = real.PrepStage().run(_ctx()).meta
        assert meta["local_script"].startswith(ONE) and "अंधेरी" in meta["local_script"]
        assert "Raju" in meta["spoken_text"]

    def test_which_failures_it_is_for(self):
        assert StageErrorCode.BUDGET_EXHAUSTED not in orchestrator.VIDEO_BACKUP_CODES
        assert StageErrorCode.INTERNAL not in orchestrator.VIDEO_BACKUP_CODES
        assert StageErrorCode.ASSET_MISSING not in orchestrator.VIDEO_BACKUP_CODES


class TestSecondLook:
    @pytest.mark.parametrize(("model", "attempts", "again"), [
        (MUSE, 1, True), (MUSE, 2, False), (KLING, 1, False), (None, 1, False),
        (f"mock:{MUSE}", 1, True),
    ])
    def test_one_more_try_and_only_for_the_speaking_model(self, model, attempts, again):
        run = {"model_id": model, "attempts": attempts}
        delay = orchestrator.second_look_delay(run, StageErrorCode.VENDOR_REJECTED)
        assert (delay is not None) is again

    def test_only_for_a_refusal(self):
        run = {"model_id": MUSE, "attempts": 1}
        assert orchestrator.second_look_delay(run, StageErrorCode.VENDOR_TIMEOUT) is None


def test_the_model_id_says_who_speaks():
    assert speaks_script(MUSE) and speaks_script(f"mock:{MUSE}")
    assert not speaks_script(KLING) and not speaks_script("kling/ai-avatar-pro")
