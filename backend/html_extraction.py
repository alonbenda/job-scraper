"""
Static page fetching and extracting job entries from page HTML.
"""

import re
from urllib.parse import urlparse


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


# Multi-employer listing sites — a job's real "company" is the employer that
# posted it, not the aggregator's own name. See extract_jobs_from_html's
# is_aggregator param / _find_company_near.
AGGREGATOR_SITE_NAMES = {
    "LinkedIn", "LinkedIn (Company)", "Indeed", "GlassDoor", "gotfriend", "Secret Hunter",
}
