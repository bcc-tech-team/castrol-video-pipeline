-- Show which language each video speaks, on the panel, and filter by it.
--
-- 0016 left the views alone because every job was Hindi. By 2026-12-21 half of
-- them were not (735 of 1,474), and the Jobs table gave no way to tell a Telugu
-- video from a Hindi one.
--
-- `jobs.language`, NOT the client's raw `language` field. The raw field is what
-- the Submissions page shows and it is blank on almost every row, including
-- rows whose video is Telugu or Bengali. The job's column is what the video was
-- actually made in.
--
-- The CODE, not a name. The names live with the panel (lib/language.ts), so a
-- new language still needs no migration.
--
-- Every other column is 0014's, restated unchanged and in the same order, with
-- the new one APPENDED: the only shape Postgres accepts on a view `daily_usage`
-- is built on. `daily_usage` and `job_usage_totals` are not affected.
--
-- Apply BEFORE the panel that reads it deploys: selecting a column the view does
-- not have is an error on the Jobs page, not a blank cell.

create or replace view job_usage with (security_invoker = true) as
select
  j.id                  as job_id,
  j.status,
  j.created_at,
  j.failure_reason,
  s.mechanic_id,
  s.phone_e164          as whatsapp_number,
  s.card_phone_e164,
  s.user_name,
  s.workshop_name,
  s.address_raw,
  -- `video_raw` by name, from 0010, and that is the load-bearing part: this is
  -- the RENDER we paid for, never the shorter trimmed file that ships. The
  -- fallback stays — publish copies the asset row without re-probing, and
  -- `billed_seconds` is what the probe measured at submit time (invariant 12),
  -- so it is the same quantity arrived at from the other side.
  ceil(
    coalesce(
      (select max(a.duration_ms) / 1000.0
         from assets a
        where a.job_id = j.id
          and a.kind = 'video_raw'
          and a.duration_ms is not null),
      (select max(sr.billed_seconds)
         from stage_runs sr
        where sr.job_id = j.id
          and sr.stage = 'video'
          and sr.status = 'succeeded')
    )::numeric
  )                 as video_seconds,
  coalesce(
    (select d.cdn_url from deliveries d where d.job_id = j.id),
    (select a.cdn_url
       from assets a
      where a.job_id = j.id
        and a.kind = 'video_final'
        and a.cdn_url is not null
      order by a.created_at desc
      limit 1)
  )                 as video_url,
  j.language
from jobs j
join submissions s on s.id = j.submission_id;

comment on column job_usage.language is
  'The code of the language the video speaks (jobs.language), e.g. hi, te, bn.';

-- ---- the filter's counts ----------------------------------------------------
--
-- The Jobs heading's figures, one row per language. It feeds the number on each
-- language chip AND the heading: the heading is the chosen language's row, or
-- the sum of them all. So the filter costs no extra call - this REPLACES the
-- page's call to `job_usage_totals` (0015) - and next to no time: 12.8ms
-- against that function's 12.2ms over 1,474 jobs, measured 2026-12-21.
--
-- It takes the window and the search but NOT the chosen language. A chip says
-- what clicking it would list, so its number must not move when another one is
-- picked.
--
-- `job_usage_totals` stays because the panel already deployed calls it; nothing
-- does once the new one is out.
--
-- As in 0015, the window and search restate app/page.tsx. Change one, change
-- both. Seconds are per-render ceiled (0014), so they add up exactly.

create or replace function job_usage_by_language(
  p_from timestamptz default null,
  p_to   timestamptz default null,
  p_q    text        default null
)
returns table (language text, jobs bigint, delivered bigint, seconds numeric)
language sql
stable
security invoker
set search_path = public
as $$
  select
    u.language,
    count(*)                                               as jobs,
    count(*) filter (where u.status = 'completed')         as delivered,
    coalesce(sum(u.video_seconds) filter (where u.status = 'completed'), 0)
                                                           as seconds
  from job_usage u
  where (p_from is null or u.created_at >= p_from)
    and (p_to   is null or u.created_at <  p_to)
    and (
      p_q is null or p_q = ''
      or u.mechanic_id     ilike '%' || p_q || '%'
      or u.whatsapp_number ilike '%' || p_q || '%'
    )
  group by u.language
  order by count(*) desc, u.language;
$$;

comment on function job_usage_by_language(timestamptz, timestamptz, text) is
  'Jobs, delivered and seconds of video per language, for one date window and
   search, exact across all pages: the language chips and the heading of the
   admin panel Jobs page. Durations and counts only - no cost, vendor or stage.';

-- Same grants as 0015, for its reasons: only the panel's secret key may call it.
revoke all on function job_usage_by_language(timestamptz, timestamptz, text) from public, anon, authenticated;
grant execute on function job_usage_by_language(timestamptz, timestamptz, text) to service_role;

notify pgrst, 'reload schema';
