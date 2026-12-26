"""
Job identity: link canonicalization and stable job-ID assignment.
"""

import hashlib
import re
from urllib.parse import parse_qsl, urlencode, urlparse


# Query params that carry no job identity — they change between scrapes and
# would otherwise churn the job ID. This is a blocklist on purpose: an allowlist
# would silently drop the params that ARE the job ID on some boards
# (gh_jid, vjk, jk, currentJobId, pid, ...).
_TRACKING_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "gh_src", "src", "source", "ref", "refid", "referer", "referrer",
    "trk", "trackingid", "sessionid", "session_id",
    "fbclid", "gclid", "mc_cid", "mc_eid", "_ga",
    # A job's rank in that scrape's search results, not part of its identity —
    # reshuffles between scans and was causing the same LinkedIn/Indeed posting
    # to get a new ID (and re-notify as "new") almost every scan.
    "position", "pagenum", "bb", "xkcb",
}


def _norm_text(s: str) -> str:
    """Lowercase, collapse internal whitespace, strip."""
    return re.sub(r"\s+", " ", (s or "")).strip().lower()


def canonical_link(link: str, source_url: str = "") -> str:
    """
    Normalize a job URL down to its stable identity, or "" if the link can't
    identify a job. Most boards already put a unique req ID in the URL
    (Workday _R00123, Greenhouse /jobs/456, Comeet UID, Indeed vjk=), so this
    is the strongest signal we have for telling apart two openings that share
    a title at the same company.
    """
    if not link:
        return ""
    try:
        parsed = urlparse(link.strip())
    except Exception:
        return ""
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""

    netloc = parsed.netloc.lower()
    if netloc.startswith("www."):
        netloc = netloc[4:]
    path = parsed.path.rstrip("/")

    # Sort surviving params so param order can't fork the ID
    params = sorted(
        (k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if k.lower() not in _TRACKING_PARAMS
    )
    query = urlencode(params)

    # Keep the fragment — some boards hash-route the job ID (#/careers/job/123)
    canon = f"{netloc}{path}"
    if query:
        canon += f"?{query}"
    if parsed.fragment:
        canon += f"#{parsed.fragment}"
    canon = canon.lower()

    # A link that just points back at the listing page identifies nothing
    if source_url and canon == canonical_link(source_url):
        return ""

    return canon


def job_identity(job: dict, canon: str = None) -> str:
    """
    Build the string that gets hashed into the job ID.

    Pass canon="" to force the metadata identity — assign_job_ids() does that
    for sites whose links turn out not to discriminate between openings.
    """
    # The ATS's own posting ID, scoped by company so two companies whose IDs
    # happen to collide (small integers are common) stay distinct.
    if canon is None and job.get("external_id"):
        return f"ext|{_norm_text(job.get('site', ''))}|{job['external_id']}"
    if canon is None:
        canon = canonical_link(job.get("link", ""), job.get("source_url", ""))
    if canon:
        return f"url|{canon}"
    meta = "|".join(_norm_text(job.get(k, "")) for k in ("site", "title", "location"))
    return f"meta|{meta}"


def job_id(job: dict, canon: str = None) -> str:
    return hashlib.md5(job_identity(job, canon).encode()).hexdigest()


def _link_job_id(job: dict, canon: str = None) -> str:
    """The pre-external-ID scheme (link / metadata) — kept to recognise jobs
    stored under their old ID."""
    if canon is None:
        canon = canonical_link(job.get("link", ""), job.get("source_url", ""))
    if canon:
        identity = f"url|{canon}"
    else:
        identity = "meta|" + "|".join(_norm_text(job.get(k, "")) for k in ("site", "title", "location"))
    return hashlib.md5(identity.encode()).hexdigest()


def assign_job_ids(jobs: list[dict], context_jobs: list[dict] = None) -> None:
    """
    Set job["id"] for a batch of jobs from one site.

    Whether a link discriminates is decided per batch, not per job: a site
    where every opening links to the same URL (Google Jobs, where link is just
    the search page) would otherwise collapse into a single ID — worse than the
    old scheme. The test is titles, not counts: one URL shared by two *different*
    titles can't be identifying, while one URL repeated for the *same* title is
    a genuine duplicate (same anchor matched by several selectors) and should
    collapse.

    context_jobs is the site's unfiltered scrape. Judging discrimination from
    the filtered list alone would call a useless link "unique" whenever only one
    job survives the keyword filter, and the next scan's survivor would then
    inherit its ID.
    """
    titles_per_canon = {}
    for job in (context_jobs if context_jobs is not None else jobs):
        canon = canonical_link(job.get("link", ""), job.get("source_url", ""))
        if canon:
            titles_per_canon.setdefault(canon, set()).add(_norm_text(job.get("title", "")))

    for job in jobs:
        canon = canonical_link(job.get("link", ""), job.get("source_url", ""))
        if canon and len(titles_per_canon.get(canon, ())) > 1:
            canon = ""  # link is shared across distinct openings — not identifying
        if job.get("external_id"):
            job["id"] = job_id(job)
            job["legacy_id"] = _link_job_id(job, canon)  # lets run_scraper migrate stored rows
        else:
            job["id"] = job_id(job, canon)
