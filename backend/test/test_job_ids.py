"""
Job identity: job IDs, link canonicalization, batch ID assignment, external (ATS) IDs.
Run with: python -m pytest backend/test -v
"""

import job_store
from job_store import LocalFileJobStore
from job_ids import job_id, canonical_link, assign_job_ids


# ===========================================================================
# Job ID generation
# ===========================================================================

def test_same_job_same_id():
    job1 = {"site": "Google", "title": "Software Intern"}
    job2 = {"site": "Google", "title": "Software Intern"}
    assert job_id(job1) == job_id(job2)

def test_different_title_different_id():
    job1 = {"site": "Google", "title": "Software Intern"}
    job2 = {"site": "Google", "title": "Data Science Intern"}
    assert job_id(job1) != job_id(job2)

def test_different_site_different_id():
    job1 = {"site": "Google", "title": "Software Intern"}
    job2 = {"site": "Meta", "title": "Software Intern"}
    assert job_id(job1) != job_id(job2)

def test_same_title_same_company_different_link_different_id():
    """Two distinct reqs with an identical title must not collide."""
    job1 = {"site": "Intel", "title": "Student Software Engineer",
            "link": "https://intel.wd1.myworkdayjobs.com/jobs/_R00123"}
    job2 = {"site": "Intel", "title": "Student Software Engineer",
            "link": "https://intel.wd1.myworkdayjobs.com/jobs/_R00456"}
    assert job_id(job1) != job_id(job2)

def test_whitespace_variation_same_id():
    job1 = {"site": "Google", "title": "Software  Intern "}
    job2 = {"site": "Google", "title": "Software Intern"}
    assert job_id(job1) == job_id(job2)


# ===========================================================================
# Link canonicalization
# ===========================================================================

def test_tracking_params_stripped():
    a = canonical_link("https://boards.greenhouse.io/acme/jobs/456?utm_source=email&gh_src=x")
    b = canonical_link("https://boards.greenhouse.io/acme/jobs/456")
    assert a == b

def test_job_id_params_preserved():
    a = canonical_link("https://il.indeed.com/viewjob?vjk=abc123")
    b = canonical_link("https://il.indeed.com/viewjob?vjk=def456")
    assert a != b

def test_www_and_trailing_slash_normalized():
    a = canonical_link("https://www.Example.com/jobs/12/")
    b = canonical_link("https://example.com/jobs/12")
    assert a == b

def test_param_order_irrelevant():
    a = canonical_link("https://example.com/j?b=2&a=1")
    b = canonical_link("https://example.com/j?a=1&b=2")
    assert a == b

def test_fragment_kept_for_hash_routing():
    a = canonical_link("https://example.com/careers#/job/123")
    b = canonical_link("https://example.com/careers#/job/456")
    assert a != b

def test_link_equal_to_source_url_is_not_identifying():
    url = "https://example.com/careers"
    assert canonical_link(url, url) == ""

def test_empty_and_non_http_links_rejected():
    assert canonical_link("") == ""
    assert canonical_link("javascript:void(0)") == ""
    assert canonical_link("mailto:jobs@example.com") == ""


# ===========================================================================
# Tracking-param extension: ephemeral LinkedIn/Indeed params
# ===========================================================================

def test_linkedin_position_and_pagenum_stripped():
    a = canonical_link("https://il.linkedin.com/jobs/view/automation-student-at-radware-4452294600?position=60&pageNum=0&refId=x&trackingId=y")
    b = canonical_link("https://il.linkedin.com/jobs/view/automation-student-at-radware-4452294600?position=57&pageNum=0&refId=z&trackingId=w")
    assert a == b

def test_indeed_bb_and_xkcb_stripped():
    a = canonical_link("https://il.indeed.com/rc/clk?jk=8ceedeece4e45355&bb=aaa&xkcb=bbb&fccid=be72bcf1")
    b = canonical_link("https://il.indeed.com/rc/clk?jk=8ceedeece4e45355&bb=ccc&xkcb=ddd&fccid=be72bcf1")
    assert a == b

def test_indeed_different_jk_still_differs():
    a = canonical_link("https://il.indeed.com/rc/clk?jk=aaaaaaaaaaaaaaaa&bb=x&xkcb=y")
    b = canonical_link("https://il.indeed.com/rc/clk?jk=bbbbbbbbbbbbbbbb&bb=x&xkcb=y")
    assert a != b


# ===========================================================================
# Batch ID assignment
# ===========================================================================

def test_batch_same_link_different_titles_falls_back_to_metadata():
    """Google Jobs style: every card shares the search URL."""
    search = "https://www.google.com/search?q=jobs&udm=8"
    jobs = [
        {"site": "Wiz", "title": "Backend Engineer", "link": search, "location": "Tel Aviv"},
        {"site": "Wiz", "title": "Frontend Engineer", "link": search, "location": "Tel Aviv"},
    ]
    assign_job_ids(jobs)
    assert jobs[0]["id"] != jobs[1]["id"]

def test_batch_useless_links_still_separate_by_location():
    search = "https://www.google.com/search?q=jobs&udm=8"
    jobs = [
        {"site": "Wiz", "title": "Backend Engineer", "link": search, "location": "Tel Aviv"},
        {"site": "Wiz", "title": "Backend Engineer", "link": search, "location": "Haifa"},
        {"site": "Wiz", "title": "Data Engineer", "link": search, "location": "Haifa"},
    ]
    assign_job_ids(jobs)
    assert len({j["id"] for j in jobs}) == 3

def test_batch_same_title_same_link_collapses():
    """One anchor matched by several selectors is a real duplicate."""
    jobs = [
        {"site": "Acme", "title": "SW Intern", "link": "https://acme.com/jobs/1"},
        {"site": "Acme", "title": "SW Intern", "link": "https://acme.com/jobs/1?utm_source=x"},
    ]
    assign_job_ids(jobs)
    assert jobs[0]["id"] == jobs[1]["id"]

def test_batch_distinct_links_stay_distinct():
    jobs = [
        {"site": "Acme", "title": "SW Intern", "link": "https://acme.com/jobs/1"},
        {"site": "Acme", "title": "SW Intern", "link": "https://acme.com/jobs/2"},
    ]
    assign_job_ids(jobs)
    assert jobs[0]["id"] != jobs[1]["id"]

def test_context_jobs_expose_useless_link_when_one_job_matches():
    """A useless link must not look unique just because the filter kept one job."""
    listing = "https://acme.com/all-jobs"
    raw = [
        {"site": "Acme", "title": "SW Intern", "link": listing, "location": "Tel Aviv"},
        {"site": "Acme", "title": "VP Sales", "link": listing, "location": "Tel Aviv"},
    ]
    matching = [raw[0]]
    assign_job_ids(matching, context_jobs=raw)
    # Fell back to metadata rather than hashing the shared listing URL
    assert matching[0]["id"] == job_id({"site": "Acme", "title": "SW Intern",
                                        "location": "Tel Aviv"}, "")


# ---------------------------------------------------------------------------
# External (ATS) job IDs
# ---------------------------------------------------------------------------

def test_external_id_scoped_by_company():
    a = {"title": "Dev", "link": "https://x.com/1", "site": "Acme", "external_id": "42"}
    b = {"title": "Dev", "link": "https://x.com/1", "site": "Globex", "external_id": "42"}
    assign_job_ids([a, b])
    assert a["id"] != b["id"]  # same external ID, different company


def test_external_id_survives_link_and_title_change():
    a = {"title": "Dev", "link": "https://x.com/old", "site": "Acme", "external_id": "42"}
    b = {"title": "Senior Dev", "link": "https://x.com/new", "site": "Acme ", "external_id": "42"}
    assign_job_ids([a]); assign_job_ids([b])
    assert a["id"] == b["id"]


def test_external_id_keeps_legacy_link_id():
    j = {"title": "Dev", "link": "https://x.com/1", "site": "Acme", "external_id": "42"}
    plain = {"title": "Dev", "link": "https://x.com/1", "site": "Acme"}
    assign_job_ids([j]); assign_job_ids([plain])
    assert j["legacy_id"] == plain["id"] and j["id"] != plain["id"]


def test_job_helper_includes_external_id_only_when_given():
    from api_fetchers import _job
    assert _job("t", "l", "s", external_id=7)["external_id"] == "7"
    assert "external_id" not in _job("t", "l", "s")


def test_local_store_rename_job_ids(tmp_path, monkeypatch):
    from job_store import LocalFileJobStore
    store = LocalFileJobStore({})
    monkeypatch.setattr(store, "_save_seen_jobs", lambda: None)
    store._seen_jobs = {"old": {"title": "x"}}
    store.rename_job_ids({"old": "new"})
    assert list(store._seen_jobs) == ["new"]


# --- listing pages, 429, empty descriptions ---------------------------------

def test_is_listing_title_detects_category_pages():
    from matching import is_listing_title
    assert is_listing_title("משרות DevOps")
    assert is_listing_title("Backend jobs")
    assert not is_listing_title("DevOps Engineer")

def test_fetch_via_api_raises_when_rate_limited(monkeypatch):
    import api_fetchers
    def _boom(url, name):
        raise RuntimeError("429 Client Error: TOO MANY REQUESTS")
    monkeypatch.setattr(api_fetchers, "_handler_for", lambda url: _boom)
    import pytest
    with pytest.raises(RuntimeError, match="rate-limited"):
        api_fetchers.fetch_via_api("https://x.example/jobs", "Nope", None)


def test_jobposting_description_from_json_ld():
    import descriptions
    body = "Build things. " * 40
    html = ('<html><script type="application/ld+json">{"@type":"WebSite"}</script>'
            '<script type="application/ld+json">{"@type":"JobPosting","description":"<p>' + body + '</p>"}</script></html>')
    assert descriptions._jobposting_description(html).startswith("Build things.")
    assert descriptions._jobposting_description("<html></html>") == ""


def test_salesforce_description_falls_back_to_selenium(monkeypatch):
    import descriptions
    seen = []
    monkeypatch.setattr(descriptions, "try_static_fetch", lambda url: None)
    monkeypatch.setattr(descriptions, "_selenium_description", lambda link: (seen.append(link), "8+ years of experience")[1])
    link = "https://careers.salesforce.com/company/careers/jobs/JR368460/lead-backend-software-engineer/"
    assert descriptions.fetch_job_description({"link": link, "title": "x"}, {}) == "8+ years of experience"
    other = descriptions.fetch_job_description({"link": "https://example.com/job/1", "title": "x"}, {})
    assert other == "" and len(seen) == 1  # other hosts never launch a browser
