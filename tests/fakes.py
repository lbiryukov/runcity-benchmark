"""Stand-ins for the two paid APIs, so the whole pipeline runs in tests without keys."""
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

from rcbench.tasks import Task

EVENT_DAY = (datetime.now(timezone.utc) - timedelta(days=40)).date().isoformat()
BEFORE = (datetime.now(timezone.utc) - timedelta(days=60)).date().isoformat()     # a page from well before the game
OLD_DAY = (datetime.now(timezone.utc) - timedelta(days=400)).date().isoformat()
CUTOFF = (datetime.now(timezone.utc) - timedelta(days=500)).date().isoformat()   # before every test game


def make_task(cp="700", **kw) -> Task:
    base = dict(id=f"x2026/cp{cp}", event="x2026", event_title="Бегущий Город Икс 2026", event_date=EVENT_DAY, cp=cp,
                kind="riddle", place_label="Загадка", description=f"загадка номер {cp} про мост и фонарь",
                question="кодовое слово", answers=["Яма"],
                explanation=f"Загадан Выдуманный мост номер {cp} через реку Примерную у старой мельницы.",
                lat=52.5170, lon=13.4100, human_taken=30, human_teams=40)
    return Task(**{**base, **kw})


def use(name, **inp):
    return NS(type="tool_use", id=f"id_{name}", name=name, input=inp)


def submit(place="Выдуманный мост", onsite_answer="", reasoning="мост из загадки"):
    return use("submit_answer", place=place, reasoning=reasoning, onsite_answer=onsite_answer)


def reply(stop, content):
    return NS(stop_reason=stop, content=content, usage=NS(input_tokens=10, output_tokens=5))


class FakeClaude:
    """Replays scripted turns; a turn is (stop_reason, [blocks]) or an exception to raise."""

    def __init__(self, turns):
        self.turns, self.requests = list(turns), []
        self.messages = NS(create=self._create)

    def _create(self, **kw):
        self.requests.append(json.loads(json.dumps(kw)))   # a copy: the caller keeps appending to its list
        turn = self.turns.pop(0)
        if isinstance(turn, Exception):
            raise turn
        return reply(*turn)


class RoutedClaude:
    """Plays every role in an end-to-end run: the agent (one search, then an answer), the judge, and the
    leak check, which calls a page a leak when its title says so."""

    def __init__(self, verdict="correct", fail_agent_calls=()):
        self.agent_calls = self.judge_calls = self.guard_calls = 0
        self.verdict, self.fail_agent_calls = verdict, set(fail_agent_calls)
        self.messages = NS(create=self._create)

    def _create(self, **kw):
        from rcbench import guard
        if kw.get("system") == guard.PROMPT:
            self.guard_calls += 1
            pages = json.loads(kw["messages"][0]["content"])["pages"]
            text = json.dumps({"pages": [{"n": p["n"], "leak": "утечка" in (p["title"] or ""), "reason": "проверено"}
                                         for p in pages]}, ensure_ascii=False)
            return reply("end_turn", [NS(type="text", text=text)])
        if "format" in kw.get("output_config", {}):
            self.judge_calls += 1
            text = json.dumps({"comment": "то же место", "place": self.verdict, "reasoning": "matches",
                               "knows_answer": False}, ensure_ascii=False)
            return reply("end_turn", [NS(type="text", text=text)])
        self.agent_calls += 1
        if self.agent_calls in self.fail_agent_calls:
            import anthropic
            import httpx2
            response = httpx2.Response(500, request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages"))
            raise anthropic.InternalServerError("upstream down", response=response, body=None)
        searched = len(kw["messages"]) > 1
        can_search = any(t["name"] == "web_search" for t in kw["tools"])
        if can_search and not searched:
            return reply("tool_use", [use("web_search", queries=["мост фонарь"])])
        return reply("tool_use", [submit()])


class FakeTM:
    deny = ("runcity.org",)
    last_from_cache = False
    page_date = BEFORE

    def __init__(self, snapshot=None, fail=None, published_before=None):
        self.snapshot_as_of, self.fail, self.calls = snapshot, fail, 0
        self.published_before, self.read_only = published_before, None

    def _call(self):
        self.calls += 1
        if self.fail:
            raise self.fail

    def search(self, queries):
        self._call()
        return [{"title": "t", "url": "https://example.org", "snippet": "s", "date": self.page_date}]

    def read(self, urls, only=None):
        self._call()
        self.read_only = only
        return [{"url": u, "status": "ok", "title": "t", "markdown": "отчёт об игре Бегущий город"} for u in urls]


class FakePerplexity:
    def __init__(self, fail=None):
        self.search_calls, self.context_calls, self.fail = [], [], fail
        self.search = NS(create=self._search)
        self.context = NS(create=self._context)

    def _search(self, **kw):
        self.search_calls.append(kw)
        if self.fail:
            raise self.fail
        return NS(results=[NS(title="ok", url="https://example.org/a", snippet="s", date="2026-01-01", last_updated="2026-02-01"),
                           NS(title="leak", url="https://forum.runcity.org/t/1", snippet="answer", date=None),
                           NS(title="channel", url="https://t.me/s/runcity_official/347", snippet="answer", date="2025-01-01"),
                           NS(title="undated", url="https://example.org/undated", snippet="s", date=None),
                           NS(title="late", url="https://example.org/late", snippet="s", date="2099-01-01")])

    def _context(self, **kw):
        self.context_calls.append(kw)
        if self.fail:
            raise self.fail
        return NS(results=[NS(url=u, status=NS(type="ok"), metadata=NS(title="t"), markdown="x" * 50) for u in kw["urls"]])


class ApiError(Exception):
    """Shaped like the SDKs' status errors: the wrapper only looks at `status_code`."""

    def __init__(self, status_code):
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code
