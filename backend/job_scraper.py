"""
Job Scraper v2 - Monitors 90+ career pages for jobs matching your keywords.
Stores every job that could match any user's keywords in Supabase; each user's
dashboard then filters them by that user's own keywords.

Usage:
    python job_scraper.py              # Run a scan
    python job_scraper.py --setup      # Interactive setup wizard
    python job_scraper.py --reset      # Clear seen jobs and rescan
    python job_scraper.py --list       # Show all configured sites
"""

import argparse
import logging
import random
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout, as_completed
from pathlib import Path
from urllib.parse import urlparse

from api_fetchers import detect_api, needs_api_detection, no_api_marker
from browser import quit_all_drivers
from classification import classify_job, level_from_title
from descriptions import fetch_job_description
from html_extraction import AGGREGATOR_SITE_NAMES
from job_ids import assign_job_ids
from job_store import get_store
from matching import looks_like_job_link, dedupe_across_sources, is_listing_title, matches_candidate, matches_field, matches_job, matches_location
from settings import DESC_FETCH_DELAY, MAX_DESC_FETCHES_PER_RUN, SEEN_JOBS_FILE, apply_db_keywords, load_config, save_config
from site_discovery import build_discovered_entries, company_already_covered, google_web_search
from site_scrapers import scrape_site

logger = logging.getLogger(__name__)


def run_scraper():
    config = apply_db_keywords(load_config())
    role_keywords = config.get("role_keywords", ["student", "intern", "internship"])
    field_keywords = config.get("field_keywords", ["software", "engineer"])
    exclude_keywords = config.get("exclude_keywords", [])
    location_filters = config.get("location_filter", [])

    store = get_store(config)
    logger.info(store.backend_name)
    urls = store.get_all_sites()
    seen_job_ids = store.get_seen_job_ids()
    if not urls:
        logger.error("No sites configured! Check config.json's \"urls\", or run migrate_to_supabase.py.")
        return []

    # Companies we already scrape directly — an aggregator-sourced job attributed
    # to one of these is redundant, it'll turn up on the company's own page.
    known_company_names = {
        u["name"] for u in urls if u["name"] not in AGGREGATOR_SITE_NAMES
    }

    # --- General Google search: discover new sites for generic queries ---
    general_queries = store.get_search_queries()

    if general_queries:
        known_domains = {urlparse(u["url"]).netloc for u in urls}
        discovered_entries = []
        for gq in general_queries:
            links = google_web_search(
                gq["query"],
                config.get("general_search_num_results", 6),
                config.get("headless", True),
                config.get("page_load_timeout", 15),
            )
            new_entries = build_discovered_entries(gq["name"], links, known_domains)
            for entry in new_entries:
                known_domains.add(urlparse(entry["url"]).netloc)
                store.add_discovered_site(entry["name"], entry["url"])
            discovered_entries.extend(new_entries)

        urls = urls + discovered_entries
        logger.info(
            f"🔎 General search: {len(general_queries)} quer(y/ies) → "
            f"{len(discovered_entries)} new site(s) discovered"
        )

    logger.info("=" * 60)
    logger.info(f"Job Scraper v2 — Scanning {len(urls)} sites")
    logger.info(f"Role filter (must match ≥1): {role_keywords}")
    logger.info(f"Field filter (must match ≥1): {field_keywords}")
    logger.info(f"Exclude filter (reject if any): {exclude_keywords}")
    logger.info(f"Location filter: Israel")
    logger.info("=" * 60)

    all_new_jobs = []
    total_raw = 0
    total_matching = 0
    errors = 0
    failed_sites = []       # Sites that threw exceptions
    empty_sites = []        # Sites that returned 0 raw jobs (likely broken)
    dropped_sites = []      # Curated sites whose job count fell sharply vs. their history
    discovered_scraped = 0     # Discovered (search-result) sites scraped this run
    discovered_with_jobs = 0    # ...of which had ≥1 raw job
    aggregator_skipped = 0      # Aggregator jobs dropped — company already scraped directly
    currently_live_ids = set()  # Track job IDs found in this scan
    existing_seen_ids = []  # Track IDs of jobs we've already seen
    id_migrations = {}      # old link-based job ID -> external-ID-based one
    desc_fetches = 0       # Description fetches used so far this run

    # --- Parallel scraping with ThreadPoolExecutor ---
    max_workers = config.get("max_workers", 5)
    logger.info(f"🚀 Scraping {len(urls)} sites with {max_workers} parallel workers...")

    # --- API auto-detection, in parallel with the scraping ---
    # Sites with no API spec yet are probed on their own pool. Their scrape is queued
    # last (other sites go first) and, when its turn comes, waits for the probe to
    # finish, then uses the API if one was found.
    detections = {}  # site name -> Future (done once the probe found an API or gave up)
    detect_pool = None
    pending_detect = [e for e in urls if needs_api_detection(e)]
    if pending_detect:
        logger.info(f"🔍 Looking for an API on {len(pending_detect)} new site(s)")
        detect_pool = ThreadPoolExecutor(max_workers=config.get("detect_workers", 4))

        def _detect_one(entry):
            name = entry["name"]
            try:
                spec = detect_api(entry["url"], name)
            except Exception as e:
                # Network trouble: don't remember anything, try again next run
                logger.warning(f"  [{name}] API detection failed: {e}")
                return None
            if spec:
                logger.info(f"  [{name}] 🔌 API detected: {spec.get('type')}")
            else:
                logger.info(f"  [{name}] no API found, will scrape the page")
            store.set_site_api(name, spec or no_api_marker())
            return spec

        detections = {e["name"]: detect_pool.submit(_detect_one, e) for e in pending_detect}
        # sites being probed go last, so workers don't sit waiting while others could run
        urls = [e for e in urls if e["name"] not in detections] + pending_detect

    def _scrape_one(url_entry):
        """Scrape a single site — runs in a thread."""
        try:
            fut = detections.get(url_entry.get("name"))
            if fut is not None:
                spec = fut.result()  # blocks until the probe is done
                if spec:
                    url_entry = {**url_entry, "api": spec}
            jobs = scrape_site(url_entry, config)
            for j in jobs:
                j["source_url"] = url_entry["url"]
            return {"url_entry": url_entry, "jobs": jobs, "error": None}
        except Exception as e:
            return {"url_entry": url_entry, "jobs": [], "error": str(e)}

    # Run scraping in parallel
    scrape_results = []
    # Hard deadline for the whole phase, so one wedged site can't hang the run forever.
    # On expiry, pending sites are recorded as errors and every browser is killed
    # (which also unblocks any worker stuck inside a driver call).
    phase_timeout = config.get("scrape_phase_timeout_seconds", 1800)
    executor = ThreadPoolExecutor(max_workers=max_workers)
    futures = {executor.submit(_scrape_one, entry): entry for entry in urls}
    try:
        for future in as_completed(futures, timeout=phase_timeout):
            scrape_results.append(future.result())
    except FuturesTimeout:
        stuck = [e for f, e in futures.items() if not f.done()]
        logger.error(
            f"⏱️ Scrape phase exceeded {phase_timeout}s; abandoning {len(stuck)} site(s): "
            + ", ".join(e.get("name", e["url"]) for e in stuck)
        )
        for f, e in futures.items():
            if not f.done():
                f.cancel()
                scrape_results.append({"url_entry": e, "jobs": [], "error": "scrape phase timeout"})
        quit_all_drivers()
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
        if detect_pool:
            detect_pool.shutdown(wait=False, cancel_futures=True)
    # Completion order is random; a fixed order keeps cross-source dedup (below) picking
    # the same source every run.
    scrape_results.sort(key=lambda r: r["url_entry"].get("name", ""))
    cross_source_seen = {}

    # Scraping (and the general-search phase before it) is done — close every
    # pooled browser now rather than leaving them idle for the rest of the run.
    quit_all_drivers()

    # --- Process results sequentially ---
    for result in scrape_results:
        url_entry = result["url_entry"]
        jobs = result["jobs"]
        error = result["error"]

        is_discovered = url_entry.get("discovered", False)

        if error:
            errors += 1
            if is_discovered:
                discovered_scraped += 1
            else:
                failed_sites.append(url_entry.get("name", url_entry["url"]))
            logger.error(f"  ❌ [{url_entry.get('name', '?')}] Error: {error}")
            store.update_site_status(url_entry.get("name", "?"), "error", 0)
            continue

        total_raw += len(jobs)

        # Update site status
        status = "ok" if jobs else "empty"
        drop = store.update_site_status(url_entry["name"], status, len(jobs))
        if drop and not is_discovered:
            dropped_sites.append({"name": url_entry["name"], **drop})

        if is_discovered:
            # Discovered (search-result) sites are speculative — most won't have
            # matching jobs, so they don't count as "broken" like curated sites do.
            discovered_scraped += 1
            if jobs:
                discovered_with_jobs += 1
        elif len(jobs) == 0:
            empty_sites.append(url_entry.get("name", url_entry["url"]))

        # Filter: must match ROLE + FIELD + LOCATION
        is_aggregator = url_entry.get("name") in AGGREGATOR_SITE_NAMES
        matching = []
        candidates = []
        for job in jobs:
            if is_aggregator and company_already_covered(job["site"], known_company_names):
                # We already scrape this company's own page directly — the
                # aggregator copy would just be a redundant duplicate.
                aggregator_skipped += 1
                continue
            # Company extraction succeeded (job["site"] isn't the aggregator's own
            # fallback name) and it's not one of our direct sources — worth flagging
            # in the dashboard, purely informational (not auto-added as a site).
            if is_aggregator and job["site"] not in AGGREGATOR_SITE_NAMES:
                job["new_company"] = True
                logger.info(f"  🆕 New company via {url_entry.get('name')}: {job['site']} — {job['title']}")
            if is_listing_title(job["title"]):
                continue
            match = matches_job(job["title"], role_keywords, field_keywords, exclude_keywords)
            if match:
                job["level"] = level_from_title(job["title"])
                job["matched_keywords"] = match["all"]
                job["matched_roles"] = match["roles"]
                job["matched_fields"] = match["fields"]
                if matches_location(job, location_filters):
                    matching.append(job)
            elif (job.get("via_api") or looks_like_job_link(job.get("link", ""))) \
                    and matches_candidate(job["title"], role_keywords, field_keywords, exclude_keywords):
                # Scraped HTML also yields product pages / blog posts / headings whose
                # title happens to contain "AI" or "Software"; only trust API jobs and
                # links that look like a posting.
                if matches_location(job, location_filters):
                    candidates.append(job)

        if not is_aggregator:  # an aggregator's jobs belong to many different companies
            entry_name = url_entry.get("name", "")
            matching = dedupe_across_sources(matching, entry_name, cross_source_seen)
            candidates = dedupe_across_sources(candidates, entry_name, cross_source_seen)

        # Jobs with no role keyword in the title: stored with the level and years read from the
        # description (nothing is rejected here — each user's own keywords and experience setting decide)
        if candidates:
            assign_job_ids(candidates, context_jobs=jobs)
            for job in candidates:
                jid, legacy = job["id"], job.get("legacy_id")
                if jid in seen_job_ids or legacy in seen_job_ids:
                    # Already stored earlier: keep it live so last_seen is bumped, and don't re-fetch.
                    matching.append(job)
                    continue
                if desc_fetches >= MAX_DESC_FETCHES_PER_RUN:
                    continue  # budget spent — picked up on a later run
                desc_fetches += 1
                desc = fetch_job_description(job, config)
                time.sleep(random.uniform(*DESC_FETCH_DELAY))
                if not desc.strip():
                    # Without a description there are no years to filter by (JS-only page,
                    # blocked, rate-limited): not stored, so it's retried on the next run.
                    logger.info(f"  [{url_entry.get('name')}] no readable description, skipping for now: {job['title'][:80]}")
                    seen_job_ids.discard(jid)
                    continue
                info = classify_job(job["title"], desc)
                job["category"] = "desc"  # reached the dashboard by description, not by a role word in the title
                job["level"], job["min_years"], job["max_years"] = info["level"], info["min_years"], info["max_years"]
                job["matched_fields"] = matches_field(job["title"], field_keywords)
                job["matched_roles"] = []
                job["matched_keywords"] = job["matched_fields"]
                matching.append(job)

        total_matching += len(matching)

        # Assign IDs for the whole batch at once — link discrimination is a
        # per-site property (see assign_job_ids)
        assign_job_ids(matching, context_jobs=jobs)
        for job in matching:
            currently_live_ids.add(job["id"])

        # Find new jobs (not seen before)
        new_jobs = []
        for job in matching:
            jid = job["id"]
            legacy = job.get("legacy_id")
            if jid not in seen_job_ids and legacy in seen_job_ids:
                # Stored under the old link-based ID: same job, just re-key it
                id_migrations[legacy] = jid
                seen_job_ids.discard(legacy)
                seen_job_ids.add(jid)
            if jid in seen_job_ids:
                existing_seen_ids.append(jid)
            else:
                new_jobs.append(job)
                seen_job_ids.add(jid)  # Prevent duplicates within same scan

        # New jobs matched by title still get their description read (budget permitting),
        # so users' experience settings can filter them too; without it min_years stays empty
        # and the job passes every years filter.
        for job in new_jobs:
            if job.get("category") == "desc" or desc_fetches >= MAX_DESC_FETCHES_PER_RUN:
                continue
            desc_fetches += 1
            desc = fetch_job_description(job, config)
            time.sleep(random.uniform(*DESC_FETCH_DELAY))
            if desc.strip():
                info = classify_job(job["title"], desc)
                job["level"], job["min_years"], job["max_years"] = info["level"], info["min_years"], info["max_years"]

        if new_jobs:
            logger.info(f"  ✅ [{url_entry.get('name')}] {len(new_jobs)} NEW matching job(s)")
            all_new_jobs.extend(new_jobs)
        else:
            logger.info(f"  [{url_entry.get('name')}] {len(matching)} matching, 0 new")

    # Save data
    store.save_new_jobs(all_new_jobs)
    if id_migrations:
        logger.info(f"🔁 Re-keying {len(id_migrations)} stored job(s) to external IDs")
        store.rename_job_ids(id_migrations)
    store.update_last_seen(existing_seen_ids)
    store.delete_stale_jobs(currently_live_ids)

    # Summary
    logger.info("=" * 60)
    logger.info(f"SCAN COMPLETE: {total_raw} raw → {total_matching} matching → {len(all_new_jobs)} NEW")
    logger.info(f"Sites scanned: {len(urls)} | Errors: {errors} | Empty (0 jobs): {len(empty_sites)}")
    if discovered_scraped:
        logger.info(f"🔎 Discovered sites: {discovered_scraped} scraped, {discovered_with_jobs} had matching jobs")
    if aggregator_skipped:
        logger.info(f"🏢 Aggregator jobs skipped (company already scraped directly): {aggregator_skipped}")
    logger.info("=" * 60)

    # Report problematic sites
    if failed_sites:
        logger.warning(f"⚠️  FAILED SITES ({len(failed_sites)}) — crashed or blocked:")
        for name in failed_sites:
            logger.warning(f"     ❌ {name}")

    if empty_sites:
        logger.warning(f"⚠️  EMPTY SITES ({len(empty_sites)}) — returned 0 jobs (may be broken/blocked):")
        for name in empty_sites:
            logger.warning(f"     ⚠️  {name}")

    if dropped_sites:
        logger.warning(f"📉 SHARP DROP ({len(dropped_sites)}) — job count far below recent typical (HTML may have changed):")
        for d in dropped_sites:
            logger.warning(f"     📉 {d['name']}: {d['count']} jobs (typically ~{d['baseline']})")

    for job in all_new_jobs:
        logger.info(f"  NEW: {job['title']} @ {job['site']}")
    if not all_new_jobs:
        logger.info("No new matching jobs found this scan.")

    return all_new_jobs


def setup_wizard():
    print("\n" + "=" * 60)
    print("  JOB SCRAPER v2 — Setup Wizard")
    print("=" * 60 + "\n")

    config = load_config()

    # Keywords — a job must match at least one of each list to be kept
    print(f"Current role keywords (must match ≥1): {config['role_keywords']}")
    kw_input = input("Enter role keywords (comma-separated) or press Enter to keep:\n> ").strip()
    if kw_input:
        config["role_keywords"] = [k.strip().lower() for k in kw_input.split(",") if k.strip()]

    print(f"\nCurrent field keywords (must match ≥1): {config['field_keywords']}")
    kw_input = input("Enter field keywords (comma-separated) or press Enter to keep:\n> ").strip()
    if kw_input:
        config["field_keywords"] = [k.strip().lower() for k in kw_input.split(",") if k.strip()]

    save_config(config)
    print(f"\n✅ Configuration saved! {len(config['urls'])} sites configured.")


def list_sites():
    config = load_config()
    print(f"\n📋 Configured Sites ({len(config['urls'])} total):\n")
    for i, u in enumerate(config["urls"], 1):
        print(f"  {i:3d}. {u.get('name', 'Unnamed'):30s}  {u['url'][:70]}")
    print()


def show_status():
    """Show failed and empty sites from the last run by reading the log."""
    log_file = Path(__file__).parent / "scraper.log"
    if not log_file.exists():
        print("No log file found. Run the scraper first.")
        return

    lines = log_file.read_text(encoding="utf-8", errors="replace").splitlines()

    # Find the last scan's summary
    last_scan_start = 0
    for i, line in enumerate(lines):
        if "Job Scraper v2" in line and "Scanning" in line:
            last_scan_start = i

    recent_lines = lines[last_scan_start:]

    failed = []
    empty = []
    summary = ""
    for line in recent_lines:
        if "FAILED SITES" in line or ("❌" in line and "FAILED" not in line and "Error:" not in line):
            # Collect failed site names from the warning lines
            if "❌" in line and "FAILED" not in line:
                name = line.split("❌")[-1].strip()
                if name:
                    failed.append(name)
        if "EMPTY SITES" in line or ("⚠️" in line and "EMPTY" not in line and "FAILED" not in line):
            if "⚠️" in line and "EMPTY" not in line and "FAILED" not in line:
                name = line.split("⚠️")[-1].strip()
                if name:
                    empty.append(name)
        if "SCAN COMPLETE" in line:
            summary = line.split("]")[-1].strip() if "]" in line else line.strip()

    print("\n" + "=" * 60)
    print("  LAST SCAN STATUS")
    print("=" * 60)

    if summary:
        print(f"\n  {summary}")

    if failed:
        print(f"\n  ❌ FAILED SITES ({len(failed)}) — crashed or blocked:")
        for name in failed:
            print(f"     • {name}")
    else:
        print("\n  ✅ No crashed sites")

    if empty:
        print(f"\n  ⚠️  EMPTY SITES ({len(empty)}) — returned 0 jobs (may be broken):")
        for name in empty:
            print(f"     • {name}")
    else:
        print("\n  ✅ All sites returned jobs")

    print()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Job Scraper v2")
    parser.add_argument("--setup", action="store_true", help="Run setup wizard")
    parser.add_argument("--reset", action="store_true", help="Clear seen jobs")
    parser.add_argument("--list", action="store_true", help="List all configured sites")
    parser.add_argument("--status", action="store_true", help="Show failed/empty sites from last run")
    args = parser.parse_args()

    if args.setup:
        setup_wizard()
    elif args.reset:
        if SEEN_JOBS_FILE.exists():
            SEEN_JOBS_FILE.unlink()
        print("✅ Seen jobs cleared. Next scan will treat all jobs as new.")
    elif args.list:
        list_sites()
    elif args.status:
        show_status()
    else:
        run_scraper()
