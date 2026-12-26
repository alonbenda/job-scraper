"""
Deciding whether a scraped job is relevant: keywords, location, job-link sanity and cross-source dedupe.
"""

import re

from job_ids import _norm_text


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


def looks_like_job_link(link: str) -> bool:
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
