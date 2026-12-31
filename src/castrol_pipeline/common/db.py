"""Postgres access: pool, transaction scope, and the claim/release helpers.

Connection note: use the Supabase SESSION pooler (5432). Transaction pooling
(6543) cannot hold `FOR UPDATE ... SKIP LOCKED` semantics across statements the
way the reaper expects, and prepared-statement caching breaks against it.
"""

from __future__ import annotations

import atexit
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from ..config import get_settings
from .logging import get_logger

log = get_logger(__name__)

_pool: ConnectionPool | None = None


def get_pool() -> ConnectionPool:
    global _pool
    if _pool is None:
        dsn = get_settings().require("supabase_db_url")
        _pool = ConnectionPool(
            dsn,
            min_size=1,
            max_size=10,
            kwargs={"row_factory": dict_row, "autocommit": False},
            open=True,
        )
        # Without this every CLI invocation ends in psycopg's "couldn't stop
        # thread within 5.0 seconds" warnings, which train the reader to ignore
        # the tail of the output — where the real errors are.
        atexit.register(close_pool)
    return _pool


def close_pool() -> None:
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None


@contextmanager
def connection() -> Iterator[psycopg.Connection]:
    with get_pool().connection() as conn:
        yield conn


#: Namespace for this pipeline's advisory locks, so a key here cannot collide
#: with one taken by anything else sharing the database. Arbitrary constant.
ADVISORY_LOCK_NAMESPACE = 0x6361_7374  # "cast"

#: libpq options for the advisory-lock connection, which sits idle for up to
#: the cycle's whole 8h deadline. Keepalives stop that idle connection being
#: dropped silently in between, and `tcp_user_timeout` puts a ceiling on how
#: long a write to a dead peer can block. Without it the unlock on 2026-11-18
#: waited out the kernel's retransmission timeout, about 15 minutes, before
#: raising "SSL SYSCALL error: Connection timed out".
LOCK_CONNECT_KWARGS: dict[str, Any] = {
    "keepalives": 1,
    "keepalives_idle": 60,
    "keepalives_interval": 10,
    "keepalives_count": 3,
    "tcp_user_timeout": 60_000,  # ms
}


@contextmanager
def advisory_lock(key: int) -> Iterator[bool]:
    """Try to take a session-level advisory lock. Yields whether we got it.

    Deliberately NOT taken from the pool. A session lock lives and dies with
    its Postgres session, and a pooled connection is handed back at the end of
    every statement - so a lock taken on one would be released at a moment
    nothing in the calling code can see. This opens its own connection and
    holds it for the whole block, which makes the lock last exactly as long as
    the work it guards, and releases it if the process is killed.

    **The unlock never raises.** If the connection is already dead, the session
    is gone or going, and the lock goes with it. There is nothing to release.
    Raising from this `finally` did real damage on 2026-11-18. It replaced the
    error that actually ended the cycle, so the traceback named the unlock and
    not the cause, and it skipped everything the caller had left to do.
    """
    dsn = get_settings().require("supabase_db_url")
    conn = psycopg.connect(dsn, autocommit=True, row_factory=dict_row, **LOCK_CONNECT_KWARGS)
    try:
        row = conn.execute(
            "SELECT pg_try_advisory_lock(%s, %s) AS got;",
            (ADVISORY_LOCK_NAMESPACE, key),
        ).fetchone()
        got = bool(row and row["got"])
        try:
            yield got
        finally:
            if got:
                _release_advisory_lock(conn, key)
    finally:
        _close_quietly(conn)


def _release_advisory_lock(conn: psycopg.Connection, key: int) -> None:
    if conn.closed:
        log.warning("db.advisory_unlock_skipped", key=key, reason="connection closed")
        return
    try:
        conn.execute(
            "SELECT pg_advisory_unlock(%s, %s);",
            (ADVISORY_LOCK_NAMESPACE, key),
        )
    except psycopg.Error as exc:
        # The lock belongs to the session. If the session cannot answer, the
        # server ends it, and a lock nobody can reach cannot block anyone
        # once that has happened.
        log.warning("db.advisory_unlock_failed", key=key, error=str(exc)[:300])


def _close_quietly(conn: psycopg.Connection) -> None:
    try:
        conn.close()
    except Exception as exc:  # noqa: BLE001 - closing a dead socket is not news
        log.warning("db.lock_connection_close_failed", error=str(exc)[:300])


@contextmanager
def transaction() -> Iterator[psycopg.Cursor]:
    """A cursor inside a transaction. Commits on clean exit, rolls back on error."""
    with get_pool().connection() as conn, conn.transaction(), conn.cursor() as cur:
        yield cur


def fetch_one(sql: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
    with transaction() as cur:
        cur.execute(sql, params or {})
        return cur.fetchone()


def fetch_all(sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    with transaction() as cur:
        cur.execute(sql, params or {})
        return cur.fetchall()


def execute(sql: str, params: dict[str, Any] | None = None) -> int:
    with transaction() as cur:
        cur.execute(sql, params or {})
        return cur.rowcount


# ------------------------------------------------------------------ claiming --

#: One statement. `attempts` increments at CLAIM time, not at failure time: a
#: worker that dies mid-stage still burns an attempt, otherwise a crash loop
#: retries forever.
_CLAIM_SQL = """
UPDATE stage_runs
   SET status      = 'claimed',
       claimed_by  = %(worker)s,
       claimed_at  = now(),
       attempts    = attempts + 1
 WHERE id = (
       SELECT id
         FROM stage_runs
        WHERE stage = %(stage)s
          AND status = 'pending'
          AND next_attempt_at <= now()
          AND (%(job_id)s::uuid IS NULL OR job_id = %(job_id)s::uuid)
        ORDER BY next_attempt_at
        FOR UPDATE SKIP LOCKED
        LIMIT 1
 )
RETURNING *;
"""


def claim_stage_run(
    stage: str, worker: str, job_id: str | None = None
) -> dict[str, Any] | None:
    """Claim one ready run of `stage`, or return None if the queue is empty.

    `job_id` narrows the queue to one job — `castrol run`. Without it, running
    one mechanic by hand would claim, and pay for, everything else queued.
    """
    return fetch_one(_CLAIM_SQL, {"stage": stage, "worker": worker, "job_id": job_id})


def enqueue_stage_run(
    job_id: str, stage: str, input_hash: str
) -> dict[str, Any] | None:
    """Create a pending run.

    Returns None when one is already in flight for this (job, stage) — the
    partial unique index is what makes double-enqueue impossible rather than
    merely unlikely.
    """
    return fetch_one(
        """
        INSERT INTO stage_runs (job_id, stage, input_hash, status)
        VALUES (%(job_id)s, %(stage)s, %(input_hash)s, 'pending')
        ON CONFLICT (job_id, stage)
          WHERE status IN ('pending', 'claimed', 'running')
          DO NOTHING
        RETURNING *;
        """,
        {"job_id": job_id, "stage": stage, "input_hash": input_hash},
    )


def find_succeeded_run(
    job_id: str, stage: str, input_hash: str
) -> dict[str, Any] | None:
    """The idempotency check: has this exact input already succeeded?"""
    return fetch_one(
        """
        SELECT * FROM stage_runs
         WHERE job_id = %(job_id)s
           AND stage = %(stage)s
           AND input_hash = %(input_hash)s
           AND status = 'succeeded'
         LIMIT 1;
        """,
        {"job_id": job_id, "stage": stage, "input_hash": input_hash},
    )


def mark_running(
    run_id: str,
    *,
    vendor: str,
    vendor_task_id: str,
    model_id: str,
    cost_usd: Any = None,
    billed_seconds: Any = None,
    billed_units: Any = None,
    state: dict[str, Any] | None = None,
) -> None:
    """Async submit: record the task id, the spend, and release the worker.

    Cost lands HERE, not on completion. The submit is what incurred it, and a
    task that never completes still cost money — recording it only on success
    would make exactly the failures worth counting invisible.

    `started_at` is THIS submit's time, reset on every attempt, because it is
    the clock `orchestrator._fail_if_overdue` times the vendor task against.
    It used to be `coalesce(started_at, now())` - the FIRST attempt's time,
    kept across retries on the same row. Once provider 500s earned 12 attempts
    over ~3.5 hours, a run past the 2h limit had its next render failed as
    `VENDOR_TIMEOUT` on the first poll, seconds after submitting it, and that
    failure is terminal. Two Batch 2 regenerations were lost that way on
    2026-11-24, 25 seconds after their 9th submit.
    """
    execute(
        """
        UPDATE stage_runs
           SET status = 'running',
               vendor = %(vendor)s,
               vendor_task_id = %(task)s,
               model_id = %(model)s,
               cost_usd = %(cost)s,
               billed_seconds = %(seconds)s,
               billed_units = %(units)s,
               params = coalesce(%(state)s::jsonb, params),
               started_at = now()
         WHERE id = %(id)s;
        """,
        {
            "id": run_id,
            "vendor": vendor,
            "task": vendor_task_id,
            "model": model_id,
            "cost": cost_usd,
            "seconds": billed_seconds,
            "units": billed_units,
            "state": psycopg.types.json.Jsonb({"state": state}) if state else None,
        },
    )


def mark_succeeded(
    run_id: str,
    *,
    output_key: str | None,
    params: dict[str, Any] | None = None,
    cost_usd: Any = None,
    billed_seconds: Any = None,
    billed_units: Any = None,
) -> None:
    """Finish a run.

    Cost columns use COALESCE so a poller completing an async run cannot erase
    the figure the submit already recorded — the poll itself costs nothing, and
    passing None there must mean "unchanged", not "free".
    """
    execute(
        """
        UPDATE stage_runs
           SET status = 'succeeded',
               output_key = %(key)s,
               params = coalesce(%(params)s::jsonb, params),
               cost_usd = coalesce(%(cost)s, cost_usd),
               billed_seconds = coalesce(%(seconds)s, billed_seconds),
               billed_units = coalesce(%(units)s, billed_units),
               finished_at = now(),
               error_code = NULL,
               error_message = NULL
         WHERE id = %(id)s;
        """,
        {
            "id": run_id,
            "key": output_key,
            "params": psycopg.types.json.Jsonb(params) if params else None,
            "cost": cost_usd,
            "seconds": billed_seconds,
            "units": billed_units,
        },
    )


def mark_failed(
    run_id: str,
    *,
    error_code: str,
    error_message: str,
    retry_in_seconds: int | None,
) -> None:
    """Fail a run.

    `retry_in_seconds is None` means terminal: the run stays `failed` and is not
    picked up again. Otherwise it returns to `pending` behind a backoff.

    A terminal failure that carried a cost is marked `refunded` in the same
    statement. Every failed vendor job refunds its credits, so the figure the
    submit recorded is money that came back; `job_costs` excludes it. The row
    keeps the number rather than zeroing it, because what was reserved is still
    what reconciles against the provider's own record of the call.
    """
    if retry_in_seconds is None:
        execute(
            """
            UPDATE stage_runs
               SET status = 'failed',
                   error_code = %(code)s,
                   error_message = %(msg)s,
                   finished_at = now(),
                   -- Every failed vendor job refunds its credits, with no
                   -- exception (migration 0013). Only a run that actually
                   -- reserved something is marked, so a free stage stays false
                   -- and `job_costs` has nothing to subtract.
                   --
                   -- A spoken video is several vendor tasks in one run. The
                   -- ones the provider FINISHED were charged and stay charged,
                   -- so only the task that failed comes off. A failed speech
                   -- check is our verdict on a finished task: all of it stays.
                   refunded = (cost_usd > 0 AND %(code)s <> 'SPEECH_CHECK_FAILED'
                               AND coalesce((params->'state'->>'spent_usd')::numeric, 0) = 0)
                              IS TRUE,
                   cost_usd = CASE
                       WHEN %(code)s <> 'SPEECH_CHECK_FAILED'
                            AND (params->'state'->>'spent_usd')::numeric > 0
                       THEN (params->'state'->>'spent_usd')::numeric ELSE cost_usd END,
                   billed_seconds = CASE
                       WHEN %(code)s <> 'SPEECH_CHECK_FAILED'
                            AND (params->'state'->>'spent_usd')::numeric > 0
                       THEN (params->'state'->>'spent_s')::numeric ELSE billed_seconds END
             WHERE id = %(id)s;
            """,
            {"id": run_id, "code": error_code, "msg": error_message},
        )
    else:
        execute(
            """
            UPDATE stage_runs
               SET status = 'pending',
                   error_code = %(code)s,
                   error_message = %(msg)s,
                   claimed_by = NULL,
                   claimed_at = NULL,
                   next_attempt_at = now() + make_interval(secs => %(delay)s)
             WHERE id = %(id)s;
            """,
            {
                "id": run_id,
                "code": error_code,
                "msg": error_message,
                "delay": retry_in_seconds,
            },
        )


def release_claim(run_id: str, *, delay_seconds: float, reason: str) -> None:
    """Put a claimed run back in the queue as if it had never been claimed.

    For a request the provider refused before looking at it (a 429), or one
    we chose not to send (a paused provider). `attempts` is handed back,
    because claiming took it and nothing was attempted: without that, a busy
    afternoon of 429s would spend a run's whole retry budget on requests that
    never reached a render. The cost columns are untouched - nothing reached
    `mark_running`, so there is nothing on the row to undo.

    `error_code` is left as it was. The reason goes in `error_message`, where
    `castrol show` prints it, rather than overwriting the code of a real
    failure on an earlier attempt.
    """
    execute(
        """
        UPDATE stage_runs
           SET status = 'pending',
               claimed_by = NULL,
               claimed_at = NULL,
               attempts = greatest(attempts - 1, 0),
               error_message = %(reason)s,
               next_attempt_at = now() + make_interval(secs => %(delay)s)
         WHERE id = %(id)s AND status = 'claimed';
        """,
        {"id": run_id, "delay": float(delay_seconds), "reason": reason[:2000]},
    )


def count_in_flight(stage: str) -> int:
    """Runs of `stage` claimed or running right now: the in-flight cap's count."""
    row = fetch_one(
        """
        SELECT count(*) AS n FROM stage_runs
         WHERE stage = %(stage)s AND status IN ('claimed', 'running');
        """,
        {"stage": stage},
    )
    return int(row["n"]) if row else 0


def reap_stuck_claims(timeout_seconds: int) -> int:
    """Return rows stuck in `claimed` to `pending`.

    Without this a worker OOM silently parks a job forever.
    """
    return execute(
        """
        UPDATE stage_runs
           SET status = 'pending',
               claimed_by = NULL,
               claimed_at = NULL,
               next_attempt_at = now(),
               error_code = 'STUCK_CLAIM_REAPED'
         WHERE status = 'claimed'
           AND claimed_at < now() - make_interval(secs => %(timeout)s);
        """,
        {"timeout": timeout_seconds},
    )
