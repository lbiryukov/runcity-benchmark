"""The only window to the web the agent gets: Perplexity Search + Context.

In snapshot mode every request carries `snapshot_as_of`, so the agent sees
pages as they were stored before the game. Rules checked against
docs.perplexity.ai (November 2026): RFC 3339 time with a zone, not in the
future, at most 365 days back; a search takes up to 5 queries and still costs
one Time Machine request; Tiers 1-5 get 50 such requests *in total* per API.
That is why every response is cached on disk and every uncached call is
counted before it is sent.
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

MAX_QUERIES = 5
MAX_AGE = timedelta(days=365)


class QuotaExceeded(RuntimeError):
    """The local Time Machine budget is spent; stop the run instead of degrading it."""


class Quota:
    """Counts uncached Time Machine requests per API across runs."""

    def __init__(self, path: Path, limit: int = 50):
        self.path, self.limit = path, limit

    def _load(self) -> dict[str, int]:
        return json.loads(self.path.read_text()) if self.path.exists() else {}

    def remaining(self, api: str) -> int:
        return self.limit - self._load().get(api, 0)

    def spend(self, api: str) -> None:
        used = self._load()
        if used.get(api, 0) >= self.limit:
            raise QuotaExceeded(f"Time Machine budget for {api} is spent ({self.limit} requests)")
        used[api] = used.get(api, 0) + 1
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(used))


def is_denied(url: str, deny: tuple[str, ...]) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == d or host.endswith("." + d) for d in deny)


class TimeMachine:
    def __init__(self, snapshot_as_of: datetime | None, cache_dir: Path, quota: Quota | None = None,
                 deny: tuple[str, ...] = ("runcity.org",), client=None, max_page_chars: int = 20_000):
        if snapshot_as_of is not None:
            if snapshot_as_of.tzinfo is None:
                raise ValueError("snapshot_as_of needs a time zone")
            now = datetime.now(timezone.utc)
            if snapshot_as_of > now or now - snapshot_as_of > MAX_AGE:
                raise ValueError(f"snapshot_as_of {snapshot_as_of.isoformat()} is outside the last 365 days")
        self.snapshot_as_of = snapshot_as_of      # None = live web (the "leak" baseline arm)
        self.cache_dir, self.quota, self.deny = cache_dir, quota, deny
        self.max_page_chars = max_page_chars
        self._client = client

    @property
    def client(self):
        if self._client is None:
            from perplexity import Perplexity
            # In a cloud environment the key is saved as a network secret and added by the proxy,
            # so the SDK only needs a placeholder to start. Without either, the API answers 401.
            self._client = Perplexity(api_key=os.environ.get("PERPLEXITY_API_KEY") or "added-by-proxy")
        return self._client

    def _cached(self, api: str, payload: dict, call):
        stamp = self.snapshot_as_of.isoformat() if self.snapshot_as_of else "live"
        key = hashlib.sha256(json.dumps([api, stamp, payload], sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        path = self.cache_dir / api / f"{key}.json"
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
        if self.snapshot_as_of and self.quota:
            self.quota.spend(api)
        result = call()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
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
