"""The only window to the web the agent gets: Perplexity Search + Context.

In snapshot mode every request carries `snapshot_as_of`, so the agent sees
pages as they were stored before the game. Rules checked against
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
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

from .errors import InfraError, PauseRun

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
        used = self._load()
        if self.limit is not None and used.get(api, 0) >= self.limit:
            raise QuotaExceeded(f"Time Machine budget for {api} is spent ({self.limit} requests)")
        used[api] = used.get(api, 0) + 1
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(used))


def is_denied(url: str, deny: tuple[str, ...]) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in deny)


class TimeMachine:
    def __init__(self, snapshot_as_of: datetime | None, cache_dir: Path, quota: Quota | None = None,
                 deny: tuple[str, ...] = ("runcity.org",), client=None, max_page_chars: int = 20_000,
                 use_cache: bool = True, retries: int = 3, backoff: float = 5.0):
        if snapshot_as_of is not None:
            if snapshot_as_of.tzinfo is None:
                raise ValueError("snapshot_as_of needs a time zone")
            now = datetime.now(timezone.utc)
            if snapshot_as_of > now or now - snapshot_as_of > MAX_AGE:
                raise ValueError(f"snapshot_as_of {snapshot_as_of.isoformat()} is outside the last 365 days")
        self.snapshot_as_of = snapshot_as_of      # None = live web (the "leak" baseline arm)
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
        # A live answer is only "the web today" on the day it was fetched.
        stamp = self.snapshot_as_of.isoformat() if self.snapshot_as_of else f"live:{datetime.now(timezone.utc):%Y-%m-%d}"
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
        path.write_text(json.dumps(entry, ensure_ascii=False), encoding="utf-8")
        return result

    def _snapshot_kwargs(self) -> dict:
        return {"snapshot_as_of": self.snapshot_as_of} if self.snapshot_as_of else {}

    def search(self, queries: list[str], max_results: int = 10) -> list[dict]:
        queries = [q.strip() for q in queries if q.strip()][:MAX_QUERIES]
        if not queries:
            raise ValueError("search needs at least one query")
        domain_filter = [f"-{d}" for d in self.deny]

        def call():
            resp = self.client.search.create(query=queries, max_results=max_results,
                                             search_domain_filter=domain_filter, **self._snapshot_kwargs())
            return [{"title": r.title, "url": r.url, "snippet": r.snippet, "date": getattr(r, "date", None)}
                    for r in resp.results]

        results = self._cached("search", {"q": queries, "n": max_results, "deny": domain_filter}, call)
        return [r for r in results if not is_denied(r["url"], self.deny)]  # the filter is a request, this is the check

    def read(self, urls: list[str]) -> list[dict]:
        allowed = [u for u in urls if not is_denied(u, self.deny)]
        out = [{"url": u, "status": "blocked", "title": None, "markdown": ""} for u in urls if u not in allowed]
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
