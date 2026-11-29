import asyncio
import json
import sys
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest

from fakes import ApiError
from rcbench import grade as G
from rcbench import manifest as M
from rcbench.errors import PauseRun
from rcbench.subscription import (Session, ToolError, finish_run, mark_infra, resume_run, solver_agent, start_run,
                                  status)
from rcbench.tasks import Task, save_tasks
from rcbench.timemachine import Quota

DAY = (datetime.now(timezone.utc) - timedelta(days=40)).date().isoformat()
TOWER = "Загадана Часовая башня на Ратушной площади, построенная в 1900 году."


def task(cp, **kw):
    base = dict(id=f"x2026/cp{cp}", event="x2026", event_title="Бегущий Город Икс 2026", event_date=DAY, cp=str(cp),
                kind="riddle", place_label="Загадка", description=f"загадка {cp}", question="номер", answers=["Яма"],
                explanation=f"СЕКРЕТНАЯ ОТГАДКА {cp}", lat=52.5170, lon=13.4100, human_taken=3, human_teams=4)
    return Task(**{**base, **kw})


class FakePerplexity:
    def __init__(self, fail=None):
        self.calls, self.fail = [], fail
        self.search = NS(create=self._search)
        self.context = NS(create=self._context)

    def _search(self, **kw):
        self.calls.append(kw)
        if self.fail:
            raise self.fail
        early = (datetime.fromisoformat(DAY) - timedelta(days=30)).date().isoformat()
        return NS(results=[NS(title="t", url="https://example.org/a", snippet="s", date=early, last_updated=DAY)])

    def _context(self, **kw):
        self.calls.append(kw)
        return NS(results=[NS(url=u, status=NS(type="ok"), metadata=NS(title="t"), markdown="text") for u in kw["urls"]])


@pytest.fixture
def home(tmp_path):
    tasks = [task(700), task(701, image_urls=["https://img.runcity.org/x.jpg"], media=["image"]),
             task(702, media=["video"]), task(703, explanation=TOWER),
             task(704, explanation=TOWER),                                 # the same solution again: a duplicate
             task(101, kind="address")]
    save_tasks(tasks, tmp_path / "data" / "tasks" / "x2026.jsonl")
    return tmp_path


def open_run(home, model="sonnet", **kw):
    """A run without the leak check, so that no test reaches a real model; the tests of the check ask for it."""
    kw.setdefault("model_cutoff", (datetime.now(timezone.utc) - timedelta(days=500)).date().isoformat())
    return start_run(home, [home / "data" / "tasks" / "x2026.jsonl"], model, **{"guard_mode": "off", **kw})


def ids(run, cp=700):
    """The closed and the snapshot id of one riddle in this run."""
    return f"{run['run_id']}/closed/x2026/cp{cp}", f"{run['run_id']}/snapshot/x2026/cp{cp}"


def answer(s, sid, **kw):
    return s.call("submit_answer", sid, **{"place": "мост у дома 5", "reasoning": "игра слов", **kw})


def test_run_has_the_same_text_riddles_in_every_arm(home):
    run = open_run(home)
    C, S = ids(run)
    assert run["task_ids"] == ["x2026/cp700", "x2026/cp703"]
    assert run["skipped"] == {"needs a picture": 1, "needs a video": 1, "duplicate of an earlier task": 1,
                              "address is given, no riddle": 1}
    assert run["solver_ids"] == [C, ids(run, 703)[0], S, ids(run, 703)[1]]
    assert C == f"{run['run_id']}/closed/x2026/cp700" and run["run_dir"] == f"runs/{run['run_id']}"   # the id names its run


def test_get_task_never_exposes_the_key(home):
    C, S = ids(open_run(home))
    got = Session(home).call("get_task", S)
    assert got["checkpoint_text"] == "загадка 700" and got["web_calls_allowed"] == 100 and got["task_id"] == S
    assert got["city"] == "Икс" and got["game"] == "Бегущий Город Икс 2026"       # the solver is told the city
    text = json.dumps(got, ensure_ascii=False)
    assert "СЕКРЕТНАЯ" not in text and "Яма" not in text and "52.517" not in text


def test_the_arm_in_the_id_decides_the_web(home):
    C, S = ids(open_run(home))
    fake = FakePerplexity()
    s = Session(home, client=fake)
    assert s.call("get_task", C)["web_calls_allowed"] == 0
    for tool, args in (("web_search", {"queries": ["q"]}), ("read_pages", {"urls": ["https://example.org"]})):
        with pytest.raises(ToolError, match="нет доступа в интернет"):
            s.call(tool, C, **args)
    assert not fake.calls
    s.call("web_search", S, queries=["q"])
    assert (datetime.fromisoformat(DAY).date() - fake.calls[0]["snapshot_as_of"].date()).days == 1
    assert fake.calls[0]["search_domain_filter"] == ["-runcity.org"]


def test_per_task_budget_and_unknown_ids(home):
    run = open_run(home, max_requests=2)
    C, S = ids(run)
    s = Session(home, client=FakePerplexity())
    s.call("web_search", S, queries=["a"])
    s.call("read_pages", S, urls=["https://example.org/a"])
    for tool, args in (("web_search", {"queries": ["b"]}), ("read_pages", {"urls": ["https://example.org/b"]})):
        with pytest.raises(ToolError, match="Веб-вызовы для этой задачи закончились"):      # one budget for searches and reads together
            s.call(tool, S, **args)
    s.call("web_search", ids(run, 703)[1], queries=["a"])                 # the budget is per id
    rid = run["run_id"]
    for bad in ("x2026/cp700", f"{rid}/snapshot/x2026/cp701", f"{rid}/live/x2026/cp700", f"{rid}/snapshot/y/cp1",
                f"{rid}/x2026/cp700", "no-such-run/closed/x2026/cp700", "../data/closed/x2026/cp700", ""):
        with pytest.raises(ToolError, match="неизвестный номер"):
            s.call("get_task", bad)


def test_answer_needs_place_and_reasoning_and_is_recorded_once(home):
    C, _ = ids(open_run(home))
    s = Session(home)
    for bad in ({"reasoning": " "}, {"place": ""}):
        with pytest.raises(ToolError):
            answer(s, C, **bad)
    with pytest.raises(TypeError):                                          # nobody is asked for coordinates
        answer(s, C, lat=52.0, lon=13.0)
    assert answer(s, C) == "recorded"
    with pytest.raises(ToolError, match="уже записан"):
        answer(s, C)


def test_judge_sees_the_key_and_the_trail_and_verdict_is_recorded_once(home):
    C, S = ids(open_run(home))
    s = Session(home, client=FakePerplexity())
    with pytest.raises(ToolError, match="судить нечего"):
        s.get_case(S)
    s.call("web_search", S, queries=["мост"])
    answer(s, S)
    case = s.get_case(S)
    assert case["key"] == {"organisers_explanation": "СЕКРЕТНАЯ ОТГАДКА 700", "on_site_answers": ["Яма"]}
    assert case["city"] == "Икс"                                            # and so is the judge
    assert case["solver_had_web"] and case["solver"]["reasoning"] == "игра слов"
    text = json.dumps(case, ensure_ascii=False)                              # the verdict cannot lean on the map:
    assert "52.51" not in text and "13.41" not in text and "distance" not in text
    assert case["solver"]["web_trail"] == [{"tool": "web_search", "input": {"queries": ["мост"]},
                                            "results": [{"title": "t", "url": "https://example.org/a"}]}]
    assert "model" not in json.dumps(case)                                  # the judge is blind to the model
    with pytest.raises(ToolError, match="place должно быть одним из"):
        s.submit_verdict(S, "almost", "matches", False, "к")
    assert s.submit_verdict(S, "correct", "matches", False, "верно") == "recorded"
    with pytest.raises(ToolError, match="уже записан"):
        s.submit_verdict(S, "wrong", "none", True, "к")


def test_status_and_results(home):
    run = open_run(home)
    C, S = ids(run)
    C3, S3 = ids(run, 703)
    s = Session(home, client=FakePerplexity())
    assert len(status(home)["to_solve"]) == 4 and status(home)["to_judge"] == []
    answer(s, C)
    s.call("get_task", S)
    s.call("web_search", S, queries=["мост"])
    s.call("read_pages", S, urls=["https://example.org/a"])
    answer(s, S)
    assert status(home) == {"paused": None, "to_solve": [C3, S3], "to_retry": [], "to_judge": [C, S]}
    s.submit_verdict(C, "partial", "different", True, "к")
    s.submit_verdict(S, "correct", "matches", False, "к")
    assert status(home)["to_judge"] == []

    path, rows = finish_run(home, home / "no-transcripts")
    by_id = {r["solver_id"]: r for r in rows}
    assert by_id[C]["status"] == "judged" and by_id[C]["mode"] == "closed" and "distance_m" not in by_id[C]
    assert by_id[S]["verdict"]["place"] == "correct" and by_id[S]["task_id"] == "x2026/cp700"
    assert by_id[C3]["status"] == "not_started"
    assert len(path.read_text(encoding="utf-8").splitlines()) == 4
    # the files of an id sit in its run under the arm and the task; the row points at the call log and keeps
    # what was asked and what came back by address and date, not the page text
    assert by_id[S]["calls"] == "calls/snapshot_x2026_cp700.jsonl" and (path.parent / by_id[S]["calls"]).exists()
    steps = by_id[S]["transcript"]
    assert [x["tool"] for x in steps] == ["get_task", "web_search", "read_pages", "submit_answer"]
    assert steps[1]["results"][0]["url"] == "https://example.org/a" and steps[1]["signs"] == []
    assert "text" not in json.dumps(steps[2]) and "загадка" not in json.dumps(steps, ensure_ascii=False)
    assert (by_id[S]["searches"], by_id[S]["reads"], by_id[S]["effort"]) == (1, 1, "xhigh")
    assert by_id[S]["seconds"] is not None and by_id[S]["output_tokens"] is None      # the tool log has the time only

    assert by_id[S]["human_rate"] == 0.75 and by_id[S]["run_id"] and by_id[S]["config_sha"]

    closed, snap = G.summarize(rows)                      # a solver that never started is not a failed riddle
    assert (closed["mode"], closed["tasks"], closed["infra"], closed["graded"]) == ("closed", 2, 1, 1)
    assert (closed["place_correct"], closed["place_partial"], closed["knows_answer"]) == (0.0, 1.0, 1)
    assert (snap["place_correct"], snap["reasoning_matches"], snap["effort"]) == (1.0, 1.0, "xhigh")
    assert snap["human"] == 0.75


def test_two_runs_open_at_once_do_not_mix(home):
    """A tool call belongs to the run its id names, whichever run was opened or resumed last."""
    first, second = open_run(home, model="sonnet"), open_run(home, model="haiku")
    assert json.loads((home / "data" / "run.json").read_text())["run_dir"] == second["run_dir"]
    C1, S1 = ids(first)
    C2, _ = ids(second)
    s = Session(home, client=FakePerplexity())
    answer(s, C1, place="ответ первого прогона")
    s.call("web_search", S1, queries=["q"])
    assert s.get_case(C1)["solver"]["place"] == "ответ первого прогона"
    with pytest.raises(ToolError, match="судить нечего"):                # the same riddle in the other run is untouched
        s.get_case(C2)
    s.submit_verdict(C1, "wrong", "none", False, "к")
    for run, done in ((first, True), (second, False)):
        folder = home / run["run_dir"]
        assert (folder / "answers" / "closed_x2026_cp700.json").exists() is done
        assert (folder / "verdicts" / "closed_x2026_cp700.json").exists() is done
        assert (folder / "calls" / "snapshot_x2026_cp700.jsonl").exists() is done
    # commands name their run; without a name they mean the one opened last
    assert status(home, first["run_dir"])["to_solve"] == [ids(first, 703)[0], ids(first, 703)[1]]
    assert len(status(home)["to_solve"]) == 4
    _, rows = finish_run(home, home / "none", first["run_dir"])
    assert {r["run_id"] for r in rows} == {first["run_id"]} and rows[0]["verdict"]["place"] == "wrong"
    assert not (home / second["run_dir"] / "results.jsonl").exists()
    mark_infra(home, S1, "the session died")                                # the id is enough to find the run
    assert status(home, first["run_dir"])["to_retry"] == [S1] and status(home)["to_retry"] == []


def test_an_id_from_before_ids_carried_the_run_still_works(home):
    run = open_run(home)
    old = ["closed/x2026/cp700", "snapshot/x2026/cp700"]
    path = home / run["run_dir"] / "run.json"
    path.write_text(json.dumps({**run, "solver_ids": old}), encoding="utf-8")
    s = Session(home)
    assert answer(s, old[0]) == "recorded" and status(home)["to_judge"] == [old[0]]
    assert (home / run["run_dir"] / "answers" / "closed_x2026_cp700.json").exists()


def test_an_offline_run_needs_no_web_and_names_the_agent_without_web_tools(home):
    run = open_run(home, arms=("closed",))
    assert run["arms"] == ["closed"] and all("/closed/" in i for i in run["solver_ids"])
    assert not (home / "data" / "quota.json").exists()
    C, S = ids(run)
    assert solver_agent(C) == "riddle-solver-offline" and solver_agent(S) == "riddle-solver"
    s = Session(home, client=FakePerplexity(fail=AssertionError("the web must not be touched")))
    assert "нет доступа в интернет" in s.call("get_task", C)["web"] and answer(s, C) == "recorded"
    with pytest.raises(ToolError, match="неизвестный номер"):                       # a run without the arm has no such id
        s.call("web_search", S, queries=["q"])


def test_the_dated_arm_searches_by_publication_date_and_spends_no_time_machine_quota(home):
    run = open_run(home, arms=("closed", "dated"), quota=0)                 # not one Time Machine request to spend
    D = f"{run['run_id']}/dated/x2026/cp700"
    fake = FakePerplexity()
    s = Session(home, client=fake)
    cutoff = datetime.fromisoformat(DAY).date() - timedelta(days=1)
    assert f"опубликованные раньше {cutoff.isoformat()}" in s.call("get_task", D)["web"]
    with pytest.raises(ToolError, match="неизвестный номер"):
        s.call("get_task", f"{run['run_id']}/snapshot/x2026/cp700")
    out = s.call("read_pages", D, urls=["https://example.org/a"])           # not found by a search yet
    assert out[0]["status"] == "not_in_your_search_results" and not fake.calls
    assert [r["url"] for r in s.call("web_search", D, queries=["q"])] == ["https://example.org/a"]
    sent = fake.calls[0]
    assert sent["search_before_date_filter"] == f"{cutoff - timedelta(days=1):%m/%d/%Y}" and "snapshot_as_of" not in sent
    assert sent["search_domain_filter"] == ["-runcity.org"]
    out = s.call("read_pages", D, urls=["https://example.org/a", "https://example.org/b"])
    assert {p["url"]: p["status"] for p in out} == {"https://example.org/a": "ok",
                                                   "https://example.org/b": "not_in_your_search_results"}
    assert fake.calls[1]["urls"] == ["https://example.org/a"] and "snapshot_as_of" not in fake.calls[1]
    assert not (home / "data" / "quota.json").exists()
    answer(s, D)
    _, rows = finish_run(home, home / "none")
    row = {r["solver_id"]: r for r in rows}[D]
    assert (row["mode"], row["snapshot"], row["searches"], row["reads"]) == ("dated", cutoff.isoformat(), 1, 2)
    assert row["transcript"][2]["dropped_by_date"] == 0 and row["transcript"][2]["results"][0]["last_updated"] == DAY


def test_wikipedia_is_read_by_address_in_the_dated_arm(home):
    run = open_run(home, arms=("dated",))
    D = f"{run['run_id']}/dated/x2026/cp700"
    fake = FakePerplexity()
    s = Session(home, client=fake)
    assert "Википедия" in s.call("get_task", D)["web"]
    out = s.call("read_pages", D, urls=["https://ru.wikipedia.org/wiki/Казань", "https://example.org/blog"])
    assert {p["url"]: p["status"] for p in out} == {"https://ru.wikipedia.org/wiki/Казань": "ok",
                                                   "https://example.org/blog": "not_in_your_search_results"}
    assert fake.calls[0]["urls"] == ["https://ru.wikipedia.org/wiki/Казань"]


def test_the_web_ends_at_least_a_day_before_the_game(home, monkeypatch):
    monkeypatch.setattr(M, "notify", lambda url, text: None)
    game = datetime.fromisoformat(DAY).date()
    for margin in (0, -2):
        with pytest.raises(ValueError, match="at least 1 day before the game"):
            open_run(home, margin_days=margin)
    run = open_run(home, arms=("closed", "dated", "snapshot"))
    rid = run["run_id"]
    D, S = f"{rid}/dated/x2026/cp700", f"{rid}/snapshot/x2026/cp700"
    s = Session(home, client=FakePerplexity())
    for sid in (D, S):
        s.call("web_search", sid, queries=["q"])
        s.call("read_pages", sid, urls=["https://example.org/a"])
        answer(s, sid)
    _, rows = finish_run(home, home / "none")
    by_id = {r["solver_id"]: r for r in rows}
    for sid in (D, S):
        row = by_id[sid]
        # each row says where the web ended and when the game was; each web call says what it was limited to
        assert row["game_date"] == DAY and row["snapshot"] == (game - timedelta(days=1)).isoformat()
        assert [x.get("cutoff") for x in row["transcript"]] == [row["snapshot"], row["snapshot"], None]
        assert row["transcript"][0]["dropped_by_date"] == 0 and row["flags"] == [] and row["status"] == "answered"
    assert by_id[f"{rid}/closed/x2026/cp700"]["snapshot"] is None

    # a call that was limited to the game's own day makes the task invalid, whatever the run's settings say
    log = home / run["run_dir"] / "calls" / "snapshot_x2026_cp700.jsonl"
    lines = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
    lines[0]["cutoff"] = DAY
    log.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n", encoding="utf-8")
    _, rows = finish_run(home, home / "none")
    bad = {r["solver_id"]: r for r in rows}[S]
    assert bad["flags"] == [f"the web cutoff {DAY} is not at least one day before the game ({DAY})"]
    assert bad["status"] == "invalid"

    # a run whose settings were changed to cut the web off on the day of the game stops instead of searching
    path = home / run["run_dir"] / "run.json"
    path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), "margin_days": 0}), encoding="utf-8")
    fake = FakePerplexity()
    s = Session(home, client=fake)
    with pytest.raises(ToolError, match="не сдавай ответ"):
        s.call("web_search", f"{rid}/dated/x2026/cp703", queries=["q"])
    assert not fake.calls and "at least 1 day before the game" in status(home)["paused"]


def test_the_dated_arm_takes_games_older_than_the_snapshot_window(home):
    old = (datetime.now(timezone.utc) - timedelta(days=400)).date().isoformat()
    save_tasks([task(700, event_date=old)], home / "data" / "tasks" / "x2026.jsonl")
    assert open_run(home, arms=("closed", "dated"))["task_ids"] == ["x2026/cp700"]


def stdio(module, home, calls):
    """Start a real server process, list its tools and make the calls. Returns (tools by name, results)."""
    from mcp import ClientSession, StdioServerParameters, stdio_client

    async def go():
        params = StdioServerParameters(command=sys.executable, args=["-m", module], env={"RCBENCH_HOME": str(home)})
        # the server's stderr goes to the real one: the library's default is whatever sys.stderr was at import
        async with stdio_client(params, errlog=sys.__stderr__) as (read, write), ClientSession(read, write) as client:
            await client.initialize()
            tools = {t.name: t for t in (await client.list_tools()).tools}
            return tools, [await client.call_tool(name, args) for name, args in calls]

    return asyncio.run(go())


def test_the_two_servers_over_stdio(home):
    """The real server processes. The solver's server must not offer the judge's tools."""
    C, _ = ids(open_run(home))
    names, (got, refused, done) = stdio("rcbench.mcp_server", home, [
        ("get_task", {"task_id": C}),
        ("web_search", {"task_id": C, "queries": ["q"]}),
        ("submit_answer", {"task_id": C, "place": "мост", "reasoning": "игра слов"}),
    ])
    assert sorted(names) == ["get_task", "read_pages", "submit_answer", "web_search"]
    assert "загадка 700" in got.content[0].text and not got.is_error
    assert refused.is_error and "нет доступа в интернет" in refused.content[0].text
    assert done.content[0].text == "recorded"

    names, (case, bad, verdict) = stdio("rcbench.judge_server", home, [
        ("get_case", {"case_id": C}),
        ("submit_verdict", {"case_id": C, "place": "almost", "reasoning": "matches", "knows_answer": False, "comment": "к"}),
        ("submit_verdict", {"case_id": C, "place": "correct", "reasoning": "matches", "knows_answer": False, "comment": "к"}),
    ])
    assert sorted(names) == ["get_case", "submit_verdict"]
    assert "СЕКРЕТНАЯ ОТГАДКА" in case.content[0].text
    assert bad.is_error and verdict.content[0].text == "recorded"


def test_the_answer_tool_asks_for_no_coordinates(home):
    tool = stdio("rcbench.mcp_server", home, [])[0]["submit_answer"]
    assert set(tool.input_schema["properties"]) == {"task_id", "place", "reasoning", "onsite_answer"}
    assert "координат" not in tool.description and "догадку" in tool.description


SOLVER_TOOLS = ["mcp__rcbench__get_task", "mcp__rcbench__web_search", "mcp__rcbench__read_pages",
                "mcp__rcbench__submit_answer", "SubagentHandback"]


def write_transcript(root, agent_id, prompt, model, tools, effort="xhigh", offered=None, use_id=None):
    """A transcript shaped like the ones Claude Code writes: the harness's records around the conversation."""
    path = root / "proj" / "sess" / "subagents" / f"agent-{agent_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    own_id = use_id or prompt.split(": ", 1)[1]
    argument = "case_id" if prompt.startswith("Номер дела") else "task_id"
    noise = {"uuid": "u", "sessionId": "sess-1", "cwd": "/home/user/x", "version": "2.1.332", "gitBranch": "b"}
    lines = [{"type": "user", "timestamp": "2026-11-28T10:00:00.000Z", "message": {"role": "user", "content": prompt}, **noise},
             {"type": "attachment", "attachment": {"type": "mcp_instructions_delta", "addedBlocks": ["## Gmail " + "x" * 5000]}},
             {"type": "attachment", "attachment": {"type": "prompt_snapshot", "systemPrompt": ["You are solving"],
                                                   "tools": [{"name": n, "schema": {}} for n in offered or SOLVER_TOOLS]}}]
    for n, tool in enumerate(tools):
        usage = {"input_tokens": 2, "output_tokens": 100, "cache_read_input_tokens": 1000, "cache_creation_input_tokens": 50,
                 "output_tokens_details": {"thinking_tokens": 60}, "service_tier": "standard", "iterations": [{}]}
        turn = {"type": "assistant", "effort": effort, "perTurnEffort": effort, "attributionAgent": "riddle-solver",
                "serverClassifierRequest": "r", "requestId": "req", **noise}
        message = {"role": "assistant", "model": model, "id": f"msg_{n}", "stop_reason": "tool_use", "usage": usage}
        # one turn is written as two lines, a reasoning block and a tool call, each repeating the turn's token counts
        lines.append({**turn, "timestamp": f"2026-11-28T10:00:{10 * n + 5:02d}.000Z",
                      "message": {**message, "content": [{"type": "thinking", "thinking": "", "signature": "S" * 900}]}})
        lines.append({**turn, "timestamp": f"2026-11-28T10:00:{10 * n + 6:02d}.000Z", "wireToolInputs": {"t": {"a": 1}},
                      "message": {**message, "content": [{"type": "tool_use", "name": tool, "input": {argument: own_id}}]}})
        lines.append({"type": "user", "timestamp": f"2026-11-28T10:00:{10 * n + 9:02d}.000Z", "permissionDecision": {"d": 1},
                      "message": {"role": "user", "content": [{"type": "tool_result", "content": "страница целиком"}]}, **noise})
    path.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n{broken", encoding="utf-8")
    return path


def test_transcripts_are_kept_and_foreign_tools_are_flagged(home, tmp_path):
    root = tmp_path / "claude-projects"
    run = open_run(home)
    C, S = ids(run)
    s = Session(home)
    answer(s, C)
    answer(s, S)
    s.submit_verdict(C, "correct", "matches", False, "к")
    write_transcript(root, "a1", f"Номер задачи: {C}", "claude-sonnet-5-5", ["mcp__rcbench__get_task", "mcp__rcbench__submit_answer"])
    write_transcript(root, "a2", f"Номер дела: {C}", "claude-opus-5-5", ["mcp__rcjudge__get_case", "mcp__rcjudge__submit_verdict"],
                     effort="medium", offered=["mcp__rcjudge__get_case", "mcp__rcjudge__submit_verdict", "SubagentHandback"])
    write_transcript(root, "a3", f"Номер задачи: {S}", "claude-haiku-5-5", ["mcp__rcbench__get_task", "Bash", "SubagentHandback"],
                     effort="medium", offered=SOLVER_TOOLS + ["Bash", "WebSearch"])
    write_transcript(root, "a4", "Номер задачи: closed/x2026/cp703", "claude-sonnet-5-5", ["Bash"])   # another run's id: not ours

    path, rows = finish_run(home, root)
    by_id = {r["solver_id"]: r for r in rows}
    clean, dirty = by_id[C], by_id[S]
    assert clean["flags"] == [] and clean["trace"]["solver"]["models"] == ["claude-sonnet-5-5"]
    assert clean["trace"]["judge"]["tools"] == ["mcp__rcjudge__get_case", "mcp__rcjudge__submit_verdict"]
    assert clean["trace"]["solver"]["prompt"] == f"Номер задачи: {C}"            # the message each subagent was started with
    assert clean["trace"]["solver"]["tools_offered"] == SOLVER_TOOLS        # and the tools it was given
    assert dirty["flags"] == ["solver called a tool outside the benchmark: Bash",
                              "solver was offered a tool outside the benchmark: WebSearch",
                              "solver ran on claude-haiku-5-5, the run is labelled sonnet",
                              "solver ran at effort medium, the run is set to xhigh"]
    assert dirty["trace"]["judge"] is None and by_id[ids(run, 703)[0]]["trace"] == {"solver": None, "judge": None}
    # a solver that reached outside its tools fails the riddle, even if a judge were to call the place correct
    assert dirty["status"] == "invalid" and clean["status"] == "judged"
    dirty["verdict"] = {"place": "correct", "reasoning": "matches", "knows_answer": False}
    snap = [x for x in G.summarize(rows) if x["mode"] == "snapshot"][0]
    assert (snap["graded"], snap["place_correct"]) == (1, 0.0)


def test_effort_time_and_tokens_are_recorded_for_each_task(home, tmp_path):
    root = tmp_path / "claude-projects"
    run = open_run(home)
    C, _ = ids(run)
    assert run["effort"] == "xhigh" and run["config"]["effort"] == "xhigh"   # what the solvers are to be started with
    assert open_run(home, model="haiku", effort="high")["config_sha"] != run["config_sha"]
    with pytest.raises(ValueError, match="effort"):
        open_run(home, model="opus", effort="extreme")
    s = Session(home)
    answer(s, C)
    s.submit_verdict(C, "correct", "matches", False, "к")
    write_transcript(root, "a1", f"Номер задачи: {C}", "claude-sonnet-5-5", ["mcp__rcbench__get_task", "mcp__rcbench__submit_answer"])
    write_transcript(root, "a2", f"Номер дела: {C}", "claude-opus-5-5", ["mcp__rcjudge__get_case"], effort="medium")
    _, rows = finish_run(home, root, run["run_dir"])
    row = {r["solver_id"]: r for r in rows}[C]
    assert row["effort"] == "xhigh" and row["trace"]["solver"]["efforts"] == ["xhigh"]   # asked for, and what it ran at
    assert row["trace"]["judge"]["efforts"] == ["medium"]
    # two turns: each is counted once although it is written on two lines; the time runs from the prompt to the last line
    assert (row["turns"], row["input_tokens"], row["output_tokens"], row["thinking_tokens"]) == (2, 4, 200, 120)
    assert (row["cache_read_tokens"], row["cache_write_tokens"], row["seconds"]) == (2000, 100, 19.0)
    assert row["trace"]["judge"]["output_tokens"] == 100 and row["trace"]["judge"]["seconds"] == 9.0
    line = [x for x in G.summarize(rows) if x["mode"] == "closed"][0]
    assert (line["effort"], line["median_seconds"], line["mean_output_tokens"]) == ("xhigh", 19, 200)


def test_a_kept_transcript_is_the_conversation_without_the_harness_records(home, tmp_path):
    root = tmp_path / "claude-projects"
    run = open_run(home)
    C, S = ids(run)
    s = Session(home)
    answer(s, C)
    raw = write_transcript(root, "a1", f"Номер задачи: {C}", "claude-sonnet-5-5", ["mcp__rcbench__get_task", "mcp__rcbench__submit_answer"])
    path, rows = finish_run(home, root)
    kept = path.parent / rows[0]["trace"]["solver"]["transcript"]
    lines = [json.loads(x) for x in kept.read_text(encoding="utf-8").splitlines()]
    assert kept.stat().st_size < raw.stat().st_size / 3
    head = lines[0]
    assert head["type"] == "header" and head["tools_offered"] == SOLVER_TOOLS and head["left_out"] == {"attachments": 2}
    assert head["session"] == "sess-1" and head["claude_code"] == "2.1.332" and head["system_prompt_sha256"]
    text = kept.read_text(encoding="utf-8")
    for gone in ("Gmail", "signature", "sessionId", "wireToolInputs", "permissionDecision", "serverClassifierRequest", "cwd"):
        assert gone not in text.replace('"session"', "")
    # everything said and done is still there: the prompt, each call with its input, each result in full
    assert lines[1]["message"]["content"] == f"Номер задачи: {C}" and "страница целиком" in text
    calls = [b for x in lines[1:] for b in (x["message"]["content"] if isinstance(x["message"]["content"], list) else [])
             if b.get("type") == "tool_use"]
    assert [c["name"] for c in calls] == ["mcp__rcbench__get_task", "mcp__rcbench__submit_answer"]
    assert calls[0]["input"] == {"task_id": C} and lines[3]["effort"] == "xhigh" and lines[3]["timestamp"]
    assert lines[3]["message"]["usage"] == {"input_tokens": 2, "output_tokens": 100, "cache_read_input_tokens": 1000,
                                            "cache_creation_input_tokens": 50, "thinking_tokens": 60}

    # in a later session the source is gone; the copy in the run still says what the solver did and spent
    raw.unlink()
    _, rows = finish_run(home, root)
    solver = rows[0]["trace"]["solver"]
    assert solver["tools"] == ["mcp__rcbench__get_task", "mcp__rcbench__submit_answer"] and rows[0]["output_tokens"] == 200
    assert solver["tools_offered"] == SOLVER_TOOLS and rows[0]["seconds"] == 19.0 and rows[0]["flags"] == []

    # the raw file is kept on request
    write_transcript(root, "a5", f"Номер задачи: {S}", "claude-sonnet-5-5", ["mcp__rcbench__get_task"])
    path, rows = finish_run(home, root, full_transcripts=True)
    assert "Gmail" in (path.parent / rows[2]["trace"]["solver"]["transcript"]).read_text(encoding="utf-8")
    assert rows[2]["output_tokens"] == 100


def test_a_solver_that_uses_another_id_fails_the_riddle(home, tmp_path):
    """The arm is part of the id, so a closed solver calling the tools with the snapshot id would get the web."""
    root = tmp_path / "claude-projects"
    run = open_run(home)
    C, S = ids(run)
    s = Session(home)
    answer(s, C)
    s.submit_verdict(C, "correct", "matches", False, "к")
    write_transcript(root, "a1", f"Номер задачи: {C}", "claude-sonnet-5-5", ["mcp__rcbench__web_search"], use_id=S)
    _, rows = finish_run(home, root)
    row = {r["solver_id"]: r for r in rows}[C]
    assert row["flags"] == [f"solver used an id that is not its own: {S}"] and row["status"] == "invalid"
    assert [x for x in G.summarize(rows) if x["mode"] == "closed"][0]["place_correct"] == 0.0


def test_the_run_keeps_what_produced_it(home):
    run = open_run(home)
    kept = M.read(home / run["run_dir"])
    assert kept["status"] == "running" and kept["code"]["git_commit"] and kept["config_sha"] and kept["schema"] == 2
    assert kept["config"]["max_requests"] == 100 and kept["config"]["arms"] == ["closed", "snapshot"]
    assert kept["environment"]["packages"]["perplexityai"]
    assert list(kept["tasks"]["files"].values()) == [M.sha256_file(home / "data" / "tasks" / "x2026.jsonl")]
    assert kept["prompts"]["launch"] == {"solver": "Номер задачи: {id}", "judge": "Номер дела: {id}"}
    assert "Сдать окончательный ответ" in kept["prompts"]["tools"]["rcbench.submit_answer"]
    assert "Ты — фильтр" in kept["prompts"]["guard"]["prompt"]
    assert "**place**" in kept["prompts"]["judge_rubric"]
    assert json.loads((home / "data" / "run.json").read_text()) == {"run_dir": run["run_dir"]}   # only a pointer


def test_an_older_game_is_refused_in_every_arm(home):
    old = (datetime.now(timezone.utc) - timedelta(days=400)).date().isoformat()
    save_tasks([task(700, event_date=old)], home / "data" / "tasks" / "x2026.jsonl")
    for arms in (("closed", "snapshot"), ("closed",), ("dated", "snapshot")):
        with pytest.raises(ValueError, match="GUARDRAIL"):
            open_run(home, arms=arms)
    with pytest.raises(ValueError):
        open_run(home, arms=("closed", "snapshot"), allow_old_games=True)      # never with a snapshot arm
    assert open_run(home, arms=("closed",), allow_old_games=True)["task_ids"] == ["x2026/cp700"]


def test_a_game_from_before_the_model_cutoff_is_refused_in_every_arm(home):
    with pytest.raises(ValueError, match="cutoff is not given"):
        open_run(home, model_cutoff=None)
    for arms in (("closed", "snapshot"), ("closed",), ("live",)):
        with pytest.raises(ValueError, match="knowledge cutoff"):
            open_run(home, arms=arms, model_cutoff=DAY, allow_old_games=True)    # the game day itself is not after it
    day_before = (date.fromisoformat(DAY) - timedelta(days=1)).isoformat()
    run = open_run(home, model_cutoff=day_before)
    assert run["task_ids"] and run["config"]["model_cutoff"] == day_before


def test_a_spent_budget_pauses_the_run_and_the_task_is_not_scored(home, monkeypatch):
    notes = []
    monkeypatch.setattr(M, "notify", lambda url, text: notes.append(text))
    run = open_run(home, quota=1)
    C, S = ids(run)
    S3 = ids(run, 703)[1]
    s = Session(home, client=FakePerplexity())
    s.call("get_task", S)
    s.call("web_search", S, queries=["a"])                                 # the last request the account has
    with pytest.raises(ToolError, match="не сдавай ответ"):
        s.call("web_search", S, queries=["b"])
    state = status(home)
    assert "budget for search is spent" in state["paused"] and state["to_retry"] == [S]
    assert "paused" in notes[0] and "sub-resume" in notes[0] and len(notes) == 1
    with pytest.raises(ToolError, match="Ответ не записан"):          # a guess without the web is not its result
        answer(s, S)
    with pytest.raises(ToolError, match="недоступны"):                     # nobody else starts on a web arm
        s.call("get_task", S3)
    assert S3 in status(home)["to_solve"]                                   # turned away, not started
    assert s.call("get_task", C)["web_calls_allowed"] == 0 and answer(s, C) == "recorded"   # closed arm goes on

    _, rows = finish_run(home, home / "none")
    by_id = {r["solver_id"]: r for r in rows}
    assert by_id[S]["status"] == "infra_error" and "budget" in by_id[S]["error"] and by_id[S]["answer"] is None
    snap = [x for x in G.summarize(rows) if x["mode"] == "snapshot"][0]
    assert (snap["tasks"], snap["infra"], snap["graded"], snap["place_correct"]) == (2, 2, 0, None)
    assert M.read(home / "runs" / by_id[S]["run_id"])["status"] == "paused"

    with pytest.raises(PauseRun, match="still spent"):
        resume_run(home)
    run = resume_run(home, quota=50)                                        # the limit was raised
    assert run["status"] == "running" and "pause" not in run and run["resumes"][0]["retried"] == [S]
    assert run["resumes"][0]["tasks_changed"] == []
    assert status(home)["paused"] is None and S in status(home)["to_solve"]
    assert s.call("web_search", S, queries=["a"]) and Quota(home / "data" / "quota.json", 50).remaining("search") == 49
    assert answer(s, S) == "recorded"                                       # cached: the retry cost no quota
    assert len(list((home / run["run_dir"] / "retries").iterdir())) == 2


def test_a_web_outage_interrupts_the_task_and_repeated_ones_pause_the_run(home, monkeypatch):
    monkeypatch.setattr(M, "notify", lambda url, text: None)
    monkeypatch.setattr("rcbench.timemachine.time.sleep", lambda s: None)
    save_tasks([task(n) for n in (700, 701, 702)], home / "data" / "tasks" / "x2026.jsonl")
    run = open_run(home, arms=("snapshot",))
    fake = FakePerplexity(fail=ApiError(503))
    s = Session(home, client=fake)
    web = [ids(run, n)[1] for n in (700, 701, 702)]
    for i in web[:2]:
        with pytest.raises(ToolError, match="не сдавай ответ"):
            s.call("web_search", i, queries=["q"])
    assert status(home)["paused"] is None and status(home)["to_retry"] == web[:2]
    with pytest.raises(ToolError):
        s.call("web_search", web[2], queries=["q"])
    assert "3 tasks were interrupted" in status(home)["paused"]
    fake.fail = ApiError(400)                                               # a rejected request is the solver's to fix
    resume_run(home)
    with pytest.raises(ToolError, match="HTTP 400"):
        s.call("web_search", web[0], queries=["q"])
    assert status(home)["to_retry"] == [] and status(home)["paused"] is None


def test_the_orchestrator_can_report_a_solver_that_died(home):
    run = open_run(home)
    C, _ = ids(run)
    C3 = ids(run, 703)[0]
    s = Session(home)
    s.call("get_task", C)
    mark_infra(home, C, "usage limit reached")
    assert status(home)["to_retry"] == [C]
    _, rows = finish_run(home, home / "none")
    assert {r["solver_id"]: r["status"] for r in rows}[C] == "infra_error"
    answer(s, C3)
    with pytest.raises(ValueError, match="recorded answer"):
        mark_infra(home, C3, "x")


def test_a_run_is_resumed_from_its_directory(home):
    run = open_run(home)
    C, S = ids(run)
    s = Session(home)
    answer(s, C)
    (home / "data" / "run.json").unlink()                                   # a new session: the pointer is gone
    assert s.call("get_task", S)["task_id"] == S                           # the tools do not need it: the id names the run
    with pytest.raises(ToolError, match="no run is open"):                  # the command line does, when no run is named
        status(home)
    assert status(home, run["run_dir"])["to_judge"] == [C]
    resume_run(home, home / run["run_dir"])
    assert status(home)["to_judge"] == [C] and C not in status(home)["to_solve"]   # done work is not redone


def test_a_resumed_run_notes_task_files_that_changed(home):
    run = open_run(home)
    save_tasks([task(700, description="загадку переписали")], home / "data" / "tasks" / "x2026.jsonl")
    assert resume_run(home, run["run_dir"])["resumes"][0]["tasks_changed"] == [str(home / "data" / "tasks" / "x2026.jsonl")]


def test_on_site_answer_in_the_submission_raises_the_canary(home):
    run = open_run(home)
    C, _ = ids(run)
    C3 = ids(run, 703)[0]
    s = Session(home)
    answer(s, C, onsite_answer="яма")
    answer(s, C3, reasoning="на табличке написано Яма")
    assert s.get_case(C)["solver"]["on_site_answer"] == "яма"
    _, rows = finish_run(home, home / "none")
    flagged = {r["solver_id"]: (r["canary"], r["flags"]) for r in rows if r["canary"]}
    assert set(flagged) == {C, C3}
    assert flagged[C] == ("strong", ["canary: the solver stated the on-site answer (strong)"])


def test_call_log_survives_unicode_line_separators(tmp_path):
    # a page's text may carry U+2028/U+2029/U+0085; json.dumps(ensure_ascii=False) keeps them raw, and
    # str.splitlines() would cut the record there, so a solver's next tool call could not read its own log
    s = Session(tmp_path)
    run = {"run_dir": "runs/r"}
    sid = "20261129-000000-sub-x/dated/x2026/cp1"
    s._log(run, sid, "read_pages", {"urls": ["u"]}, "строка другая третья\x85конец", False)
    s._log(run, sid, "web_search", {"queries": ["q"]}, [], False)
    calls = s.calls(run, sid)
    assert [c["tool"] for c in calls] == ["read_pages", "web_search"]
    assert calls[0]["output"].endswith("конец")


def test_a_fault_of_the_harness_interrupts_the_task_instead_of_blaming_the_solver(home, monkeypatch):
    """Tbilisi 2026: a call log the server could not read failed every later web call of that solver as if the
    solver had asked wrongly; it answered without the web and the answer stood. Such an id is run again."""
    monkeypatch.setattr(M, "notify", lambda url, text: None)
    run = open_run(home, arms=("snapshot",))
    _, S = ids(run)
    s = Session(home, client=FakePerplexity())
    s.call("web_search", S, queries=["q"])
    from rcbench.subscription import local_name
    log = home / run["run_dir"] / "calls" / f"{local_name(S)}.jsonl"
    log.write_text(log.read_text(encoding="utf-8") + '{"broken\n', encoding="utf-8")
    with pytest.raises(ToolError, match="не сдавай ответ"):
        s.call("web_search", S, queries=["q2"])
    with pytest.raises(ToolError, match="прервана"):
        answer(s, S)
    assert status(home)["to_retry"] == [S] and status(home)["to_judge"] == []
    resume_run(home)                                                        # the broken log is set aside with the attempt
    assert s.call("web_search", S, queries=["q2"])
    with pytest.raises(ToolError, match="хотя бы один запрос"):           # an empty search is still the solver's to fix
        s.call("web_search", S, queries=[" "])
    assert status(home)["to_retry"] == []


def test_solvers_do_not_wait_for_each_other_but_one_solver_takes_turns(monkeypatch):
    """Tbilisi 2026: one lock for the whole server put every solver of three runs in one queue, and get_task of a
    solver with no web waited behind the others' searches until it timed out."""
    import threading
    from rcbench import mcp_server
    inside, most, both = [], [], threading.Barrier(2, timeout=10)

    class Slow:
        def call(self, tool, task_id, **args):
            inside.append(task_id)
            most.append(inside.count(task_id))
            if tool == "web_search":
                both.wait()                      # passes only when two different ids are in here at once
            inside.remove(task_id)
            return task_id

    monkeypatch.setattr(mcp_server, "session", Slow())
    done = []
    threads = [threading.Thread(target=lambda i=i: done.append(mcp_server.call("web_search", i, queries=["q"])))
               for i in ("r/dated/x/cp1", "r/dated/x/cp2")]
    threads += [threading.Thread(target=lambda: done.append(mcp_server.call("get_task", "r/dated/x/cp1"))) for _ in range(5)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(15)
    assert len(done) == 7 and max(most) == 1    # all finished, and no id was ever inside twice at once
