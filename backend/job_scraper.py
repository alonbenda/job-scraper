"""
Job Scraper v2 - Monitors 90+ career pages for jobs matching your keywords.
Sends email notifications when new matching jobs are found.

Usage:
    python job_scraper.py              # Run a scan
    python job_scraper.py --setup      # Interactive setup wizard
    python job_scraper.py --test-email # Send a test email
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
import smtplib
import hashlib
import re
import random
import threading
import atexit
import db
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from datetime import datetime
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as FuturesTimeout
from urllib.parse import urlparse, parse_qsl, urlencode

from api_fetchers import fetch_via_api, fetch_description, desc_ref_from_link
from job_store import get_store

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

SCRIPT_DIR = Path(__file__).parent
CONFIG_FILE = SCRIPT_DIR / "config.json"
SEEN_JOBS_FILE = SCRIPT_DIR / "seen_jobs.json"
CV_FILE = SCRIPT_DIR / "cv_skills.json"  # Cached parsed CV skills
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
    Overlay the dashboard-managed filter keywords (Supabase `keywords` table)
    onto config. config.json's lists are only the fallback: used when Supabase
    isn't configured, the table is unreachable, or it hasn't been seeded yet
    (completely empty). Once the table has rows, it is authoritative for every
    kind — including a kind the user deliberately emptied.
    """
    if not db.is_configured():
        return config
    kws = db.get_keywords()
    if kws is None:
        logger.warning("Could not read keywords from Supabase — using config.json's lists.")
        return config
    if not any(kws.values()):
        logger.info("Supabase keywords table is empty — using config.json's lists.")
        return config
    for kind, key in _KEYWORD_CONFIG_KEYS.items():
        config[key] = kws[kind]
    logger.info("Using filter keywords from Supabase.")
    return config


def save_config(config: dict):
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=2, ensure_ascii=False)
    logger.info(f"Config saved to {CONFIG_FILE}")


def send_email(config: dict, subject: str, body_html: str):
    """
    Send an email via SMTP. Credentials come only from environment variables
    (SENDER_EMAIL, SENDER_PASSWORD, RECIPIENT_EMAIL) — never from config.json —
    so nothing secret ever gets written to disk or committed. config.json only
    supplies the non-secret bits (enabled, smtp_server, smtp_port).
    """
    email_cfg = config["email"]
    if not email_cfg.get("enabled"):
        logger.info("Email disabled – skipping.")
        return

    sender_email = os.environ.get("SENDER_EMAIL", "")
    sender_password = os.environ.get("SENDER_PASSWORD", "")
    recipient_email = os.environ.get("RECIPIENT_EMAIL", "")
    if not (sender_email and sender_password and recipient_email):
        logger.warning("Email enabled but SENDER_EMAIL/SENDER_PASSWORD/RECIPIENT_EMAIL "
                        "are not all set as environment variables – skipping.")
        return

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = sender_email
    msg["To"] = recipient_email
    msg.attach(MIMEText(body_html, "html"))

    try:
        with smtplib.SMTP(email_cfg["smtp_server"], email_cfg["smtp_port"]) as server:
            server.ehlo()
            server.starttls()
            server.ehlo()
            server.login(sender_email, sender_password)
            server.sendmail(sender_email, recipient_email, msg.as_string())
        logger.info(f"Email sent to {recipient_email}")
    except Exception as e:
        logger.error(f"Failed to send email: {e}")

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


# --- Description-based seniority classification (ordered rules) -------------

# "3+ years", "0-2 years", "1 to 3 yrs" ...
_YEARS_EN_RE = re.compile(
    r'(\d{1,2})\s*(?:\+|plus)?\s*(?:(?:-|–|to)\s*(\d{1,2})\s*\+?\s*)?(?:years?|yrs?)\b', re.I)
# "5 שנות ניסיון", "3-5 שנים"
_YEARS_HE_RE = re.compile(
    r'(\d{1,2})\s*\+?\s*(?:(?:-|–)\s*(\d{1,2})\s*)?(?:שנות|שנים|שנה)')
_SENIOR_RE = re.compile(
    r'\b(?:team\s+lead|tech(?:nical)?\s+lead|principal\s+(?:software\s+)?(?:engineer|developer)|'
    r'staff\s+(?:software\s+)?(?:engineer|developer)|(?:engineer|developer)\s+(?:iii|iv))\b', re.I)
_JUNIOR_RE = re.compile(
    r'\b(?:entry[- ]level|new\s+grads?|recent\s+graduates?|fresh\s+graduates?|'
    r'graduate\s+(?:program|role|position|engineer|developer)|early[- ]career|trainee|'
    r'no\s+(?:prior\s+|previous\s+)?experience\s+(?:is\s+)?(?:required|needed|necessary))\b'
    # NOT a bare "בוגר": "בוגר.ת תואר ראשון" is an ordinary degree requirement, not entry level
    r'|ללא\s+ניסיון|ללא\s+צורך\s+בניסיון|בוגר(?:ים|ות|י)?[.\s/]*(?:ות\s+)?טרי(?:ים|ות)?|בתחילת\s+דרכ'
    r'|\b(?-i:(?:Engineer|Developer)\s+I(?![A-Za-z]))',  # case-sensitive on purpose: "Engineer I", not "engineer i will"
    re.I)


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


def classify_by_description(text: str, title: str = "") -> str:
    """
    Ordered rules for a job whose title has no role keyword:
      1. 'reject' — requires 2+ years, or lead/principal/staff/Engineer III+
      2. 'junior' — up to 1 year minimum, entry level, graduate, new grad, ...
      3. 'maybe'  — can't tell (shown separately in the dashboard)
    """
    full = f"{title}\n{text or ''}"
    years = _extract_experience_years(full)
    if any(low >= 2 for low, _ in years) or _SENIOR_RE.search(full):
        return "reject"
    # Minimum must be at most 1 year ("1+", "0-2", "1-3" yes — "2+", "2-4" are rejected above).
    if any(low <= 1 and (high is None or high <= 3) for low, high in years) \
            or _JUNIOR_RE.search(full):
        return "junior"
    return "maybe"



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

# ---------------------------------------------------------------------------
# CV Parsing & Job Fit Scoring
# ---------------------------------------------------------------------------

# Common tech skills and keywords to look for in CVs and job descriptions
_TECH_SKILLS = {
    # Programming languages
    "python", "java", "javascript", "typescript", "c++", "c#", "go", "golang",
    "rust", "ruby", "php", "swift", "kotlin", "scala", "r", "matlab", "perl",
    "bash", "shell", "powershell", "sql", "html", "css", "assembly",
    # Frameworks & libraries
    "react", "angular", "vue", "node.js", "nodejs", "express", "django", "flask",
    "fastapi", "spring", "spring boot", ".net", "asp.net", "rails", "laravel",
    "next.js", "nextjs", "nuxt", "svelte", "tailwind", "bootstrap",
    "tensorflow", "pytorch", "keras", "scikit-learn", "pandas", "numpy",
    "matplotlib", "opencv", "selenium",
    # Databases
    "mysql", "postgresql", "postgres", "mongodb", "redis", "elasticsearch",
    "dynamodb", "cassandra", "sqlite", "oracle", "sql server", "neo4j",
    "firebase", "supabase",
    # Cloud & DevOps
    "aws", "azure", "gcp", "google cloud", "docker", "kubernetes", "k8s",
    "terraform", "ansible", "jenkins", "ci/cd", "cicd", "github actions",
    "gitlab", "circleci", "helm", "prometheus", "grafana", "datadog",
    "cloudformation", "serverless", "lambda", "ec2", "s3",
    # Tools & concepts
    "git", "linux", "unix", "rest", "restful", "graphql", "grpc",
    "microservices", "api", "apis", "agile", "scrum", "jira", "confluence",
    "kafka", "rabbitmq", "celery", "nginx", "apache",
    # Data & ML
    "machine learning", "deep learning", "nlp", "natural language processing",
    "computer vision", "data science", "data engineering", "data analysis",
    "big data", "spark", "hadoop", "airflow", "etl", "data pipeline",
    "statistics", "a/b testing", "ab testing",
    # Security
    "cybersecurity", "penetration testing", "siem", "soc", "firewall",
    "encryption", "oauth", "jwt", "ssl", "tls",
    # Soft skills & concepts
    "algorithms", "data structures", "oop", "object oriented",
    "design patterns", "system design", "distributed systems",
    "multithreading", "concurrency", "networking", "tcp/ip",
    "operating systems", "embedded", "firmware", "rtos",
    "qa", "testing", "unit testing", "integration testing", "automation",
    # Degrees & fields
    "computer science", "software engineering", "electrical engineering",
    "information systems", "mathematics", "physics", "data science",
    "bsc", "b.sc", "msc", "m.sc", "phd", "bachelor", "master",
}


def parse_cv(cv_path: str) -> dict:
    """
    Parse a CV file (PDF, DOCX, or TXT) and extract skills and keywords.
    Returns a dict with 'skills' (set), 'raw_text' (str), and 'file' (str).
    """
    cv_path = Path(cv_path)
    if not cv_path.exists():
        logger.warning(f"CV file not found: {cv_path}")
        return {"skills": set(), "raw_text": "", "file": str(cv_path)}

    raw_text = ""
    ext = cv_path.suffix.lower()

    try:
        if ext == ".pdf":
            raw_text = _read_pdf(cv_path)
        elif ext in (".docx", ".doc"):
            raw_text = _read_docx(cv_path)
        elif ext == ".txt":
            raw_text = cv_path.read_text(encoding="utf-8", errors="replace")
        else:
            logger.warning(f"Unsupported CV format: {ext}. Use PDF, DOCX, or TXT.")
            return {"skills": set(), "raw_text": "", "file": str(cv_path)}
    except Exception as e:
        logger.error(f"Error reading CV: {e}")
        return {"skills": set(), "raw_text": "", "file": str(cv_path)}

    # Extract skills from CV text
    skills = _extract_skills(raw_text)
    logger.info(f"📄 CV parsed: {len(skills)} skills found from {cv_path.name}")
    logger.info(f"   Skills: {', '.join(sorted(skills)[:20])}{'...' if len(skills) > 20 else ''}")

    return {"skills": skills, "raw_text": raw_text, "file": str(cv_path)}


def _read_pdf(path: Path) -> str:
    """Extract text from a PDF file."""
    try:
        import fitz  # PyMuPDF
        doc = fitz.open(str(path))
        text = ""
        for page in doc:
            text += page.get_text()
        doc.close()
        return text
    except ImportError:
        pass

    # Fallback: pdfplumber
    try:
        import pdfplumber
        text = ""
        with pdfplumber.open(str(path)) as pdf:
            for page in pdf.pages:
                page_text = page.extract_text()
                if page_text:
                    text += page_text + "\n"
        return text
    except ImportError:
        logger.error("Install PyMuPDF or pdfplumber to parse PDFs: pip install PyMuPDF --break-system-packages")
        return ""


def _read_docx(path: Path) -> str:
    """Extract text from a DOCX file."""
    try:
        from docx import Document
        doc = Document(str(path))
        return "\n".join(p.text for p in doc.paragraphs)
    except ImportError:
        logger.error("Install python-docx to parse DOCX: pip install python-docx --break-system-packages")
        return ""


def _extract_skills(text: str) -> set:
    """Extract recognized skills/technologies from text."""
    text_lower = text.lower()
    found = set()
    for skill in _TECH_SKILLS:
        # Use word boundary matching for short skills to avoid false positives
        if len(skill) <= 2:
            if re.search(r'\b' + re.escape(skill) + r'\b', text_lower):
                found.add(skill)
        else:
            if skill in text_lower:
                found.add(skill)
    return found


def load_cv_skills(config: dict) -> dict | None:
    """
    Load CV skills — from cache if available, otherwise parse the CV.
    Returns None if no CV is configured.
    """
    cv_path = config.get("cv_path", "")
    if not cv_path:
        return None

    cv_full_path = Path(cv_path)
    if not cv_full_path.is_absolute():
        cv_full_path = SCRIPT_DIR.parent / cv_path  # relative to the project root

    if not cv_full_path.exists():
        logger.warning(f"CV file not found: {cv_full_path}")
        return None

    # Check if we have a cached version that's still fresh
    if CV_FILE.exists():
        try:
            with open(CV_FILE, "r", encoding="utf-8") as f:
                cached = json.load(f)
            # Re-parse if CV file changed
            cv_mtime = cv_full_path.stat().st_mtime
            if cached.get("cv_mtime") == cv_mtime:
                cached["skills"] = set(cached["skills"])
                return cached
        except Exception:
            pass

    # Parse CV fresh
    cv_data = parse_cv(cv_full_path)
    if not cv_data["skills"]:
        return cv_data

    # Cache it
    cache = {
        "skills": list(cv_data["skills"]),
        "raw_text": cv_data["raw_text"],
        "file": cv_data["file"],
        "cv_mtime": cv_full_path.stat().st_mtime,
    }
    with open(CV_FILE, "w", encoding="utf-8") as f:
        json.dump(cache, f, indent=2, ensure_ascii=False)

    return cv_data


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


def calculate_fit_score(cv_data: dict, job_description: str, job_title: str) -> dict:
    """
    Calculate how well a CV matches a job description.
    Returns dict with 'score' (0-100), 'matched_skills', 'missing_skills'.
    """
    if not cv_data or not cv_data.get("skills"):
        return {"score": 0, "matched_skills": [], "missing_skills": [], "total_job_skills": 0}

    cv_skills = cv_data["skills"]
    job_text = (job_description + " " + job_title).lower()

    # Extract skills from job description
    job_skills = _extract_skills(job_text)

    if not job_skills:
        return {"score": 0, "matched_skills": [], "missing_skills": [], "total_job_skills": 0}

    # Find overlap
    matched = cv_skills & job_skills
    missing = job_skills - cv_skills

    # Score: percentage of job skills that appear in CV
    score = round((len(matched) / len(job_skills)) * 100)

    return {
        "score": score,
        "matched_skills": sorted(matched),
        "missing_skills": sorted(missing),
        "total_job_skills": len(job_skills),
    }


def score_jobs(jobs: list[dict], cv_data: dict, config: dict) -> list[dict]:
    """
    Fetch job descriptions and calculate fit scores for a list of jobs.
    Adds 'fit_score', 'matched_skills', 'missing_skills' to each job dict.
    """
    if not cv_data or not cv_data.get("skills"):
        logger.info("No CV configured — skipping fit scoring.")
        return jobs

    logger.info(f"📊 Scoring {len(jobs)} job(s) against your CV...")

    for i, job in enumerate(jobs):
        try:
            desc = fetch_job_description(job, config)
            if desc:
                fit = calculate_fit_score(cv_data, desc, job.get("title", ""))
                job["fit_score"] = fit["score"]
                job["matched_skills"] = fit["matched_skills"]
                job["missing_skills"] = fit["missing_skills"]
                job["total_job_skills"] = fit["total_job_skills"]
                logger.info(f"  [{i+1}/{len(jobs)}] {job['title']} @ {job['site']} → {fit['score']}% fit ({len(fit['matched_skills'])}/{fit['total_job_skills']} skills)")
            else:
                job["fit_score"] = -1  # Couldn't fetch description
                job["matched_skills"] = []
                job["missing_skills"] = []
                job["total_job_skills"] = 0
                logger.info(f"  [{i+1}/{len(jobs)}] {job['title']} @ {job['site']} → N/A (couldn't read job page)")

            # Small delay to be polite
            time.sleep(0.5)

        except Exception as e:
            job["fit_score"] = -1
            job["matched_skills"] = []
            job["missing_skills"] = []
            job["total_job_skills"] = 0
            logger.debug(f"  Error scoring {job.get('title', '?')}: {e}")

    # Sort by fit score (highest first), N/A at the end
    jobs.sort(key=lambda j: j.get("fit_score", -1), reverse=True)
    return jobs

def _categorize_job(job: dict) -> str:
    """Categorize a job as 'student', 'junior' or 'maybe' (description was inconclusive)."""
    if job.get("category") == "maybe":
        return "maybe"
    roles = job.get("matched_roles", [])
    for r in roles:
        if r in ("student", "intern", "internship"):
            return "student"
    return "junior"


def build_email_html(new_jobs: list[dict], config: dict,
                     failed_sites: list[str] = None, empty_sites: list[str] = None,
                     dropped_sites: list[dict] = None) -> str:
    role_kws = config.get("role_keywords", [])
    field_kws = config.get("field_keywords", [])
    has_cv = bool(config.get("cv_path"))
    failed_sites = failed_sites or []
    empty_sites = empty_sites or []
    dropped_sites = dropped_sites or []

    def _score_badge(score):
        """Return an HTML badge for the fit score with color coding."""
        if score < 0:
            return '<span style="background:#f3f4f6;padding:2px 8px;border-radius:4px;font-size:11px;color:#6b7280;">N/A</span>'
        if score >= 75:
            color, bg = "#166534", "#dcfce7"  # Green
        elif score >= 50:
            color, bg = "#854d0e", "#fef9c3"  # Yellow
        elif score >= 25:
            color, bg = "#9a3412", "#ffedd5"  # Orange
        else:
            color, bg = "#991b1b", "#fee2e2"  # Red
        return f'<span style="background:{bg};padding:2px 8px;border-radius:4px;font-size:12px;font-weight:bold;color:{color};">{score}%</span>'

    def _build_jobs_table(jobs_list, has_cv):
        """Build an HTML table for a list of jobs."""
        if not jobs_list:
            return ""

        # Sort by fit score if CV configured
        if has_cv:
            jobs_list = sorted(jobs_list, key=lambda j: j.get("fit_score", -1), reverse=True)

        fit_header = ""
        if has_cv:
            fit_header = '<th style="padding:10px 12px;text-align:center;border-bottom:2px solid #e2e8f0;">CV Fit</th>'

        rows = ""
        for job in jobs_list:
            link_html = f'<a href="{job["link"]}" style="color:#2563eb;">Apply →</a>' if job.get("link") else "N/A"
            roles = ", ".join(job.get("matched_roles", []))
            fields = ", ".join(job.get("matched_fields", []))
            posted = job.get("posted_date", "") or "—"
            # Shown under the company: two openings can now share a title at the
            # same company, and location is often the only visible difference
            location = job.get("location", "")
            location_html = (
                f'<div style="font-size:11px;color:#6b7280;margin-top:2px;">📍 {location}</div>'
                if location else ""
            )

            fit_html = ""
            if has_cv:
                score = job.get("fit_score", -1)
                matched_s = job.get("matched_skills", [])
                missing_s = job.get("missing_skills", [])
                tooltip = ""
                if matched_s or missing_s:
                    tooltip = f"✅ You have: {', '.join(matched_s[:10])}"
                    if missing_s:
                        tooltip += f"\\n❌ Missing: {', '.join(missing_s[:10])}"
                fit_html = f"""
                    <td style="padding:8px 12px;border-bottom:1px solid #eee;text-align:center;" title="{tooltip}">
                        {_score_badge(score)}
                    </td>"""

            rows += f"""
                <tr>
                    <td style="padding:8px 12px;border-bottom:1px solid #eee;">{job['title']}</td>
                    <td style="padding:8px 12px;border-bottom:1px solid #eee;">{job['site']}{location_html}</td>
                    {fit_html}
                    <td style="padding:8px 12px;border-bottom:1px solid #eee;white-space:nowrap;">
                        <span style="background:#fef3c7;padding:2px 6px;border-radius:4px;font-size:11px;color:#92400e;">{posted}</span>
                    </td>
                    <td style="padding:8px 12px;border-bottom:1px solid #eee;">
                        <span style="background:#dcfce7;padding:2px 6px;border-radius:4px;font-size:11px;color:#166534;">{roles}</span>
                        <span style="background:#e0f2fe;padding:2px 6px;border-radius:4px;font-size:11px;color:#1e40af;">{fields}</span>
                    </td>
                    <td style="padding:8px 12px;border-bottom:1px solid #eee;">{link_html}</td>
                </tr>"""

        return f"""
        <table style="border-collapse:collapse;width:100%;font-size:14px;">
            <thead>
                <tr style="background:#f8fafc;">
                    <th style="padding:10px 12px;text-align:left;border-bottom:2px solid #e2e8f0;">Job Title</th>
                    <th style="padding:10px 12px;text-align:left;border-bottom:2px solid #e2e8f0;">Company</th>
                    {fit_header}
                    <th style="padding:10px 12px;text-align:left;border-bottom:2px solid #e2e8f0;">Posted</th>
                    <th style="padding:10px 12px;text-align:left;border-bottom:2px solid #e2e8f0;">Keywords</th>
                    <th style="padding:10px 12px;text-align:left;border-bottom:2px solid #e2e8f0;">Link</th>
                </tr>
            </thead>
            <tbody>{rows}</tbody>
        </table>"""

    # Split jobs into categories
    student_jobs = [j for j in new_jobs if _categorize_job(j) == "student"]
    junior_jobs = [j for j in new_jobs if _categorize_job(j) == "junior"]
    maybe_jobs = [j for j in new_jobs if _categorize_job(j) == "maybe"]

    # Build sections
    jobs_section = ""

    if student_jobs:
        jobs_section += f"""
        <div style="background:#f0fdf4;border:1px solid #bbf7d0;border-radius:8px;padding:16px;margin-bottom:20px;">
            <h2 style="margin:0 0 12px;font-size:18px;color:#166534;">🎓 Student / Intern Positions ({len(student_jobs)})</h2>
            {_build_jobs_table(student_jobs, has_cv)}
        </div>"""

    if junior_jobs:
        jobs_section += f"""
        <div style="background:#eff6ff;border:1px solid #bfdbfe;border-radius:8px;padding:16px;margin-bottom:20px;">
            <h2 style="margin:0 0 12px;font-size:18px;color:#1e40af;">🚀 Junior / Entry-Level Positions ({len(junior_jobs)})</h2>
            {_build_jobs_table(junior_jobs, has_cv)}
        </div>"""

    if maybe_jobs:
        jobs_section += f"""
        <div style="background:#fffbeb;border:1px solid #fde68a;border-radius:8px;padding:16px;margin-bottom:20px;">
            <h2 style="margin:0 0 12px;font-size:18px;color:#92400e;">❓ Not Sure — Check Manually ({len(maybe_jobs)})</h2>
            <p style="margin:0 0 12px;font-size:12px;color:#78350f;">No "junior" in the title and the description didn't settle it. You can remove irrelevant ones from the dashboard.</p>
            {_build_jobs_table(maybe_jobs, has_cv)}
        </div>"""

    # Skills breakdown for all jobs with CV
    skills_detail = ""
    if has_cv and new_jobs:
        all_sorted = sorted(new_jobs, key=lambda j: j.get("fit_score", -1), reverse=True)
        detail_rows = ""
        for job in all_sorted:
            score = job.get("fit_score", -1)
            if score < 0:
                continue
            matched_s = job.get("matched_skills", [])
            missing_s = job.get("missing_skills", [])
            matched_html = ", ".join(f'<span style="background:#dcfce7;padding:1px 4px;border-radius:3px;font-size:10px;color:#166534;">{s}</span>' for s in matched_s[:8])
            missing_html = ", ".join(f'<span style="background:#fee2e2;padding:1px 4px;border-radius:3px;font-size:10px;color:#991b1b;">{s}</span>' for s in missing_s[:8])
            if not matched_html and not missing_html:
                continue
            category_icon = {"student": "🎓", "maybe": "❓"}.get(_categorize_job(job), "🚀")
            detail_rows += f"""
            <tr>
                <td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;font-size:12px;">{category_icon} {job['title'][:40]}</td>
                <td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;font-size:12px;">{_score_badge(score)}</td>
                <td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;font-size:11px;">{matched_html or "—"}</td>
                <td style="padding:4px 8px;border-bottom:1px solid #f3f4f6;font-size:11px;">{missing_html or "—"}</td>
            </tr>"""

        if detail_rows:
            skills_detail = f"""
            <div style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;padding:16px;margin-top:16px;">
                <h3 style="margin:0 0 12px;font-size:15px;color:#334155;">📊 Skills Breakdown</h3>
                <table style="border-collapse:collapse;width:100%;font-size:12px;">
                    <thead>
                        <tr>
                            <th style="padding:6px 8px;text-align:left;border-bottom:1px solid #cbd5e1;">Job</th>
                            <th style="padding:6px 8px;text-align:center;border-bottom:1px solid #cbd5e1;">Score</th>
                            <th style="padding:6px 8px;text-align:left;border-bottom:1px solid #cbd5e1;">✅ Your Skills</th>
                            <th style="padding:6px 8px;text-align:left;border-bottom:1px solid #cbd5e1;">❌ Missing</th>
                        </tr>
                    </thead>
                    <tbody>{detail_rows}</tbody>
                </table>
            </div>"""

    if jobs_section:
        jobs_section += skills_detail
        jobs_section += f"""
        <p style="margin-top:12px;color:#999;font-size:11px;">
            ℹ️ Posted date shown when available. "—" means the site doesn't display a date.
            {' CV Fit shows % of job skills matching your CV.' if has_cv else ''}
        </p>"""

    # Build problem sites section
    problem_section = ""
    if failed_sites or empty_sites:
        problem_rows = ""
        for name in failed_sites:
            problem_rows += f"""
            <tr>
                <td style="padding:6px 12px;border-bottom:1px solid #fee2e2;">{name}</td>
                <td style="padding:6px 12px;border-bottom:1px solid #fee2e2;">
                    <span style="background:#fee2e2;padding:2px 8px;border-radius:4px;font-size:11px;color:#991b1b;">❌ Crashed / Error</span>
                </td>
            </tr>"""
        for name in empty_sites:
            problem_rows += f"""
            <tr>
                <td style="padding:6px 12px;border-bottom:1px solid #fef3c7;">{name}</td>
                <td style="padding:6px 12px;border-bottom:1px solid #fef3c7;">
                    <span style="background:#fef3c7;padding:2px 8px;border-radius:4px;font-size:11px;color:#92400e;">⚠️ 0 jobs found</span>
                </td>
            </tr>"""

        total_problems = len(failed_sites) + len(empty_sites)
        problem_section = f"""
        <div style="background:#fef2f2;border:1px solid #fecaca;border-radius:8px;padding:16px;margin-top:24px;">
            <h3 style="margin:0 0 12px;font-size:16px;color:#991b1b;">⚠️ {total_problems} Site(s) Could Not Be Accessed</h3>
            <p style="margin:0 0 12px;font-size:13px;color:#7f1d1d;">These companies' career pages were unreachable or returned no jobs. You may want to check them manually.</p>
            <table style="border-collapse:collapse;width:100%;font-size:13px;">
                <thead>
                    <tr>
                        <th style="padding:8px 12px;text-align:left;border-bottom:2px solid #fca5a5;">Company</th>
                        <th style="padding:8px 12px;text-align:left;border-bottom:2px solid #fca5a5;">Issue</th>
                    </tr>
                </thead>
                <tbody>{problem_rows}</tbody>
            </table>
        </div>"""

    # Sites whose job count dropped sharply (likely changed HTML, scraper now grabbing junk)
    drop_section = ""
    if dropped_sites:
        drop_rows = "".join(f"""
            <tr>
                <td style="padding:6px 12px;border-bottom:1px solid #fde68a;">{d['name']}</td>
                <td style="padding:6px 12px;border-bottom:1px solid #fde68a;">
                    <span style="background:#fef3c7;padding:2px 8px;border-radius:4px;font-size:11px;color:#92400e;">📉 {d['count']} jobs (typically ~{d['baseline']})</span>
                </td>
            </tr>""" for d in dropped_sites)
        drop_section = f"""
        <div style="background:#fffbeb;border:1px solid #fde68a;border-radius:8px;padding:16px;margin-top:24px;">
            <h3 style="margin:0 0 12px;font-size:16px;color:#92400e;">📉 {len(dropped_sites)} Site(s) With a Sharp Drop in Jobs</h3>
            <p style="margin:0 0 12px;font-size:13px;color:#78350f;">These sites returned far fewer jobs than usual — their page structure may have changed. Worth checking manually.</p>
            <table style="border-collapse:collapse;width:100%;font-size:13px;">
                <thead>
                    <tr>
                        <th style="padding:8px 12px;text-align:left;border-bottom:2px solid #fcd34d;">Company</th>
                        <th style="padding:8px 12px;text-align:left;border-bottom:2px solid #fcd34d;">Jobs found</th>
                    </tr>
                </thead>
                <tbody>{drop_rows}</tbody>
            </table>
        </div>"""

    # Count by category for the header
    student_count =len([j for j in new_jobs if _categorize_job(j) == "student"])
    junior_count = len([j for j in new_jobs if _categorize_job(j) == "junior"])
    category_summary = []
    if student_count:
        category_summary.append(f"🎓 {student_count} Student/Intern")
    if junior_count:
        category_summary.append(f"🚀 {junior_count} Junior/Entry-Level")
    if len(maybe_jobs):
        category_summary.append(f"❓ {len(maybe_jobs)} Not Sure")
    category_text = " | ".join(category_summary) if category_summary else ""

    return f"""
    <html>
    <body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;color:#1a1a1a;max-width:950px;margin:0 auto;padding:20px;">
        <div style="background:linear-gradient(135deg,#2563eb,#7c3aed);color:white;padding:24px;border-radius:12px;margin-bottom:20px;">
            <h1 style="margin:0;font-size:24px;">🔔 {len(new_jobs)} New Engineering Job(s) in Israel!</h1>
            <p style="margin:8px 0 0;opacity:0.9;">{category_text}</p>
            <p style="margin:4px 0 0;opacity:0.7;font-size:13px;">{datetime.now().strftime('%B %d, %Y %H:%M')}</p>
        </div>
        {jobs_section}
        {problem_section}
        {drop_section}
        <p style="margin-top:16px;color:#999;font-size:11px;">
            Sent by Job Scraper v2 • {datetime.now().strftime('%Y-%m-%d %H:%M')}
        </p>
    </body>
    </html>
    """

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
    rejected_jobs = []      # Jobs rejected by description — stored hidden so they aren't re-fetched
    desc_fetches = 0       # Description fetches used so far this run

    # --- Parallel scraping with ThreadPoolExecutor ---
    max_workers = config.get("max_workers", 5)
    logger.info(f"🚀 Scraping {len(urls)} sites with {max_workers} parallel workers...")

    def _scrape_one(url_entry):
        """Scrape a single site — runs in a thread."""
        try:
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

        # Jobs with no role keyword in the title: decide by description (ordered rules)
        if candidates:
            assign_job_ids(candidates, context_jobs=jobs)
            for job in candidates:
                jid, legacy = job["id"], job.get("legacy_id")
                if jid in seen_job_ids or legacy in seen_job_ids:
                    # Already stored earlier (kept, "maybe", or rejected-by-description):
                    # keep it live so last_seen is bumped, and don't re-fetch.
                    matching.append(job)
                    continue
                if desc_fetches >= MAX_DESC_FETCHES_PER_RUN:
                    continue  # budget spent — picked up on a later run
                desc_fetches += 1
                desc = fetch_job_description(job, config)
                time.sleep(random.uniform(*DESC_FETCH_DELAY))
                if not desc.strip():
                    # Can't judge a job we can't read (JS-only page, blocked, rate-limited):
                    # filing it as 'maybe' let 4-5 year jobs through. Not stored, so it's
                    # retried on the next run.
                    logger.info(f"  [{url_entry.get('name')}] no readable description, skipping for now: {job['title'][:80]}")
                    seen_job_ids.discard(jid)
                    continue
                verdict = classify_by_description(desc, job["title"])
                if verdict == "reject":
                    # Remembered as a hidden row so the next run doesn't fetch it again
                    job["category"] = "rejected"
                    rejected_jobs.append(job)
                    seen_job_ids.add(jid)
                    continue
                job["category"] = verdict  # 'junior' or 'maybe'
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

        if new_jobs:
            logger.info(f"  ✅ [{url_entry.get('name')}] {len(new_jobs)} NEW matching job(s)")
            all_new_jobs.extend(new_jobs)
        else:
            logger.info(f"  [{url_entry.get('name')}] {len(matching)} matching, 0 new")

    # Save data
    store.save_new_jobs(all_new_jobs + rejected_jobs)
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

    # --- CV Fit Scoring ---
    cv_data = load_cv_skills(config)
    if all_new_jobs and cv_data and cv_data.get("skills"):
        all_new_jobs = score_jobs(all_new_jobs, cv_data, config)

    # Send notification
    problem_sites = failed_sites + empty_sites
    if all_new_jobs or problem_sites or dropped_sites:
        logger.info(f"🎉 Sending email with {len(all_new_jobs)} new job(s), {len(problem_sites)} problem site(s), {len(dropped_sites)} dropped site(s)...")
        email_html = build_email_html(all_new_jobs, config, failed_sites, empty_sites, dropped_sites)
        subject_parts = []
        if all_new_jobs:
            subject_parts.append(f"🔔 {len(all_new_jobs)} New Job(s)")
        if problem_sites:
            subject_parts.append(f"⚠️ {len(problem_sites)} Site(s) Failed")
        if dropped_sites:
            subject_parts.append(f"📉 {len(dropped_sites)} Site(s) Dropped")
        send_email(config, " | ".join(subject_parts) + " – Job Scraper", email_html)
        for job in all_new_jobs:
            logger.info(f"  NEW: {job['title']} @ {job['site']}")
    else:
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

    # Email
    print("\n--- Email Setup ---")
    print("Email credentials are never stored in config.json — set them as environment")
    print("variables instead, then flip \"email.enabled\" to true in config.json:")
    print("  SENDER_EMAIL, SENDER_PASSWORD (Gmail App Password: https://myaccount.google.com/apppasswords), RECIPIENT_EMAIL")
    enable_input = input(f"Enable email now? [{'y' if config['email'].get('enabled') else 'n'}]: ").strip().lower()
    if enable_input:
        config["email"]["enabled"] = enable_input in ("y", "yes")

    save_config(config)
    print(f"\n✅ Configuration saved! {len(config['urls'])} sites configured.")
    print("   Run: python job_scraper.py --test-email")


def test_email():
    config = load_config()
    test_jobs = [{
        "title": "Software Engineer Intern (Test)",
        "site": "Test Company",
        "link": "https://example.com/job/123",
        "matched_keywords": ["intern", "software", "engineer"],
        "matched_roles": ["intern"],
        "matched_fields": ["software", "engineer"],
        "posted_date": "Feb 10, 2026",
    }]
    html = build_email_html(test_jobs, config)
    send_email(config, "🧪 Test Email – Job Scraper v2", html)
    print("Test email sent! Check your inbox.")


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
    parser.add_argument("--test-email", action="store_true", help="Send test email")
    parser.add_argument("--reset", action="store_true", help="Clear seen jobs")
    parser.add_argument("--list", action="store_true", help="List all configured sites")
    parser.add_argument("--status", action="store_true", help="Show failed/empty sites from last run")
    args = parser.parse_args()

    if args.setup:
        setup_wizard()
    elif args.test_email:
        test_email()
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