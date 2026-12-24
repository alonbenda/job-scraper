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

import json
import os
import sys
import time
import logging
from logging.handlers import RotatingFileHandler
import argparse
import hashlib
import re
import random
import threading
import atexit
import db
from datetime import datetime
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as FuturesTimeout
from urllib.parse import urlparse, parse_qsl, urlencode

from api_fetchers import (fetch_via_api, fetch_description, desc_ref_from_link,
                          detect_api, needs_api_detection, no_api_marker)
from job_store import get_store

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

SCRIPT_DIR = Path(__file__).parent
CONFIG_FILE = SCRIPT_DIR / "config.json"
SEEN_JOBS_FILE = SCRIPT_DIR / "seen_jobs.json"
MIN_DESC_CHARS = 300  # Shorter page text is a JS app's nav/header, not a job description
DESC_FETCH_DELAY = (0.5, 1.5)  # random pause (seconds) between description fetches, to look less robotic
MAX_DESC_FETCHES_PER_RUN = 100  # Cap on description fetches for jobs without a role keyword in the title
LOG_FILE = SCRIPT_DIR / "scraper.log"

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        RotatingFileHandler(LOG_FILE, maxBytes=2_000_000, backupCount=3, encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------

def load_config() -> dict:
    if CONFIG_FILE.exists():
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    logger.error(f"Config file not found: {CONFIG_FILE}")
    sys.exit(1)


_KEYWORD_CONFIG_KEYS = {
    "role": "role_keywords",
    "field": "field_keywords",
    "exclude": "exclude_keywords",
    "location": "location_filter",
}


def apply_db_keywords(config: dict) -> dict:
    """
    Overlay the combined users' filter keywords (Supabase `keywords` table, see
    db.combine_keyword_rows) onto config, so the scraper stores every job that
    could match at least one user. config.json's lists are only the fallback:
    used when Supabase isn't configured, the table is unreachable, or nobody
    has any keywords yet.
    """
    if not db.is_configured():
        return config
    rows = db.get_keyword_rows()
    combined = db.combine_keyword_rows(rows) if rows is not None else None
    if combined is None:
        logger.warning("No usable keywords in Supabase — using config.json's lists.")
        return config
    for kind, key in _KEYWORD_CONFIG_KEYS.items():
        config[key] = combined[kind]
    logger.info(f"Using combined user keywords from Supabase "
                f"({len(combined['role'])} role, {len(combined['field'])} field, "
                f"{len(combined['exclude'])} exclude, {len(combined['location'])} location).")
    return config


def save_config(config: dict):
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2, ensure_ascii=False)
    logger.info(f"Config saved to {CONFIG_FILE}")


# ---------------------------------------------------------------------------
# Selenium driver
# ---------------------------------------------------------------------------

_thread_local = threading.local()
_driver_registry = []
_driver_registry_lock = threading.Lock()


_chromedriver_path = None
_chromedriver_resolved = False
_chromedriver_lock = threading.Lock()


def _get_chromedriver_path():
    """
    Resolve the chromedriver path once per process, under a lock.

    ChromeDriverManager().install() checks the network for the latest version and
    unpacks the binary. Called from every worker thread on every browser launch, it
    was slow when the network was flaky and made threads fight over the same file
    (WinError 5 'Access is denied'). Returns None if it can't be resolved, in which
    case the caller falls back to Selenium Manager.
    """
    global _chromedriver_path, _chromedriver_resolved
    with _chromedriver_lock:
        if _chromedriver_resolved:
            return _chromedriver_path
        try:
            from webdriver_manager.chrome import ChromeDriverManager
            _chromedriver_path = ChromeDriverManager().install()
        except Exception as e:
            logger.warning(f"chromedriver download/check failed ({e}); using Selenium Manager")
            _chromedriver_path = None
        _chromedriver_resolved = True
        return _chromedriver_path


def _launch_driver(headless: bool = True):
    """Launch a brand-new Chrome WebDriver instance."""
    from selenium import webdriver
    from selenium.webdriver.chrome.options import Options
    from selenium.webdriver.chrome.service import Service

    options = Options()
    if headless:
        options.add_argument("--headless=new")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-gpu")
    options.add_argument("--disable-extensions")
    options.add_argument("--disable-infobars")
    options.add_argument("--window-size=1920,1080")
    options.add_argument("--log-level=3")
    options.add_argument(
        "--user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
    )
    options.add_experimental_option("excludeSwitches", ["enable-logging"])

    driver_path = _get_chromedriver_path()
    if driver_path:
        driver = webdriver.Chrome(service=Service(driver_path), options=options)
    else:
        driver = webdriver.Chrome(options=options)  # Selenium Manager fallback

    driver.set_page_load_timeout(30)
    driver.set_script_timeout(30)
    # Default HTTP read timeout to chromedriver is 120s x 3 retries; a wedged browser
    # then blocks a worker for ~8 minutes per call. Cap it.
    try:
        executor = driver.command_executor
        if hasattr(executor, "_client_config"):
            executor._client_config.timeout = 45
        elif hasattr(executor, "set_timeout"):
            executor.set_timeout(45)
    except Exception:
        pass
    return driver


def _discard_driver(driver):
    """Kill a driver and drop it from the pool — used when it's found dead."""
    _thread_local.driver = None
    try:
        driver.quit()
    except Exception:
        pass
    with _driver_registry_lock:
        if driver in _driver_registry:
            _driver_registry.remove(driver)


def get_driver(headless: bool = True):
    """
    Return this thread's pooled WebDriver, launching one on first use and
    reusing it for every subsequent call on the same thread. Chrome startup
    costs seconds; a scan touches 90+ sites across a handful of worker
    threads, so one browser per thread instead of one per site saves most
    of that cost.

    Selenium sessions aren't safe to share across threads, so the pool is
    strictly per-thread (via threading.local) — nothing here needs locking
    except the registry used to close every driver at the end of a run.
    """
    driver = getattr(_thread_local, "driver", None)
    if driver is not None:
        try:
            _ = driver.current_url  # cheap liveness check — raises if the session died
            return driver
        except Exception:
            _discard_driver(driver)

    driver = _launch_driver(headless)
    _thread_local.driver = driver
    with _driver_registry_lock:
        _driver_registry.append(driver)
    return driver


def quit_all_drivers():
    """Close every pooled driver. Call once the parallel scraping phase is done."""
    with _driver_registry_lock:
        drivers, _driver_registry[:] = list(_driver_registry), []
    for driver in drivers:
        try:
            driver.quit()
        except Exception:
            pass


# Each run is its own `python job_scraper.py` process, so a plain atexit hook
# is enough to catch drivers left behind by a crash mid-scan — no need to
# thread a try/finally through run_scraper() for the same guarantee.
atexit.register(quit_all_drivers)

# ---------------------------------------------------------------------------
# Scraping strategies
# ---------------------------------------------------------------------------

def try_static_fetch(url: str) -> str | None:
    """Try fetching page with requests first (faster than Selenium)."""
    try:
        import requests
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        }
        resp = requests.get(url, headers=headers, timeout=15)
        resp.raise_for_status()
        return resp.text
    except Exception:
        return None


def extract_jobs_from_html(html: str, site_name: str, base_url: str, is_aggregator: bool = False) -> list[dict]:
    """
    Extract job listings from raw HTML using BeautifulSoup.

    is_aggregator: True for multi-employer listing sites (LinkedIn, Indeed, ...) —
    each job's "site" becomes the real posting company (via _find_company_near)
    instead of the aggregator's own name, falling back to site_name when nothing
    is found nearby so this never drops a job just because extraction came up empty.
    """
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    jobs = []
    # Keyed on (title, link), not title alone: a company can post several
    # distinct openings under one title, and each has its own URL.
    seen_keys = set()

    # Date-related patterns for extracting posting dates
    _date_patterns = [
        # ISO dates: 2025-01-15
        r'\b(\d{4}-\d{1,2}-\d{1,2})\b',
        # US dates: Jan 15, 2025 or January 15, 2025
        r'\b((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2},?\s+\d{4})\b',
        # European dates: 15 Jan 2025
        r'\b(\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+\d{4})\b',
        # Relative: "2 days ago", "1 week ago", "Posted today"
        r'\b(\d+\s+(?:day|week|month|hour)s?\s+ago)\b',
        r'\b(today|yesterday)\b',
        # Slash dates: 01/15/2025 or 15/01/2025
        r'\b(\d{1,2}/\d{1,2}/\d{4})\b',
        # Dot dates: 15.01.2025
        r'\b(\d{1,2}\.\d{1,2}\.\d{4})\b',
    ]

    def _find_date_near(element):
        """Try to find a posting date near a job element."""
        # Check common date/location containers near the job link
        containers_to_check = []

        # Check parent, grandparent, great-grandparent
        parent = element.parent
        for _ in range(4):
            if parent:
                containers_to_check.append(parent)
                parent = parent.parent

        # Check sibling elements
        if element.parent:
            containers_to_check.extend(element.parent.find_all(True, recursive=False))

        for container in containers_to_check:
            if not container:
                continue
            # Look for date-specific elements
            date_els = container.select(
                '[class*="date"], [class*="time"], [class*="posted"], '
                '[class*="publish"], [class*="created"], '
                'time, [datetime], [data-date], '
                'span[class*="meta"], div[class*="meta"]'
            )
            for date_el in date_els:
                # Check datetime attribute first
                dt_attr = date_el.get("datetime") or date_el.get("data-date") or ""
                if dt_attr:
                    return dt_attr.strip()
                text = date_el.get_text(strip=True)
                if text and len(text) < 60:
                    for pattern in _date_patterns:
                        m = re.search(pattern, text, re.IGNORECASE)
                        if m:
                            return m.group(1)

            # Also check raw text of the container (but keep it tight)
            container_text = container.get_text(" ", strip=True)
            if len(container_text) < 300:
                for pattern in _date_patterns:
                    m = re.search(pattern, container_text, re.IGNORECASE)
                    if m:
                        return m.group(1)

        return ""

    def _find_location_near(element):
        """Try to find a location near a job element."""
        containers_to_check = []
        parent = element.parent
        for _ in range(4):
            if parent:
                containers_to_check.append(parent)
                parent = parent.parent
        if element.parent:
            containers_to_check.extend(element.parent.find_all(True, recursive=False))

        for container in containers_to_check:
            if not container:
                continue
            loc_els = container.select(
                '[class*="location"], [class*="place"], [class*="city"], '
                '[class*="region"], [class*="office"], [data-location]'
            )
            for loc_el in loc_els:
                loc_attr = loc_el.get("data-location") or ""
                if loc_attr:
                    return loc_attr.strip()
                text = loc_el.get_text(strip=True)
                if text and len(text) < 100:
                    return text
        return ""

    def _find_company_near(element):
        """
        Try to find the posting company near a job element — only meaningful
        on aggregator sites (LinkedIn, Indeed, ...) where one page lists many
        employers. Verified against live pages: LinkedIn uses a "subtitle"
        class, Indeed a "company-name" data-testid, GlassDoor an "employer"
        class — case varies by site, hence the "i" flag throughout.
        """
        containers_to_check = []
        parent = element.parent
        for _ in range(4):
            if parent:
                containers_to_check.append(parent)
                parent = parent.parent
        if element.parent:
            containers_to_check.extend(element.parent.find_all(True, recursive=False))

        for container in containers_to_check:
            if not container:
                continue
            company_els = container.select(
                '[class*="company" i], [class*="employer" i], [class*="subtitle" i], '
                '[data-testid*="company" i], [data-testid*="employer" i]'
            )
            for company_el in company_els:
                text = company_el.get_text(strip=True)
                if text and 1 < len(text) < 100:
                    return text
        return ""

    # Common selectors for job listings across many ATS platforms
    selectors = [
        # Greenhouse
        "div.opening a",
        "table.job-board a",
        # Lever
        ".posting-title a", ".posting a.posting-title",
        # Comeet
        ".position-name a", ".career-listing a",
        # TalentBrew (Palo Alto, Intuit, etc.)
        "#search-results-list a[href*='job']",
        "li[class*='job'] a",
        # General patterns
        "a[href*='/job/']", "a[href*='/jobs/']",
        "a[href*='/position/']", "a[href*='/positions/']",
        "a[href*='/career']",
        "a[href*='apply']",
        "[class*='job-title'] a",
        "[class*='job-listing'] a",
        "[class*='position'] a",
        "[class*='opening'] a",
        "[class*='vacancy'] a",
        "h2 a", "h3 a", "h4 a",
    ]

    for selector in selectors:
        try:
            elements = soup.select(selector)
            for el in elements:
                title = el.get_text(strip=True)
                link = el.get("href", "")

                # Make relative URLs absolute
                if link and not link.startswith("http"):
                    parsed = urlparse(base_url)
                    link = f"{parsed.scheme}://{parsed.netloc}{link}"

                # Filter: must have a reasonable title
                key = (title, link)
                if title and 5 < len(title) < 200 and key not in seen_keys:
                    # Skip navigation / non-job links
                    skip_words = ["blog", "about", "contact", "privacy", "terms",
                                  "login", "sign up", "cookie", "home", "menu",
                                  "learn more", "read more", "view all", "see all",
                                  "follow us", "powered by"]
                    if any(sw in title.lower() for sw in skip_words):
                        continue
                    seen_keys.add(key)

                    # Extract date and location from nearby elements
                    posted_date = _find_date_near(el)
                    location = _find_location_near(el)
                    job_site = site_name
                    if is_aggregator:
                        job_site = _find_company_near(el) or site_name

                    jobs.append({
                        "title": title,
                        "link": link,
                        "site": job_site,
                        "posted_date": posted_date,
                        "location": location,
                    })
        except Exception:
            continue

    return jobs


def scrape_with_selenium(url: str, site_name: str, headless: bool = True, timeout: int = 15, is_aggregator: bool = False) -> list[dict]:
    """Use Selenium for JS-rendered pages."""
    from selenium.webdriver.common.by import By

    driver = None
    jobs = []

    try:
        driver = get_driver(headless)
        driver.get(url)
        time.sleep(timeout)

        # Scroll to load lazy content
        for _ in range(3):
            driver.execute_script("window.scrollBy(0, 800);")
            time.sleep(1)

        # Check for Comeet iframe
        iframes = driver.find_elements(By.TAG_NAME, "iframe")
        for iframe in iframes:
            src = iframe.get_attribute("src") or ""
            if "comeet" in src.lower():
                logger.debug(f"  [{site_name}] Switching to Comeet iframe")
                driver.switch_to.frame(iframe)
                time.sleep(3)
                break

        # Try to click "Show More" / "Load More" buttons
        try:
            for btn_text in ["Show More", "Load More", "See All", "View All", "show more"]:
                buttons = driver.find_elements(By.XPATH, f"//*[contains(text(), '{btn_text}')]")
                for btn in buttons:
                    try:
                        btn.click()
                        time.sleep(2)
                    except Exception:
                        pass
        except Exception:
            pass

        # Get full page HTML and parse it
        page_html = driver.page_source
        jobs = extract_jobs_from_html(page_html, site_name, url, is_aggregator=is_aggregator)

        # Fallback: grab all visible text links
        if not jobs:
            all_links = driver.find_elements(By.TAG_NAME, "a")
            seen = set()
            for el in all_links:
                try:
                    title = el.text.strip()
                    link = el.get_attribute("href") or ""
                    if title and 10 < len(title) < 200 and (title, link) not in seen:
                        seen.add((title, link))
                        jobs.append({
                            "title": title,
                            "link": link,
                            "site": site_name,
                            "location": "",
                            "posted_date": "",
                        })
                except Exception:
                    continue

    except Exception as e:
        logger.warning(f"  [{site_name}] Selenium error: {e}")

    return jobs


def scrape_google_jobs(url: str, site_name: str, headless: bool = True, timeout: int = 15) -> list[dict]:
    """Special scraper for Google Jobs results (requires Selenium)."""
    from selenium.webdriver.common.by import By

    driver = None
    jobs = []

    try:
        driver = get_driver(headless)
        driver.get(url)
        time.sleep(timeout)

        # Scroll to load more results
        for _ in range(5):
            driver.execute_script("window.scrollBy(0, 600);")
            time.sleep(1)

        # Google Jobs uses li elements with job cards
        # Try multiple selectors for Google Jobs
        job_elements = driver.find_elements(By.CSS_SELECTOR, "li.iFjolb")
        if not job_elements:
            job_elements = driver.find_elements(By.CSS_SELECTOR, "[data-ved] .BjJfJf")
        if not job_elements:
            job_elements = driver.find_elements(By.CSS_SELECTOR, ".gws-plugins-horizon-jobs__li-ed")

        seen_titles = set()
        for el in job_elements:
            try:
                # Try to get title
                title_el = el.find_elements(By.CSS_SELECTOR, ".BjJfJf, .sH3zFd, h2, .tJ9zfc")
                title = title_el[0].text.strip() if title_el else ""

                # Try to get company
                company_el = el.find_elements(By.CSS_SELECTOR, ".vNEEBe, .nJlQNd, .company_location .companyName")
                company = company_el[0].text.strip() if company_el else ""

                # Try to get location
                location_el = el.find_elements(By.CSS_SELECTOR, ".Qk80Jf, .nJlQNd:nth-child(2), .companyLocation")
                location = location_el[0].text.strip() if location_el else ""

                # Try to get date
                date_el = el.find_elements(By.CSS_SELECTOR, ".SuWscb, .LL4CDc")
                posted_date = date_el[0].text.strip() if date_el else ""

                # Google Jobs gives every card the same link, so company +
                # location are all we have to tell two same-titled cards apart
                key = (title, company, location)
                if title and key not in seen_titles:
                    seen_titles.add(key)
                    # Build a display name with company
                    display_site = f"{company}" if company else site_name
                    jobs.append({
                        "title": title,
                        "link": url,  # Google Jobs doesn't easily expose direct links
                        "site": display_site,
                        "location": location,
                        "posted_date": posted_date,
                    })
            except Exception:
                continue

        # Fallback: parse the page source
        if not jobs:
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(driver.page_source, "html.parser")

            # Look for job title patterns in Google Jobs
            for el in soup.select("li .BjJfJf, li .sH3zFd, [role='treeitem'] div"):
                title = el.get_text(strip=True)
                # Only the title is available on this path, so dedup on it alone
                if title and 5 < len(title) < 150 and (title, "", "") not in seen_titles:
                    seen_titles.add((title, "", ""))
                    jobs.append({
                        "title": title,
                        "link": url,
                        "site": site_name,
                        "location": "",
                        "posted_date": "",
                    })

    except Exception as e:
        logger.warning(f"  [{site_name}] Google Jobs scraping error: {e}")

    return jobs


_SEARCH_RESULT_BLOCKLIST = (
    "google.com", "google.co.il", "googleusercontent.com", "gstatic.com",
    "youtube.com", "facebook.com", "instagram.com", "twitter.com", "x.com",
    "tiktok.com", "pinterest.com",
)


def _is_useful_search_result(url: str) -> bool:
    """Filter out Google's own pages and generic social/media domains from search results."""
    if not url:
        return False
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    netloc = parsed.netloc.lower()
    return not any(netloc == d or netloc.endswith("." + d) for d in _SEARCH_RESULT_BLOCKLIST)


def _build_discovered_entries(query_name: str, links: list[str], known_domains: set) -> list[dict]:
    """Turn raw search-result links into scrapable site entries, deduped by domain."""
    entries = []
    seen_domains = set()
    for link in links:
        domain = urlparse(link).netloc
        if domain in known_domains or domain in seen_domains:
            continue
        seen_domains.add(domain)
        entries.append({
            "url": link,
            "name": f"{domain} (via \"{query_name}\")",
            "discovered": True,
        })
    return entries


_CAPTCHA_MARKERS = (
    "unusual traffic", "detected unusual traffic", "recaptcha", "/sorry/index",
)


def google_web_search(query: str, num_results: int = 6, headless: bool = True, timeout: int = 15) -> list[str]:
    """Run a plain organic Google search and return useful result links (not the udm=8 Jobs vertical)."""
    from urllib.parse import quote_plus

    driver = None
    links = []

    try:
        driver = get_driver(headless)
        search_url = f"https://www.google.com/search?q={quote_plus(query)}&num={num_results}&hl=en&gl=il"
        driver.get(search_url)
        time.sleep(timeout)

        page_source = driver.page_source
        if any(marker in page_source.lower() for marker in _CAPTCHA_MARKERS):
            logger.warning(f"  [Google Search] Blocked/CAPTCHA'd the search for '{query}'")
            return []

        from bs4 import BeautifulSoup
        soup = BeautifulSoup(page_source, "html.parser")

        seen = set()
        for h3 in soup.find_all("h3"):
            a = h3.find_parent("a")
            if not a or not a.get("href"):
                continue
            href = a["href"]
            if href in seen:
                continue
            seen.add(href)
            if _is_useful_search_result(href):
                links.append(href)
            if len(links) >= num_results:
                break

    except Exception as e:
        logger.warning(f"  [Google Search] Error searching for '{query}': {e}")

    return links


def scrape_site(url_entry: dict, config: dict) -> list[dict]:
    """Scrape a single site using the best available method."""
    url = url_entry["url"]
    site_name = url_entry.get("name", urlparse(url).netloc)
    headless = config.get("headless", True)
    timeout = config.get("page_load_timeout", 15)
    is_aggregator = site_name in _AGGREGATOR_SITE_NAMES

    logger.info(f"Scraping: {site_name}")

    # Special handler for Google Jobs
    if "google.com/search" in url and "udm=8" in url:
        jobs = scrape_google_jobs(url, site_name, headless, timeout)
        logger.info(f"  [{site_name}] Found {len(jobs)} raw job entries")
        return jobs

    # Strategy 0: the site's ATS API, if we know it (fast, structured). An empty
    # answer is not trusted (the API may be filtered or stale) — fall through
    # to scraping just like on a failure.
    api_jobs = fetch_via_api(url, site_name, url_entry.get("api"))
    if api_jobs:
        for j in api_jobs:
            j["via_api"] = True  # see matches_location: the page URL's location filter doesn't apply
        return api_jobs
    if api_jobs is not None:
        logger.info(f"  [{site_name}] API returned 0 jobs, falling back to scraping")

    # Strategy 1: Try static fetch first (much faster)
    html = try_static_fetch(url)
    jobs = []
    if html:
        jobs = extract_jobs_from_html(html, site_name, url, is_aggregator=is_aggregator)

    # Strategy 2: If static didn't work well, use Selenium
    if len(jobs) < 2:
        selenium_jobs = scrape_with_selenium(url, site_name, headless, timeout, is_aggregator=is_aggregator)
        if len(selenium_jobs) > len(jobs):
            jobs = selenium_jobs

    logger.info(f"  [{site_name}] Found {len(jobs)} raw job entries")
    return jobs

# ---------------------------------------------------------------------------
# Filtering
# ---------------------------------------------------------------------------

def _whole_word_match(text: str, keyword: str) -> bool:
    """
    Check if keyword appears as a whole word in text.
    'intern' matches 'Software Intern' but NOT 'Internal Tools'.
    Uses word boundaries (\\b) so punctuation/hyphens/spaces count as boundaries.
    """
    pattern = r'\b' + re.escape(keyword.lower()) + r'\b'
    return bool(re.search(pattern, text.lower()))


def matches_role(title: str, role_keywords: list[str]) -> list[str]:
    """
    Check if a job title contains a ROLE keyword (student/intern) as a whole word.
    The job MUST match at least one of these — this is mandatory.
    """
    return [kw for kw in role_keywords if _whole_word_match(title, kw)]


def matches_field(title: str, field_keywords: list[str]) -> list[str]:
    """
    Check if a job title is engineering-related (whole word match).
    The job MUST match at least one of these — this is mandatory.
    """
    return [kw for kw in field_keywords if _whole_word_match(title, kw)]


def matches_exclude(title: str, exclude_keywords: list[str]) -> list[str]:
    """
    Check if a job title contains any EXCLUDED keywords (whole word match).
    If any match, the job should be REJECTED.
    """
    return [kw for kw in exclude_keywords if _whole_word_match(title, kw)]


def matches_job(title: str, role_keywords: list[str], field_keywords: list[str],
                exclude_keywords: list[str] = None) -> dict | None:
    """
    A job matches ONLY if ALL conditions are met:
      1. Title contains a role keyword (student / intern / internship)  — whole word
      2. Title contains an engineering field keyword                    — whole word
      3. Title does NOT contain any exclude keyword (senior, manager)   — whole word
    Returns matched keywords dict or None.
    """
    # Check exclusions first (fast reject)
    if exclude_keywords:
        excluded = matches_exclude(title, exclude_keywords)
        if excluded:
            return None

    matched_roles = matches_role(title, role_keywords)
    matched_fields = matches_field(title, field_keywords)

    if matched_roles and matched_fields:
        return {
            "roles": matched_roles,
            "fields": matched_fields,
            "all": matched_roles + matched_fields,
        }
    return None


_JOB_LINK_RE = re.compile(
    r"/jobs?/|/positions?/|/openings?/|/vacanc|/postings?/|/requisitions?/|/details/|"
    r"job[_-]?id|gh_jid|/career/[\w.-]+/?$", re.I)


# Aggregators (Secret Hunter) expose category pages — "משרות DevOps", "Backend jobs" —
# whose links look like postings. They are lists of jobs, not jobs.
_LISTING_TITLE_RE = re.compile(r"^\s*משרות(?:\s|$)|\bjobs\s*$", re.I)


def is_listing_title(title: str) -> bool:
    return bool(_LISTING_TITLE_RE.search(title or ""))


def _looks_like_job_link(link: str) -> bool:
    """A scraped link that plausibly points at one posting (/job/..., ?gh_jid=...) rather
    than a product page, blog post, team page or a section heading of the careers page."""
    return bool(_JOB_LINK_RE.search(link or ""))


def dedupe_across_sources(jobs: list[dict], entry_name: str, seen: dict) -> list[dict]:
    """
    Drop jobs another configured source of the SAME company already listed. A company
    can be configured twice (HPE: its Phenom site and its Workday board return the same
    postings); each copy gets a different ID because the company name is part of it, so
    every such job was stored and notified twice.

    `seen` maps (company, title, city) -> the source entry that claimed it. Only a
    different entry loses, so a source never drops its own jobs (multi-location
    postings, two teams hiring the same title). run_scraper processes sources in name
    order, which keeps the winner stable between runs — otherwise it would flip and
    the same job would keep re-appearing as new under the other name.
    """
    company = re.sub(r"\s*\(.*?\)\s*", " ", entry_name).strip().lower()
    kept = []
    for job in jobs:
        city = re.split(r"[,/;-]", job.get("location", "") or "")[0].strip().lower()
        key = (company, _norm_text(job.get("title", "")), city)
        if seen.setdefault(key, entry_name) == entry_name:
            kept.append(job)
    return kept


def matches_candidate(title: str, role_keywords: list[str], field_keywords: list[str],
                      exclude_keywords: list[str] = None) -> list[str]:
    """
    A job with NO role keyword in its title (so matches_job rejects it) that is
    still worth checking against its description: it has a field keyword and no
    exclude keyword. Returns the matched field keywords ([] if not a candidate).
    """
    if exclude_keywords and matches_exclude(title, exclude_keywords):
        return []
    if matches_role(title, role_keywords):
        return []  # handled by matches_job
    return matches_field(title, field_keywords)


# --- Job level and required years, read from the title / description ---------

# "3+ years", "0-2 years", "1 to 3 yrs" ...
_YEARS_EN_RE = re.compile(
    r'(\d{1,2})\s*(?:\+|plus)?\s*(?:(?:-|–|to)\s*(\d{1,2})\s*\+?\s*)?(?:years?|yrs?)\b', re.I)
# "5 שנות ניסיון", "3-5 שנים"
_YEARS_HE_RE = re.compile(
    r'(\d{1,2})\s*\+?\s*(?:(?:-|–)\s*(\d{1,2})\s*)?(?:שנות|שנים|שנה)')

# --- Job level: student / junior / mid / senior --------------------------------
# A job's level is a LABEL (shown in the dashboard), decided by its title first and,
# when the title says nothing, by phrases in its description. It is not a filter and
# says nothing about years: each user filters by years with their own "years of experience"
# setting (see min_years below and my_jobs() in schema.sql).
_STUDENT_TITLE_RE = re.compile(
    r'\b(?:students?|interns?|internships?|סטודנט(?:ים|ית|ות)?|מתמחה|מתמחים|התמחות)\b', re.I)
_JUNIOR_TITLE_RE = re.compile(
    r'\b(?:junior|jr\b\.?|entry[- ]level|new\s+grads?|graduates?|early[- ]career|trainee|'
    r'ג\'וניור|ג׳וניור|זוטר(?:ה|ים|ות)?|בוגר(?:ים|ות|י)?[.\s/]*(?:ות\s+)?טרי(?:ים|ות)?)\b'
    r'|(?-i:\b(?:Engineer|Developer)\s+I(?![A-Za-z]))',
    re.I)
_MID_TITLE_RE = re.compile(
    r'\b(?:mid[- ]?level|intermediate|mid\s+(?:level\s+)?(?:engineer|developer))\b'
    r'|(?-i:\b(?:Engineer|Developer)\s+II(?![A-Za-z]))',
    re.I)
_SENIOR_TITLE_RE = re.compile(
    r'\b(?:senior|sr\b\.?|lead|leader|team\s+lead|principal|staff|architect|manager|management|'
    r'director|head\s+of|vp|chief|בכיר(?:ה)?|ראש\s+צוות|מוביל(?:ה)?|מנהל(?:ת)?|סמנכ"ל)\b'
    r'|(?-i:\b(?:Engineer|Developer)\s+(?:III|IV)(?![A-Za-z]))',
    re.I)

# Description phrases, used only when the title doesn't say. "team lead" is deliberately
# absent: descriptions mention the lead you will work WITH.
_SENIOR_DESC_RE = re.compile(
    r'\b(?:principal\s+(?:software\s+)?(?:engineer|developer)|'
    r'staff\s+(?:software\s+)?(?:engineer|developer)|(?:engineer|developer)\s+(?:iii|iv))\b', re.I)
_MID_DESC_RE = re.compile(
    r'\b(?:mid[- ]?level|intermediate[- ]level)\b|(?-i:\b(?:Engineer|Developer)\s+II(?![A-Za-z]))', re.I)
_JUNIOR_RE = re.compile(
    r'\b(?:entry[- ]level|new\s+grads?|recent\s+graduates?|fresh\s+graduates?|'
    r'graduate\s+(?:program|role|position|engineer|developer)|early[- ]career|trainee|'
    r'no\s+(?:prior\s+|previous\s+)?experience\s+(?:is\s+)?(?:required|needed|necessary))\b'
    # NOT a bare "בוגר": "בוגר.ת תואר ראשון" is an ordinary degree requirement, not entry level
    r'|ללא\s+ניסיון|ללא\s+צורך\s+בניסיון|בוגר(?:ים|ות|י)?[.\s/]*(?:ות\s+)?טרי(?:ים|ות)?|בתחילת\s+דרכ'
    r'|\b(?-i:(?:Engineer|Developer)\s+I(?![A-Za-z]))',  # case-sensitive on purpose: "Engineer I", not "engineer i will"
    re.I)

LEVELS = ("student", "junior", "mid", "senior", "unknown")


def _extract_experience_years(text: str) -> list[tuple[int, int | None]]:
    """(low, high) of every 'N years' / 'N-M years' mention that is about experience;
    high is None for a single number or an 'N+' form."""
    found = []
    for rx in (_YEARS_EN_RE, _YEARS_HE_RE):
        for m in rx.finditer(text):
            # "experience" usually follows: "3+ years of non-internship professional
            # software development experience" is 62 chars after "years"
            window = text[max(0, m.start() - 60): m.end() + 110].lower()
            if "experience" in window or "ניסיון" in window:
                found.append((int(m.group(1)), int(m.group(2)) if m.group(2) else None))
    if re.search(r'שנתיים', text) and "ניסיון" in text:
        found.append((2, None))
    return found


def level_from_title(title: str) -> str:
    """'student' | 'junior' | 'senior' | 'mid' | 'unknown', from the title alone."""
    for level, rx in (("student", _STUDENT_TITLE_RE), ("junior", _JUNIOR_TITLE_RE),
                      ("senior", _SENIOR_TITLE_RE), ("mid", _MID_TITLE_RE)):
        if rx.search(title or ""):
            return level
    return "unknown"


def classify_job(title: str, description: str = "") -> dict:
    """
    {"level": ..., "min_years": int | None, "max_years": int | None} for one job.

    level: the title decides; if it says nothing, phrases in the description do
    (entry level / mid-level / principal engineer ...), else 'unknown'.
    min_years / max_years: the experience range the description asks for. The strictest
    mention wins ("3-5 years Python, 1 year SQL" -> 3..5); max_years is None for an
    open-ended "3+" or a single number, and both are None when the description names none
    (or there is no description). Nothing here rejects a job: each user's own
    experience setting is compared with this range (my_jobs() in schema.sql).
    """
    level = level_from_title(title)
    years = _extract_experience_years(f"{title}\n{description or ''}") if description else []
    if level == "unknown" and description:
        for lv, rx in (("junior", _JUNIOR_RE), ("mid", _MID_DESC_RE), ("senior", _SENIOR_DESC_RE)):
            if rx.search(description):
                level = lv
                break
    min_years = max_years = None
    if years:
        # strictest mention = the highest minimum; on a tie the wider (open-ended) one
        low, high = max(years, key=lambda y: (y[0], 10**6 if y[1] is None else y[1]))
        min_years = min(low, 30)
        max_years = None if high is None else min(high, 30)
    return {"level": level, "min_years": min_years, "max_years": max_years}


# Places seen on careers-site locations that the plain substring list in
# matches_location misses (US states spelled out, more cities/countries, and
# region labels like APAC). Whole-word match, so "Perth" doesn't hit "Perthshire"
# style accidents and short tokens don't match inside other words.
_FOREIGN_EXTRA_RE = re.compile(r"\b(?:" + "|".join([
    # US states spelled out (the list above only has ", XX" abbreviations)
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado", "connecticut", "delaware",
    "florida", "georgia", "hawaii", "idaho", "illinois", "indiana", "iowa", "kansas", "kentucky",
    "louisiana", "maryland", "massachusetts", "michigan", "minnesota", "mississippi", "missouri",
    "montana", "nebraska", "nevada", "new hampshire", "new jersey", "new mexico", "north carolina",
    "north dakota", "ohio", "oklahoma", "oregon", "pennsylvania", "rhode island", "south carolina",
    "south dakota", "tennessee", "texas", "utah", "vermont", "virginia", "washington", "west virginia",
    "wisconsin", "wyoming", "puerto rico",
    # US cities / areas
    "raleigh", "philadelphia", "nashville", "nashua", "bentonville", "salt lake city", "overland park",
    "waco", "pittsburgh", "minneapolis", "west coast", "east coast", "midwest",
    r"remote\s*\(?\s*us(?:a)?\s*\)?", r"us\s*[-–]\s*remote", r"remote\s*[-–,]?\s*us(?:a)?",
    # other countries / cities
    "ukraine", "kyiv", "kiev", "iceland", r"reykjav[ií]k", r"k[oó]pavogur", "bangkok", "perth", "bristol",
    "bengaluru", "uruguay", "south africa", "united arab emirates", "uae", "dubai", "abu dhabi", "saudi arabia",
    "egypt", "cyprus", "limassol", "nicosia", "bulgaria", "sofia", "serbia", "belgrade", "lithuania", "vilnius",
    "estonia", "tallinn", "latvia", "riga", "croatia", "zagreb", "slovakia", "bratislava", "slovenia",
    "luxembourg", "new zealand", "auckland", "pakistan", "bangladesh", "sri lanka", "russia", "moscow",
    "kazakhstan", "peru", "ecuador", "venezuela", "costa rica", "panama", "guatemala", "kenya", "nigeria",
    "fiji", "adelaide", "brisbane", "scotland", "dundee", "wales", "england", "edinburgh", "glasgow",
    # region labels
    "apac", "emea", "latam", "nordics", "benelux", "iberia", "americas?", "dach",
]) + r")\b")


def matches_location(job: dict, location_filters: list[str]) -> bool:
    """
    Check if a job is in Israel.
    - If confirmed Israel → accept
    - If explicitly foreign (USA, UK, etc.) → reject
    - If unknown → accept (permissive)
    """
    if not location_filters:
        return True

    # Check all available text from the job
    raw_text = " ".join([
        job.get("title", ""),
        job.get("link", ""),
        job.get("location", ""),
        job.get("site", ""),
    ]).lower()
    # Normalize: replace hyphens, underscores, URL encoding with spaces
    # so "United-Kingdom" and "New%20York" become "united kingdom" and "new york"
    text_to_check = raw_text.replace("-", " ").replace("_", " ").replace("%20", " ").replace("+", " ")

    # If the source URL already has Israel/location filter, assume it's relevant
    url_indicators = [
        "israel", "tel-aviv", "tel%20aviv", "herzliya",
        "/il/", "/he/", "country=il", "geoId=101620260",
        "/en-il/", "haifa", "petach", "petah", "hod-hasharon",
        "hod%20hasharon", "beer-sheva", "jerusalem", "ramat-gan",
        "kfar-saba", "kefar-sava", "yokneam", "ra'anana", "raanana",
        "rehovot", "netanya", "modiin", "locationId=30000000",
        "region%5B%5D=TA", "location=telaviv",
    ]
    # Not for API jobs: an API lists a company's jobs worldwide and ignores the
    # "?location=Israel" in the careers-page URL, so that URL says nothing about
    # where each job actually is (it let New York / London jobs through).
    source_url_lower = job.get("source_url", "").lower()
    if not job.get("via_api") and any(ind in source_url_lower for ind in url_indicators):
        return True

    # Check if any Israeli location appears in job info
    for loc in location_filters:
        if loc.lower() in text_to_check:
            return True

    # REJECT if explicitly foreign — known non-Israel locations
    foreign_indicators = [
        # Countries
        "usa", "united states", "united kingdom", "uk", "canada", "germany",
        "france", "india", "china", "japan", "australia", "brazil", "spain",
        "italy", "netherlands", "ireland", "singapore", "south korea", "mexico",
        "poland", "romania", "czech", "hungary", "portugal", "sweden", "norway",
        "finland", "denmark", "switzerland", "austria", "belgium", "greece",
        "turkey", "argentina", "colombia", "chile", "philippines", "vietnam",
        "thailand", "malaysia", "indonesia", "taiwan", "hong kong",
        # US states (abbreviations after comma — e.g. "Sandy, UT")
        ", al", ", ak", ", az", ", ar", ", ca", ", co", ", ct", ", de", ", fl",
        ", ga", ", hi", ", id", ", il", ", in", ", ia", ", ks", ", ky", ", la",
        ", me", ", md", ", ma", ", mi", ", mn", ", ms", ", mo", ", mt", ", ne",
        ", nv", ", nh", ", nj", ", nm", ", ny", ", nc", ", nd", ", oh", ", ok",
        ", or", ", pa", ", ri", ", sc", ", sd", ", tn", ", tx", ", ut", ", vt",
        ", va", ", wa", ", wv", ", wi", ", wy",
        # Major foreign cities
        "new york", "san francisco", "los angeles", "seattle", "austin",
        "boston", "chicago", "denver", "atlanta", "dallas", "houston",
        "miami", "phoenix", "san jose", "san diego", "portland", "detroit",
        "london", "manchester", "berlin", "munich", "paris", "amsterdam",
        "dublin", "barcelona", "madrid", "milan", "rome", "vienna",
        "zurich", "geneva", "stockholm", "oslo", "copenhagen", "helsinki",
        "warsaw", "prague", "budapest", "bucharest", "lisbon", "brussels",
        "toronto", "vancouver", "montreal", "sydney", "melbourne",
        "bangalore", "hyderabad", "mumbai", "delhi", "pune", "chennai",
        "singapore", "tokyo", "shanghai", "beijing", "seoul",
        "sao paulo", "mexico city", "buenos aires",
        "mountain view", "sunnyvale", "santa clara", "palo alto", "menlo park", "redmond", "bellevue",
        "cupertino", "irvine", "plano", "tempe", "scottsdale", "san mateo", "fremont", "milpitas",
    ]
    for foreign in foreign_indicators:
        if foreign in text_to_check:
            return False
    if _FOREIGN_EXTRA_RE.search(text_to_check):
        return False

    # PERMISSIVE: if we can't determine location, include it (better to include than miss)
    return True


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

# Multi-employer listing sites — a job's real "company" is the employer that
# posted it, not the aggregator's own name. See extract_jobs_from_html's
# is_aggregator param / _find_company_near.
_AGGREGATOR_SITE_NAMES = {
    "LinkedIn", "LinkedIn (Company)", "Indeed", "GlassDoor", "gotfriend", "Secret Hunter",
}

_COMPANY_NAME_SUFFIXES = (
    " ltd", " inc", " llc", " gmbh", " technologies", " systems", " software", " group",
)


def _normalize_company_name(name: str) -> str:
    """Lowercase, strip punctuation and common corporate suffixes, for fuzzy company matching."""
    n = re.sub(r"[^\w\s]", " ", (name or "").lower())
    n = re.sub(r"\s+", " ", n).strip()
    for suffix in _COMPANY_NAME_SUFFIXES:
        if n.endswith(suffix):
            n = n[: -len(suffix)].strip()
    return n


def _company_already_covered(company: str, known_company_names: set) -> bool:
    """
    True if `company` (extracted from an aggregator listing) is a site we
    already scrape directly — that job will turn up there anyway, so the
    aggregator copy is redundant. Matches if the shorter normalized name is
    a substring of the longer one, e.g. "Check Point" vs "Check Point
    Software Technologies". Guarded by a minimum length so short names
    (e.g. "AU") can't trivially false-match everything.
    """
    norm_company = _normalize_company_name(company)
    if len(norm_company) < 3:
        return False
    for known in known_company_names:
        norm_known = _normalize_company_name(known)
        if len(norm_known) < 3:
            continue
        shorter, longer = sorted((norm_company, norm_known), key=len)
        if shorter in longer:
            return True
    return False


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

def _jobposting_description(html: str) -> str:
    """Description from a schema.org JobPosting JSON-LD block, which many JS-rendered
    career sites (Phenom, Salesforce, ...) embed for search engines even though the
    visible page is an empty shell."""
    from api_fetchers import _html_to_text
    for m in re.finditer(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', html or "", re.S | re.I):
        try:
            data = json.loads(m.group(1).strip())
        except ValueError:
            continue
        for item in (data if isinstance(data, list) else [data]):
            if isinstance(item, dict) and item.get("@type") == "JobPosting" and item.get("description"):
                text = _html_to_text(item["description"])
                if len(text) > MIN_DESC_CHARS:
                    return text[:5000]
    return ""


# Sites whose job pages render the description only in JavaScript and expose no
# JSON-LD / API for it. Read with a real browser; a few seconds per job.
_SELENIUM_DESC_HOSTS = ("careers.salesforce.com", "www.salesforce.com")
SELENIUM_DESC_WAIT = 12  # seconds to wait for the description to render


def _selenium_description(link: str) -> str:
    """Render the job page in the pooled browser and return the description text."""
    from selenium.webdriver.common.by import By
    # Salesforce lists /company/careers/jobs/JR123/slug/ on careers.salesforce.com, which
    # 404s; the working page is the same path on www.salesforce.com with a lowercase ID.
    m = re.match(r"https://careers\.salesforce\.com(/company/careers/jobs/)(JR\d+)(/.*)?$", link, re.I)
    if m:
        link = f"https://www.salesforce.com{m.group(1)}{m.group(2).lower()}{m.group(3) or '/'}"
    driver = get_driver(True)
    driver.get(link)
    deadline = time.time() + SELENIUM_DESC_WAIT
    while time.time() < deadline:
        for sel in ("[class*='job-description']", "[class*='jobDescription']", "article", "main"):
            for el in driver.find_elements(By.CSS_SELECTOR, sel):
                text = el.text.strip()
                if len(text) > MIN_DESC_CHARS and "{{" not in text:
                    return text[:5000]
        time.sleep(1)
    return ""


def fetch_job_description(job: dict, config: dict) -> str:
    """
    Fetch the full job description from the job's link.
    Tries static fetch first, then Selenium if needed.
    """
    # Some ATS APIs (Comeet) hand us the description directly — their hosted pages
    # are JS-rendered, so fetching the link would only return an empty template.
    if job.get("description"):
        return job["description"][:5000]
    # ATS with a per-job details endpoint (Eightfold; Workday, recognised by its link)
    ref = job.get("desc_ref") or desc_ref_from_link(job.get("link", ""))
    if ref:
        text = fetch_description(ref)
        if text:
            return text

    link = job.get("link", "")
    if not link or not link.startswith("http"):
        return ""

    try:
        # Try static fetch (fast)
        html = try_static_fetch(link)
        if html:
            ld_text = _jobposting_description(html)
            if ld_text:
                return ld_text
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(html, "html.parser")

            # Remove nav, header, footer, scripts
            for tag in soup.select("nav, header, footer, script, style, noscript"):
                tag.decompose()

            # Try to find the job description container
            desc_selectors = [
                "[class*='job-description']", "[class*='jobDescription']",
                "[class*='job-detail']", "[class*='jobDetail']",
                "[class*='description']", "[class*='posting-']",
                "[class*='content']", "[id*='job-description']",
                "[id*='jobDescription']", "[data-automation*='jobDescription']",
                "article", "main", ".job-post", ".posting-page",
            ]
            for sel in desc_selectors:
                el = soup.select_one(sel)
                if el:
                    text = el.get_text(" ", strip=True)
                    # "{{" = unrendered JS template; short text = nav/header of a JS app
                    if len(text) > MIN_DESC_CHARS and "{{" not in text:
                        return text[:5000]  # Cap at 5000 chars

            # Fallback: get body text
            body = soup.find("body")
            if body:
                text = body.get_text(" ", strip=True)
                if len(text) > MIN_DESC_CHARS and "{{" not in text:
                    return text[:5000]

    except Exception as e:
        logger.debug(f"  Could not fetch job description from {link}: {e}")

    if urlparse(link).netloc in _SELENIUM_DESC_HOSTS:
        try:
            return _selenium_description(link)
        except Exception as e:
            logger.debug(f"  Selenium could not read {link}: {e}")

    return ""


# ---------------------------------------------------------------------------
# Main logic
# ---------------------------------------------------------------------------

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
        u["name"] for u in urls if u["name"] not in _AGGREGATOR_SITE_NAMES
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
            new_entries = _build_discovered_entries(gq["name"], links, known_domains)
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
        is_aggregator = url_entry.get("name") in _AGGREGATOR_SITE_NAMES
        matching = []
        candidates = []
        for job in jobs:
            if is_aggregator and _company_already_covered(job["site"], known_company_names):
                # We already scrape this company's own page directly — the
                # aggregator copy would just be a redundant duplicate.
                aggregator_skipped += 1
                continue
            # Company extraction succeeded (job["site"] isn't the aggregator's own
            # fallback name) and it's not one of our direct sources — worth flagging
            # in the dashboard, purely informational (not auto-added as a site).
            if is_aggregator and job["site"] not in _AGGREGATOR_SITE_NAMES:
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
            elif (job.get("via_api") or _looks_like_job_link(job.get("link", ""))) \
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


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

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