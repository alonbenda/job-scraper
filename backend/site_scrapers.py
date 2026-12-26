"""
Per-site scraping strategies (ATS API, static HTML, Selenium, Google Jobs) behind scrape_site().
"""

import logging
import time
from urllib.parse import urlparse

from api_fetchers import fetch_via_api
from browser import wait_for_content, get_driver
from html_extraction import AGGREGATOR_SITE_NAMES, extract_jobs_from_html, try_static_fetch

logger = logging.getLogger(__name__)


def scrape_with_selenium(url: str, site_name: str, headless: bool = True, timeout: int = 15, is_aggregator: bool = False) -> list[dict]:
    """Use Selenium for JS-rendered pages."""
    from selenium.webdriver.common.by import By

    driver = None
    jobs = []

    try:
        driver = get_driver(headless)
        driver.get(url)
        wait_for_content(driver, timeout, "a", 5)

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
        wait_for_content(driver, timeout,
                          "li.iFjolb, [data-ved] .BjJfJf, .gws-plugins-horizon-jobs__li-ed", 1)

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


def scrape_site(url_entry: dict, config: dict) -> list[dict]:
    """Scrape a single site using the best available method."""
    url = url_entry["url"]
    site_name = url_entry.get("name", urlparse(url).netloc)
    headless = config.get("headless", True)
    timeout = config.get("page_load_timeout", 15)
    is_aggregator = site_name in AGGREGATOR_SITE_NAMES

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
