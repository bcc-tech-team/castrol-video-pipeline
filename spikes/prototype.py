"""End-to-end prototype: one mechanic photo + one plate -> one finished video.

Straight-line, no database, no orchestrator, no budget. This exists to produce
the Phase 0 exit artefact: one video a human would accept. Everything it does
by hand is what the pipeline will later do properly.

    plate.png + mechanic.jpg
            |
      [1] image   gpt-image-2           person replacement on the plate
            |
      [2] audio   sonic-3.6             script (Hindi, or --language) -> mp3 + probed duration
            |
      [3] video   kling-avatar-v2       avatar lipsync   (8-20 MINUTES)
            |
      [4] card    Pillow + ffmpeg       burn in the lower-third
            |
      out/final.mp4

Steps are resumable. Each writes its output into --out and records the state in
_state.json, so a crash during the 20-minute video step does not cost you the
image and audio again.

    uv run python spikes/prototype.py --plate spikes/in/plate.png \\
        --photo spikes/in/mechanic.jpg --out spikes/out/run1

    uv run python spikes/prototype.py --out spikes/out/run1 --only video
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import pathlib
import sys
import time
import uuid

import httpx

# The card geometry and the ffmpeg settings were tuned against real client
# review, so they live in the package and this spike borrows them. Two copies
# would drift on the first revision, and the spike is what the client sees.
from castrol_pipeline.prep.normalise import spoken_place_from
from castrol_pipeline.prep.script import (
    SUPPORTED_LANGUAGES,
    current_version,
    fill_script,
    get_language,
    templates_for,
)
from castrol_pipeline.stages.media import (
    composite as _composite,
)
from castrol_pipeline.stages.media import (
    normalise_for_image_provider as _normalise_for_image_provider,
)
from castrol_pipeline.stages.media import (
    probe_dimensions,
    probe_duration_seconds,
    render_card,
)
from castrol_pipeline.stages.media import (
    to_mp3 as _to_mp3,
)

# Same reason: the avatar motion prompt is tuned content. If the spike and the
# pipeline sent different prompts, a spike run would not predict what the
# pipeline produces — which is the only thing the spike is for.
from castrol_pipeline.stages.vendors import AVATAR_PROMPT

# --------------------------------------------------------------- config ----

ENV: dict[str, str] = {}


def load_env(path: str = ".env") -> None:
    p = pathlib.Path(path)
    if not p.exists():
        die(f"{path} not found. Copy .env.example to .env and fill it.")
    for line in p.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.strip().startswith("#"):
            k, _, v = line.partition("=")
            ENV[k.strip()] = v.split("  #")[0].strip()


def need(key: str) -> str:
    v = ENV.get(key, "")
    if not v:
        die(f"{key} is not set in .env")
    return v


def die(msg: str) -> None:
    print(f"\n  FAIL  {msg}\n", file=sys.stderr)
    raise SystemExit(1)


def say(step: str, msg: str) -> None:
    print(f"  [{step}] {msg}", flush=True)


# ---------------------------------------------------------------- state ----


class State:
    """Resumable step outputs, so the 20-minute video step is never redone."""

    def __init__(self, out: pathlib.Path):
        self.path = out / "_state.json"
        self.data: dict = json.loads(self.path.read_text()) if self.path.exists() else {}

    def get(self, k: str):
        return self.data.get(k)

    def set(self, k: str, v) -> None:
        self.data[k] = v
        self.path.write_text(json.dumps(self.data, indent=2), encoding="utf-8")


# ----------------------------------------------------------- media utils ----


def ffprobe_duration(path: pathlib.Path) -> float:
    return probe_duration_seconds(path)


def to_mp3(
    src: pathlib.Path, dst: pathlib.Path, *, seconds: float | None = None
) -> pathlib.Path:
    return _to_mp3(src, dst, seconds=seconds)


def normalise_for_image_provider(src: pathlib.Path, dst: pathlib.Path) -> pathlib.Path:
    return _normalise_for_image_provider(src, dst)


def sniff_is_image(b: bytes) -> bool:
    return b.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"RIFF"))


def download(url: str, dst: pathlib.Path, expect_image: bool = False) -> pathlib.Path:
    """Copy a provider result to local disk immediately.

    Provider result URLs have an unmeasured TTL; never depend on one lasting.
    """
    with httpx.Client(timeout=120.0, follow_redirects=True) as c:
        r = c.get(url)
        r.raise_for_status()
        if expect_image and not sniff_is_image(r.content[:16]):
            die(f"{url[:80]} did not return an image (HTML error page?)")
        dst.write_bytes(r.content)
    return dst


# -------------------------------------------------------- public hosting ----


def publish(path: pathlib.Path) -> str:
    """Return a URL the providers can fetch `path` from.

    Both gateways fetch inputs BY URL - not base64, not upload-then-
    reference. The URL must return bytes on the first GET; a CDN transform path
    that 202s on a cold miss makes the provider's fetcher bail.

    Uses S3 when configured. Without it the prototype cannot reach step 3.
    """
    bucket = ENV.get("S3_BUCKET", "")
    if not bucket:
        die(
            "S3_BUCKET is not set, so there is nowhere to host the audio and "
            "image for the video provider to fetch.\n"
            "        The image result is already a public URL, but the "
            "MP3 has no home.\n"
            "        Either set up the S3 bucket, or pass --audio-url / "
            "--image-url pointing at\n"
            "        somewhere already public."
        )
    import boto3
    from botocore.config import Config

    region = ENV.get("AWS_REGION", "ap-south-1")
    # The endpoint and the signature region MUST match the bucket's region.
    # boto3's default resolves to the global host `<bucket>.s3.amazonaws.com`,
    # and a SigV4 signature made against that does not validate for a bucket
    # in another region - the presigned URL 403s while the SDK's own calls
    # work fine, which reads as an IAM problem and is not one.
    s3 = boto3.client(
        "s3",
        region_name=region,
        endpoint_url=f"https://s3.{region}.amazonaws.com",
        config=Config(signature_version="s3v4",
                      s3={"addressing_style": "virtual"}),
        aws_access_key_id=need("AWS_ACCESS_KEY_ID"),
        aws_secret_access_key=need("AWS_SECRET_ACCESS_KEY"),
    )
    # The uuid is load-bearing: named by the second alone, runs started together
    # overwrote each other's inputs, and five paid renders got the same plate.
    key = (f"{ENV.get('S3_PREFIX', 'castrol/')}prototype/"
           f"{int(time.time())}_{uuid.uuid4().hex[:8]}_{path.name}")
    ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    s3.upload_file(str(path), bucket, key, ExtraArgs={"ContentType": ctype})
    # 1 hour is the documented presign life elsewhere in the stack; the video
    # step can queue for 20 minutes, so give it real headroom.
    url = s3.generate_presigned_url(
        "get_object", Params={"Bucket": bucket, "Key": key}, ExpiresIn=6 * 3600
    )
    say("host", f"uploaded {path.name} -> s3://{bucket}/{key}")
    return url


# ----------------------------------------------- [1] image (provider) --

# Kept in step with stages/vendors.py by hand - unlike the card, the prompt is
# duplicated here rather than imported, because the point of the spike is to try
# wordings the pipeline has not adopted yet.
PRESERVE = """\
Reproduce this image EXACTLY as-is. Same camera framing, same crop, same \
subject scale, same head size and position, same shoulder line, same belt \
line, same pose, same hand position, same background, same lighting, same uniform \
geometry, the Castrol mark on the chest panel and the Castrol MAGNATEC \
overhead banner, identical in placement, size and colour. The chest panel's \
Castrol mark is the uniform's only branding, and the sleeves are plain.

Make EXACTLY ONE change: replace the person with the person in the second \
reference image. It is that person standing there, not the first person \
wearing their face - so carry over their face, apparent age, ethnicity, skin \
tone, facial hair, body build and posture, and keep all of it consistent with \
one another throughout the frame. Their HANDS, wrists and \
forearms are theirs too: the age, skin tone, thickness and hair of the hands \
must match that same person, not the hands in the first image. Keep their \
eyeglasses if they wear any.

The second reference image is a close-up taken near the lens, so it shows what \
he looks like, not how large his head is. Take the size of his head from the \
first image: from chin to brow and from ear to ear, his face takes up the same \
space in the frame as the first person's face does. His head, neck and \
shoulders are in the natural proportion of a grown man photographed standing, \
full figure, from several metres away. He keeps his own face shape at that size.

The result is an ordinary, unretouched photograph of an ordinary man. Render \
his skin as real skin, with its own texture, pores, lines and marks, and \
render his facial hair as real hair. Take his beard, moustache and stubble \
from the second reference image exactly as they already are there: the same \
outline and jawline edge, the same length, density, patchiness, direction of \
growth and amount of grey, resolved as individual hairs that meet the skin at \
a clean edge, with the mouth and lips reading clearly through it. A \
clean-shaven man stays clean-shaven.\
"""

# Only sent when --uniform-ref is given. Still ONE generation and ONE change:
# this reads as part of the preserve half - where to read the uniform's detail
# from - not as a second edit, or it contradicts "Make EXACTLY ONE change"
# above. The garment's fit, size and position come from the first image, and
# the flat shot's own framing and background must not leak in.
UNIFORM = """\
That one change does not include the uniform, which stays exactly as it is. \
The third reference image is that same uniform, laid out flat on a plain \
background - use it as the reference for what the uniform already looks like: \
its exact fabric, colour, panel seams, collar and cuff shape, and the exact \
shape, proportion and colour of every printed logo and text mark on it. It \
tells you nothing else. The third image's framing, pose, lighting and \
background are irrelevant, and so is the way the garment is laid out in it - \
how the uniform sits on the body, its size in the frame and its place in the \
frame all come from the first image and do not change.\
"""

CONSTRAIN = """\
Do not reframe. Do not zoom. Do not move or rescale the subject within the \
frame. Do not enlarge the head. Do not redesign, restyle, idealise or beautify anything. Do not \
smooth, airbrush or even out the skin. Do not tidy, trim, thin, reshape or \
fill in the facial hair. Do not invent new text, logos or branding.\
"""


def prompt_for(with_uniform: bool) -> str:
    parts = [PRESERVE] + ([UNIFORM] if with_uniform else []) + [CONSTRAIN]
    return "\n\n".join(parts)


#: The two-image prompt, unchanged.
PROMPT = prompt_for(False)


def step_image(
    plate_url: str,
    photo_url: str,
    out: pathlib.Path,
    uniform_ref_url: str | None = None,
) -> str:
    base = ENV.get("APIMART_BASE_URL") or "https://api.apimart.ai/v1"
    model = ENV.get("IMAGE_EDIT_MODEL_ID") or "gpt-image-2"
    # Ordinals: the prompt says "second" and "third", so plate, mechanic,
    # uniform, in that order.
    image_urls = [plate_url, photo_url]
    if uniform_ref_url:
        image_urls.append(uniform_ref_url)
    body = {
        "model": model,
        "prompt": prompt_for(bool(uniform_ref_url)),
        "image_urls": image_urls,
        "size": "9:16",
        "resolution": ENV.get("IMAGE_EDIT_RESOLUTION", "2K"),
        "n": 1,
        "official_fallback": False,
    }
    # 60s, not 15s: a short timeout orphans jobs - the provider accepts and starts,
    # the client raises, and the result is keyed to a task_id nobody recorded.
    with httpx.Client(timeout=60.0) as c:
        r = c.post(
            f"{base}/images/generations",
            headers={"Authorization": f"Bearer {need('APIMART_API_KEY')}"},
            json=body,
        )
        j = r.json()
        # HTTP 200 with code != 200 is an error on both gateways.
        if j.get("code") != 200:
            die(f"image provider submit rejected: {json.dumps(j)[:400]}")
        data = j["data"]
        task_id = (data[0] if isinstance(data, list) else data)["task_id"]
        say("image", f"submitted task {task_id}; avg ~83s, worst seen 644s")

        deadline = time.time() + 2700
        delay = 4.0
        while time.time() < deadline:
            time.sleep(delay)
            delay = min(delay * 1.5, 60.0)
            pr = c.get(
                f"{base}/tasks/{task_id}",
                headers={"Authorization": f"Bearer {need('APIMART_API_KEY')}"},
            ).json()
            d = pr.get("data", {})
            status = d.get("status")
            if status == "completed":
                res = d.get("result", {})
                images = res.get("images") or res.get("data") or []
                url = images[0].get("url") if isinstance(images[0], dict) else images[0]
                if isinstance(url, list):
                    url = url[0]
                say("image", "completed")
                download(url, out, expect_image=True)
                return url
            if status in {"failed", "cancelled"}:
                err = json.dumps(d.get("error", d))[:400]
                # 11 of 20 observed failures on this model were content safety.
                die(f"image provider {status}: {err}")
            say("image", f"  {status}...")
    die("image provider poll timed out after 45 minutes")
    return ""


# ----------------------------------------------- [2] audio (provider) --


# Pronunciation overrides applied to the SPOKEN text only. The card still
# renders the brand exactly as supplied, so nothing the viewer sees changes.
#
# All-caps tokens are read as initialisms: "MAGNATEC" came back spelled out
# letter by letter. Writing it as a word fixes it. In the real pipeline this
# becomes the pronunciation-override table prep/normalise.py owns.
SPOKEN_OVERRIDES = {
    "MAGNATEC": "Magnatec",
}


def normalise_for_tts(text: str) -> str:
    for src, dst in SPOKEN_OVERRIDES.items():
        text = text.replace(src, dst)
    return text


def step_audio(
    script_text: str, out_dir: pathlib.Path, language: str | None = None
) -> tuple[pathlib.Path, float]:
    """`language` is sent as the provider's field only when given.

    Hindi has never sent one (TECH_DESIGN: test before adding it), so None is
    the Hindi request byte for byte. With it set, the same voice id is asked
    to speak that language.
    """
    base = ENV.get("TTS_BASE_URL") or "https://api.cartesia.ai"
    spoken = normalise_for_tts(script_text)
    if spoken != script_text:
        say("audio", "normalised all-caps tokens so they are read as words")
    raw = out_dir / "audio_raw.wav"
    body = {
        "model_id": ENV.get("TTS_MODEL_ID", "sonic-3.6"),
        "transcript": spoken,
        "voice": {"mode": "id", "id": need("TTS_VOICE_ID")},
        "output_format": {
            "container": "wav",
            "encoding": "pcm_f32le",
            "sample_rate": 44100,
        },
    }
    if language:
        body["language"] = language
    say("audio", f"language field: {language or '(omitted)'}")
    with httpx.Client(timeout=180.0) as c:
        r = c.post(
            f"{base}/tts/bytes",
            headers={
                "Authorization": f"Bearer {need('CARTESIA_API_KEY')}",
                "Cartesia-Version": ENV.get("CARTESIA_VERSION", "2026-05-11"),
                "Content-Type": "application/json",
            },
            json=body,
        )
        if r.status_code != 200:
            die(f"voice provider {r.status_code}: {r.text[:400]}")
        raw.write_bytes(r.content)

    mp3 = to_mp3(raw, out_dir / "audio.mp3")
    dur = ffprobe_duration(mp3)
    say("audio", f"{len(script_text)} chars -> {dur:.1f}s, "
                 f"{raw.stat().st_size // 1024}KB wav -> {mp3.stat().st_size // 1024}KB mp3")
    if dur > 60:
        say("audio", f"WARNING: {dur:.0f}s exceeds the longest proven render (39s)")
    return mp3, dur


# ----------------------------------------------- [3] video (provider) --


def step_video(image_url: str, audio_url: str, out: pathlib.Path) -> str:
    base = ENV.get("KIE_BASE_URL") or "https://api.kie.ai"
    # The avatar model only: this script lip-syncs a recording, which the
    # speaking model the pipeline now runs does badly (vendors.SPEAKING_PROMPT).
    model = ENV.get("VIDEO_MODEL_ID") or ""
    if not model.startswith("kling/"):
        model = "kling/ai-avatar-standard"
    hdr = {"Authorization": f"Bearer {need('KIE_API_KEY')}",
           "Content-Type": "application/json"}
    with httpx.Client(timeout=120.0) as c:
        r = c.post(
            f"{base}/api/v1/jobs/createTask",
            headers=hdr,
            json={"model": model,
                  "input": {"image_url": image_url,
                            "audio_url": audio_url,
                            "prompt": AVATAR_PROMPT}},
        )
        j = r.json()
        if j.get("code") != 200:
            die(f"video provider submit rejected: {json.dumps(j)[:400]}")
        task_id = j["data"]["taskId"]
        say("video", f"submitted task {task_id}. THIS TAKES 8-20 MINUTES.")

        deadline = time.time() + 3600
        while time.time() < deadline:
            time.sleep(20)
            pr = c.get(f"{base}/api/v1/jobs/recordInfo",
                       params={"taskId": task_id}, headers=hdr).json()
            d = pr.get("data", {})
            state = d.get("state")
            if state == "success":
                # resultJson is a JSON *string*, not an object.
                result = json.loads(d["resultJson"])
                url = result["resultUrls"][0]
                say("video", "completed")
                download(url, out)
                return url
            if state in {"fail", "FAILED", "failed", "error", "ERROR"}:
                msg = d.get("failMsg") or d.get("errorReason") or d.get("msg")
                die(f"video provider {state}: {d.get('failCode', '')} {msg}")
            say("video", f"  {state}... ({int(time.time() - deadline + 3600)}s elapsed)")
    die("video provider poll timed out after 60 minutes")
    return ""


# ------------------------------------------------------ [4] card + composite --


def step_composite(video: pathlib.Path, card: pathlib.Path,
                   out: pathlib.Path) -> pathlib.Path:
    return _composite(video, card, out)


# ----------------------------------------------------------------- main ----


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--plate", help="frozen garage plate png")
    ap.add_argument("--photo", help="mechanic source photo")
    ap.add_argument("--uniform-ref",
                    help="plain-background shot of the uniform, sent as a third "
                         "reference so its fabric and printed marks are copied "
                         "rather than reconstructed")
    ap.add_argument("--out", default="spikes/out/run1")
    ap.add_argument("--script", help="file holding the filled script text; "
                    "without it, --language fills the package template")
    ap.add_argument("--language", choices=SUPPORTED_LANGUAGES,
                    help="fill this language's template from --name/--workshop/"
                    "--address, and send it as the voice provider's language field")
    ap.add_argument("--script-version",
                    help="template version; default is that language's latest")
    ap.add_argument("--omit-language-field", action="store_true",
                    help="fill the --language template but send no language "
                    "field, as Hindi does - the A/B for the field itself")
    ap.add_argument("--name", default="Raju Shetty")
    ap.add_argument("--workshop", default="Shetty Motors")
    ap.add_argument("--address", default="Andheri, Mumbai")
    ap.add_argument("--phone", default="9898989898")
    ap.add_argument("--plate-url", help="skip hosting; plate is already public")
    ap.add_argument("--photo-url", help="skip hosting; photo is already public")
    ap.add_argument("--audio-url", help="skip hosting; mp3 is already public")
    ap.add_argument("--image-url",
                    help="skip step 1; drive the avatar from this image directly. "
                         "Useful before the plates exist.")
    ap.add_argument("--trim-audio", type=float, metavar="SECONDS",
                    help="send only the first N seconds of the mp3 to the avatar "
                         "model. Prompt work costs $0.036 per output second on "
                         "standard, so a 10s probe is ~$0.37 against ~$1.06 for "
                         "the full take. "
                         "Hands, fingers and the chest logo are all judgable in "
                         "the first few seconds.")
    ap.add_argument("--only", choices=["image", "audio", "video", "composite"],
                    help="run one step and stop")
    args = ap.parse_args()

    load_env()
    out = pathlib.Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    st = State(out)
    only = args.only

    # [1] image
    if args.image_url:
        st.set("image_url", args.image_url)
    elif not args.image_url and args.photo and not (args.plate or st.get("image_url")):
        # No plate yet: drive the avatar straight from the source photo so the
        # audio -> video -> card path can be proven before the plates land.
        st.set("image_url", publish(
            normalise_for_image_provider(pathlib.Path(args.photo), out / "photo_norm.png")))
        say("image", "no --plate given; using the source photo as the avatar image")
    if only in (None, "image") and not st.get("image_url"):
        if not (args.plate and args.photo):
            die("--plate and --photo are required for the image step")
        plate_url = args.plate_url or publish(
            normalise_for_image_provider(pathlib.Path(args.plate), out / "plate_norm.png"))
        photo_url = args.photo_url or publish(
            normalise_for_image_provider(pathlib.Path(args.photo), out / "photo_norm.png"))
        uniform_ref_url = publish(normalise_for_image_provider(
            pathlib.Path(args.uniform_ref), out / "uniform_ref_norm.png"),
        ) if args.uniform_ref else None
        st.set("image_url", step_image(
            plate_url, photo_url, out / "image_edit.png", uniform_ref_url))
    if only == "image":
        return 0

    # [2] audio
    if only in (None, "audio") and not st.get("audio_seconds"):
        if args.script:
            text = pathlib.Path(args.script).read_text(encoding="utf-8").strip()
        elif args.language:
            # The same fill the pipeline runs, so the take under review is the
            # take a real job would get. The card stays English, so --address
            # is what the card prints and its last segment is what is said.
            version = args.script_version or current_version(args.language)
            if version not in templates_for(args.language):
                die(f"{args.language} has no script {version!r}; "
                    f"known: {sorted(templates_for(args.language))}")
            lang = get_language(args.language)
            if not lang.approved:
                say("audio", f"{lang.name} {version} is a PLACEHOLDER - "
                    "for review, not for a mechanic")
            filled = fill_script(
                version=version, language=args.language, name=args.name,
                workshop=args.workshop, locality=spoken_place_from(args.address),
            )
            text = filled.spoken_text
            (out / "script_spoken.txt").write_text(text + "\n", encoding="utf-8")
            say("audio", f"filled {args.language} {version} -> {out / 'script_spoken.txt'}")
        else:
            die("--script <file> or --language is required for the audio step")
        # The registry decides the field, as AudioStage does - Hindi's entry
        # sends none - so a prototype take matches a pipeline take.
        send = (
            None if args.omit_language_field or not args.language
            else get_language(args.language).tts_language
        )
        mp3, dur = step_audio(text, out, language=send)
        st.set("audio_seconds", dur)
        st.set("audio_path", str(mp3))
    if only == "audio":
        return 0

    # [3] video
    if only in (None, "video") and not st.get("video_path"):
        audio_path = pathlib.Path(st.get("audio_path"))
        if args.trim_audio:
            audio_path = to_mp3(audio_path, out / "audio_trimmed.mp3",
                                seconds=args.trim_audio)
            say("video", f"trimmed audio to {ffprobe_duration(audio_path):.1f}s "
                         f"~${ffprobe_duration(audio_path) * 0.036:.2f} render")
        audio_url = args.audio_url or publish(audio_path)
        step_video(st.get("image_url"), audio_url, out / "video_raw.mp4")
        st.set("video_path", str(out / "video_raw.mp4"))
    if only == "video":
        return 0

    # [4] card + composite
    video_in = pathlib.Path(st.get("video_path"))
    fw, fh = probe_dimensions(video_in)
    card = render_card(
        {"name": args.name, "workshop": args.workshop,
         "address": args.address, "phone": args.phone},
        fw, fh, out / "card.png",
    )
    final = step_composite(video_in, card, out / "final.mp4")
    say("done", f"{final}  ({final.stat().st_size // 1024}KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
