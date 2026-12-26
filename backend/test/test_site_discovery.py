"""
Discovering new sites via Google search: result filtering, discovered entries, company matching.
Run with: python -m pytest backend/test -v
"""

from site_discovery import _is_useful_search_result, build_discovered_entries, _normalize_company_name, company_already_covered


# ===========================================================================
# General Google search: result-link filtering
# ===========================================================================

def test_company_careers_link_is_useful():
    assert _is_useful_search_result("https://careers.example-company.com/jobs/123") is True

def test_linkedin_job_link_is_useful():
    assert _is_useful_search_result("https://www.linkedin.com/jobs/view/1234567") is True

def test_google_search_link_rejected():
    assert _is_useful_search_result("https://www.google.com/search?q=x") is False

def test_google_cache_link_rejected():
    assert _is_useful_search_result("https://webcache.googleusercontent.com/search?q=cache:x") is False

def test_youtube_link_rejected():
    assert _is_useful_search_result("https://www.youtube.com/watch?v=abc") is False

def test_facebook_link_rejected():
    assert _is_useful_search_result("https://www.facebook.com/somepage") is False

def test_empty_link_rejected():
    assert _is_useful_search_result("") is False

def test_non_http_link_rejected():
    assert _is_useful_search_result("/search?q=x") is False


# ===========================================================================
# General Google search: discovered-entry construction
# ===========================================================================

def test_build_discovered_entries_basic():
    entries = build_discovered_entries(
        "Software Student",
        ["https://a.com/jobs", "https://b.com/careers"],
        set(),
    )
    urls = [e["url"] for e in entries]
    assert "https://a.com/jobs" in urls
    assert "https://b.com/careers" in urls
    assert all(e["discovered"] is True for e in entries)
    assert all("Software Student" in e["name"] for e in entries)

def test_build_discovered_entries_dedupes_by_domain():
    entries = build_discovered_entries(
        "Software Student",
        ["https://a.com/jobs", "https://a.com/careers"],
        set(),
    )
    assert len(entries) == 1
    assert entries[0]["url"] == "https://a.com/jobs"

def test_build_discovered_entries_skips_known_domains():
    entries = build_discovered_entries(
        "Software Student",
        ["https://a.com/jobs", "https://b.com/careers"],
        {"a.com"},
    )
    urls = [e["url"] for e in entries]
    assert urls == ["https://b.com/careers"]

def test_build_discovered_entries_empty_links():
    assert build_discovered_entries("Software Student", [], set()) == []


# ===========================================================================
# Company name normalization / already-covered matching
# ===========================================================================

def test_normalize_strips_suffix_and_punctuation():
    assert _normalize_company_name("Check Point Software Technologies") == "check point"
    assert _normalize_company_name("Wiz, Inc.") == "wiz"

def test_company_already_covered_exact_match():
    assert company_already_covered("Radware", {"Radware", "SAP"}) is True

def test_company_already_covered_substring_match():
    assert company_already_covered("Amazon Web Services", {"Amazon"}) is True
    assert company_already_covered("Check Point", {"Check Point Software Technologies"}) is True

def test_company_not_covered_when_unrelated():
    assert company_already_covered("Some Random Startup", {"Radware", "SAP", "Wiz"}) is False

def test_company_short_names_dont_false_match():
    """Guards against a short name trivially substring-matching everything."""
    assert company_already_covered("AU", {"Australian Something Corp"}) is False

def test_company_already_covered_empty_known_set():
    assert company_already_covered("Radware", set()) is False
