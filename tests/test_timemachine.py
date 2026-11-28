from datetime import datetime, timedelta, timezone
import json

import pytest

from fakes import ApiError, FakePerplexity
from rcbench.errors import InfraError, PauseRun
from rcbench.timemachine import Quota, QuotaExceeded, TimeMachine, ToolError

SNAP = datetime.now(timezone.utc) - timedelta(days=30)


def make(tmp_path, snapshot=SNAP, limit=50, fail=None, **kw):
    fake = FakePerplexity(fail)
    quota = Quota(tmp_path / "quota.json", limit)
    return TimeMachine(snapshot, tmp_path / "cache", quota, client=fake, backoff=0, **kw), fake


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


def test_cache_serves_only_the_identical_request(tmp_path):
    """A new run can get from the cache what the same question returned for the same snapshot, and nothing else."""
    snap_tm, fake = make(tmp_path)
    snap_tm.search(["a"])
    assert snap_tm.last_from_cache is False
    other_day = TimeMachine(SNAP - timedelta(days=1), tmp_path / "cache", client=fake)
    live = TimeMachine(None, tmp_path / "cache", client=fake)
    for tm in (other_day, live):                      # same query, another point in time: not a hit
        tm.search(["a"])
        assert tm.last_from_cache is False
    snap_tm.search(["b"])                             # same snapshot, another query: not a hit
    assert len(fake.search_calls) == 4
    again = TimeMachine(SNAP, tmp_path / "cache", client=fake)
    again.search(["a"])
    assert again.last_from_cache is True and len(fake.search_calls) == 4


def test_a_live_answer_is_stored_under_the_day_it_was_fetched(tmp_path):
    tm, _ = make(tmp_path, snapshot=None)
    tm.search(["a"])
    entry = json.loads(next((tmp_path / "cache" / "search").glob("*.json")).read_text(encoding="utf-8"))
    assert entry["request"]["as_of"] == f"live:{datetime.now(timezone.utc):%Y-%m-%d}"
    assert entry["request"]["q"] == ["a"] and entry["stored_at"]


def test_no_cache_asks_again(tmp_path):
    tm, fake = make(tmp_path)
    tm.search(["a"])
    fresh = TimeMachine(SNAP, tmp_path / "cache", client=fake, use_cache=False)
    fresh.search(["a"])
    assert len(fake.search_calls) == 2 and fresh.last_from_cache is False


def test_failures_are_sorted_and_never_cached(tmp_path):
    tm, fake = make(tmp_path, fail=ApiError(500), retries=2)
    with pytest.raises(InfraError):
        tm.search(["a"])
    assert len(fake.search_calls) == 3                # retried, then given up as an outage
    for status, error in ((429, PauseRun), (402, PauseRun), (401, PauseRun), (400, ToolError)):
        fake.fail = ApiError(status)
        with pytest.raises(error):
            tm.search(["a"])
    fake.fail = ConnectionError("reset")
    with pytest.raises(InfraError):
        tm.read(["https://example.org/a"])
    assert not list((tmp_path / "cache").rglob("*.json"))
    fake.fail = None
    assert tm.search(["a"]) and tm.last_from_cache is False


def test_a_bug_is_not_reported_as_an_outage(tmp_path):
    tm, _ = make(tmp_path, fail=TypeError("our mistake"))
    with pytest.raises(TypeError):
        tm.search(["a"])
