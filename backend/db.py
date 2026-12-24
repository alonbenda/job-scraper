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
        params = {"select": "name,url,source,api", "order": "name.asc", "limit": 1000}
        resp = requests.get(f"{SUPABASE_URL}/rest/v1/sites", headers=_headers(), params=params)
        if not resp.ok:
            # the `api` column isn't there yet (schema.sql not applied): read without it
            params["select"] = "name,url,source"
            resp = requests.get(f"{SUPABASE_URL}/rest/v1/sites", headers=_headers(), params=params)
        resp.raise_for_status()
        rows = resp.json()
        # Convert to the format expected by scrape_site: [{"url": ..., "name": ..., "discovered": ...}]
        sites = []
        for r in rows:
            site = {"url": r["url"], "name": r["name"], "discovered": r.get("source") == "discovered"}
            if r.get("api"):
                site["api"] = r["api"]
            sites.append(site)
        return sites
    except Exception as e:
        logger.error(f"DB: Failed to fetch sites: {e}")
        return []


def set_site_api(name: str, api: dict):
    """Store the API spec found for a site (or the "none" marker). Non-critical."""
    try:
        resp = requests.patch(
            f"{SUPABASE_URL}/rest/v1/sites",
            headers=_headers(),
            params={"name": f"eq.{name}"},
            json={"api": api},
        )
        if not resp.ok:
            logger.warning(f"DB: could not save API spec for {name}: {resp.status_code}")
    except Exception as e:
        logger.warning(f"DB: could not save API spec for {name}: {e}")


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
                "matched_roles": job.get("matched_roles", []),
                "matched_fields": job.get("matched_fields", []),
                "new_company": job.get("new_company", False),
                "notified": True,
                "first_seen": datetime.now(timezone.utc).isoformat(),
                "last_seen": datetime.now(timezone.utc).isoformat(),
            }
            # Optional columns: only jobs that were classified carry them, and leaving the
            # rest out keeps older schemas working for the plain rows.
            if job.get("category"):
                row["category"] = job["category"]   # 'desc' = found by description, not by a role word in the title
            if job.get("level"):
                row["level"] = job["level"]
            if job.get("min_years") is not None:
                row["min_years"] = job["min_years"]
                if job.get("max_years") is not None:
                    row["max_years"] = job["max_years"]   # None = open-ended ("3+")
            rows.append(row)

        # Batch insert. PostgREST rejects a bulk insert whose objects have different
        # keys (PGRST102), and only some rows carry 'category'/'level'/'min_years'/'max_years' — so post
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


def get_jobs_to_reclassify(include_checked: bool = False, limit: int = 5000) -> list[dict]:
    """
    Jobs whose level / required years were never read from a description: visible rows
    stored before the `level` / `min_years` columns existed, and the old hidden
    'rejected' rows. include_checked returns every visible job instead.
    """
    params = {"select": "id,title,company,link,category,dismissed,level,min_years",
              "order": "first_seen.desc", "limit": limit}
    if include_checked:
        params["or"] = "(dismissed.is.null,dismissed.eq.false,category.eq.rejected)"
    else:
        params["or"] = ("(category.eq.rejected,"
                        "and(min_years.is.null,or(dismissed.is.null,dismissed.eq.false)))")
    resp = requests.get(f"{SUPABASE_URL}/rest/v1/jobs", headers=_headers(), params=params)
    resp.raise_for_status()
    return resp.json()


# ---------------------------------------------------------------------------
# Filter keywords (per user — edited in the web dashboard, see schema.sql)
#
# `keywords` rows belong to a user (user_id). The scraper (service key, bypasses
# RLS) reads everyone's to decide which jobs are worth storing; each user's own
# keywords then filter the jobs they see (my_jobs() in schema.sql).
# ---------------------------------------------------------------------------

KEYWORD_KINDS = ("role", "field", "exclude", "location")


def get_keyword_rows() -> list[dict] | None:
    """All keyword rows [{user_id, kind, keyword}], or None if the table is unreachable."""
    rows: list[dict] = []
    page = 1000  # PostgREST's default max rows per response
    try:
        while True:
            resp = requests.get(
                f"{SUPABASE_URL}/rest/v1/keywords",
                headers=_headers(),
                params={"select": "user_id,kind,keyword", "order": "id.asc",
                        "limit": str(page), "offset": str(len(rows))},
                timeout=30,
            )
            resp.raise_for_status()
            batch = resp.json()
            rows.extend(batch)
            if len(batch) < page:
                return rows
    except Exception as e:
        logger.error(f"DB: Failed to fetch keywords: {e}")
        return None


def combine_keyword_rows(rows: list[dict]) -> dict | None:
    """
    Merge every user's keywords into the one set the scraper filters by, so a
    job is stored if it could match ANY user:
      role / field / location -> union across users
      exclude                 -> intersection (only drop what everyone excludes;
                                 each user's own excludes apply in their my_jobs() view)
    Users without any role/field keyword don't constrain anything. Returns None
    when there is nothing to go on (caller falls back to config.json).
    """
    by_user: dict = {}
    for r in rows:
        if r.get("kind") in KEYWORD_KINDS and r.get("user_id") is not None:
            by_user.setdefault(r["user_id"], {k: set() for k in KEYWORD_KINDS})[r["kind"]].add(r["keyword"])
    sets = [u for u in by_user.values() if u["role"] or u["field"]]
    if not sets:
        return None
    out = {k: sorted(set().union(*(s[k] for s in sets))) for k in ("role", "field", "location")}
    out["exclude"] = sorted(set.intersection(*(s["exclude"] for s in sets)))
    return out
