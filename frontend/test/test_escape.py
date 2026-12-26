"""
Tests for the XSS-escaping helpers in frontend/web/js/escape.js (esc, safeUrl).
Run with: python -m pytest frontend/test/test_escape.py -v
"""

import json
import os
import shutil
import subprocess

import pytest

ESCAPE_JS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "web", "js", "escape.js")

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is required")


def _run(expr):
    code = open(ESCAPE_JS, encoding="utf-8").read() + f"\nconsole.log(JSON.stringify({expr}));"
    out = subprocess.run(["node", "-e", code], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def esc(s):
    return _run(f"esc({json.dumps(s)})")


def safe_url(u):
    return _run(f"safeUrl({json.dumps(u)})")


def test_esc_neutralizes_html_and_quotes():
    out = esc('<img src=x onerror="alert(1)">\'&')
    assert "<" not in out and ">" not in out and '"' not in out and "'" not in out
    assert out == "&lt;img src=x onerror=&quot;alert(1)&quot;&gt;&#39;&amp;"


def test_esc_handles_null_and_numbers():
    assert _run("esc(null)") == ""
    assert _run("esc(undefined)") == ""
    assert _run("esc(42)") == "42"


def test_safe_url_allows_http_and_https():
    assert safe_url("https://example.com/jobs?id=1") == "https://example.com/jobs?id=1"
    assert safe_url("http://example.com/") == "http://example.com/"


@pytest.mark.parametrize("bad", ["javascript:alert(1)", "JaVaScRiPt:alert(1)", "data:text/html,<script>1</script>", "not a url", "", "//evil.com"])
def test_safe_url_rejects_dangerous_or_invalid(bad):
    assert safe_url(bad) == ""


def test_safe_url_escapes_quotes_so_attribute_cannot_break_out():
    out = safe_url('https://example.com/"onmouseover="alert(1)')
    assert '"' not in out
