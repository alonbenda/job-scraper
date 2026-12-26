"""
db.py (mocked requests, no live network): search queries / discovered sites, per-user keywords overlay.
Run with: python -m pytest backend/test -v
"""

from fakes import FakeResponse
import db
import settings


# ===========================================================================
# db.py: search queries / discovered sites (mocked requests, no live network)
# ===========================================================================

def test_get_search_queries_returns_rows(monkeypatch):
    rows = [{"name": "Software Student", "query": "software student position israel"}]
    monkeypatch.setattr(db.requests, "get", lambda *a, **k: FakeResponse(rows))
    result = db.get_search_queries()
    assert result == rows

def test_get_search_queries_handles_error(monkeypatch):
    def _raise(*a, **k):
        raise ConnectionError("boom")
    monkeypatch.setattr(db.requests, "get", _raise)
    assert db.get_search_queries() == []

def test_add_discovered_site_posts_with_source(monkeypatch):
    captured = {}
    def _fake_post(url, headers=None, json=None, **k):
        captured["url"] = url
        captured["json"] = json
        return FakeResponse({}, status_code=201)
    monkeypatch.setattr(db.requests, "post", _fake_post)
    db.add_discovered_site("example.com", "https://example.com/careers")
    assert captured["url"].endswith("/sites")
    assert captured["json"]["name"] == "example.com"
    assert captured["json"]["url"] == "https://example.com/careers"
    assert captured["json"]["source"] == "discovered"

def test_add_discovered_site_swallows_errors(monkeypatch):
    def _raise(*a, **k):
        raise ConnectionError("boom")
    monkeypatch.setattr(db.requests, "post", _raise)
    db.add_discovered_site("example.com", "https://example.com/careers")  # must not raise

def test_get_all_sites_marks_discovered_flag(monkeypatch):
    rows = [
        {"name": "Wiz", "url": "https://www.wiz.io/careers", "source": "manual"},
        {"name": "example.com", "url": "https://example.com/careers", "source": "discovered"},
    ]
    monkeypatch.setattr(db.requests, "get", lambda *a, **k: FakeResponse(rows))
    result = db.get_all_sites()
    by_name = {r["name"]: r for r in result}
    assert by_name["Wiz"]["discovered"] is False
    assert by_name["example.com"]["discovered"] is True

def test_get_all_sites_defaults_missing_source_to_manual(monkeypatch):
    rows = [{"name": "Wiz", "url": "https://www.wiz.io/careers"}]
    monkeypatch.setattr(db.requests, "get", lambda *a, **k: FakeResponse(rows))
    result = db.get_all_sites()
    assert result[0]["discovered"] is False


# ---------------------------------------------------------------------------
# Per-user keywords combined for the scraper (db.keywords -> config overlay)
# ---------------------------------------------------------------------------



def _cfg():
    return {"role_keywords": ["intern"], "field_keywords": ["software"],
            "exclude_keywords": ["senior"], "location_filter": ["israel"]}


def _rows(user, **kinds):
    return [{"user_id": user, "kind": k, "keyword": kw} for k, kws in kinds.items() for kw in kws]


def test_combine_keyword_rows_unions_users_and_intersects_excludes():
    rows = (_rows("a", role=["intern"], field=["software"], exclude=["senior", "lead"], location=["haifa"])
            + _rows("b", role=["student"], field=["data"], exclude=["senior"], location=["israel"])
            + _rows(None, role=["orphan"], field=["orphan"]))  # rows without an owner are ignored
    c = db.combine_keyword_rows(rows)
    assert c["role"] == ["intern", "student"]
    assert c["field"] == ["data", "software"]
    assert c["exclude"] == ["senior"]
    assert c["location"] == ["haifa", "israel"]


def test_combine_keyword_rows_user_without_excludes_disables_exclude_pruning():
    rows = (_rows("a", role=["intern"], field=["x"], exclude=["senior"])
            + _rows("b", role=["intern"], field=["x"]))
    assert db.combine_keyword_rows(rows)["exclude"] == []


def test_combine_keyword_rows_empty_or_unusable():
    assert db.combine_keyword_rows(_rows(None, role=["r"], field=["f"])) is None
    assert db.combine_keyword_rows([]) is None
    assert db.combine_keyword_rows(_rows("a", exclude=["senior"])) is None  # no role/field -> unusable


def test_apply_db_keywords_overlays_and_falls_back(monkeypatch):
    monkeypatch.setattr(db, "is_configured", lambda: True)
    monkeypatch.setattr(db, "get_keyword_rows", lambda: _rows("a", role=["student"], field=["data"], location=["haifa"]))
    cfg = settings.apply_db_keywords(_cfg())
    assert cfg["role_keywords"] == ["student"] and cfg["location_filter"] == ["haifa"]
    assert cfg["exclude_keywords"] == []
    for rows in (None, []):
        monkeypatch.setattr(db, "get_keyword_rows", lambda r=rows: r)
        assert settings.apply_db_keywords(_cfg()) == _cfg()
    monkeypatch.setattr(db, "is_configured", lambda: False)
    assert settings.apply_db_keywords(_cfg()) == _cfg()
