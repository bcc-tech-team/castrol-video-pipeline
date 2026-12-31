"""The video model that speaks the script itself, and the backup behind it.

What must hold: every word it is given is in local script; it is never handed
our recording to lip-sync (its lips drift against one); and a job it refuses
ends up on the avatar model with nobody doing anything.
"""

from __future__ import annotations

from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from castrol_pipeline import orchestrator
from castrol_pipeline.common import budget
from castrol_pipeline.common.errors import AssetMissing, StageErrorCode, VendorUnavailable
from castrol_pipeline.config import get_settings, speaks_script
from castrol_pipeline.prep import spoken_forms
from castrol_pipeline.prep.script import LANGUAGES, fill_local_script, get_language
from castrol_pipeline.stages import real, vendors
from castrol_pipeline.stages.base import JobContext

MUSE = "muse/video-2-0"
KLING = "kling/ai-avatar-standard"
HINDI = "मैं हूँ राजू, शेट्टी मोटर्स से।"


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "video_model_id", MUSE)
    monkeypatch.setattr(s, "video_backup_model_id", KLING)
    monkeypatch.setattr(s, "voice_sample_version", "v1")
    return s


def _ctx(*, local: str | None = HINDI, ms: int = 28_600, failed=(), language="hi") -> JobContext:
    return JobContext(
        job_id="j1", submission_id="s1", script_version="v2", voice_id="v",
        language=language, user_name="Raju", workshop_name="Shetty Motors",
        spoken_place="Andheri", failed_video_inputs=frozenset(failed),
        upstream={
            "prep": {"meta": {"spoken_text": "Mai hoon Raju", "local_script": local}},
            "audio": {"sha256": "a", "output_key": "k/audio.mp3", "duration_ms": ms},
            "image": {"sha256": "i", "output_key": "k/image.png"},
        },
    )


# --------------------------------------------------------- the local script --


@pytest.mark.parametrize("lang", LANGUAGES, ids=lambda x: x.code)
class TestEveryLocalScript:
    def test_nothing_in_it_is_latin_or_a_digit(self, lang):
        # The rule the approved test videos were made by, brand included.
        assert lang.local is not None
        text = lang.local.template.format(name="", workshop="", place="")
        assert not [c for c in text if c.isascii() and c.isalnum()]
        lo, hi = lang.local.block
        assert all(lo <= ord(c) <= hi or c in " ,.-।\u200c\u200d" for c in text)

    def test_it_says_all_three_slots_once(self, lang):
        text = fill_local_script(lang.code, name="NNN", workshop="WWW", place="PPP")
        assert [text.count(x) for x in ("NNN", "WWW", "PPP")] == [1, 1, 1]

    def test_it_cannot_end_the_quoted_line_early(self, lang):
        assert '"' not in lang.local.template


def test_hindi_synthetic_is_split_by_syllable():
    # Heard as "sintik" when written whole. Not a typo; do not tidy it.
    assert "सिन-थे-टिक" in get_language("hi").local.template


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
    def test_the_prompt_speaks_and_never_copies(self):
        p = real.VideoStage()._params_for(_ctx(), MUSE)["prompt"]
        assert f'word for word: "{HINDI}"' in p and "speaks Hindi" in p
        assert "copy the audio" not in p.lower() and "in sync with" not in p.lower()
        assert "Raju" not in p.replace(HINDI, "")

    @pytest.mark.parametrize(("audio", "asked"), [
        (28.6, 29), (28.0, 28), (30.3, 30), (45.0, 30), (1.0, 4),
    ])
    def test_the_length_is_the_recording_rounded_up_within_limits(self, audio, asked):
        assert vendors.speaking_seconds(audio) == asked

    @pytest.fixture
    def sent(self, monkeypatch):
        calls: dict = {}
        store = SimpleNamespace(exists=lambda k: calls.get("sample", True),
                                presigned_get_url=lambda k: f"https://s3/{k}")
        monkeypatch.setattr(real, "get_storage", lambda: store)
        monkeypatch.setattr(real, "record_event", lambda *a, **k: None)

        def reserve(vendor, cost_usd=0, seconds=0):
            calls["reserved"] = (vendor, cost_usd, seconds)
            return nullcontext()
        monkeypatch.setattr(budget, "vendor_call", reserve)
        monkeypatch.setattr(vendors, "speaking_submit",
                            lambda *a, **k: calls.update(speaking=(a, k)) or "t1")
        monkeypatch.setattr(vendors, "video_submit",
                            lambda *a, **k: calls.update(avatar=(a, k)) or "t2")
        return calls

    def test_it_gets_the_voice_sample_not_the_recording(self, sent):
        out = real.VideoStage().run(_ctx())
        (image, voice), kw = sent["speaking"]
        assert voice.endswith("voice-samples/hi_v1.wav") and image.endswith("image.png")
        assert kw["seconds"] == 29 and out.model_id == MUSE and "avatar" not in sent
        assert sent["reserved"] == (budget.VENDOR_VIDEO, budget.video_cost_usd(29, MUSE), 29)

    def test_a_missing_sample_stops_before_anything_is_paid(self, sent):
        sent["sample"] = False
        with pytest.raises(AssetMissing, match="register-voice-sample"):
            real.VideoStage().run(_ctx())
        assert "reserved" not in sent

    def test_the_backup_gets_the_recording_at_its_own_price(self, sent):
        stage = real.VideoStage()
        failed = stage.input_hash(_ctx())
        out = stage.run(_ctx(failed=[failed]))
        assert sent["avatar"][0][1].endswith("audio.mp3") and "speaking" not in sent
        assert out.model_id == KLING and out.cost_usd == budget.video_cost_usd(28.6, KLING)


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
        old = self.stage.input_hash(_ctx(local="पुराना"))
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
        assert meta["local_script"].startswith(HINDI) and "अंधेरी" in meta["local_script"]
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
