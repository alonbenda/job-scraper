"""
db.py - Supabase database operations for Job Scraper.
Replaces seen_jobs.json and config.json URLs with Supabase tables.

Environment variables required:
    SUPABASE_URL - your Supabase project URL
    SUPABASE_KEY - your Supabase secret key
"""

import os
import logging
import requests
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

SUPABASE_URL = os.environ.get("SUPABASE_URL", "")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "")

NEW_BADGE_GRACE = timedelta(minutes=2)  # jobs stay NEW for this long after being found


def _headers(prefer: str = "") -> dict:
    """Build request headers for Supabase REST API."""
    h = {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json",
    }
    if prefer:
        h["Prefer"] = prefer
    return h


def is_configured() -> bool:
    """Check if Supabase credentials are set."""
    return bool(SUPABASE_URL and SUPABASE_KEY)


# ---------------------------------------------------------------------------
# Sites operations
# ---------------------------------------------------------------------------

def get_all_sites() -> list[dict]:
    """Fetch all sites from the database."""
    try:
        resp = requests.get(
            f"{SUPABASE_URL}/rest/v1/sites",
            headers=_headers(),
            params={"select": "name,url,source", "order": "name.asc", "limit": 1000},
        )
        resp.raise_for_status()
        rows = resp.json()
        # Convert to the format expected by scrape_site: [{"url": ..., "name": ..., "discovered": ...}]
        return [
            {"url": r["url"], "name": r["name"], "discovered": r.get("source") == "discovered"}
            for r in rows
        ]
    except Exception as e:
        logger.error(f"DB: Failed to fetch sites: {e}")
        return []


def add_discovered_site(name: str, url: str):
    """Insert (or update) a site discovered via general Google search."""
    try:
        requests.post(
            f"{SUPABASE_URL}/rest/v1/sites",
            headers=_headers(prefer="resolution=merge-duplicates"),
            json={"name": name, "url": url, "source": "discovered"},
        )
    except Exception:
        pass  # Non-critical, don't crash the scraper


def get_search_queries() -> list[dict]:
    """Fetch all general-search queries from the database."""
    try:
        resp = requests.get(
            f"{SUPABASE_URL}/rest/v1/search_queries",
            headers=_headers(),
            params={"select": "name,query", "order": "name.asc", "limit": 1000},
        )
        resp.raise_for_status()
        rows = resp.json()
        return [{"name": r["name"], "query": r["query"]} for r in rows]
    except Exception as e:
        logger.error(f"DB: Failed to fetch search queries: {e}")
        return []


# Sharp-drop detection: a site whose job count falls far below its recent
# typical (median) count has probably changed its HTML and is now returning
# junk (e.g. navigation links) instead of real listings — "empty" can't catch it.
HISTORY_LEN = 10        # how many recent runs feed the baseline
MIN_HISTORY = 3         # need at least this many past runs to judge
MIN_BASELINE = 5        # ignore tiny sites — 2 → 1 jobs isn't a signal
DROP_RATIO = 0.5        # flag when count <= baseline * this


def detect_count_drop(history: list[int], job_count: int) -> dict | None:
    """
    Return {"baseline": N, "count": M} if `job_count` is a sharp drop versus the
    median of `history` (previous successful runs), else None. A count of 0 is
    not handled here — that's already reported as an "empty" site.
    """
    if job_count <= 0 or len(history) < MIN_HISTORY:
        return None
    ordered = sorted(history)
    mid = len(ordered) // 2
    baseline = ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2
    baseline = int(round(baseline))
    if baseline >= MIN_BASELINE and job_count <= baseline * DROP_RATIO:
        return {"baseline": baseline, "count": job_count}
    return None


def _get_count_state(name: str):
    """Return (count_history, drop_since) for a site, or None if the columns don't exist yet."""
    resp = requests.get(
        f"{SUPABASE_URL}/rest/v1/sites",
        headers=_headers(),
        params={"select": "count_history,drop_since", "name": f"eq.{name}"},
    )
    if not resp.ok:
        return None  # migration not applied yet
    rows = resp.json()
    if not rows:
        return None
    return list(rows[0].get("count_history") or []), rows[0].get("drop_since")


def update_site_status(name: str, status: str, job_count: int = 0) -> dict | None:
    """
    Update a site's last_scraped timestamp and status, and track its job-count
    history. Returns {"baseline", "count"} if this run is a sharp drop, else None.
    """
    try:
        now = datetime.now(timezone.utc).isoformat()
        payload = {"last_scraped": now, "last_status": status, "job_count": job_count}
        extra = {}
        drop = None

        if status == "ok":
            state = _get_count_state(name)
            if state is not None:
                history, drop_since = state
                drop = detect_count_drop(history, job_count)
                extra["count_history"] = (history + [job_count])[-HISTORY_LEN:]
                extra["drop_baseline"] = drop["baseline"] if drop else None
                extra["drop_since"] = (drop_since or now) if drop else None

        resp = requests.patch(
            f"{SUPABASE_URL}/rest/v1/sites",
            headers=_headers(),
            params={"name": f"eq.{name}"},
            json={**payload, **extra},
        )
        if extra and not resp.ok:
            # Never lose the basic status update because of the extra columns
            requests.patch(
                f"{SUPABASE_URL}/rest/v1/sites",
                headers=_headers(),
                params={"name": f"eq.{name}"},
                json=payload,
            )
        return drop
    except Exception:
        return None  # Non-critical, don't crash the scraper


# ---------------------------------------------------------------------------
# Jobs operations
# ---------------------------------------------------------------------------

def get_seen_job_ids() -> set:
    """Fetch all seen job IDs from the database."""
    try:
        all_ids = set()
        offset = 0
        batch_size = 1000
        while True:
            resp = requests.get(
                f"{SUPABASE_URL}/rest/v1/jobs",
                headers=_headers(),
                params={
                    "select": "id",
                    "limit": batch_size,
                    "offset": offset,
                },
            )
            resp.raise_for_status()
            rows = resp.json()
            if not rows:
                break
            for r in rows:
                all_ids.add(r["id"])
            if len(rows) < batch_size:
                break
            offset += batch_size
        return all_ids
    except Exception as e:
        logger.error(f"DB: Failed to fetch seen jobs: {e}")
        return set()


def save_new_jobs(jobs: list[dict]):
    """Insert new jobs into the database."""
    if not jobs:
        return
    try:
        rows = []
        for job in jobs:
            row = {
                "id": job["id"],
                "title": job.get("title", ""),
                "company": job.get("site", ""),
                "link": job.get("link", ""),
                "location": job.get("location", ""),
                "posted_date": job.get("posted_date", ""),
                "fit_score": job.get("fit_score", -1),
                "matched_skills": job.get("matched_skills", []),
                "missing_skills": job.get("missing_skills", []),
                "matched_roles": job.get("matched_roles", []),
                "matched_fields": job.get("matched_fields", []),
                "new_company": job.get("new_company", False),
                "notified": True,
                "first_seen": datetime.now(timezone.utc).isoformat(),
                "last_seen": datetime.now(timezone.utc).isoformat(),
            }
            # Only description-classified jobs carry a category ('junior'/'maybe');
            # leaving it out for the rest keeps older schemas working.
            if job.get("category"):
                row["category"] = job["category"]
            if job.get("category") == "rejected":
                row["dismissed"] = True  # hidden from the dashboard; kept only so it isn't re-fetched
            rows.append(row)

        # Batch insert. PostgREST rejects a bulk insert whose objects have different
        # keys (PGRST102), and only some rows carry 'category'/'dismissed' — so post
        # each key-shape as its own batch.
        groups: dict[tuple, list[dict]] = {}
        for r in rows:
            groups.setdefault(tuple(sorted(r)), []).append(r)
        batch_size = 500
        for group in groups.values():
            for i in range(0, len(group), batch_size):
                batch = group[i:i + batch_size]
                resp = requests.post(
                    f"{SUPABASE_URL}/rest/v1/jobs",
                    headers=_headers(prefer="resolution=merge-duplicates"),
                    json=batch,
                )
                if resp.status_code not in (200, 201):
                    logger.error(f"DB: Failed to save {len(batch)} jobs: {resp.status_code} {resp.text}")
    except Exception as e:
        logger.error(f"DB: Failed to save jobs: {e}")


def update_last_seen(job_ids: list[str]):
    """Update last_seen timestamp for existing jobs."""
    if not job_ids:
        return
    try:
        # Process in batches
        batch_size = 100
        now = datetime.now(timezone.utc).isoformat()
        for i in range(0, len(job_ids), batch_size):
            batch = job_ids[i:i + batch_size]
            ids_filter = ",".join(batch)
            requests.patch(
                f"{SUPABASE_URL}/rest/v1/jobs",
                headers=_headers(),
                params={"id": f"in.({ids_filter})"},
                json={"last_seen": now},
            )
    except Exception:
        pass  # Non-critical


def rename_job_ids(mapping: dict):
    """Change the primary key of stored jobs ({old_id: new_id}), keeping every
    other column. A row whose new ID already exists is dropped instead."""
    for old, new in mapping.items():
        try:
            resp = requests.patch(
                f"{SUPABASE_URL}/rest/v1/jobs",
                headers=_headers(),
                params={"id": f"eq.{old}"},
                json={"id": new},
            )
            if resp.status_code == 409:  # new ID already present
                requests.delete(f"{SUPABASE_URL}/rest/v1/jobs", headers=_headers(),
                                params={"id": f"eq.{old}"})
            elif resp.status_code not in (200, 204):
                logger.error(f"DB: Failed to rename job {old}: {resp.status_code} {resp.text}")
        except Exception as e:
            logger.error(f"DB: Failed to rename job {old}: {e}")


def delete_stale_jobs(keep_ids: set, max_age_days: int = 30):
    """Delete jobs not seen in recent scans and older than max_age_days."""
    try:
        resp = requests.get(
            f"{SUPABASE_URL}/rest/v1/jobs",
            headers=_headers(),
            params={
                "select": "id,last_seen",
                "limit": 5000,
            },
        )
        resp.raise_for_status()
        rows = resp.json()

        to_delete = []
        for r in rows:
            if r["id"] not in keep_ids:
                try:
                    last_seen = datetime.fromisoformat(r["last_seen"].replace("Z", "+00:00"))
                    if last_seen.tzinfo is None:
                        last_seen = last_seen.replace(tzinfo=timezone.utc)
                    age_days = (datetime.now(timezone.utc) - last_seen).days
                    if age_days > max_age_days:
                        to_delete.append(r["id"])
                except Exception:
                    pass

        if to_delete:
            ids_filter = ",".join(to_delete)
            requests.delete(
                f"{SUPABASE_URL}/rest/v1/jobs",
                headers=_headers(),
                params={"id": f"in.({ids_filter})"},
            )
            logger.info(f"DB: Cleaned up {len(to_delete)} stale jobs")

    except Exception as e:
        logger.error(f"DB: Failed to clean stale jobs: {e}")


# ---------------------------------------------------------------------------
# Dashboard operations
# ---------------------------------------------------------------------------

def get_jobs(limit: int = 300) -> list[dict]:
    """Fetch jobs for the dashboard, newest first (dismissed ones excluded)."""
    try:
        params = {"select": "*", "order": "first_seen.desc", "limit": limit}
        resp = requests.get(
            f"{SUPABASE_URL}/rest/v1/jobs",
            headers=_headers(),
            params={**params, "or": "(dismissed.is.null,dismissed.eq.false)"},
        )
        if not resp.ok:
            # 'dismissed' column not migrated yet — show everything
            resp = requests.get(f"{SUPABASE_URL}/rest/v1/jobs", headers=_headers(), params=params)
        resp.raise_for_status()
        return resp.json()
    except Exception as e:
        logger.error(f"DB: Failed to fetch jobs: {e}")
        return []


def get_sites_status() -> list[dict]:
    """Fetch site statuses for the dashboard."""
    try:
        base_cols = "name,url,source,last_scraped,last_status,job_count"
        resp = None
        # Try with the drop-tracking columns first; fall back if the migration isn't applied.
        for cols in (base_cols + ",drop_baseline,drop_since", base_cols):
            resp = requests.get(
                f"{SUPABASE_URL}/rest/v1/sites",
                headers=_headers(),
                params={"select": cols, "order": "name.asc", "limit": 1000},
            )
            if resp.ok:
                break
        resp.raise_for_status()
        return resp.json()
    except Exception as e:
        logger.error(f"DB: Failed to fetch site statuses: {e}")
        return []


def get_last_viewed() -> str | None:
    """Fetch the timestamp the dashboard was last viewed."""
    try:
        resp = requests.get(
            f"{SUPABASE_URL}/rest/v1/ui_state",
            headers=_headers(),
            params={"select": "last_viewed_at", "id": "eq.1"},
        )
        resp.raise_for_status()
        rows = resp.json()
        return rows[0]["last_viewed_at"] if rows else None
    except Exception as e:
        logger.error(f"DB: Failed to fetch last_viewed_at: {e}")
        return None


def set_last_viewed():
    """
    Mark the dashboard as viewed. Anchored to (now - NEW_BADGE_GRACE), not to
    when any one tab/session started — a job stays NEW for that long after
    being found, consistently across however many tabs are open, instead of
    every refresh resetting the clock for all of them.
    """
    try:
        cutoff = (datetime.now(timezone.utc) - NEW_BADGE_GRACE).isoformat()
        requests.post(
            f"{SUPABASE_URL}/rest/v1/ui_state",
            headers=_headers(prefer="resolution=merge-duplicates"),
            json={"id": 1, "last_viewed_at": cutoff},
        )
    except Exception:
        pass  # Non-critical, don't crash the dashboard


def dismiss_job(job_id: str) -> bool:
    """
    Hide a job from the dashboard. A soft delete on purpose: removing the row
    would drop its ID from the seen set and the scraper would re-add the job
    as new on the next run.
    """
    try:
        resp = requests.patch(
            f"{SUPABASE_URL}/rest/v1/jobs",
            headers=_headers(),
            params={"id": f"eq.{job_id}"},
            json={"dismissed": True},
        )
        return resp.ok
    except Exception as e:
        logger.error(f"DB: Failed to dismiss job {job_id}: {e}")
        return False


def update_job(job_id: str, fields: dict) -> bool:
    """Patch columns on one stored job. Returns True on success."""
    try:
        resp = requests.patch(
            f"{SUPABASE_URL}/rest/v1/jobs",
            headers=_headers(),
            params={"id": f"eq.{job_id}"},
            json=fields,
        )
        return resp.ok
    except Exception as e:
        logger.error(f"DB: Failed to update job {job_id}: {e}")
        return False


def get_unclassified_jobs(limit: int = 5000, include_maybe: bool = False) -> list[dict]:
    """Visible jobs with no category and no role match — i.e. stored before
    description-based classification existed (or before its columns did).
    include_maybe also returns jobs already marked 'maybe', to re-check them."""
    category = "or(category.is.null,category.eq.maybe)" if include_maybe else "category.is.null"
    resp = requests.get(
        f"{SUPABASE_URL}/rest/v1/jobs",
        headers=_headers(),
        params={"select": "id,title,company,link,matched_roles,category,dismissed",
                "and": f"({category},or(dismissed.is.null,dismissed.eq.false))",
                "limit": limit},
    )
    resp.raise_for_status()
    return [r for r in resp.json() if not r.get("matched_roles")]


def mark_job_clicked(job_id: str):
    """Record that the user clicked through to a job's listing."""
    try:
        requests.patch(
            f"{SUPABASE_URL}/rest/v1/jobs",
            headers=_headers(),
            params={"id": f"eq.{job_id}"},
            json={"clicked_at": datetime.now(timezone.utc).isoformat()},
        )
    except Exception:
        pass  # Non-critical, don't crash the dashboard


# ---------------------------------------------------------------------------
# Filter keywords (editable from the dashboard)
#
# Table (run once in the Supabase SQL editor):
#   create table keywords (
#     id bigserial primary key,
#     kind text not null check (kind in ('role','field','exclude','location')),
#     keyword text not null,
#     unique (kind, keyword)
#   );
# ---------------------------------------------------------------------------

KEYWORD_KINDS = ("role", "field", "exclude", "location")


def get_keywords() -> dict | None:
    """
    Fetch all filter keywords as {kind: [keyword, ...]}. Returns None when the
    table is unreachable/missing (callers then fall back to config.json) and an
    all-empty dict when the table exists but has no rows yet.
    """
    try:
        resp = requests.get(
            f"{SUPABASE_URL}/rest/v1/keywords",
            headers=_headers(),
            params={"select": "kind,keyword", "order": "id.asc", "limit": "5000"},
            timeout=30,
        )
        resp.raise_for_status()
        out = {k: [] for k in KEYWORD_KINDS}
        for row in resp.json():
            if row.get("kind") in out:
                out[row["kind"]].append(row["keyword"])
        return out
    except Exception as e:
        logger.error(f"DB: Failed to fetch keywords: {e}")
        return None


def add_keyword(kind: str, keyword: str) -> bool:
    """Add a keyword (idempotent — an existing (kind, keyword) is left alone)."""
    if kind not in KEYWORD_KINDS or not keyword.strip():
        return False
    try:
        resp = requests.post(
            f"{SUPABASE_URL}/rest/v1/keywords",
            headers=_headers(prefer="resolution=ignore-duplicates"),
            params={"on_conflict": "kind,keyword"},
            json={"kind": kind, "keyword": keyword.strip().lower()},
            timeout=30,
        )
        resp.raise_for_status()
        return True
    except Exception as e:
        logger.error(f"DB: Failed to add keyword {kind}/{keyword}: {e}")
        return False


def delete_keyword(kind: str, keyword: str) -> bool:
    """Delete one keyword."""
    if kind not in KEYWORD_KINDS:
        return False
    try:
        resp = requests.delete(
            f"{SUPABASE_URL}/rest/v1/keywords",
            headers=_headers(),
            params={"kind": f"eq.{kind}", "keyword": f"eq.{keyword.strip().lower()}"},
            timeout=30,
        )
        resp.raise_for_status()
        return True
    except Exception as e:
        logger.error(f"DB: Failed to delete keyword {kind}/{keyword}: {e}")
        return False


def seed_keywords(defaults: dict) -> bool:
    """Bulk-insert {kind: [keywords]} (used once to import config.json's lists)."""
    rows = [
        {"kind": k, "keyword": kw.strip().lower()}
        for k in KEYWORD_KINDS for kw in defaults.get(k, []) if kw.strip()
    ]
    if not rows:
        return True
    try:
        resp = requests.post(
            f"{SUPABASE_URL}/rest/v1/keywords",
            headers=_headers(prefer="resolution=ignore-duplicates"),
            params={"on_conflict": "kind,keyword"},
            json=rows,
            timeout=60,
        )
        resp.raise_for_status()
        return True
    except Exception as e:
        logger.error(f"DB: Failed to seed keywords: {e}")
        return False
