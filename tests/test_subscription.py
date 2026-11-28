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
from rcbench.subscription import Session, ToolError, finish_run, mark_infra, resume_run, start_run, status
from rcbench.tasks import Task, save_tasks
from rcbench.timemachine import Quota

DAY = (datetime.now(timezone.utc) - timedelta(days=40)).date().isoformat()
C, S = "closed/x2026/cp700", "snapshot/x2026/cp700"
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
        return NS(results=[NS(title="t", url="https://example.org/a", snippet="s", date=DAY)])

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


def open_run(home, **kw):
    kw.setdefault("model_cutoff", (datetime.now(timezone.utc) - timedelta(days=500)).date().isoformat())
    return start_run(home, [home / "data" / "tasks" / "x2026.jsonl"], "sonnet", **kw)


def answer(s, sid, **kw):
    return s.call("submit_answer", sid, **{"place": "мост у дома 5", "reasoning": "игра слов", **kw})


def test_run_has_the_same_text_riddles_in_every_arm(home):
    run = open_run(home)
    assert run["task_ids"] == ["x2026/cp700", "x2026/cp703"]
    assert run["skipped"] == {"needs a picture": 1, "needs a video": 1, "duplicate of an earlier task": 1,
                              "address is given, no riddle": 1}
    assert run["solver_ids"] == [C, "closed/x2026/cp703", S, "snapshot/x2026/cp703"]


def test_get_task_never_exposes_the_key(home):
    open_run(home)
    got = Session(home).call("get_task", S)
    assert got["checkpoint_text"] == "загадка 700" and got["web_calls_allowed"] == 100 and got["task_id"] == S
    text = json.dumps(got, ensure_ascii=False)
    assert "СЕКРЕТНАЯ" not in text and "Яма" not in text and "52.517" not in text


def test_the_arm_in_the_id_decides_the_web(home):
    open_run(home)
    fake = FakePerplexity()
    s = Session(home, client=fake)
    assert s.call("get_task", C)["web_calls_allowed"] == 0
    for tool, args in (("web_search", {"queries": ["q"]}), ("read_pages", {"urls": ["https://example.org"]})):
        with pytest.raises(ToolError, match="no web access"):
            s.call(tool, C, **args)
    assert not fake.calls
    s.call("web_search", S, queries=["q"])
    assert (datetime.fromisoformat(DAY).date() - fake.calls[0]["snapshot_as_of"].date()).days == 1
    assert fake.calls[0]["search_domain_filter"] == ["-runcity.org"]


def test_per_task_budget_and_unknown_ids(home):
    open_run(home, max_requests=2)
    s = Session(home, client=FakePerplexity())
    s.call("web_search", S, queries=["a"])
    s.call("read_pages", S, urls=["https://example.org/a"])
    for tool, args in (("web_search", {"queries": ["b"]}), ("read_pages", {"urls": ["https://example.org/b"]})):
        with pytest.raises(ToolError, match="No web calls left"):      # one budget for searches and reads together
            s.call(tool, S, **args)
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
    assert case["key"] == {"organisers_explanation": "СЕКРЕТНАЯ ОТГАДКА 700", "on_site_answers": ["Яма"]}
    assert case["solver_had_web"] and case["solver"]["reasoning"] == "игра слов"
    text = json.dumps(case, ensure_ascii=False)                              # the verdict cannot lean on the map:
    assert "52.51" not in text and "13.41" not in text and "distance" not in text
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
    assert status(home) == {"paused": None, "to_solve": ["closed/x2026/cp703", "snapshot/x2026/cp703"],
                            "to_retry": [], "to_judge": [C, S]}
    s.submit_verdict(C, "partial", "different", True, "к")
    s.submit_verdict(S, "correct", "matches", False, "к")
    assert status(home)["to_judge"] == []

    path, rows = finish_run(home, home / "no-transcripts")
    by_id = {r["solver_id"]: r for r in rows}
    assert by_id[C]["status"] == "judged" and by_id[C]["mode"] == "closed" and by_id[C]["distance_m"] is None
    assert by_id[S]["verdict"]["place"] == "correct" and by_id[S]["distance_m"] < 20 and by_id[S]["task_id"] == "x2026/cp700"
    assert by_id["closed/x2026/cp703"]["status"] == "not_started"
    assert len(path.read_text(encoding="utf-8").splitlines()) == 4

    assert by_id[S]["human_rate"] == 0.75 and by_id[S]["run_id"] and by_id[S]["config_sha"]

    closed, snap = G.summarize(rows)                      # a solver that never started is not a failed riddle
    assert (closed["mode"], closed["tasks"], closed["infra"], closed["graded"]) == ("closed", 2, 1, 1)
    assert (closed["place_correct"], closed["place_partial"], closed["knows_answer"]) == (0.0, 1.0, 1)
    assert (snap["place_correct"], snap["reasoning_matches"]) == (1.0, 1.0) and snap["median_m"] < 20
    assert snap["human"] == 0.75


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
    assert clean["trace"]["solver"]["prompt"] == f"Task id: {C}"            # the message each subagent was started with
    # a solver that reached outside its tools fails the riddle, even if a judge were to call the place correct
    assert dirty["status"] == "invalid" and clean["status"] == "judged"
    dirty["verdict"] = {"place": "correct", "reasoning": "matches", "knows_answer": False}
    snap = [x for x in G.summarize(rows) if x["mode"] == "snapshot"][0]
    assert (snap["graded"], snap["place_correct"]) == (1, 0.0)


def test_the_run_keeps_what_produced_it(home):
    run = open_run(home)
    kept = M.read(home / run["run_dir"])
    assert kept["status"] == "running" and kept["code"]["git_commit"] and kept["config_sha"]
    assert kept["config"]["max_requests"] == 100 and kept["config"]["arms"] == ["closed", "snapshot"]
    assert kept["environment"]["packages"]["perplexityai"]
    assert list(kept["tasks"]["files"].values()) == [M.sha256_file(home / "data" / "tasks" / "x2026.jsonl")]
    assert kept["prompts"]["launch"] == {"solver": "Task id: {id}", "judge": "Case id: {id}"}
    assert "Give the final answer" in kept["prompts"]["tools"]["rcbench.submit_answer"]
    assert "**place**" in kept["prompts"]["judge_rubric"]
    assert json.loads((home / "data" / "run.json").read_text()) == {"run_dir": run["run_dir"]}   # only a pointer


def test_an_older_game_is_refused_in_every_arm(home):
    old = (datetime.now(timezone.utc) - timedelta(days=400)).date().isoformat()
    save_tasks([task(700, event_date=old)], home / "data" / "tasks" / "x2026.jsonl")
    for arms in (("closed", "snapshot"), ("closed",)):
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
    open_run(home, quota=1)
    s = Session(home, client=FakePerplexity())
    s.call("get_task", S)
    s.call("web_search", S, queries=["a"])                                 # the last request the account has
    with pytest.raises(ToolError, match="do not submit an answer"):
        s.call("web_search", S, queries=["b"])
    state = status(home)
    assert "budget for search is spent" in state["paused"] and state["to_retry"] == [S]
    assert "paused" in notes[0] and "sub-resume" in notes[0] and len(notes) == 1
    with pytest.raises(ToolError, match="No answer is recorded"):          # a guess without the web is not its result
        answer(s, S)
    with pytest.raises(ToolError, match="unavailable"):                     # nobody else starts on a web arm
        s.call("get_task", "snapshot/x2026/cp703")
    assert "snapshot/x2026/cp703" in status(home)["to_solve"]              # turned away, not started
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
    assert status(home)["paused"] is None and S in status(home)["to_solve"]
    assert s.call("web_search", S, queries=["a"]) and Quota(home / "data" / "quota.json", 50).remaining("search") == 49
    assert answer(s, S) == "recorded"                                       # cached: the retry cost no quota
    assert len(list((home / run["run_dir"] / "retries").iterdir())) == 2


def test_a_web_outage_interrupts_the_task_and_repeated_ones_pause_the_run(home, monkeypatch):
    monkeypatch.setattr(M, "notify", lambda url, text: None)
    monkeypatch.setattr("rcbench.timemachine.time.sleep", lambda s: None)
    save_tasks([task(n) for n in (700, 701, 702)], home / "data" / "tasks" / "x2026.jsonl")
    open_run(home, arms=("snapshot",))
    fake = FakePerplexity(fail=ApiError(503))
    s = Session(home, client=fake)
    ids = [f"snapshot/x2026/cp{n}" for n in (700, 701, 702)]
    for i in ids[:2]:
        with pytest.raises(ToolError, match="do not submit"):
            s.call("web_search", i, queries=["q"])
    assert status(home)["paused"] is None and status(home)["to_retry"] == ids[:2]
    with pytest.raises(ToolError):
        s.call("web_search", ids[2], queries=["q"])
    assert "3 tasks were interrupted" in status(home)["paused"]
    fake.fail = ApiError(400)                                               # a rejected request is the solver's to fix
    resume_run(home)
    with pytest.raises(ToolError, match="HTTP 400"):
        s.call("web_search", ids[0], queries=["q"])
    assert status(home)["to_retry"] == [] and status(home)["paused"] is None


def test_the_orchestrator_can_report_a_solver_that_died(home):
    open_run(home)
    s = Session(home)
    s.call("get_task", C)
    mark_infra(home, C, "usage limit reached")
    assert status(home)["to_retry"] == [C]
    _, rows = finish_run(home, home / "none")
    assert {r["solver_id"]: r["status"] for r in rows}[C] == "infra_error"
    answer(s, "closed/x2026/cp703")
    with pytest.raises(ValueError, match="recorded answer"):
        mark_infra(home, "closed/x2026/cp703", "x")


def test_a_run_is_resumed_from_its_directory(home):
    run = open_run(home)
    s = Session(home)
    answer(s, C)
    (home / "data" / "run.json").unlink()                                   # a new session: the pointer is gone
    with pytest.raises(ToolError, match="no run is open"):
        s.call("get_task", S)
    resume_run(home, home / run["run_dir"])
    assert status(home)["to_judge"] == [C] and C not in status(home)["to_solve"]   # done work is not redone


def test_on_site_answer_in_the_submission_raises_the_canary(home):
    open_run(home)
    s = Session(home)
    answer(s, C, onsite_answer="яма")
    answer(s, "closed/x2026/cp703", reasoning="на табличке написано Яма")
    assert s.get_case(C)["solver"]["on_site_answer"] == "яма"
    _, rows = finish_run(home, home / "none")
    flagged = {r["solver_id"]: (r["canary"], r["flags"]) for r in rows if r["canary"]}
    assert set(flagged) == {C, "closed/x2026/cp703"}
    assert flagged[C] == ("strong", ["canary: the solver stated the on-site answer (strong)"])
