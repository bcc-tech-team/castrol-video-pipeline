"""CLI entrypoints. Every `castrol <cmd>` in the docs lands in this file.

    doctor      config + database reachable
    seed-job    create one job by hand from local files   -> seed.py
    register-plate  activate plate artwork + uniform ref  -> seed.py
    register-voice-sample  the clip a language's voice is copied from
    spoken-form     how a name/workshop/place is spelled for the voice
    intake      pull an export window                     -> intake/runner.py
    cycle       pull + work everything, unattended        -> cycle.py
    schedule    enqueue ready stages                      -> orchestrator.py
    work        drain one stage                           -> orchestrator.py
    poll        reconcile in-flight vendor tasks          -> orchestrator.py
    redo        re-run a stage on a finished job (SPENDS) -> orchestrator.py
    find        any identifier -> job(s), or list jobs    -> jobref.py
    run         drive ONE job to a finish (SPENDS)        -> jobrun.py
    reset-for-launch  wipe rehearsal job data, keep plates -> dryrun.py
    seed-panel-data   fabricate panel history (mock only)  -> panelseed.py
    drain       sweep every stage until nothing moves     -> orchestrator.py
    show        one job: runs, cost, assets, checks       -> seed.py:describe
    events      one job's durable timeline                -> common/events.py
    costs       per-generation spend + today's caps       -> job_costs view
    report      the morning number for a batch

Every per-job command (show, events, run, redo) takes ANY identifier - job id,
submission id, client row id, WhatsApp or card phone, mechanic id, stage run id,
vendor task id - and resolves it through jobref.py.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from typing import Annotated

import typer

from .common.logging import configure_logging, get_logger
from .config import get_settings
from .stages.base import DEFAULT_PLAN, PipelineStage

app = typer.Typer(add_completion=False, help="Castrol MAGNATEC video pipeline")
log = get_logger("cli")


def _boot() -> None:
    settings = get_settings()
    configure_logging(settings.log_level)


def _job(ref: str) -> str:
    """Resolve any identifier to exactly one job id, or exit with the candidates."""
    from .jobref import AmbiguousRef, resolve_one

    try:
        return resolve_one(ref)
    except AmbiguousRef as exc:
        typer.echo(str(exc), err=True)
        _print_jobs(exc.matches, err=True)
        raise typer.Exit(2) from None
    except LookupError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(2) from None


def _print_jobs(rows: list[dict], *, err: bool = False) -> None:
    for r in rows:
        stamp = r["created_at"].strftime("%Y-%m-%d %H:%M")
        why = f"  [{r['matched_on']}]" if r.get("matched_on") else ""
        fail = f"  {r['failure_reason']}" if r.get("failure_reason") else ""
        typer.echo(
            f"{r['job_id']}  {stamp}  {r['status']:<9} {str(r['current_stage']):<9} "
            f"{r['phone_e164'] or '-':<13}  client_id={r['client_submission_id'] or '-'}  "
            f"{r['user_name'] or ''}{fail}{why}",
            err=err,
        )


def _parse_date(value: str) -> date:
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise typer.BadParameter(f"Expected YYYY-MM-DD, got {value!r}") from None


@app.command()
def intake(
    from_: Annotated[str, typer.Option("--from", help="Window start, YYYY-MM-DD")],
    to: Annotated[str, typer.Option("--to", help="Window end, YYYY-MM-DD")],
    fixture: Annotated[
        str | None,
        typer.Option("--fixture", help="Read a saved export JSON instead of calling the API"),
    ] = None,
    no_media: Annotated[
        bool, typer.Option("--no-media", help="Skip the photo fetch (row logic only)")
    ] = False,
) -> None:
    """Pull one export window, validate, land photos, create jobs."""
    _boot()
    from .intake.runner import run_intake
    from .orchestrator import _checked_mode

    _checked_mode()  # a real pull over rehearsal data would dedupe it away

    counters = run_intake(
        from_date=_parse_date(from_),
        to_date=_parse_date(to),
        fixture=fixture,
        fetch_media=not no_media,
    )
    typer.echo(json.dumps(counters.as_dict(), indent=2))


@app.command()
def cycle(
    lookback_days: Annotated[
        int, typer.Option("--lookback-days", help="How far back the pull window reaches")
    ] = 1,
    deadline_minutes: Annotated[
        int, typer.Option("--deadline-minutes", help="Stop working after this long")
    ] = 480,
    interval: Annotated[int, typer.Option(help="Seconds between ticks when idle")] = 20,
    no_fetch: Annotated[
        bool, typer.Option("--no-fetch", help="Skip intake; only finish existing work")
    ] = False,
) -> None:
    """One unattended run: pull the window, then work every job to a finish.

    This is what the twice-daily timer runs — see `deploy/`. It holds a database
    advisory lock, so a second cycle starting while this one is still rendering
    exits immediately rather than piling more load onto a paid vendor.

    The window is computed on the CLIENT's calendar and overlaps deliberately;
    re-pulling is free because intake dedupes on the client's own row id.

    EXIT CODES: 0 normally, including a clean run that found nothing to do.
    1 if the export pull failed, or if the deadline was reached with work still
    outstanding. 75 if the database connection was lost mid-run. 143 if a
    SIGTERM stopped it between steps. None of these loses anything —
    readiness is recomputed, so the next cycle resumes — but all are worth
    waking up for.
    """
    _boot()
    from .cycle import run_cycle

    out = run_cycle(
        lookback_days=lookback_days,
        deadline_minutes=deadline_minutes,
        interval_s=interval,
        fetch=not no_fetch,
    )
    typer.echo(json.dumps(out, indent=2, default=str))
    raise typer.Exit(cycle_exit_code(out))


#: EX_TEMPFAIL from sysexits.h: a temporary failure, try again later.
EXIT_DB_LOST = 75
#: 128 + SIGTERM, the code a shell reports for a process a SIGTERM ended.
EXIT_INTERRUPTED = 143


def cycle_exit_code(out: dict) -> int:
    """The exit code for one cycle's summary. The most serious cause wins.

    A lost database comes first because it explains the others: a cycle that
    lost its database also stopped early with work left.
    """
    if out.get("db_lost"):
        return EXIT_DB_LOST
    if out.get("interrupted"):
        return EXIT_INTERRUPTED
    if out.get("intake_error") or out.get("deadline_hit"):
        return 1
    return 0


@app.command("seed-job")
def seed_job_cmd(
    photo: Annotated[str, typer.Option(help="Mechanic photo (local file)")],
    name: Annotated[str, typer.Option(help="Mechanic name — spoken and on the card")],
    workshop: Annotated[str, typer.Option(help="Workshop name — spoken and on the card")],
    address: Annotated[str, typer.Option(help="Full address, as printed on the card")],
    phone: Annotated[str, typer.Option(help="Indian mobile — card only, never spoken")],
    plate: Annotated[
        str | None, typer.Option(help="Plate image to upload and activate")
    ] = None,
    plate_id: Annotated[
        str | None, typer.Option("--plate-id", help="Use an already-registered plate")
    ] = None,
    uniform_ref: Annotated[
        str | None,
        typer.Option(
            "--uniform-ref",
            help="Plain-background shot of the uniform, handed to the image edit "
                 "as a third input. Only read alongside --plate.",
        ),
    ] = None,
    spoken_place: Annotated[
        str | None,
        typer.Option(
            "--spoken-place",
            help="What the voice says. Defaults to the last segment of --address, "
                 "so landmarks are not read aloud.",
        ),
    ] = None,
    uniform: Annotated[str, typer.Option(help="uniform_id for the plate")] = "u1_tshirt",
    background: Annotated[
        str, typer.Option(help="background_id for the plate")
    ] = "bg2_dark_sedan",
    language: Annotated[
        str,
        typer.Option(
            help="Spoken language, code or name (hi, ta, Tamil, ...). The card "
                 "stays English. An unapproved language fails at prep unless "
                 "ALLOW_PLACEHOLDER_SCRIPTS=true.",
        ),
    ] = "hi",
) -> None:
    """Create one job by hand from local files. Idempotent on (photo, phone).

    The manual-entry path — a single mechanic, a plate test, a client sample —
    without the export API in the way. It creates the rows and lands the photo;
    it does not run anything. Follow it with `drain`.
    """
    _boot()
    from pathlib import Path

    from .seed import seed_job

    out = seed_job(
        photo=Path(photo),
        plate=Path(plate) if plate else None,
        plate_id=plate_id,
        uniform_ref=Path(uniform_ref) if uniform_ref else None,
        name=name,
        workshop=workshop,
        address=address,
        phone=phone,
        spoken_place=spoken_place,
        uniform_id=uniform,
        background_id=background,
        language=language,
    )
    typer.echo(json.dumps(out, indent=2))


@app.command("register-voice-sample")
def register_voice_sample_cmd(
    language: Annotated[str, typer.Option(help="Language code or name, e.g. te")],
    file: Annotated[str, typer.Option(help="10-12s WAV of the voice alone, no music")],
) -> None:
    """Upload the clip the video model copies one language's voice from.

    Cut it from a recording that SAYS THE PRODUCT NAME: that, with the word
    split by dashes, is what fixed Hindi "Synthetic". It must not contain a
    mechanic's name. Refuses to overwrite - set a new VOICE_SAMPLE_VERSION
    instead, which regenerates open jobs. Costs nothing and runs nothing.
    """
    _boot()
    from pathlib import Path

    from .common.s3 import get_storage, voice_sample_key
    from .prep.script import resolve_language
    from .stages.media import probe_duration_seconds

    path = Path(file)
    data = path.read_bytes()
    if not (data[:4] == b"RIFF" and data[8:12] == b"WAVE"):
        raise typer.BadParameter("not a WAV file")
    seconds = probe_duration_seconds(path)
    if not 8 <= seconds <= 15:
        raise typer.BadParameter(f"{seconds:.1f}s long; 10-12s matches the voice best")
    key = voice_sample_key(resolve_language(language), get_settings().voice_sample_version)
    store = get_storage()
    if store.exists(key):
        raise typer.BadParameter(f"{key} exists; bump VOICE_SAMPLE_VERSION to replace it")
    store.put(key, data, content_type="audio/wav")
    typer.echo(json.dumps({"key": key, "seconds": round(seconds, 2)}))


@app.command("spoken-form")
def spoken_form_cmd(
    language: Annotated[str, typer.Option(help="Language code or name, e.g. te")],
    kind: Annotated[str, typer.Option(help="name | workshop | place")],
    text: Annotated[str, typer.Option(help="The English text, as in the export")],
    say: Annotated[
        str | None, typer.Option(help="The local-script spelling to use from now on")
    ] = None,
) -> None:
    """Show, or correct, how the voice is told to say something.

    A word that is swallowed or garbled is fixed by splitting it into syllables
    with dashes. Later videos pick the correction up by themselves; to remake a
    finished one, `castrol redo <ref> --stage prep` (SPENDS on the next work).
    """
    _boot()
    from .prep import spoken_forms
    from .prep.normalise import expand_for_speech
    from .prep.script import get_language, resolve_language

    lang = get_language(resolve_language(language))
    if kind not in spoken_forms.KINDS:
        raise typer.BadParameter(f"--kind is one of {', '.join(spoken_forms.KINDS)}")
    # Stored under what prep looks up, which is the text after expansion.
    source = expand_for_speech(text, language=lang.code)
    if say is not None:
        if lang.local is None or not spoken_forms.is_local(say, lang.local, source):
            raise typer.BadParameter(f"--say must be written entirely in {lang.name} script")
        spoken_forms.save(lang.code, kind, source, say, person=True)
    found = spoken_forms.known(lang.code, {kind: source})
    typer.echo(json.dumps({"language": lang.code, "kind": kind, "text": source,
                           "spoken": found.get(kind)}, ensure_ascii=False))


@app.command("register-plate")
def register_plate_cmd(
    plate: Annotated[str, typer.Option(help="Plate artwork (local file)")],
    uniform: Annotated[str, typer.Option(help="uniform_id, e.g. u1_tshirt")],
    background: Annotated[str, typer.Option(help="background_id, e.g. bg2_dark_sedan")],
    uniform_ref: Annotated[
        str | None,
        typer.Option(
            "--uniform-ref",
            help="Plain-background shot of the uniform. Handed to the image edit "
                 "as a third reference so the garment's fabric and printed marks "
                 "are copied rather than reconstructed. Omit and this "
                 "combination submits plate + photo only.",
        ),
    ] = None,
    approved_by: Annotated[
        str, typer.Option("--approved-by", help="Who approved this artwork")
    ] = "register-plate",
) -> None:
    """Upload plate artwork for one combination and make it the active one.

    Append-only: the current row for this combination is RETIRED and a new one
    inserted, so every job keeps pointing at the artwork it was actually built
    from (invariant 31). Registering is also how a uniform reference is
    attached or removed — there is no in-place edit, deliberately.

    The reference belongs to the uniform, not the background, so the same file
    is normally registered against all three of that uniform's combinations. It
    is content-addressed in S3, so doing that uploads one object.

    Costs nothing and runs nothing. Existing jobs are untouched; new ones pick
    up the new row. A job that has not yet run its image stage will regenerate
    rather than skip, because the reference is in that stage's input_hash.
    """
    _boot()
    from pathlib import Path

    from .seed import register_plate

    plate_id = register_plate(
        Path(plate),
        uniform_id=uniform,
        background_id=background,
        approved_by=approved_by,
        uniform_ref=Path(uniform_ref) if uniform_ref else None,
    )
    typer.echo(json.dumps({
        "plate_id": plate_id,
        "uniform_id": uniform,
        "background_id": background,
        "uniform_ref": bool(uniform_ref),
    }, indent=2))


@app.command()
def find(
    ref: Annotated[
        str | None,
        typer.Argument(help="Any identifier. Omit to list recent jobs instead."),
    ] = None,
    status: Annotated[
        str | None, typer.Option(help="pending | running | completed | failed | cancelled")
    ] = None,
    since: Annotated[str | None, typer.Option(help="Created on or after, YYYY-MM-DD")] = None,
    limit: Annotated[int, typer.Option(help="Max jobs listed")] = 50,
) -> None:
    """Which job is this? Or: which jobs are failed / running / from today?

    With an identifier, every kind is tried at once and each hit says what it
    matched on — a ten-digit string can be a phone and a client row id both.
    """
    _boot()
    from .jobref import list_jobs, resolve

    rows = resolve(ref) if ref else list_jobs(status=status, since=since, limit=limit)
    if not rows:
        typer.echo("no matching jobs", err=True)
        raise typer.Exit(1)
    _print_jobs(rows)


@app.command()
def run(
    ref: Annotated[str, typer.Argument(help="Any identifier for ONE job")],
    retry: Annotated[
        bool,
        typer.Option(
            "--retry",
            help="Also re-attempt stages that failed terminally. Without it a "
                 "failed stage stays failed.",
        ),
    ] = False,
    timeout_minutes: Annotated[
        int, typer.Option("--timeout-minutes", help="Stop waiting after this long")
    ] = 150,
    interval: Annotated[int, typer.Option(help="Seconds between polls")] = 30,
    yes: Annotated[bool, typer.Option("--yes", help="Skip the spend confirmation")] = False,
) -> None:
    """Drive ONE job to a finish: schedule, work, poll, wait. SPENDS.

    Only this job's runs are claimed or polled, so nothing else queued is paid
    for. Safe to interrupt and safe to repeat — after Ctrl-C, a dropped session
    or a reboot, run it again and it carries on from the database. Fine to run
    while a cycle is running.

    A completed job has nothing to run; re-rendering one is `redo`.

    EXIT CODES: 0 completed, 1 failed or timed out, 2 no such job / ambiguous,
    3 another `run` already holds this job.
    """
    _boot()
    from .common import db
    from .jobrun import paid_stages_left, run_job, stage_table

    job_id = _job(ref)
    job = db.fetch_one(
        "SELECT status, failure_reason FROM jobs WHERE id = %(id)s;", {"id": job_id}
    )
    table = stage_table(job_id)
    typer.echo(f"job {job_id}  status={job['status']}"
               + (f"  ({job['failure_reason']})" if job["failure_reason"] else ""))
    for row in table:
        extra = f"  {row['error_code']}" if row.get("error_code") else ""
        typer.echo(f"  {row['stage']:<10} {row['status'] or '-':<10}{extra}")

    if job["status"] == "completed":
        typer.echo(
            "Already completed - nothing to run. "
            "To re-render: castrol redo <ref> --stage <stage>"
        )
        return
    if job["status"] == "cancelled":
        typer.echo("Job is cancelled - not running it.")
        raise typer.Exit(1)

    blocked = [r["stage"] for r in table if r["status"] == "failed"]
    if blocked and not retry:
        typer.echo(f"Failed stage(s) {blocked} stay failed without --retry.")

    paid = paid_stages_left(table, retry_failed=retry)
    if paid and get_settings().effective_stage_mode == "real":
        typer.echo(
            f"May SPEND on: {paid}  (video ~ $0.014 + $0.036/s standard, "
            "$0.072/s pro, ~$0.91 for 25s)"
        )
        if not yes and not typer.confirm("Proceed?"):
            raise typer.Abort()

    out = run_job(job_id, retry_failed=retry, timeout_minutes=timeout_minutes, interval_s=interval)
    typer.echo(json.dumps(out, indent=2, default=str))
    if out.get("skipped"):
        raise typer.Exit(3)
    if out.get("timed_out") or out.get("status") != "completed":
        raise typer.Exit(1)


@app.command()
def show(ref: Annotated[str, typer.Argument(help="Any job identifier")]) -> None:
    """Everything known about one job: runs, cost, assets, checks."""
    _boot()
    from .seed import describe

    typer.echo(describe(_job(ref)))


@app.command()
def events(
    ref: Annotated[str, typer.Argument(help="Any job identifier")],
    limit: Annotated[int, typer.Option(help="Max events")] = 200,
) -> None:
    """The durable timeline for one job, oldest first.

    Queried newest-first (that is the index), then reversed for display —
    a run reads forwards.
    """
    _boot()
    from .common.events import job_timeline

    rows = job_timeline(_job(ref), limit)
    for row in reversed(rows):
        stamp = row["created_at"].strftime("%H:%M:%S")
        stage = row["stage"] or "-"
        extra = json.dumps(row["fields"], default=str) if row["fields"] else ""
        typer.echo(f"{stamp}  {row['level']:<7} {stage:<10} {row['event']:<24} {extra}")


@app.command()
def costs(
    since: Annotated[str | None, typer.Option(help="YYYY-MM-DD")] = None,
    limit: Annotated[int, typer.Option(help="Max jobs listed")] = 50,
) -> None:
    """Per-generation spend, and today's usage against the caps."""
    _boot()
    from .common import db

    jobs = db.fetch_all(
        """
        SELECT job_id, status, cost_usd, video_seconds, paid_calls, failed_runs,
               created_at
          FROM job_costs
         WHERE (%(since)s::date IS NULL OR created_at >= %(since)s::date)
         ORDER BY created_at DESC
         LIMIT %(limit)s;
        """,
        {"since": since, "limit": limit},
    )
    usage = db.fetch_all(
        """
        SELECT u.vendor, u.usage_date, u.calls, u.cost_usd, u.seconds,
               l.daily_cost_cap_usd, l.daily_call_cap
          FROM vendor_usage u
          JOIN vendor_limits l ON l.vendor = u.vendor
         WHERE u.usage_date = (now() at time zone 'Asia/Kolkata')::date
         ORDER BY u.vendor;
        """
    )
    total = sum(float(j["cost_usd"] or 0) for j in jobs)
    typer.echo(
        json.dumps(
            {
                "jobs": [dict(j) for j in jobs],
                "job_count": len(jobs),
                "total_usd": round(total, 4),
                "mean_usd": round(total / len(jobs), 4) if jobs else None,
                "today_by_vendor": [dict(u) for u in usage],
            },
            indent=2,
            default=str,
        )
    )


@app.command()
def redo(
    ref: Annotated[str, typer.Argument(help="Any job identifier")],
    stage: Annotated[str, typer.Option("--stage", help="Stage to re-run")],
    yes: Annotated[
        bool, typer.Option("--yes", help="Skip the confirmation prompt")
    ] = False,
) -> None:
    """Make one stage runnable again for a finished job, and everything after it.

    For when an input the hash cannot see has changed — a reworded avatar
    prompt, a corrected model id, a plate reissued under the same key.

    This SPENDS MONEY on the next `work`/`drain`. It clears the way and
    schedules; it does not run anything itself.
    """
    _boot()
    from .common import db
    from .orchestrator import redo_stage

    job_id = _job(ref)
    try:
        target = PipelineStage(stage)
    except ValueError:
        raise typer.BadParameter(
            f"Unknown stage {stage!r}. Known: {[str(s) for s in PipelineStage]}"
        ) from None

    # Show the bill before touching anything. The video stage is 96% of spend
    # and re-running it by accident is the expensive mistake this guards.
    prior = db.fetch_one(
        """
        SELECT cost_usd, billed_seconds FROM stage_runs
         WHERE job_id = %(job)s AND stage = %(stage)s AND status = 'succeeded'
         ORDER BY finished_at DESC LIMIT 1;
        """,
        {"job": job_id, "stage": str(target)},
    )
    if prior is None:
        typer.echo(f"No succeeded {target} run for this job — nothing to redo.")
        raise typer.Exit(1)

    cost = float(prior["cost_usd"] or 0)
    typer.echo(
        f"Re-running {target} for {job_id}.\n"
        f"  last attempt cost ${cost:.4f} (~Rs {cost * 100:.2f}) "
        f"for {prior['billed_seconds'] or '?'}s\n"
        f"  the next `castrol work --stage {target}` will spend about that again"
    )
    if not yes and not typer.confirm("Proceed?"):
        raise typer.Abort()

    typer.echo(json.dumps(redo_stage(job_id, target), indent=2))


@app.command("retry-failed")
def retry_failed(
    stage: Annotated[str, typer.Option("--stage", help="Stage whose failures to retry")],
    code: Annotated[
        list[str] | None,
        typer.Option("--code", help="Only failures with this error code (repeatable)"),
    ] = None,
    yes: Annotated[
        bool, typer.Option("--yes", help="Skip the confirmation prompt")
    ] = False,
) -> None:
    """Re-queue every job whose latest run of one stage failed terminally.

    The bulk form of `castrol run <ref> --retry`: it re-enqueues and returns,
    and the next `castrol cycle --no-fetch` renders and delivers them all.

    This SPENDS MONEY on the next cycle. It runs nothing itself.
    """
    _boot()
    from collections import Counter

    from .orchestrator import failed_at_stage, retry_failed_jobs

    try:
        target = PipelineStage(stage)
    except ValueError:
        raise typer.BadParameter(
            f"Unknown stage {stage!r}. Known: {[str(s) for s in PipelineStage]}"
        ) from None

    rows = failed_at_stage(target, [c.upper() for c in code] if code else None)
    if not rows:
        typer.echo(f"No jobs whose latest {target} run failed - nothing to retry.")
        raise typer.Exit(0)

    typer.echo(f"{len(rows)} job(s) whose latest {target} run failed:")
    # Task ids and minute counts vary per row; masked, the same failure groups.
    def shape(msg: str | None) -> str:
        return re.sub(r"\b[0-9a-f]{16,}\b|\b\d+ min\b", "*", msg or "")[:90]

    for (err, msg), n in Counter(
        (r["error_code"], shape(r["error_message"])) for r in rows
    ).most_common():
        typer.echo(f"  {n:>4}  {err}  {msg}")
    typer.echo(
        f"Each is re-queued at {target} and re-run by the next cycle. Failed "
        "vendor calls refund, so only renders that succeed are billed."
    )
    if not yes and not typer.confirm("Re-queue them?"):
        raise typer.Abort()

    typer.echo(json.dumps(retry_failed_jobs([str(r["job_id"]) for r in rows]), indent=2))


@app.command()
def work(
    stage: Annotated[str, typer.Option("--stage", help="Stage to drain")],
    limit: Annotated[int, typer.Option(help="Max runs to process")] = 1000,
) -> None:
    """Claim and execute pending runs of one stage."""
    _boot()
    from .orchestrator import drain_stage

    try:
        target = PipelineStage(stage)
    except ValueError:
        raise typer.BadParameter(
            f"Unknown stage {stage!r}. Known: {[str(s) for s in PipelineStage]}"
        ) from None

    processed = drain_stage(target, limit=limit)
    typer.echo(json.dumps({"stage": str(target), "processed": processed}))


@app.command()
def poll(
    limit: Annotated[int, typer.Option(help="Max in-flight tasks to check")] = 100,
    watch: Annotated[
        bool, typer.Option("--watch", help="Keep polling until nothing is in flight")
    ] = False,
    interval: Annotated[int, typer.Option(help="Seconds between passes with --watch")] = 30,
) -> None:
    """Reconcile in-flight async vendor tasks.

    One pass by default — that is what a cron-driven poller wants. `--watch`
    blocks until the queue is empty, which is what a person waiting on a
    20-minute avatar render wants. Ctrl-C is safe: the task keeps running at
    the vendor and the next poll picks it up.
    """
    _boot()
    import time as _time

    from .common import db
    from .orchestrator import poll_once, reap

    def _inflight() -> int:
        row = db.fetch_one(
            "SELECT count(*) AS n FROM stage_runs "
            "WHERE status = 'running' AND vendor_task_id IS NOT NULL;"
        )
        return int(row["n"]) if row else 0

    total = 0
    while True:
        reaped = reap()
        completed = poll_once(limit=limit)
        total += completed
        remaining = _inflight()
        typer.echo(json.dumps(
            {"reaped": reaped, "completed": completed, "in_flight": remaining}
        ))
        if not watch or remaining == 0:
            break
        _time.sleep(interval)

    if watch:
        typer.echo(json.dumps({"watched": True, "completed_total": total}))


@app.command()
def drain(
    passes: Annotated[int, typer.Option(help="Max sweeps over the whole plan")] = 20,
) -> None:
    """Run every stage and the poller repeatedly until nothing moves.

    This is the 1.4 acceptance path: a full batch drained end-to-end. It is a
    single-process convenience for local runs — production uses N workers and a
    separate poller.
    """
    _boot()
    from .orchestrator import drain_stage, poll_once, reap

    totals: dict[str, int] = {}
    for sweep in range(passes):
        moved = 0
        for stage in DEFAULT_PLAN:
            n = drain_stage(stage)
            if n:
                totals[str(stage)] = totals.get(str(stage), 0) + n
                moved += n
        reap()
        completed = poll_once()
        if completed:
            totals["poll"] = totals.get("poll", 0) + completed
            moved += completed
        if moved == 0:
            log.info("drain.quiet", sweeps=sweep + 1)
            break
    typer.echo(json.dumps(totals, indent=2))


@app.command()
def schedule() -> None:
    """Enqueue ready stages for every job that is not finished.

    Normally the orchestrator does this after each run. This exists to recover a
    batch whose scheduling was interrupted.
    """
    _boot()
    from .common import db
    from .orchestrator import advance_job, schedule_ready

    jobs = db.fetch_all("SELECT id FROM jobs WHERE status NOT IN ('completed', 'cancelled');")
    enqueued = 0
    for row in jobs:
        enqueued += len(schedule_ready(str(row["id"])))
        advance_job(str(row["id"]))
    typer.echo(json.dumps({"jobs": len(jobs), "enqueued": enqueued}))


@app.command()
def report(batch_id: Annotated[str | None, typer.Option(help="Defaults to latest")] = None) -> None:
    """The morning number: pulled / new / rejected / created / completed / failed."""
    _boot()
    from .common import db
    from .common.alerts import recent as recent_alerts

    batch = db.fetch_one(
        "SELECT * FROM batches WHERE id = %(id)s;" if batch_id
        else "SELECT * FROM batches ORDER BY started_at DESC LIMIT 1;",
        {"id": batch_id} if batch_id else {},
    )
    if batch is None:
        typer.echo(json.dumps({"error": "no batches"}))
        raise typer.Exit(1)

    stages = db.fetch_all(
        """
        SELECT sr.stage, sr.status, count(*) AS n
          FROM stage_runs sr
          JOIN jobs j ON j.id = sr.job_id
         WHERE j.batch_id = %(id)s
         GROUP BY sr.stage, sr.status
         ORDER BY sr.stage, sr.status;
        """,
        {"id": str(batch["id"])},
    )
    jobs = db.fetch_all(
        "SELECT status, count(*) AS n FROM jobs WHERE batch_id = %(id)s GROUP BY status;",
        {"id": str(batch["id"])},
    )

    typer.echo(
        json.dumps(
            {
                "batch_id": str(batch["id"]),
                "window": [str(batch["from_date"]), str(batch["to_date"])],
                "status": batch["status"],
                "pulled": batch["submissions_pulled"],
                "new": batch["submissions_new"],
                "rejected": batch["submissions_rejected"],
                "jobs_created": batch["jobs_created"],
                "reject_codes": batch["stage_failure_counts"],
                "jobs_by_status": {r["status"]: r["n"] for r in jobs},
                # The line a person reads first: is there anything to do?
                "alerts_24h": [f"{a['event']}: {a['summary']}" for a in recent_alerts(24)],
                "stage_runs": [
                    {"stage": r["stage"], "status": r["status"], "n": r["n"]} for r in stages
                ],
            },
            indent=2,
            default=str,
        )
    )


@app.command("alerts")
def alerts_cmd(
    hours: Annotated[float, typer.Option(help="How far back to look")] = 24,
) -> None:
    """What needs a person: credits too low, a long provider outage, a job
    past its retry cap. Newest first. Exit 1 if there are any, so a cron or a
    shell `&&` can act on it."""
    _boot()
    from .common.alerts import recent

    rows = recent(hours)
    for r in rows:
        typer.echo(f"{r['created_at']:%Y-%m-%d %H:%M} {r['event']:<24} {r['summary']}")
    if not rows:
        typer.echo(f"No alerts in the last {hours:g}h.")
    raise typer.Exit(1 if rows else 0)


@app.command("seed-panel-data")
def seed_panel_data_cmd(
    days: Annotated[int, typer.Option("--days", help="How many days of history")] = 14,
    per_day: Annotated[int, typer.Option("--per-day", help="Average jobs per day")] = 40,
    seed_value: Annotated[
        int, typer.Option("--seed", help="Same seed, same history")
    ] = 20260923,
) -> None:
    """Fabricate panel history: N days of finished jobs, with durations.

    For checking the admin panel, not for checking the pipeline. A rehearsal
    dates every job today, which is the wrong shape for a usage chart. This
    writes rows straight in, then re-reads `daily_usage`, `job_usage` and
    `job_usage_totals` and prints whether they agree with what it inserted -
    so a wrong number on screen is either a view bug or a panel bug, and you
    can tell which. Mock mode only. Removed by `reset-for-launch`.
    """
    _boot()
    from .panelseed import seed, verify

    expected = seed(days=days, per_day=per_day, seed_value=seed_value)
    result = verify(expected)
    typer.echo(json.dumps({
        "seeded": {
            "jobs": expected.jobs,
            "completed": expected.completed,
            "failed": expected.failed,
            "running": expected.running,
            "seconds_of_video": expected.seconds,
            "reported_failures": expected.reports,
            "days": len(expected.per_day),
        },
        "views_agree": result["agree"],
        "checks": {k: v for k, v in result.items() if k != "mismatches"},
        "mismatches": result["mismatches"],
        "per_day": {str(d): v for d, v in sorted(expected.per_day.items())},
    }, indent=2, default=str))
    if not result["agree"]:
        raise typer.Exit(1)


@app.command("reset-for-launch")
def reset_for_launch_cmd(
    confirm: Annotated[
        str | None,
        typer.Option("--confirm", help="Type RESET to skip the prompt (no terminal)"),
    ] = None,
) -> None:
    """Empty every job table before launch. Keeps plates, caps and panel logins.

    For after the rehearsal: the rehearsal pulled the client's real rows, and a
    real run would treat each of those mechanics as already done. Frees nothing
    in S3 - the rehearsal's files are under castrol-dryrun/ and are removed with
    an admin session (deploy/README.md).
    """
    _boot()
    from .dryrun import JOB_TABLES, KEPT_TABLES, reset_for_launch, table_counts

    typer.echo("Will EMPTY these tables:")
    for table, n in table_counts().items():
        typer.echo(f"  {table:<14} {n} rows")
    typer.echo(f"Keeps: {', '.join(KEPT_TABLES)}, the panel logins, the migrations ledger.")
    typer.echo(f"Database: {get_settings().require('supabase_db_url').split('@')[-1]}")
    answer = confirm or typer.prompt("Type RESET to wipe", default="", show_default=False)
    if answer != "RESET":
        typer.echo("Not wiped.")
        raise typer.Exit(1)
    out = reset_for_launch()
    typer.echo(json.dumps({**out, "tables": list(JOB_TABLES)}, indent=2))


@app.command()
def doctor() -> None:
    """Check that config and the database are actually usable."""
    _boot()
    settings = get_settings()
    out: dict[str, object] = {
        "environment": settings.environment,
        "storage_backend": settings.storage_backend,
        "stage_mode": settings.effective_stage_mode,
        "s3_prefix": settings.s3_prefix,
        "delivery_enabled": settings.delivery_enabled,
        "script_version": settings.script_version,
        "video_model": settings.video_model_id,
        "video_backup_model": settings.video_backup_model_id or None,
    }
    if settings.video_speaks_script:
        from .common.s3 import get_storage, voice_sample_key
        from .prep.script import LANGUAGES

        store = get_storage()
        out["voice_samples_missing"] = [
            lang.code for lang in LANGUAGES
            if lang.local
            and not store.exists(voice_sample_key(lang.code, settings.voice_sample_version))
        ]

    try:
        from .common import db

        row = db.fetch_one("SELECT count(*) AS n FROM jobs;")
        out["db"] = "ok"
        from .dryrun import DryRunGuard, check_mode_is_safe, rehearsal_residue

        out["rehearsal_residue"] = rehearsal_residue()
        try:
            check_mode_is_safe()
            out["mode_guard"] = "ok"
        except (DryRunGuard, ValueError) as exc:
            out["mode_guard"] = f"REFUSED: {exc}"
        out["jobs"] = row["n"] if row else 0
        caps = db.fetch_all("SELECT vendor, daily_call_cap, enabled FROM vendor_limits;")
        out["vendor_limits"] = [dict(c) for c in caps]
        if not caps:
            out["vendor_warning"] = (
                "vendor_limits is empty: reserve_vendor_call() denies every paid "
                "call. Expected in stub mode; apply 0002_seed before stage 1.5."
            )
    except Exception as exc:  # noqa: BLE001
        out["db"] = f"FAILED: {exc}"

    typer.echo(json.dumps(out, indent=2, default=str))


if __name__ == "__main__":
    app()
