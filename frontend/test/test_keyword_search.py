"""
Tests for the keyword library + search-as-you-type in the dashboard's "Filter keywords" panel.

The code lives in frontend/web/index.html (no build step), so this test extracts the
KW_LIBRARY / KW_HINTS / kwSuggestions block from the page and runs it with Node.
Run with: python -m pytest frontend/test/test_keyword_search.py -v
"""

import json
import os
import shutil
import subprocess

import pytest

HTML = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "web", "index.html")
KINDS = ["role", "field", "exclude", "location"]

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is required")


def _extract_block():
    src = open(HTML, encoding="utf-8").read()
    start = src.index("const KW_LIBRARY")
    end = src.index("function escAttr")
    return src[start:end]


def _run(expr):
    """Evaluate a JS expression after the extracted block; return it parsed from JSON."""
    code = _extract_block() + f"\nconsole.log(JSON.stringify({expr}));"
    out = subprocess.run(["node", "-e", code], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def suggest(kind, query, chosen=()):
    return _run(f"kwSuggestions({json.dumps(kind)}, {json.dumps(query)}, {json.dumps(list(chosen))})")


# -- library integrity --------------------------------------------------------

def test_library_has_all_kinds_and_is_large():
    lib = _run("KW_LIBRARY")
    assert set(lib) == set(KINDS)
    for kind in KINDS:
        assert len(lib[kind]) >= 15, kind


def test_library_has_no_duplicates_or_blank_words():
    lib = _run("KW_LIBRARY")
    for kind, words in lib.items():
        assert all(w.strip() == w and w for w in words), kind
        lowered = [w.lower() for w in words]
        assert len(lowered) == len(set(lowered)), f"duplicate in {kind}"


def test_hints_refer_to_words_in_the_library():
    lib = _run("KW_LIBRARY")
    everything = {w for words in lib.values() for w in words}
    for word in _run("Object.keys(KW_HINTS)"):
        assert word in everything, f"hint for '{word}' but it's not in any library list"


# -- search behaviour ---------------------------------------------------------

def test_prefix_match():
    assert "developer" in suggest("field", "dev")
    assert "senior" in suggest("exclude", "sen")
    assert "tel aviv" in suggest("location", "tel")


def test_case_insensitive():
    assert suggest("field", "DEV") == suggest("field", "dev")


def test_ignores_surrounding_whitespace():
    assert suggest("field", "  backend  ") == suggest("field", "backend")


def test_fullstack_finds_all_spellings():
    result = suggest("field", "fullstack")
    assert {"fullstack", "full stack", "full-stack"} <= set(result)


def test_partial_second_word_matches():
    assert "full stack" in suggest("field", "stack")
    assert "tel aviv" in suggest("location", "aviv")


def test_hebrew_search():
    assert "סטודנט" in suggest("role", "סט")
    assert "מהנדס" in suggest("field", "מהנ")


def test_prefix_matches_come_before_inner_matches():
    result = suggest("exclude", "sen")
    assert result[0] == "senior"
    assert result.index("senior") < result.index("representative")


def test_already_chosen_words_are_not_suggested():
    assert "developer" not in suggest("field", "dev", chosen=["developer"])


def test_empty_or_blank_query_returns_nothing():
    assert suggest("field", "") == []
    assert suggest("field", "   ") == []


def test_no_match_returns_nothing():
    assert suggest("field", "zzzqqq") == []


def test_limited_to_eight_suggestions():
    assert len(suggest("field", "e")) <= 8


def test_search_only_uses_the_requested_kind():
    assert "senior" not in suggest("role", "senior")
    assert "senior" in suggest("exclude", "senior")
    assert "haifa" not in suggest("field", "haifa")
