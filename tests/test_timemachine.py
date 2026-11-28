from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest

from rcbench.timemachine import Quota, QuotaExceeded, TimeMachine

SNAP = datetime.now(timezone.utc) - timedelta(days=30)


class FakePerplexity:
    def __init__(self):
        self.search_calls, self.context_calls = [], []
        self.search = NS(create=self._search)
        self.context = NS(create=self._context)

    def _search(self, **kw):
        self.search_calls.append(kw)
        return NS(results=[NS(title="ok", url="https://example.org/a", snippet="s", date="2026-01-01"),
                           NS(title="leak", url="https://forum.runcity.org/t/1", snippet="answer", date=None)])

    def _context(self, **kw):
        self.context_calls.append(kw)
        return NS(results=[NS(url=u, status=NS(type="ok"), metadata=NS(title="t"), markdown="x" * 50) for u in kw["urls"]])


def make(tmp_path, snapshot=SNAP, limit=50, **kw):
    fake = FakePerplexity()
    return TimeMachine(snapshot, tmp_path / "cache", Quota(tmp_path / "quota.json", limit), client=fake, **kw), fake


def test_every_request_carries_the_snapshot_and_denylist(tmp_path):
    tm, fake = make(tmp_path)
    results = tm.search(["a", "b"])
    tm.read(["https://example.org/a"])
    assert fake.search_calls[0]["snapshot_as_of"] == SNAP
    assert fake.search_calls[0]["search_domain_filter"] == ["-runcity.org"]
    assert fake.context_calls[0]["snapshot_as_of"] == SNAP
    assert [r["url"] for r in results] == ["https://example.org/a"]   # the runcity result is dropped locally too


def test_denied_urls_are_never_requested(tmp_path):
    tm, fake = make(tmp_path)
    out = tm.read(["https://www.runcity.org/ru/events/x/routes/all/"])
    assert out[0]["status"] == "blocked" and not fake.context_calls


def test_cache_hit_costs_no_quota(tmp_path):
    tm, fake = make(tmp_path)
    tm.search(["a"]); tm.search(["a"])
    assert len(fake.search_calls) == 1 and tm.quota.remaining("search") == 49


def test_quota_stops_before_the_request(tmp_path):
    tm, fake = make(tmp_path, limit=1)
    tm.search(["a"])
    with pytest.raises(QuotaExceeded):
        tm.search(["b"])
    assert len(fake.search_calls) == 1


def test_live_mode_sends_no_snapshot_and_spends_no_quota(tmp_path):
    tm, fake = make(tmp_path, snapshot=None)
    tm.search(["a"])
    assert "snapshot_as_of" not in fake.search_calls[0] and tm.quota.remaining("search") == 50


def test_snapshot_outside_the_window_is_rejected(tmp_path):
    for bad in (datetime.now(timezone.utc) - timedelta(days=366), datetime.now(timezone.utc) + timedelta(days=1),
                datetime(2026, 6, 1)):
        with pytest.raises(ValueError):
            make(tmp_path, snapshot=bad)


def test_long_pages_are_cut_with_a_marker(tmp_path):
    tm, _ = make(tmp_path, max_page_chars=10)
    page = tm.read(["https://example.org/a"])[0]
    assert page["markdown"].startswith("x" * 10) and "40 more characters" in page["markdown"]
