"""Did the video model say what it was told to?

The speaking model makes fresh speech every time and nothing about a finished
task says whether the words are right: on 2026-12-31 it returned "success" for
video after video in which the product line was garbled, skipped or said twice.
So every part is transcribed, and a text model compares that with the script.

Two steps because a string comparison cannot do it. A transcript spells names
its own way, writes "8" for आठ and the brand in either script, and none of that
is a fault; "रेकन करता हूँ" for "रेकमेंड करता हूँ" is.

What was heard and what was wrong go on the run, so a wrong verdict can be
argued with afterwards.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..common import budget
from ..common.errors import StageErrorCode, StageFailure
from ..config import get_settings
from ..prep.script import Language
from . import media, vendors

_PROMPT = """\
A voice-over artist was given a {language} script. An automatic transcriber then \
wrote down what it heard. Decide whether the artist SAID the script correctly.

The transcriber spells badly and that is NOT a fault. Ignore:
- a different spelling of the same sound, wrong or missing vowel signs, \
aspiration, joined or split words, missing punctuation
- a number as a digit or a word, and the brand in English or local letters
- names of people, workshops and places spelled another way, if they sound alike

Report a fault when a listener would notice it:
- "skipped": a word of the script was not said
- "repeated": a word or phrase was said twice, or a false start
- "added": words that are not in the script
- "garbled": a word came out as something else, so that a listener would not \
understand it

Outside the product line, one word that is nearly right is the transcriber, not \
the artist: a different or missing ending, a swallowed vowel, a common variant \
of the same word. Do not report those.

Be strict about the product line, which must be complete, in order and said \
once: Castrol / Magnatec / Full / Synthetic / Premium / Oil, and the word for \
"recommend" before it. "Synthetic" heard as sinti, sinthe, thetic or sintiyam \
is garbled. "Recommend" heard as recan, rekend or reckon is garbled; heard as \
recament, rekment or recommend with a t at the end it is fine.

Script:
{script}

Heard:
{heard}

Reply with only JSON: {{"faults": [{{"kind": "...", "script": "...", "heard": "..."}}]}}. \
An empty list means it was said correctly."""


@dataclass(frozen=True)
class Verdict:
    ok: bool
    heard: str
    faults: list[dict[str, Any]] = field(default_factory=list)


def build_prompt(lang: Language, script: str, heard: str) -> str:
    return _PROMPT.format(language=lang.name, script=script, heard=heard)


def read_faults(reply: str) -> list[dict[str, Any]]:
    """The faults in a reply. Raises on anything else: no answer is not a pass."""
    m = re.search(r"\{.*\}", reply, re.S)
    try:
        faults = json.loads(m.group(0))["faults"] if m else None
    except (ValueError, KeyError, TypeError):
        faults = None
    if not isinstance(faults, list) or not all(isinstance(f, dict) for f in faults):
        raise StageFailure(
            f"speech check gave no verdict: {reply[:200]!r}", code=StageErrorCode.INTERNAL
        )
    return faults


def compare(lang: Language, script: str, heard: str) -> Verdict:
    with budget.vendor_call(budget.VENDOR_TEXT, cost_usd=budget.USD_PER_TEXT_CALL):
        reply = vendors.text_complete(
            build_prompt(lang, script, heard), model_id=get_settings().text_model_id
        )
    faults = read_faults(reply)
    return Verdict(ok=not faults, heard=heard, faults=faults)


def check(video: Path, work: Path, lang: Language, script: str) -> Verdict:
    """Listen, and listen again before calling it wrong.

    The transcriber mishears an ordinary word now and then, differently each
    time; what the model really garbled is garbled on both. A second listen is
    a cent and making the part again is ~$0.45.
    """
    audio = media.speech_mp3(video, work / f"{video.stem}_speech.mp3")
    verdict = _listen(audio, lang, script)
    return verdict if verdict.ok else _listen(audio, lang, script)


def _listen(audio: Path, lang: Language, script: str) -> Verdict:
    with budget.vendor_call(budget.VENDOR_TEXT, cost_usd=budget.USD_PER_TRANSCRIPT):
        heard = vendors.transcribe(audio, language=lang.code, model_id=lang.transcribe_model)
    return compare(lang, script, heard)
