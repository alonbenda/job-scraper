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

-- 4) Server-side filtering: the jobs the logged-in user should see.
-- A job is shown when, for THIS user's keywords:
--   * its title has no exclude keyword, and has a field keyword, and
--   * the title has a role keyword OR the scraper's description check said junior/maybe, and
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
           or j.category in ('junior', 'maybe'))
      and (coalesce(j.location, '') = ''
           or not exists (select 1 from kw k where k.kind = 'location')
           or exists (select 1 from kw k where k.kind = 'location'
                      and position(lower(k.keyword) in lower(j.location)) > 0))
    order by j.first_seen desc
    limit p_limit
  )
  select coalesce(jsonb_agg(
    to_jsonb(h) - 'm_roles' - 'm_fields' - 'u_clicked_at'
    || jsonb_build_object('matched_roles', h.m_roles, 'matched_fields', h.m_fields, 'clicked_at', h.u_clicked_at)
    order by h.first_seen desc), '[]'::jsonb)
  from hits h
$$;
