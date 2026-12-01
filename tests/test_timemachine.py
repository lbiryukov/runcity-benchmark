from datetime import date, datetime, timedelta, timezone
import json

import pytest

from fakes import ApiError, FakePerplexity
from rcbench.errors import InfraError, PauseRun
from rcbench.timemachine import DENY, Quota, QuotaExceeded, TimeMachine, ToolError, deny_for, is_denied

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
    # the runcity results are dropped locally too. In a snapshot an undated page is fine, the stored copy is the
    # cutoff; a page dated after the snapshot's day cannot be from before it and is dropped
    assert [r["url"] for r in results] == ["https://example.org/a", "https://example.org/undated"] and tm.last_dropped == 1
    assert tm.cutoff == SNAP.date()


def test_denied_urls_are_never_requested(tmp_path):
    tm, fake = make(tmp_path)
    out = tm.read(["https://www.runcity.org/ru/events/x/routes/all/", "https://t.me/s/runcity_official"])
    assert [p["status"] for p in out] == ["blocked", "blocked"] and not fake.context_calls


def test_the_organisers_pages_on_other_sites_are_denied_too():
    deny = ("runcity.org",)
    for url in ("https://runcity.org/x", "https://forum.runcity.org/t/1", "https://t.me/s/runcity_official/347",
                "https://m.vk.ru/@runcityperm2026-o-proekte"):
        assert is_denied(url, deny)
    for url in ("https://example.org/a", "https://ru.wikipedia.org/wiki/Казань"):
        assert not is_denied(url, deny)


def test_dated_search_filters_by_publication_date_without_the_time_machine(tmp_path):
    cutoff = date(2026, 9, 19)
    tm, fake = make(tmp_path, snapshot=None, published_before=cutoff)
    results = tm.search(["a"])
    sent = fake.search_calls[0]
    assert sent["search_before_date_filter"] == "09/18/2026" and "snapshot_as_of" not in sent   # the bound is inclusive
    assert sent["search_domain_filter"] == ["-runcity.org"]
    # kept: dated before the cutoff. Dropped here whatever the API returned: no date, a later date, a denied site.
    assert [r["url"] for r in results] == ["https://example.org/a"] and tm.last_dropped == 2
    assert results[0]["last_updated"] == "2026-02-01"                 # kept for the log: the text may be newer
    assert tm.quota.remaining("search") == 50                         # no Time Machine request was spent
    entry = json.loads(next((tmp_path / "cache" / "search").glob("*.json")).read_text(encoding="utf-8"))
    assert entry["request"]["as_of"] == "before:2026-09-19"
    with pytest.raises(ValueError):                                   # one or the other, never both
        make(tmp_path, published_before=cutoff)


def test_dated_reading_is_limited_to_pages_the_searches_returned(tmp_path):
    tm, fake = make(tmp_path, snapshot=None, published_before=date(2026, 9, 19))
    out = tm.read(["https://example.org/a/", "https://example.org/other", "https://www.runcity.org/x"],
                  only={"https://example.org/a"})
    assert {p["url"]: p["status"] for p in out} == {"https://example.org/a/": "ok",
                                                   "https://example.org/other": "not_in_your_search_results",
                                                   "https://www.runcity.org/x": "blocked"}
    assert fake.context_calls[0]["urls"] == ["https://example.org/a/"] and "snapshot_as_of" not in fake.context_calls[0]
    assert tm.read(["https://example.org/a"])[0]["status"] == "not_in_your_search_results"   # nothing vouches for it
    assert len(fake.context_calls) == 1
    # Wikipedia is read by address: solutions of a game are not published in an encyclopedia
    out = tm.read(["https://ru.wikipedia.org/wiki/Ханг", "https://wikipedia.org.evil.example/x"], only=set())
    assert {p["url"]: p["status"] for p in out} == {"https://ru.wikipedia.org/wiki/Ханг": "ok",
                                                   "https://wikipedia.org.evil.example/x": "not_in_your_search_results"}


def test_the_quota_count_survives_interleaved_writers(tmp_path):
    a, b = Quota(tmp_path / "quota.json"), Quota(tmp_path / "quota.json")
    for _ in range(5):
        a.spend("search"); b.spend("search")
    assert json.loads((tmp_path / "quota.json").read_text()) == {"search": 10}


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


def test_the_live_arm_is_denied_nothing_and_finds_the_organisers_site(tmp_path):
    assert deny_for("live") == () and deny_for("dated") == deny_for("snapshot") == DENY == ("runcity.org",)
    tm, fake = make(tmp_path, snapshot=None, deny=deny_for("live"))
    urls = [r["url"] for r in tm.search(["a"])]
    assert "search_domain_filter" not in fake.search_calls[0]            # an empty filter is not sent at all
    assert "https://forum.runcity.org/t/1" in urls and "https://t.me/s/runcity_official/347" in urls and tm.last_dropped == 0
    page = "https://www.runcity.org/ru/events/x/routes/all/"
    assert [p["status"] for p in tm.read([page])] == ["ok"] and fake.context_calls[0]["urls"] == [page]
    # what was stored while the site was cut out is not the answer to the same search with the site open
    make(tmp_path, snapshot=None)[0].search(["a"])
    stored = [json.loads(p.read_text(encoding="utf-8"))["request"]["deny"] for p in (tmp_path / "cache" / "search").glob("*.json")]
    assert sorted(stored) == [[], ["-runcity.org"]]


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
