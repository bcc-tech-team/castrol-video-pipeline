-- How a name, workshop or place is WRITTEN for the voice. 2026-12-31.
--
-- The video model now speaks the script itself, in the language's own script,
-- so the export's English "Sharma Auto Garage" has to become "शर्मा ऑटो गैराज". A
-- text model writes that spelling once, and it is kept here for two reasons:
--
--   * the same place is spelled the same way in every video, and is asked for
--     once rather than per mechanic
--   * a wrong spelling is a one-row fix (`castrol spoken-form`) that every
--     later video picks up. `source = 'person'` marks a corrected row.
--
-- `kind` is in the key because some languages fuse the case ending onto the
-- noun, so "Chennai" as a place ("in Chennai") and as part of a workshop
-- ("from ...") are different strings. `source_text` is the lookup form:
-- lower case, single spaces.

create table spoken_forms (
  language     text        not null check (language ~ '^[a-z]{2,3}$'),
  kind         text        not null check (kind in ('name', 'workshop', 'place')),
  source_text  text        not null check (source_text <> ''),
  spoken_text  text        not null check (spoken_text <> ''),
  source       text        not null default 'model'
                           check (source in ('model', 'person')),
  updated_at   timestamptz not null default now(),
  primary key (language, kind, source_text)
);

comment on table spoken_forms is
  'Local-script spellings the voice reads. Never printed on the card.';

-- Deny-all with no policies, like every other table here.
alter table spoken_forms enable row level security;

-- Every paid call reserves through reserve_vendor_call(), which denies a
-- vendor with no row. Same account as the image provider, its own row, so a
-- loop here cannot spend the image budget. ~$0.005 a call, at most one per job.
insert into vendor_limits
  (vendor, daily_call_cap, daily_cost_cap_usd, billing_unit,
   require_cost_estimate, enabled, notes)
values
  ('apimart_text', 25000, 100.00, 'call', false, true,
   'Prep: spells a name, workshop and place in the local script.')
on conflict (vendor) do nothing;
