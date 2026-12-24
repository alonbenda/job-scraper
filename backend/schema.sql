-- Multi-user schema: run once in the Supabase SQL editor (safe to re-run).
-- The scraper uses the service key (bypasses RLS); the web dashboard uses the
-- anon key + each user's login, so these policies keep one user's filters and
-- dismissed/visited state away from the others.
-- Users themselves live in Supabase Auth (table auth.users; Dashboard ->
-- Authentication -> Users). The tables below point at them via user_id.

-- 1) Keywords: one set per user. Nobody gets defaults automatically.
create table if not exists keywords (
  id bigserial primary key,
  kind text not null check (kind in ('role','field','exclude','location')),
  keyword text not null
);
alter table keywords add column if not exists user_id uuid references auth.users(id) on delete cascade;
alter table keywords alter column user_id set default auth.uid();
alter table keywords drop constraint if exists keywords_kind_keyword_key;
alter table keywords drop constraint if exists keywords_user_kind_keyword_key;
alter table keywords add constraint keywords_user_kind_keyword_key unique (user_id, kind, keyword);

alter table keywords enable row level security;
drop policy if exists "keywords read" on keywords;
drop policy if exists "keywords insert" on keywords;
drop policy if exists "keywords delete" on keywords;
create policy "keywords read"   on keywords for select to authenticated using (user_id = auth.uid());
create policy "keywords insert" on keywords for insert to authenticated with check (user_id = auth.uid());
create policy "keywords delete" on keywords for delete to authenticated using (user_id = auth.uid());

-- 2) Per-user state: last time the dashboard was viewed (drives the NEW badge)
create table if not exists user_state (
  user_id uuid primary key default auth.uid() references auth.users(id) on delete cascade,
  last_viewed_at timestamptz
);
alter table user_state drop column if exists keywords_seeded;
alter table user_state enable row level security;
drop policy if exists "user_state own" on user_state;
create policy "user_state own" on user_state for all to authenticated
  using (user_id = auth.uid()) with check (user_id = auth.uid());

-- 3) Per-user job state: dismissed / clicked
create table if not exists user_jobs (
  user_id uuid not null default auth.uid() references auth.users(id) on delete cascade,
  job_id text not null,
  dismissed boolean not null default false,
  clicked_at timestamptz,
  primary key (user_id, job_id)
);
alter table user_jobs enable row level security;
drop policy if exists "user_jobs own" on user_jobs;
create policy "user_jobs own" on user_jobs for all to authenticated
  using (user_id = auth.uid()) with check (user_id = auth.uid());

-- 4) Job level and required years (filled by the scraper / reclassify_jobs.py) and the
--    user's own years of experience. level: student | junior | mid | senior | unknown, a
--    label from the title (or description phrases). min_years / max_years: the experience
--    range the description asks for ("2-4 years" = 2..4, "3+ years" = 3 and max_years NULL).
--    user_state.experience_years: how many years THIS user has; empty = don't filter.
--    A job matches when the user's number falls inside its range; a job that names no
--    years always matches.
alter table jobs add column if not exists level text;
alter table jobs add column if not exists min_years smallint;
alter table jobs add column if not exists max_years smallint;
alter table user_state add column if not exists experience_years smallint;
alter table user_state drop column if exists max_years;   -- replaced by experience_years

-- 5) Server-side filtering: the jobs the logged-in user should see.
-- A job is shown when, for THIS user's settings:
--   * its title has no exclude keyword, and has a field keyword, and
--   * the title has a role keyword, OR the scraper found it by its description
--     (category set) and it isn't a description-only "senior" with unknown years, and
--   * the job's years range contains the user's experience_years (when they set one), and
--   * its location contains one of the user's location keywords (if they set any; unknown location passes)
--   * and it isn't dismissed (globally, or by this user).
-- Matching is whole-word and case-insensitive; Latin letters, digits, '_' and
-- Hebrew letters count as word characters.
create or replace function kw_match(txt text, kw text) returns boolean
language sql immutable as $$
  select lower(coalesce(txt, '')) ~ (
    '(^|[^a-z0-9_א-ת])'
    || regexp_replace(lower(kw), '([.^$*+?()\[\]{}|\\])', '\\\1', 'g')
    || '($|[^a-z0-9_א-ת])')
$$;

create or replace function my_jobs(p_limit int default 3000) returns jsonb
language sql stable as $$
  with kw as (select kind, keyword from keywords where user_id = auth.uid()),
  hits as (
    select j.*,
      (select coalesce(jsonb_agg(k.keyword), '[]'::jsonb) from kw k where k.kind = 'role'  and kw_match(j.title, k.keyword)) as m_roles,
      (select coalesce(jsonb_agg(k.keyword), '[]'::jsonb) from kw k where k.kind = 'field' and kw_match(j.title, k.keyword)) as m_fields,
      u.clicked_at as u_clicked_at
    from jobs j
    left join user_jobs u on u.job_id = j.id and u.user_id = auth.uid()
    where coalesce(j.dismissed, false) = false
      and coalesce(j.category, '') <> 'rejected'
      and coalesce(u.dismissed, false) = false
      and not exists (select 1 from kw k where k.kind = 'exclude' and kw_match(j.title, k.keyword))
      and exists (select 1 from kw k where k.kind = 'field' and kw_match(j.title, k.keyword))
      and (exists (select 1 from kw k where k.kind = 'role' and kw_match(j.title, k.keyword))
           or (coalesce(j.category, 'rejected') <> 'rejected'
               and (j.min_years is not null or coalesce(j.level, '') <> 'senior')))
      and (j.min_years is null
           or not exists (select 1 from user_state s where s.user_id = auth.uid() and s.experience_years is not null)
           or exists (select 1 from user_state s
                      where s.user_id = auth.uid()
                        and s.experience_years >= j.min_years
                        and (j.max_years is null or s.experience_years <= j.max_years)))
      and (coalesce(j.location, '') = ''
           or not exists (select 1 from kw k where k.kind = 'location')
           or exists (select 1 from kw k where k.kind = 'location'
                      and position(lower(k.keyword) in lower(j.location)) > 0))
    order by j.first_seen desc
    limit p_limit
  )
  select coalesce(jsonb_agg(
    to_jsonb(h) - 'm_roles' - 'm_fields' - 'u_clicked_at'
    || jsonb_build_object(
         'matched_roles', h.m_roles, 'matched_fields', h.m_fields, 'clicked_at', h.u_clicked_at,
         -- rows stored before the level column existed: derive the label like the old dashboard did
         'level', case
           when h.level is not null then h.level
           when h.category = 'maybe' then 'unknown'
           when h.category = 'junior' then 'junior'
           when h.m_roles ?| array['student', 'intern', 'internship'] then 'student'
           else 'junior' end)
    order by h.first_seen desc), '[]'::jsonb)
  from hits h
$$;

-- 5) API spec per site, filled automatically by the scraper (api_fetchers.detect_api).
--    A real spec (e.g. {"type":"greenhouse","token":"acme"}) makes the site use its ATS
--    API; {"type":"none"} means detection ran and found nothing. Set it to NULL to
--    force a new detection on the next run, or write a spec by hand to override.
alter table sites add column if not exists api jsonb;
