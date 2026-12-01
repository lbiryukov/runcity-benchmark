"""The only window to the web the agent gets: Perplexity Search + Context.

Three kinds of web, chosen by how the object is built:

- snapshot (`snapshot_as_of`): Time Machine. Every request carries the instant, so the agent sees
  pages as they were stored before the game. This is the strict arm, and it spends the account's
  Time Machine quota.
- dated (`published_before`): the ordinary Search API with `search_before_date_filter`, so only
  pages *published* before the game are found. No Time Machine, no quota. It is weaker than a
  snapshot in one way: the text of a page is today's, and a page published earlier may have been
  updated since. That is why pages can be read only if a dated search returned them, and why
  every result keeps its `last_updated` date in the log.
- live (neither): the current web, the "leak" baseline.

The organisers' site, where the answers are published, is denied in the snapshot and dated kinds
and open in the live one (`deny_for`): the live arm is there to show what looking the answer up
is worth, and with the site cut out it could not find it.

Rules checked against
docs.perplexity.ai (November 2026): RFC 3339 time with a zone, not in the
future, at most 365 days back; a search takes up to 5 queries and still costs
one Time Machine request; Tiers 1-5 get 50 such requests *in total* per API.
That is why every response is cached on disk and every uncached call is
counted before it is sent.

What the cache may and may not do: it replays the answer to the *same*
request (same API, same snapshot instant, same queries or URLs) and nothing
else. Live answers are keyed by the day they were fetched, so they are never
served as a snapshot and never as "today" on a later day. Nothing a model
wrote or was graded on is stored here.

The date filter was checked on 28.11.2026 against docs.perplexity.ai ("Search Date and Time
Filters") and with a real request: `search_before_date_filter` takes MM/DD/YYYY (an ISO date is
answered with HTTP 400), filters on the publication date (`date` in the response), includes the
day it is given (a request with 06/01/2026 returned a page dated 2026-06-01), and cannot be
combined with `snapshot_as_of`. The same request showed what the filter does not promise: pages
dated before the bound whose `last_updated` was weeks after it.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

try:
    import fcntl
except ImportError:      # Windows: no file lock, so run one session at a time there
    fcntl = None

from .errors import InfraError, PauseRun
from .manifest import write_whole

MAX_QUERIES = 5
MAX_AGE = timedelta(days=365)


class QuotaExceeded(PauseRun):
    """The local Time Machine budget is spent; pause the run instead of degrading it."""


class ToolError(RuntimeError):
    """The API rejected this one request (a malformed URL, say). The agent is told; the task goes on."""


class Quota:
    """Counts uncached Time Machine requests per API across runs; `limit` None counts without stopping."""

    def __init__(self, path: Path, limit: int | None = None):
        self.path, self.limit = path, limit

    def _load(self) -> dict[str, int]:
        return json.loads(self.path.read_text()) if self.path.exists() else {}

    def remaining(self, api: str) -> int:
        return math.inf if self.limit is None else self.limit - self._load().get(api, 0)

    def spend(self, api: str) -> None:
        """Count one request. The file is shared by every run and session on this checkout, so the
        read-add-write is done under a lock and the file is replaced, never written in place."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _locked(self.path):
            used = self._load()
            if self.limit is not None and used.get(api, 0) >= self.limit:
                raise QuotaExceeded(f"Time Machine budget for {api} is spent ({self.limit} requests)")
            used[api] = used.get(api, 0) + 1
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps(used))
            tmp.replace(self.path)


@contextmanager
def _locked(path: Path):
    """Hold an exclusive lock next to `path` for the length of the block."""
    if fcntl is None:
        yield
        return
    with path.with_name(path.name + ".lock").open("w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


DENY = ("runcity.org",)      # the organisers' site: the riddles' answers are published there after the game


def deny_for(mode: str) -> tuple[str, ...]:
    """What a solver of this arm may not find or open. Nothing in the live arm: it measures the leak."""
    return () if mode == "live" else DENY


def is_denied(url: str, deny: tuple[str, ...]) -> bool:
    """Is this URL on a denied domain, or the organisers' page on another site?

    Besides the domain itself, the name of a denied domain anywhere in the URL counts: the game's
    channels and groups live at addresses like t.me/s/runcity_official and vk.com/runcity.
    """
    host = (urlparse(url).hostname or "").lower()
    if any(host == d or host.endswith("." + d) for d in deny):
        return True
    return any(d.split(".")[0] in url.lower() for d in deny)


def is_open(url: str, hosts: tuple[str, ...]) -> bool:
    """Is this page on a site that may be read by address, without a search having found it?"""
    host = (urlparse(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in hosts)


def same_page(url: str) -> str:
    """A URL reduced to what identifies the page, for comparing what was found with what is opened."""
    return url.strip().split("#")[0].rstrip("/").lower()


class TimeMachine:
    def __init__(self, snapshot_as_of: datetime | None, cache_dir: Path, quota: Quota | None = None,
                 deny: tuple[str, ...] = DENY, client=None, max_page_chars: int = 20_000,
                 use_cache: bool = True, retries: int = 3, backoff: float = 5.0,
                 published_before: date | None = None, game_date: date | None = None,
                 open_hosts: tuple[str, ...] = ("wikipedia.org",)):
        if snapshot_as_of is not None and published_before is not None:
            raise ValueError("a snapshot and a publication-date filter cannot be combined")
        cutoff = snapshot_as_of.date() if snapshot_as_of is not None else published_before
        if game_date is not None and cutoff is not None and cutoff > game_date - timedelta(days=1):
            # Checked here, at the last step before a request, whatever the caller computed.
            raise ValueError(f"the web cutoff {cutoff.isoformat()} is not at least one day before the game "
                             f"({game_date.isoformat()})")
        self.game_date, self.open_hosts = game_date, open_hosts
        if snapshot_as_of is not None:
            if snapshot_as_of.tzinfo is None:
                raise ValueError("snapshot_as_of needs a time zone")
            now = datetime.now(timezone.utc)
            if snapshot_as_of > now or now - snapshot_as_of > MAX_AGE:
                raise ValueError(f"snapshot_as_of {snapshot_as_of.isoformat()} is outside the last 365 days")
        self.snapshot_as_of = snapshot_as_of      # None and no published_before = live web (the "leak" baseline arm)
        self.published_before = published_before  # dated arm: only pages published before this day
        self.last_dropped = 0                     # results of the latest search removed by our own date check
        self.cache_dir, self.quota, self.deny = cache_dir, quota, deny
        self.max_page_chars = max_page_chars
        self.use_cache, self.retries, self.backoff = use_cache, retries, backoff
        self.last_from_cache: bool | None = None  # whether the latest answer came from disk
        self._client = client

    @property
    def client(self):
        if self._client is None:
            from perplexity import Perplexity
            # In a cloud environment the key is saved as a network secret and added by the proxy,
            # so the SDK only needs a placeholder to start. Without either, the API answers 401.
            self._client = Perplexity(api_key=os.environ.get("PERPLEXITY_API_KEY") or "added-by-proxy")
        return self._client

    def _send(self, api: str, call):
        """One request with its failures sorted: pause the run, fail the task as infrastructure, or tell the agent."""
        for attempt in range(self.retries + 1):
            try:
                return call()
            except Exception as e:
                status = getattr(e, "status_code", None)
                names = {c.__name__ for c in type(e).__mro__}
                network = status is None and (isinstance(e, OSError) or "APIConnectionError" in names)
                if status in (401, 402, 403):
                    raise PauseRun(f"Perplexity {api}: HTTP {status}, the key is rejected or the account is out of "
                                   f"credit: {e}") from e
                if status is not None and 400 <= status < 500 and status not in (408, 409, 429):
                    raise ToolError(f"HTTP {status}: {e}") from e
                if status is None and not network:
                    raise                      # a bug on our side, not an outage
                if attempt == self.retries:
                    if status == 429:          # the SDK and we both backed off: this is a spent quota, not a burst
                        raise PauseRun(f"Perplexity {api} keeps answering 429: the rate limit or the Time Machine "
                                       f"quota is exhausted") from e
                    raise InfraError(f"Perplexity {api}: {type(e).__name__}: {e}") from e
                time.sleep(self.backoff * 2 ** attempt)

    def _cached(self, api: str, payload: dict, call):
        # A live answer is only "the web today" on the day it was fetched. A dated answer is kept under its
        # cutoff: replaying it later repeats what the first run saw, which is also the copy closest to the game.
        if self.snapshot_as_of:
            stamp = self.snapshot_as_of.isoformat()
        elif self.published_before:
            stamp = f"before:{self.published_before.isoformat()}"
        else:
            stamp = f"live:{datetime.now(timezone.utc):%Y-%m-%d}"
        request = {"api": api, "as_of": stamp, **payload}
        key = hashlib.sha256(json.dumps([api, stamp, payload], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        path = self.cache_dir / api / f"{key}.json"
        if self.use_cache and path.exists():
            entry = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(entry, list):           # stored before entries carried their request; same key scheme
                self.last_from_cache = True
                return entry
            if entry.get("request") == request:   # the stored request must be this very request
                self.last_from_cache = True
                return entry["result"]
        if self.snapshot_as_of and self.quota:
            self.quota.spend(api)
        result = self._send(api, call)
        self.last_from_cache = False
        path.parent.mkdir(parents=True, exist_ok=True)
        entry = {"request": request, "stored_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "result": result}
        write_whole(path, json.dumps(entry, ensure_ascii=False))   # another solver may be reading this very entry
        return result

    @property
    def cutoff(self) -> date | None:
        """The day the web is cut off at: the snapshot's day, or the publication-date bound. None for the live web."""
        return self.snapshot_as_of.date() if self.snapshot_as_of is not None else self.published_before

    def _snapshot_kwargs(self) -> dict:
        return {"snapshot_as_of": self.snapshot_as_of} if self.snapshot_as_of else {}

    def search(self, queries: list[str], max_results: int = 10) -> list[dict]:
        queries = [q.strip() for q in queries if q.strip()][:MAX_QUERIES]
        if not queries:
            raise ValueError("поиску нужен хотя бы один запрос")      # shown to the solver
        domain_filter = [f"-{d}" for d in self.deny]
        excluded = {"search_domain_filter": domain_filter} if domain_filter else {}   # an empty filter is not sent
        self.last_dropped = 0
        dated = {}
        if self.published_before:
            # The API wants MM/DD/YYYY and includes the day it is given, so the last day allowed is the one before.
            day = self.published_before - timedelta(days=1)
            dated = {"search_before_date_filter": f"{day.month:02d}/{day.day:02d}/{day.year}"}

        def call():
            resp = self.client.search.create(query=queries, max_results=max_results, **excluded,
                                             **self._snapshot_kwargs(), **dated)
            return [{"title": r.title, "url": r.url, "snippet": r.snippet, "date": getattr(r, "date", None),
                     "last_updated": getattr(r, "last_updated", None)} for r in resp.results]

        results = self._cached("search", {"q": queries, "n": max_results, "deny": domain_filter}, call)
        # The filters are requests to the API; these are the checks. A dated result must carry a publication
        # date before the cutoff: one with no date, or a later one, cannot be shown to be older than the game.
        kept = [r for r in results if not is_denied(r["url"], self.deny)]
        if self.published_before:
            cutoff = self.published_before.isoformat()
            in_time = [r for r in kept if r.get("date") and r["date"][:10] < cutoff]
        elif self.snapshot_as_of:
            # The stored copy is the cutoff, so an undated result is fine. One dated after the snapshot's day
            # cannot be a page from before it. (A date on the snapshot's own day can be: dates carry no zone.)
            cutoff = self.snapshot_as_of.date().isoformat()
            in_time = [r for r in kept if not r.get("date") or r["date"][:10] <= cutoff]
        else:
            in_time = kept
        self.last_dropped = len(kept) - len(in_time)
        return in_time

    def read(self, urls: list[str], only: set[str] | None = None) -> list[dict]:
        """Read pages. In the dated arm `only` is required: the pages this solver's own searches returned.

        A dated search vouches for a page's publication date; a URL from anywhere else has nothing vouching
        for it, and the page behind it may have been written after the game. The exception is `open_hosts`
        (Wikipedia): an encyclopedia article is not where a game's solutions get published, so any page
        there may be opened by its address.
        """
        if self.published_before and only is None:
            only = set()
        found = None if only is None else {same_page(u) for u in only}
        allowed, out = [], []
        for u in urls:
            if is_denied(u, self.deny):
                out.append({"url": u, "status": "blocked", "title": None, "markdown": ""})
            elif found is not None and same_page(u) not in found and not is_open(u, self.open_hosts):
                out.append({"url": u, "status": "not_in_your_search_results", "title": None, "markdown": ""})
            else:
                allowed.append(u)
        if not allowed:
            self.last_from_cache = None
            return out

        def call():
            resp = self.client.context.create(urls=allowed, **self._snapshot_kwargs())
            return [{"url": r.url, "status": r.status.type,
                     "title": getattr(getattr(r, "metadata", None), "title", None),
                     "markdown": getattr(r, "markdown", None) or ""} for r in resp.results]

        for page in self._cached("context", {"urls": allowed}, call):
            text = page["markdown"]
            if len(text) > self.max_page_chars:
                cut = len(text) - self.max_page_chars
                page = {**page, "markdown": text[:self.max_page_chars] + f"\n[page cut: {cut} more characters]"}
            out.append(page)
        return out
