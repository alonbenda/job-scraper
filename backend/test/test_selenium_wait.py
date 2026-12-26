"""
Selenium page-wait helper.
Run with: python -m pytest backend/test -v
"""

import browser


# ---------------------------------------------------------------------------
# Selenium page wait (wait_for_content)
# ---------------------------------------------------------------------------

class _FakeDriver:
    """Minimal driver: the page has `anchors` links once `ready_after` polls passed."""
    def __init__(self, anchors, ready_after=0):
        self.anchors, self.ready_after, self.polls = anchors, ready_after, 0

    def execute_script(self, _script):
        self.polls += 1
        return "complete" if self.polls > self.ready_after else "loading"

    def find_elements(self, _by, _css):
        return [object()] * self.anchors


def test_wait_for_content_returns_early_when_ready():
    import time
    d = _FakeDriver(anchors=10, ready_after=1)
    start = time.time()
    browser.wait_for_content(d, timeout=10)
    assert time.time() - start < 5
    assert d.polls >= 2


def test_wait_for_content_times_out_quietly():
    d = _FakeDriver(anchors=0)
    browser.wait_for_content(d, timeout=1)  # must not raise
