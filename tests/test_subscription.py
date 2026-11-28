import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest

from rcbench import grade as G
from rcbench.subscription import Session, ToolError, finish_run, start_run, status
from rcbench.tasks import Task, save_tasks

DAY = (datetime.now(timezone.utc) - timedelta(days=40)).date().isoformat()
C, S = "closed/x2026/cp700", "snapshot/x2026/cp700"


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


def open_run(home, **kw):
    return start_run(home, [home / "data" / "tasks" / "x2026.jsonl"], "sonnet", **kw)


def answer(s, sid, **kw):
    return s.call("submit_answer", sid, **{"place": "мост у дома 5", "reasoning": "игра слов", **kw})


def test_run_has_the_same_text_riddles_in_every_arm(home):
    run = open_run(home)
    assert run["task_ids"] == ["x2026/cp700", "x2026/cp703"] and run["skipped"] == {"video": 1, "photo": 1}
    assert run["solver_ids"] == [C, "closed/x2026/cp703", S, "snapshot/x2026/cp703"]


def test_get_task_never_exposes_the_key(home):
    open_run(home)
    got = Session(home).call("get_task", S)
    assert got["checkpoint_text"] == "загадка 700" and got["search_calls_allowed"] == 6 and got["task_id"] == S
    text = json.dumps(got, ensure_ascii=False)
    assert "СЕКРЕТНАЯ" not in text and "42" not in text and "52.517" not in text


def test_the_arm_in_the_id_decides_the_web(home):
    open_run(home)
    fake = FakePerplexity()
    s = Session(home, client=fake)
    assert s.call("get_task", C)["search_calls_allowed"] == 0
    for tool, args in (("web_search", {"queries": ["q"]}), ("read_pages", {"urls": ["https://example.org"]})):
        with pytest.raises(ToolError, match="no web access"):
            s.call(tool, C, **args)
    assert not fake.calls
    s.call("web_search", S, queries=["q"])
    assert (datetime.fromisoformat(DAY).date() - fake.calls[0]["snapshot_as_of"].date()).days == 1
    assert fake.calls[0]["search_domain_filter"] == ["-runcity.org"]


def test_per_task_budget_and_unknown_ids(home):
    open_run(home, max_searches=1)
    s = Session(home, client=FakePerplexity())
    s.call("web_search", S, queries=["a"])
    with pytest.raises(ToolError, match="No web_search calls left"):
        s.call("web_search", S, queries=["b"])
    s.call("web_search", "snapshot/x2026/cp703", queries=["a"])            # the budget is per id
    for bad in ("x2026/cp700", "snapshot/x2026/cp701", "live/x2026/cp700", "snapshot/y/cp1"):
        with pytest.raises(ToolError, match="unknown id"):
            s.call("get_task", bad)


def test_answer_needs_place_and_reasoning_and_is_recorded_once(home):
    open_run(home)
    s = Session(home)
    for bad in ({"reasoning": " "}, {"lat": 52.0}, {"lat": 952.0, "lon": 13.0}):
        with pytest.raises(ToolError):
            answer(s, C, **bad)
    assert answer(s, C) == "recorded"                                       # coordinates are optional
    with pytest.raises(ToolError, match="already recorded"):
        answer(s, C)


def test_judge_sees_the_key_and_the_trail_and_verdict_is_recorded_once(home):
    open_run(home)
    s = Session(home, client=FakePerplexity())
    with pytest.raises(ToolError, match="nothing to judge"):
        s.get_case(S)
    s.call("web_search", S, queries=["мост"])
    answer(s, S, lat=52.5171, lon=13.4101)
    case = s.get_case(S)
    assert case["key"] == {"organisers_explanation": "СЕКРЕТНАЯ ОТГАДКА", "checkpoint_coordinates": [52.517, 13.41],
                           "on_site_answers": ["42"]}
    assert case["solver_had_web"] and case["solver"]["reasoning"] == "игра слов"
    assert case["solver"]["distance_to_checkpoint_m"] < 20
    assert case["solver"]["web_trail"] == [{"tool": "web_search", "input": {"queries": ["мост"]},
                                            "results": [{"title": "t", "url": "https://example.org/a"}]}]
    assert "model" not in json.dumps(case)                                  # the judge is blind to the model
    with pytest.raises(ToolError, match="place must be one of"):
        s.submit_verdict(S, "almost", "matches", False, "к")
    assert s.submit_verdict(S, "correct", "matches", False, "верно") == "recorded"
    with pytest.raises(ToolError, match="already recorded"):
        s.submit_verdict(S, "wrong", "none", True, "к")


def test_status_and_results(home):
    open_run(home)
    s = Session(home, client=FakePerplexity())
    assert len(status(home)["to_solve"]) == 4 and status(home)["to_judge"] == []
    answer(s, C)
    s.call("get_task", S)
    answer(s, S, lat=52.5171, lon=13.4101)
    assert status(home) == {"to_solve": ["closed/x2026/cp703", "snapshot/x2026/cp703"], "to_judge": [C, S]}
    s.submit_verdict(C, "partial", "different", True, "к")
    s.submit_verdict(S, "correct", "matches", False, "к")
    assert status(home)["to_judge"] == []

    path, rows = finish_run(home, home / "no-transcripts")
    by_id = {r["solver_id"]: r for r in rows}
    assert by_id[C]["status"] == "judged" and by_id[C]["mode"] == "closed" and by_id[C]["distance_m"] is None
    assert by_id[S]["verdict"]["place"] == "correct" and by_id[S]["distance_m"] < 20 and by_id[S]["task_id"] == "x2026/cp700"
    assert by_id["closed/x2026/cp703"]["status"] == "not_started"
    assert len(path.read_text(encoding="utf-8").splitlines()) == 4

    closed, snap = G.summarize(rows)
    assert (closed["mode"], closed["tasks"], closed["answered"], closed["judged"]) == ("closed", 2, 1, 1)
    assert (closed["place_correct"], closed["place_partial"], closed["knows_answer"]) == (0.0, 0.5, 1)
    assert (snap["place_correct"], snap["reasoning_matches"]) == (0.5, 0.5) and snap["median_m"] < 20


def stdio(module, home, calls):
    from mcp import ClientSession, StdioServerParameters, stdio_client

    async def go():
        params = StdioServerParameters(command=sys.executable, args=["-m", module], env={"RCBENCH_HOME": str(home)})
        async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
            await client.initialize()
            names = sorted(t.name for t in (await client.list_tools()).tools)
            return names, [await client.call_tool(name, args) for name, args in calls]

    return asyncio.run(go())


def test_the_two_servers_over_stdio(home):
    """The real server processes. The solver's server must not offer the judge's tools."""
    open_run(home)
    names, (got, refused, done) = stdio("rcbench.mcp_server", home, [
        ("get_task", {"task_id": C}),
        ("web_search", {"task_id": C, "queries": ["q"]}),
        ("submit_answer", {"task_id": C, "place": "мост", "reasoning": "игра слов"}),
    ])
    assert names == ["get_task", "read_pages", "submit_answer", "web_search"]
    assert "загадка 700" in got.content[0].text and not got.is_error
    assert refused.is_error and "no web access" in refused.content[0].text
    assert done.content[0].text == "recorded"

    names, (case, bad, verdict) = stdio("rcbench.judge_server", home, [
        ("get_case", {"case_id": C}),
        ("submit_verdict", {"case_id": C, "place": "almost", "reasoning": "matches", "knows_answer": False, "comment": "к"}),
        ("submit_verdict", {"case_id": C, "place": "correct", "reasoning": "matches", "knows_answer": False, "comment": "к"}),
    ])
    assert names == ["get_case", "submit_verdict"]
    assert "СЕКРЕТНАЯ ОТГАДКА" in case.content[0].text
    assert bad.is_error and verdict.content[0].text == "recorded"


def write_transcript(root, agent_id, prompt, model, tools):
    path = root / "proj" / "sess" / "subagents" / f"agent-{agent_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [{"type": "user", "message": {"role": "user", "content": prompt}}]
    for tool in tools:
        lines.append({"type": "assistant", "message": {"role": "assistant", "model": model, "content": [
            {"type": "thinking", "thinking": ""}, {"type": "tool_use", "name": tool, "input": {}}]}})
    path.write_text("\n".join(json.dumps(x) for x in lines) + "\n{broken", encoding="utf-8")


def test_transcripts_are_kept_and_foreign_tools_are_flagged(home, tmp_path):
    root = tmp_path / "claude-projects"
    write_transcript(root, "old", f"Task id: {C}", "claude-sonnet-5-5", ["Bash"])       # before the run: ignored
    open_run(home)
    s = Session(home)
    answer(s, C)
    answer(s, S)
    s.submit_verdict(C, "correct", "matches", False, "к")
    write_transcript(root, "a1", f"Task id: {C}", "claude-sonnet-5-5", ["mcp__rcbench__get_task", "mcp__rcbench__submit_answer"])
    write_transcript(root, "a2", f"Case id: {C}", "claude-opus-5-5", ["mcp__rcjudge__get_case", "mcp__rcjudge__submit_verdict"])
    write_transcript(root, "a3", f"Task id: {S}", "claude-haiku-5-5", ["mcp__rcbench__get_task", "Bash", "SubagentHandback"])
    import os, time
    past = time.time() - 3600
    os.utime(root / "proj" / "sess" / "subagents" / "agent-old.jsonl", (past, past))

    path, rows = finish_run(home, root)
    by_id = {r["solver_id"]: r for r in rows}
    clean, dirty = by_id[C], by_id[S]
    assert clean["flags"] == [] and clean["trace"]["solver"]["models"] == ["claude-sonnet-5-5"]
    assert clean["trace"]["judge"]["tools"] == ["mcp__rcjudge__get_case", "mcp__rcjudge__submit_verdict"]
    kept = path.parent / clean["trace"]["solver"]["transcript"]
    assert kept.exists() and "mcp__rcbench__submit_answer" in kept.read_text(encoding="utf-8")
    assert dirty["flags"] == ["solver called a tool outside the benchmark: Bash",
                              "solver ran on claude-haiku-5-5, the run is labelled sonnet"]
    assert dirty["trace"]["judge"] is None and by_id["closed/x2026/cp703"]["trace"] == {"solver": None, "judge": None}
