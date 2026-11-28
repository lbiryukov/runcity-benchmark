import asyncio
import json
import sys
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest

from rcbench.subscription import Session, ToolError, finish_run, start_run
from rcbench.tasks import Task, save_tasks

DAY = (datetime.now(timezone.utc) - timedelta(days=40)).date().isoformat()


def task(cp, **kw):
    base = dict(id=f"x2026/cp{cp}", event="x2026", event_title="Бегущий Город Икс 2026", event_date=DAY, cp=str(cp),
                kind="riddle", place_label="Загадка", description=f"загадка {cp}", question="номер", answers=["42"],
                explanation="СЕКРЕТНАЯ ОТГАДКА", lat=52.5170, lon=13.4100)
    return Task(**{**base, **kw})


class FakePerplexity:
    def __init__(self):
        self.calls = []
        self.search = NS(create=self._search)
        self.context = NS(create=self._context)

    def _search(self, **kw):
        self.calls.append(kw)
        return NS(results=[NS(title="t", url="https://example.org/a", snippet="s", date=DAY)])

    def _context(self, **kw):
        self.calls.append(kw)
        return NS(results=[NS(url=u, status=NS(type="ok"), metadata=NS(title="t"), markdown="text") for u in kw["urls"]])


@pytest.fixture
def home(tmp_path):
    tasks = [task(700), task(701, image_urls=["https://img.runcity.org/x.jpg"]), task(702, has_video=True),
             task(703), task(101, kind="address")]
    save_tasks(tasks, tmp_path / "data" / "tasks" / "x2026.jsonl")
    return tmp_path


def open_run(home, mode="snapshot", **kw):
    return start_run(home, [home / "data" / "tasks" / "x2026.jsonl"], mode, "sonnet", **kw)


def test_run_takes_text_riddles_only(home):
    run = open_run(home)
    assert run["task_ids"] == ["x2026/cp700", "x2026/cp703"]
    assert run["skipped"] == {"video": 1, "photo": 1}


def test_get_task_never_exposes_the_answer(home):
    open_run(home)
    got = Session(home).call("get_task", "x2026/cp700")
    assert got["checkpoint_text"] == "загадка 700" and got["search_calls_allowed"] == 6
    text = json.dumps(got, ensure_ascii=False)
    assert "СЕКРЕТНАЯ" not in text and "42" not in text and "52.517" not in text


def test_snapshot_search_uses_the_day_before_the_game(home):
    open_run(home)
    fake = FakePerplexity()
    Session(home, client=fake).call("web_search", "x2026/cp700", queries=["q"])
    snap = fake.calls[0]["snapshot_as_of"]
    assert (datetime.fromisoformat(DAY).date() - snap.date()).days == 1
    assert fake.calls[0]["search_domain_filter"] == ["-runcity.org"]


def test_closed_mode_has_no_web(home):
    open_run(home, mode="closed")
    fake = FakePerplexity()
    s = Session(home, client=fake)
    assert s.call("get_task", "x2026/cp700")["search_calls_allowed"] == 0
    for tool, args in (("web_search", {"queries": ["q"]}), ("read_pages", {"urls": ["https://example.org"]})):
        with pytest.raises(ToolError):
            s.call(tool, "x2026/cp700", **args)
    assert not fake.calls


def test_per_task_budget_and_unknown_ids(home):
    open_run(home, max_searches=1)
    s = Session(home, client=FakePerplexity())
    s.call("web_search", "x2026/cp700", queries=["a"])
    with pytest.raises(ToolError, match="No web_search calls left"):
        s.call("web_search", "x2026/cp700", queries=["b"])
    s.call("web_search", "x2026/cp703", queries=["a"])          # the budget is per task
    for bad in ("x2026/cp701", "x2026/cp101", "y/cp1"):          # photo riddle, address point, foreign id
        with pytest.raises(ToolError, match="unknown task id"):
            s.call("get_task", bad)


def test_answer_is_recorded_once_and_graded_from_the_log(home):
    open_run(home)
    s = Session(home, client=FakePerplexity())
    s.call("get_task", "x2026/cp700")
    s.call("web_search", "x2026/cp700", queries=["q"])
    with pytest.raises(ToolError):
        s.call("submit_answer", "x2026/cp700", place="p", lat=952.0, lon=13.0)
    assert s.call("submit_answer", "x2026/cp700", place="мост", lat=52.5171, lon=13.4101) == "recorded"
    with pytest.raises(ToolError, match="already recorded"):
        s.call("submit_answer", "x2026/cp700", place="другое", lat=0.0, lon=0.0)

    path, rows = finish_run(home)
    done, untouched = rows
    assert done["status"] == "answered" and done["hit_100"] and done["searches"] == 1 and done["model"] == "sonnet"
    assert [c["tool"] for c in done["transcript"]] == ["get_task", "web_search", "submit_answer", "submit_answer", "submit_answer"]
    assert untouched["status"] == "not_started" and untouched["distance_m"] is None
    assert len(path.read_text(encoding="utf-8").splitlines()) == 2


def test_server_over_stdio(home):
    """The real server process: tool list, a call that works, a call that is refused."""
    from mcp import ClientSession, StdioServerParameters, stdio_client

    open_run(home, mode="closed")

    async def go():
        params = StdioServerParameters(command=sys.executable, args=["-m", "rcbench.mcp_server"],
                                       env={"RCBENCH_HOME": str(home)})
        async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
            await client.initialize()
            names = sorted(t.name for t in (await client.list_tools()).tools)
            task_result = await client.call_tool("get_task", {"task_id": "x2026/cp700"})
            refused = await client.call_tool("web_search", {"task_id": "x2026/cp700", "queries": ["q"]})
            return names, task_result, refused

    names, task_result, refused = asyncio.run(go())
    assert names == ["get_task", "read_pages", "submit_answer", "web_search"]
    assert "загадка 700" in task_result.content[0].text and not task_result.is_error
    assert refused.is_error and "no web access" in refused.content[0].text
