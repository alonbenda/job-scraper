"""
Fetching a job's description text (ATS API, static page, JSON-LD, Selenium fallback).
"""

import json
import logging
import re
import time
from urllib.parse import urlparse

from api_fetchers import desc_ref_from_link, fetch_description
from browser import get_driver
from html_extraction import try_static_fetch
from settings import MIN_DESC_CHARS

logger = logging.getLogger(__name__)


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
