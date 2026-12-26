"""
reclassify_jobs.py - backfill the level and required years of jobs already stored.

Jobs saved before the `level` / `min_years` columns existed have neither, so a user's
"years of experience" setting can't filter them. This reads each job's description and writes:

  level      student / junior / mid / senior / unknown   (title first, then description phrases)
  min_years / max_years  the experience range the description asks for ("2-4 years" -> 2 and 4,
                         "3+ years" -> 3 and empty; both empty if it names none)

Old hidden 'rejected' rows (the scraper used to throw away jobs asking for 2+ years) are
re-opened: category becomes 'desc' and dismissed=false, so users whose
experience setting fits them can see them. Rows whose link isn't a real job page (a scraped heading, product
or blog page) stay hidden.

Dry run by default — prints what would change. Pass --apply to write.

    python backend/reclassify_jobs.py              # preview
    python backend/reclassify_jobs.py --apply      # update the database
    python backend/reclassify_jobs.py --all        # also re-read jobs that already have years
    python backend/reclassify_jobs.py --company "Acme" --apply
"""

import argparse
import logging
import random
import time
from collections import defaultdict

import db
from classification import classify_job
from descriptions import fetch_job_description
from matching import looks_like_job_link
from settings import DESC_FETCH_DELAY, load_config
from api_fetchers import fetch_via_api

logging.basicConfig(level=logging.WARNING)


def _norm(s: str) -> str:
    return " ".join((s or "").lower().split())


def _api_jobs(company: str, sites_by_name: dict) -> dict:
    """{link: job, normalized title: job} for the company's live jobs from its ATS API
    (jobs carry either a ready 'description' or a 'desc_ref' to fetch it on demand)."""
    entry = sites_by_name.get(company)
    if not entry:
        return {}
    try:
        jobs = fetch_via_api(entry["url"], company, entry.get("api")) or []
    except Exception as e:
        print(f"  (API fetch failed for {company}: {e})")
        return {}
    found = {}
    for j in jobs:
        if j.get("description") or j.get("desc_ref"):
            found[j.get("link", "")] = j
            found.setdefault(_norm(j.get("title", "")), j)
    return found


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="write the changes (default: preview only)")
    parser.add_argument("--all", action="store_true",
                        help="re-read every visible job, e.g. ones stored before max_years existed")
    parser.add_argument("--company", help="only check jobs of this company (exact name)")
    args = parser.parse_args()

    if not db.is_configured():
        raise SystemExit("Supabase isn't configured (SUPABASE_URL / SUPABASE_KEY) — nothing to reclassify.")

    config = load_config()
    sites_by_name = {s["name"]: s for s in db.get_all_sites()}

    rows = db.get_jobs_to_reclassify(include_checked=args.all)
    if args.company:
        rows = [r for r in rows if r.get("company") == args.company]
    print(f"{len(rows)} job(s) to read.\n")
    by_company = defaultdict(list)
    for r in rows:
        by_company[r.get("company") or ""].append(r)

    plan = []  # (row, fields to write or None, note)
    for company, jobs in sorted(by_company.items()):
        api_jobs = _api_jobs(company, sites_by_name)
        for r in jobs:
            title = r.get("title", "")
            api_job = api_jobs.get(r.get("link", "")) or api_jobs.get(_norm(title))
            if not api_job and not looks_like_job_link(r.get("link", "")):
                plan.append((r, None, "link doesn't look like a job page — left as it is"))
                continue
            desc = fetch_job_description(api_job or {"link": r.get("link", "")}, config)
            if not (api_job and api_job.get("description")):
                time.sleep(random.uniform(*DESC_FETCH_DELAY))  # a network fetch was made — be polite
            if not desc.strip():
                plan.append((r, None, "no readable description — left as it is"))
                continue
            info = classify_job(title, desc)
            fields = {"level": info["level"], "min_years": info["min_years"], "max_years": info["max_years"]}
            if r.get("category") == "rejected":
                fields.update({"category": "desc", "dismissed": False})
            plan.append((r, fields, "reopened" if "category" in fields else "updated"))

    counts = defaultdict(int)
    for r, fields, note in plan:
        counts[note] += 1
        shown = f"{fields['level']:8} years={fields['min_years']}..{fields['max_years'] or ''}" if fields else " " * 24
        print(f"  {shown}  {r.get('company', '')[:22]:22}  {r.get('title', '')[:50]:50}  ({note})")
    print(f"\nSummary: {dict(counts)}")

    if not args.apply:
        print("\nDry run — nothing written. Re-run with --apply to update the database.")
        return

    failed = 0
    for r, fields, _ in plan:
        if fields and not db.update_job(r["id"], fields):
            failed += 1
    done = sum(1 for _, f, _ in plan if f) - failed
    print(f"\nUpdated {done} job(s)" + (f", {failed} failed." if failed else "."))


if __name__ == "__main__":
    main()
