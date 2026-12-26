"""
ATS API fetchers and API auto-detection.
Run with: python -m pytest backend/test -v
"""

from fakes import FakeResponse
import db
from html_extraction import extract_jobs_from_html
from matching import matches_location


# ===========================================================================
# API fetchers
# ===========================================================================

def test_api_handler_dispatch():
    from api_fetchers import _handler_for
    assert _handler_for("https://crowdstrike.wd5.myworkdayjobs.com/crowdstrikecareers").__name__ == "_fetch_workday"
    assert _handler_for("https://job-boards.greenhouse.io/fireblocks").__name__ == "_fetch_greenhouse"
    assert _handler_for("https://www.comeet.com/jobs/claroty/F2.004").__name__ == "_fetch_comeet"
    assert _handler_for("https://www.linkedin.com/jobs/search/?keywords=x").__name__ == "_fetch_linkedin"
    assert _handler_for("https://www.cyberark.com/careers/all-job-openings/") is None


def test_fetch_via_api_unsupported_returns_none():
    from api_fetchers import fetch_via_api
    assert fetch_via_api("https://example.com/careers", "Example") is None


def test_fetch_via_api_failure_returns_none(monkeypatch):
    import api_fetchers
    def boom(*a, **k):
        raise RuntimeError("network down")
    monkeypatch.setattr(api_fetchers, "_request", boom)
    assert api_fetchers.fetch_via_api("https://x.wd1.myworkdayjobs.com/Ext", "X") is None


def test_fetch_greenhouse_parses_jobs(monkeypatch):
    import api_fetchers

    class Resp:
        status_code = 200
        def raise_for_status(self): pass
        def json(self):
            return {"jobs": [{"title": "Intern", "absolute_url": "https://x/1",
                              "location": {"name": "Tel Aviv"}, "updated_at": "2026-01-02T03:04:05Z"}]}

    monkeypatch.setattr(api_fetchers, "_request", lambda *a, **k: Resp())
    jobs = api_fetchers.fetch_via_api("https://job-boards.greenhouse.io/acme", "Acme")
    assert jobs == [{"title": "Intern", "link": "https://x/1", "site": "Acme",
                     "location": "Tel Aviv", "posted_date": "2026-01-02"}]


def test_dig_dotted_paths():
    from api_fetchers import _dig
    assert _dig({"a": {"b": [{"c": 5}]}}, "a.b.0.c") == 5
    assert _dig({"a": None}, "a.b") is None
    assert _dig([1, 2], "") == [1, 2]


def test_fetch_json_spec_parses_and_formats_link(monkeypatch):
    import api_fetchers

    class Resp:
        status_code = 200
        def raise_for_status(self): pass
        def json(self):
            return {"data": [{"id": 7, "title": "R&amp;D Intern", "loc": {"city": "Haifa"}}]}

    monkeypatch.setattr(api_fetchers, "_request", lambda *a, **k: Resp())
    spec = {"type": "json", "url": "https://x/api", "list": "data", "title": "title",
            "link_template": "https://x/job/{id}", "location": ["loc.city"]}
    jobs = api_fetchers.fetch_via_api("", "Acme", spec)
    assert jobs == [{"title": "R&D Intern", "link": "https://x/job/7", "site": "Acme",
                     "location": "Haifa", "posted_date": ""}]


def test_fetch_taleo_parses_columns(monkeypatch):
    import api_fetchers

    class Resp:
        status_code = 200
        def raise_for_status(self): pass
        def json(self):
            return {"requisitionList": [{"contestNo": "26A", "column": ["QA Intern", '["IL-Haifa"]', "Nov 1, 2026"]}],
                    "pagingData": {"pageSize": 25, "totalCount": 1}}

    monkeypatch.setattr(api_fetchers, "_request", lambda *a, **k: Resp())
    jobs = api_fetchers.fetch_via_api("", "Acme", {"type": "taleo", "base": "https://a.taleo.net"})
    assert jobs == [{"title": "QA Intern", "link": "https://a.taleo.net/careersection/ex/jobdetail.ftl?job=26A",
                     "site": "Acme", "location": "IL-Haifa", "posted_date": "Nov 1, 2026", "external_id": "26A"}]


def test_scrape_site_falls_back_to_scraping_on_empty_api(monkeypatch):
    import site_scrapers
    monkeypatch.setattr(site_scrapers, "fetch_via_api", lambda *a, **k: [])
    monkeypatch.setattr(site_scrapers, "try_static_fetch", lambda url: "<html></html>")
    monkeypatch.setattr(site_scrapers, "extract_jobs_from_html",
                        lambda *a, **k: [{"title": "A"}, {"title": "B"}])
    jobs = site_scrapers.scrape_site({"url": "https://x.example/careers", "name": "X"}, {})
    assert [j["title"] for j in jobs] == ["A", "B"]


def test_scrape_site_uses_api_jobs_when_present(monkeypatch):
    import site_scrapers
    monkeypatch.setattr(site_scrapers, "fetch_via_api", lambda *a, **k: [{"title": "API"}])
    monkeypatch.setattr(site_scrapers, "try_static_fetch",
                        lambda url: (_ for _ in ()).throw(AssertionError("should not scrape")))
    jobs = site_scrapers.scrape_site({"url": "https://x.example/careers", "name": "X"}, {})
    assert [j["title"] for j in jobs] == ["API"]
    assert jobs[0]["via_api"] is True  # lets matches_location ignore the page URL's location filter


# --- sharp-drop detection ---

def test_detect_count_drop_flags_sharp_fall():
    import db
    assert db.detect_count_drop([20, 22, 18, 21], 6) == {"baseline": 20, "count": 6}


def test_detect_count_drop_ignores_normal_small_zero_and_short_history():
    import db
    assert db.detect_count_drop([20, 22, 18, 21], 15) is None   # mild dip
    assert db.detect_count_drop([20, 22, 18, 21], 0) is None    # empty is reported separately
    assert db.detect_count_drop([20, 22], 2) is None            # not enough history
    assert db.detect_count_drop([4, 4, 4, 4], 1) is None        # tiny site


# ===========================================================================
# API auto-detection
# ===========================================================================

def test_candidate_specs_find_greenhouse_lever_ashby():
    from api_fetchers import _candidate_specs
    html = ('<a href="https://boards.greenhouse.io/acme">x</a>'
            '<a href="https://jobs.lever.co/beta">y</a>'
            '<a href="https://jobs.ashbyhq.com/gamma">z</a>')
    specs = _candidate_specs(html)
    assert {"type": "greenhouse", "token": "acme"} in specs
    assert {"type": "lever", "url": "https://jobs.lever.co/beta"} in specs
    assert {"type": "ashby", "board": "gamma"} in specs


def test_candidate_specs_greenhouse_embed_and_comeet():
    from api_fetchers import _candidate_specs
    html = ('<script src="https://boards.greenhouse.io/embed/job_board/js?for=delta"></script>'
            '{"token":"ABCDEF0123456789ABCD","company-uid":"12.345"}')
    specs = _candidate_specs(html)
    assert {"type": "greenhouse", "token": "delta"} in specs
    assert {"type": "comeet", "uid": "12.345", "token": "ABCDEF0123456789ABCD"} in specs


def test_candidate_specs_none_for_plain_page():
    from api_fetchers import _candidate_specs
    assert _candidate_specs("<html><a href='/jobs'>Jobs</a></html>") == []


def test_detect_api_returns_first_working_spec(monkeypatch):
    import api_fetchers

    class Page:
        url = "https://acme.example/careers"
        text = ('<a href="https://boards.greenhouse.io/bad">a</a>'
                '<a href="https://jobs.lever.co/good">b</a>')
        def raise_for_status(self): pass

    monkeypatch.setattr(api_fetchers, "_request", lambda *a, **k: Page())

    def fake_fetch(spec, name):
        if spec["type"] == "greenhouse":
            raise RuntimeError("404")
        return []  # a live board with no openings still counts
    monkeypatch.setattr(api_fetchers, "_fetch_from_spec", fake_fetch)
    spec = api_fetchers.detect_api("https://acme.example/careers", "Acme")
    assert spec == {"type": "lever", "url": "https://jobs.lever.co/good"}


def test_detect_api_none_when_nothing_found(monkeypatch):
    import api_fetchers

    class Page:
        url = "https://acme.example/careers"
        text = "<html></html>"
        def raise_for_status(self): pass

    monkeypatch.setattr(api_fetchers, "_request", lambda *a, **k: Page())
    assert api_fetchers.detect_api("https://acme.example/careers", "Acme") is None


def test_needs_api_detection_rules(monkeypatch):
    import api_fetchers
    monkeypatch.setattr(api_fetchers, "_load_site_apis", lambda: {"Known": {"type": "csod"}})
    need = api_fetchers.needs_api_detection
    assert need({"name": "New", "url": "https://new.example/careers"})
    assert not need({"name": "Known", "url": "https://known.example/careers"})
    assert not need({"name": "Has", "url": "https://x.example", "api": {"type": "none"}})
    assert not need({"name": "GH", "url": "https://job-boards.greenhouse.io/x"})
    assert not need({"name": "Disc", "url": "https://d.example", "discovered": True})
    assert not need({"name": "G", "url": "https://www.google.com/search?q=x&udm=8"})


def test_fetch_via_api_none_marker_falls_back_to_url_handler(monkeypatch):
    import api_fetchers
    monkeypatch.setattr(api_fetchers, "_load_site_apis", lambda: {})
    assert api_fetchers.fetch_via_api("https://example.com/careers", "E",
                                      api_fetchers.no_api_marker()) is None


def test_get_all_sites_includes_api_and_survives_missing_column(monkeypatch):
    rows = [{"name": "A", "url": "https://a.example", "source": "manual",
             "api": {"type": "greenhouse", "token": "a"}}]
    monkeypatch.setattr(db.requests, "get", lambda *a, **k: FakeResponse(rows))
    assert db.get_all_sites()[0]["api"] == {"type": "greenhouse", "token": "a"}

    calls = []
    def get(url, headers=None, params=None, **k):
        calls.append(params["select"])
        if "api" in params["select"]:
            return FakeResponse({}, status_code=400)
        return FakeResponse([{"name": "A", "url": "https://a.example"}])
    monkeypatch.setattr(db.requests, "get", get)
    result = db.get_all_sites()
    assert result and "api" not in result[0] and len(calls) == 2


def test_run_scraper_waits_for_detection_then_uses_api(monkeypatch):
    import job_scraper
    seen = {}
    spec = {"type": "greenhouse", "token": "new"}
    saved = {}

    class Store:
        backend_name = "fake"
        def get_all_sites(self):
            return [{"name": "New", "url": "https://new.example/careers", "discovered": False},
                    {"name": "Old", "url": "https://old.example/careers", "discovered": False}]
        def get_search_queries(self): return []
        def get_seen_job_ids(self): return set()
        def set_site_api(self, name, api): saved[name] = api
        def update_site_status(self, *a, **k): return None
        def save_new_jobs(self, jobs): pass
        def update_last_seen(self, ids): pass
        def rename_job_ids(self, m): pass
        def delete_stale_jobs(self, keep): pass

    def fake_scrape(entry, config):
        seen[entry["name"]] = entry.get("api")
        return []

    monkeypatch.setattr(job_scraper, "get_store", lambda c: Store())
    monkeypatch.setattr(job_scraper, "apply_db_keywords", lambda c: {"max_workers": 2})
    monkeypatch.setattr(job_scraper, "needs_api_detection", lambda e: e["name"] == "New")
    monkeypatch.setattr(job_scraper, "detect_api", lambda url, name: spec)
    monkeypatch.setattr(job_scraper, "scrape_site", fake_scrape)
    monkeypatch.setattr(job_scraper, "quit_all_drivers", lambda: None)
    try:
        job_scraper.run_scraper()
    except Exception:
        pass  # later stages (reporting) aren't under test
    assert seen["New"] == spec and seen["Old"] is None
    assert saved["New"] == spec
