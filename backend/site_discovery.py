"""
Finding new career sites via Google search, and matching discovered companies against known ones.
"""

import logging
import re
from urllib.parse import urlparse

from browser import wait_for_content, get_driver

logger = logging.getLogger(__name__)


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


def build_discovered_entries(query_name: str, links: list[str], known_domains: set) -> list[dict]:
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
        wait_for_content(driver, timeout, "h3", 1)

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


def company_already_covered(company: str, known_company_names: set) -> bool:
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
