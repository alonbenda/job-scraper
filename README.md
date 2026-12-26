# 🔍 Job Scraper v2

Monitors **90+ career pages** for job listings matching your keywords in Israel. Results land in Supabase and are viewed through a web dashboard where every user signs up and sets their own filter keywords.

## Features

- **90+ company career sites** pre-configured (Israeli tech companies + global companies with Israel offices), plus general Google-search discovery for new sites
- **Dual scraping strategy**: fast HTTP fetch for static sites, Selenium for JS-rendered pages
- **Per-user keyword filtering**: the scraper stores every job that could match *any* user; each user's dashboard then filters the shared jobs by that user's own keywords (role / field / exclude / location)
- **Israel location filter**: only shows jobs in Israeli locations
- **Web dashboard** (`frontend/web/`, deployed on Netlify): browse jobs, site status, edit your filters; sign-up on the login screen — see "Global dashboard" below
- **Duplicate detection**: link-based job IDs (falls back to title+location when a site's links don't discriminate between openings) so re-scans don't re-notify
- **Shared Supabase backend**: this same codebase runs both locally (Task Scheduler) and in the cloud (GitHub Actions) — both write into the same `sites`/`jobs` tables, so the dashboard shows results from either

## Quick Start

### 1. Install
```bash
pip install -r requirements.txt
```
Also need: **Google Chrome** installed.

### 2. Configure
Either run the setup wizard:
```bash
python backend/job_scraper.py --setup
```
Or edit `config.json` directly — keywords, `location_filter`, etc. `config.json` never holds secrets: Supabase (`SUPABASE_URL` / `SUPABASE_KEY`) are read from environment variables only. Without Supabase configured, the scraper falls back to local files (`config.json`'s `urls`, `seen_jobs.json`).

### 3. Run
```bash
python backend/job_scraper.py              # Scan all sites
python backend/job_scraper.py --list       # See all configured sites
python backend/job_scraper.py --reset      # Clear history, rescan everything
```

### 4. Schedule locally
Right-click `setup_scheduler.bat` → **Run as Administrator** (runs every 60 min). `scripts/run_scraper.bat` is a double-click launcher for manual runs.

### 5. Cloud runs (GitHub Actions)
`.github/workflows/scraper.yml` runs `job_scraper.py` directly, daily via cron. Supabase credentials come from GitHub Secrets as environment variables — same mechanism as a local run, no CI-specific wrapper or config mutation involved. It writes into the same Supabase project as local runs.

## Global dashboard (Netlify + Supabase Auth)

The static page in `frontend/web/` (`index.html` markup, `css/styles.css`, and `js/*.js` scripts loaded in order) talks to Supabase **directly from the browser** — no backend, so it deploys to Netlify's static hosting and works from any device (PC, phone, anywhere). It uses the public **anon key** (not the secret key `db.py` uses), gated by Supabase Auth (a real login) and Row Level Security policies — the anon key alone can't read anything without a valid login.

One-time setup:
1. In the Supabase SQL editor, run the RLS policy SQL (enables login-gated read access to `jobs`/`sites`/`ui_state` — the scraper's secret key bypasses RLS entirely, so this doesn't affect scraping).
2. Users create their own accounts from the dashboard's login screen (**Create account**). Email confirmation is currently off in Supabase (Authentication → Providers → Email → Confirm email), so accounts work immediately.
3. Paste the anon key (Project Settings → API) into `SUPABASE_ANON_KEY` in `frontend/web/js/config.js`.
4. Connect this repo to Netlify (`publish = "frontend/web"`, already set in `netlify.toml`, no build command) — auto-deploys on every push to `main`.

### Per-user filters

Users live in Supabase Auth (Dashboard → Authentication → Users, table `auth.users`); anyone can create an account from the login screen. Each user has their own keywords (role / field / exclude / location), edited in the "🔎 Filter keywords" panel and stored in `keywords`. **New accounts start with no keywords** — and therefore see no jobs — until they add some. Dismissed/visited jobs and the "NEW" marker are per user too (`user_jobs`, `user_state`).

One-time setup:
1. Run [`backend/schema.sql`](backend/schema.sql) in the Supabase SQL editor (safe to re-run). It creates the tables, the RLS policies and the `my_jobs()` function that filters jobs on the server.
2. Give your own account the keywords (existing ownerless rows are assigned to it; otherwise `backend/config.json`'s lists are uploaded):
   ```bash
   python backend/migrate_to_supabase.py --keywords-for you@example.com
   ```

How the filtering works: the scraper takes the **union** of all users' role/field/location keywords (and only the exclude words *every* user has) and stores each job that could match at least one user. When a user's dashboard loads, Postgres runs `my_jobs()` with *that user's* keywords (whole-word, case-insensitive match on the title; titles without a role word are matched through their description and the user's years of experience). A keyword no stored job matches yet shows results after the scraper's next run. Jobs stored before this change were already filtered by the old global lists.

### Job level and years of experience

Every stored job gets a **level** — student / junior / mid / senior / unknown — and, when the description names it, the **experience range** it asks for: `min_years` / `max_years` ("2-4 years" → 2..4, "3+ years" or "1 year" → 3 / 1 with no upper bound; with several mentions the strictest — highest minimum — wins).

- **level** is a label (shown on the dashboard, filterable there). The title decides (`level_from_title`: intern/student, junior/entry/graduate/Engineer I, mid-level/Engineer II, senior/lead/principal/staff/manager/Engineer III+); when the title says nothing, phrases in the description do (`classify_job`: "entry level", "mid-level", "principal engineer"…). It does not depend on years and nothing is rejected because of it.
- **Years are a per-user filter**: each user enters their **years of experience** in the Filter keywords panel (empty = don't filter). The server then shows the jobs whose range *contains* that number: 3 matches "2-4 years" and "1+ years", but not "0-2 years" or "5+ years". Jobs that state no years are always shown.
- Jobs with a field keyword but no role keyword in the title ("Software Engineer") are found by their description (budget `MAX_DESC_FETCHES_PER_RUN` per run) and stored with `category='desc'`. A user sees them if the years filter allows — except a description-only "senior" with unknown years, which can't be checked against the number. New jobs matched by title also get their description read (budget permitting) so the years filter covers them too.

Run once in the Supabase SQL editor (the columns are in `backend/schema.sql`, section 4):

```sql
alter table jobs add column if not exists category text;
alter table jobs add column if not exists dismissed boolean not null default false;
```

Then backfill the jobs stored before levels existed (including the old hidden "rejected" ones, which are re-opened):

```bash
python backend/reclassify_jobs.py            # preview
python backend/reclassify_jobs.py --apply
```

Jobs read by an earlier version of the scraper have no `max_years`; re-read them with `python backend/reclassify_jobs.py --all --apply`.

## Customization

Edit `config.json`:
- **role_keywords / field_keywords / exclude_keywords / location_filter**: defaults copied to new accounts, and the scraper's fallback when Supabase has no keywords
- **location_filter**: `["israel", "tel aviv", "herzliya", ...]`
- **urls / general_search_queries**: fallback site list (ignored once Supabase is configured — sites and search queries then come from the DB)
- **headless**: `false` to watch the browser (debugging)

## Files
| File | Purpose |
|------|---------|
| `backend/job_scraper.py` | Entry point — `run_scraper()` orchestration, setup wizard, CLI |
| `backend/settings.py` | Paths, tunables, logging setup, `config.json` / DB keyword helpers |
| `backend/browser.py` | Selenium driver pool (one Chrome per worker thread) and page-wait helper |
| `backend/html_extraction.py` | Static page fetch and extracting jobs from HTML |
| `backend/site_scrapers.py` | Per-site scraping strategies behind `scrape_site()` |
| `backend/site_discovery.py` | Finding new career sites via Google search |
| `backend/matching.py` | Keyword / location matching, job-link sanity, cross-source dedupe |
| `backend/classification.py` | Experience level (student / junior / mid / senior) |
| `backend/job_ids.py` | Link canonicalization and stable job IDs |
| `backend/descriptions.py` | Fetching a job's description text |
| `frontend/web/index.html` | Global dashboard markup — static, talks to Supabase directly, deployed on Netlify |
| `frontend/web/css/styles.css` | Dashboard styles |
| `frontend/web/js/` | Dashboard scripts (plain scripts, loaded in order): `config` (keys), `keyword-library` (keyword library + search), `state`, `auth`, `sites` (admin report), `jobs`, `keywords` (filter panel), `app` (wiring + boot) |
| `netlify.toml` | Netlify deploy config (`publish = "frontend/web"`) |
| `backend/db.py` | Supabase REST client (sites, jobs, search queries, keywords) |
| `backend/schema.sql` | Multi-user tables + RLS policies (run once in Supabase) |
| `backend/config.json` | All non-secret settings (site list, default keywords) |
| `setup_scheduler.bat` | Windows scheduler setup |
| `scripts/run_scraper.bat` | Manual local launcher |
| `requirements.txt` | Python dependencies |
| `backend/test/` | Backend unit tests, one file per area (`pytest backend/test`) |
| `frontend/test/test_keyword_search.py` | Tests for the keyword library and search-as-you-type (needs Node.js) |
| `seen_jobs.json` | Auto-generated: tracks seen jobs (local-file fallback mode only) |
| `scraper.log` | Auto-generated: log file |

## Notes
- First run takes 15-30 min (scraping 90+ sites)
- Some sites (LinkedIn, NSO, Fiverr) have anti-scraping measures and may not always return results
- Set `"headless": false` in config to debug specific sites
