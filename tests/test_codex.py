"""Codex solvers: the configuration, the check that a solver is locked in, the pool and the transcript reader.

`codex` here is a script that prints what codex-cli 0.172.0 prints (`thread.started`, `item.completed`,
`turn.completed`, `error`; the item types are Codex's own) and uses the solver's tools the way a model would.
"""
import json
import shutil
import stat
import sys
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from rcbench import codex, trace
from rcbench import manifest as M
from rcbench import subscription as S
from rcbench.tasks import Task, save_tasks

REPO = Path(__file__).resolve().parents[1]
DAY = (datetime.now(timezone.utc) - timedelta(days=40)).date().isoformat()

FAKE = r'''#!{python}
import base64, json, os, sys, tomllib
from pathlib import Path
args = sys.argv[1:]
mode = os.environ.get("FAKE_CODEX", "answer")
config = tomllib.loads((Path(os.environ["CODEX_HOME"]) / "config.toml").read_text(encoding="utf-8"))
def say(event): print(json.dumps(event, ensure_ascii=False), flush=True)
if args == ["--version"]:
    print("codex-cli fake")
elif args[:2] == ["login", "status"]:
    print({"signed-out": "Not logged in", "api-key": "Logged in using an API key - sk-...1234"}.get(mode, "Logged in using ChatGPT"))
    sys.exit(mode == "signed-out")
elif args[:2] == ["debug", "prompt-input"]:
    nested = ["apply_patch", "clock__curr_time"] + (["exec_command"] if mode == "shell-offered" else [])
    cell = "Run JavaScript\n" + "".join("declare const tools: { %s(args: {}): Promise<unknown>; };\n" % n for n in nested)
    told = "" if mode == "no-instructions" else config["developer_instructions"]
    print(json.dumps([
        {"type": "additional_tools", "role": "developer", "tools": [
            {"type": "namespace", "name": "functions", "tools": [{"type": "custom", "name": "exec", "description": cell},
                                                               {"type": "function", "name": "wait"}]},
            {"type": "namespace", "name": "collaboration", "tools": [{"type": "function", "name": "spawn_agent"}]}]},
        {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": "You are Codex."}]},
        {"type": "message", "role": "developer", "content": [{"type": "input_text", "text": told}]},
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": args[-1]}]}], ensure_ascii=False))
elif args[0] == "exec":
    from rcbench.subscription import Session
    task_id = sys.stdin.read().split(": ", 1)[1].strip()
    session = Session(Path(config["mcp_servers"]["rcbench"]["env"]["RCBENCH_HOME"]))
    thread = "t-" + task_id.replace("/", "-")
    say({"type": "thread.started", "thread_id": thread})
    # the session log Codex keeps in its home: what the turn ran with, and the limits after it
    log = Path(os.environ["CODEX_HOME"]) / "sessions" / "2026" / "12" / "01" / f"rollout-2026-12-01T10-00-00-{thread}.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    week = {"used_percent": float(os.environ.get("FAKE_WEEK_USED", "15")), "window_minutes": 10080, "resets_at": 4102444800}
    log.write_text("\n".join(json.dumps(e) for e in (
        {"type": "turn_context", "payload": {"model": args[args.index("-c") + 1].split("'")[1], "effort": os.environ.get("FAKE_EFFORT", "xhigh")}},
        {"type": "response_item", "payload": {"type": "message", "content": "the riddle and the answer"}},
        {"type": "event_msg", "payload": {"type": "token_count", "rate_limits": {
            "primary": week, "secondary": None, "plan_type": "pro", "credits": {"has_credits": True, "balance": "62500"}}}})),
        encoding="utf-8")
    say({"type": "turn.started"})
    if mode == "limit":
        say({"type": "turn.failed", "error": {"message": "You've hit your usage limit. Try again at 9:00 PM."}})
        sys.exit(1)
    if mode == "unapproved":
        say({"type": "item.completed", "item": {"id": "i", "type": "mcp_tool_call", "server": "rcbench", "tool": "get_task",
             "arguments": {"task_id": task_id}, "status": "failed", "result": None,
             "error": {"message": "MCP tool call requires approval, but approval policy is never"}}})
        mode = "silent"
    if mode == "silent":
        say({"type": "turn.completed", "usage": {"input_tokens": 10, "cached_input_tokens": 0, "output_tokens": 5}})
        sys.exit(0)
    def tool(name, **more):
        out = session.call(name, task_id, **more)
        held = session.attached() if name == "get_task" else []        # the riddle's pictures, as the server sends them
        blocks = [{"type": "image", "data": base64.b64encode(d).decode(), "mimeType": "image/" + f} for d, f in held]
        say({"type": "item.completed", "item": {"id": "i", "type": "mcp_tool_call", "server": "rcbench", "tool": name,
                                               "arguments": {"task_id": task_id, **more}, "status": "completed",
                                               **({"result": {"content": [{"type": "text", "text": "{}"}, *blocks]}} if blocks else {})}})
        # what the model was sent for the call: the picture itself only if its script passed the block on
        sent = ([{"type": "input_image", "image_url": "data:%s;base64,%s" % (b["mimeType"], b["data"])} for b in blocks]
                if mode == "shows-picture" else [{"type": "input_text", "text": json.dumps(blocks)[:2000]}])
        with log.open("a", encoding="utf-8") as f:
            f.write("\n" + json.dumps({"type": "response_item", "payload": {"type": "custom_tool_call_output", "output": sent}}))
        return out
    say({"type": "error", "message": "Reconnecting... 2/5 (stream disconnected before completion)"})
    tool("get_task")
    if mode == "shell":
        say({"type": "item.completed", "item": {"id": "c", "type": "command_execution", "command": "cat data/tasks/x.jsonl"}})
    if mode == "subagent":
        say({"type": "item.completed", "item": {"id": "s", "type": "collab_tool_call", "tool": "spawn_agent"}})
    say({"type": "item.completed", "item": {"id": "r", "type": "reasoning", "text": "..."}})
    if mode != "gives-up":
        tool("submit_answer", place="мост у ратуши", clues="игра слов")
    say({"type": "item.completed", "item": {"id": "m", "type": "agent_message", "text": "мост у ратуши"}})
    say({"type": "turn.completed", "usage": {"input_tokens": 1000, "cached_input_tokens": 400, "output_tokens": 300,
                                             "reasoning_output_tokens": 250}})
'''


@pytest.fixture
def home(tmp_path, monkeypatch):
    tasks = [Task(id=f"x2026/cp{cp}", event="x2026", event_title="Бегущий Город Икс 2026", event_date=DAY, cp=str(cp),
                  kind="riddle", place_label="Загадка", description=f"загадка {cp}", question="номер", answers=["Яма"],
                  explanation=f"ОТГАДКА {cp}", lat=52.5, lon=13.4, human_taken=3,
                  human_teams=4) for cp in (700, 710, 720, 730)]
    save_tasks(tasks, tmp_path / "data" / "tasks" / "x2026.jsonl")
    shutil.copytree(REPO / ".claude" / "agents", tmp_path / ".claude" / "agents")
    monkeypatch.setenv("RCBENCH_CODEX_HOME", str(tmp_path / "codex-home"))
    monkeypatch.delenv("FAKE_CODEX", raising=False)
    return tmp_path


@pytest.fixture
def binary(tmp_path):
    path = tmp_path / "codex"
    path.write_text(FAKE.replace("{python}", sys.executable), encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


def open_run(home, harness="codex", arms=("closed",), model="gpt-6.2-sol"):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=500)).date().isoformat()
    return S.start_run(home, [home / "data" / "tasks" / "x2026.jsonl"], model, arms=arms, guard_mode="off",
                       model_cutoff=cutoff, harness=harness)


def rows(home, run):
    return {r["solver_id"]: r for r in S.finish_run(home, home / "none", Path(run["run_dir"]))[1]}


def test_the_configuration_leaves_only_the_benchmark_server(home):
    config = tomllib.loads(codex.config_text(home, python="C:\\Python\\python.exe"))
    assert config["web_search"] == "disabled" and config["sandbox_mode"] == "read-only"
    assert config["approval_policy"] == "never" and config["project_doc_max_bytes"] == 0
    assert not any(config["features"].values()) and {"shell_tool", "unified_exec"} <= set(config["features"])
    assert config["skills"]["bundled"]["enabled"] is False
    assert list(config["mcp_servers"]) == ["rcbench"]
    assert config["mcp_servers"]["rcbench"]["default_tools_approval_mode"] == "approve"   # nobody to ask in `codex exec`
    server = config["mcp_servers"]["rcbench"]
    assert server["command"] == "C:\\Python\\python.exe" and server["args"] == ["-m", "rcbench.mcp_server"]
    assert server["env"]["RCBENCH_HOME"] == str(home)
    # the solver is told what the Claude solvers are told, word for word and in Russian
    told = config["developer_instructions"]
    assert told == codex.instructions(home) and "Вызови `get_task`" in told and "tools:" not in told
    assert told.strip() in (REPO / ".claude" / "agents" / "riddle-solver.md").read_text(encoding="utf-8")


def test_one_text_for_both_kinds_of_solver(home):
    path = home / ".claude" / "agents" / "riddle-solver-offline.md"
    path.write_text(path.read_text(encoding="utf-8") + "\nЕщё одно правило.\n", encoding="utf-8")
    with pytest.raises(codex.CodexError, match="no longer say the same"):
        codex.instructions(home)


def test_what_differs_between_solvers_survives_a_windows_wrapper():
    args = codex.overrides("gpt-6.2-sol", "xhigh", offline=True)
    assert "model='gpt-6.2-sol'" in args and "model_reasoning_effort='xhigh'" in args
    assert "mcp_servers.rcbench.enabled_tools=['get_task','submit_answer']" in args
    assert "mcp_servers.rcbench.env.RCBENCH_TOOLS='get_task,submit_answer'" in args
    assert not any(c in a for a in args for c in ' "%&|<>^')
    assert "web_search" in " ".join(codex.overrides("gpt-6.2-sol", "xhigh", offline=False))


def test_the_server_has_only_the_tools_it_was_started_with(home):
    import asyncio
    from mcp import ClientSession, StdioServerParameters, stdio_client

    async def tools(**env):
        params = StdioServerParameters(command=sys.executable, args=["-m", "rcbench.mcp_server"],
                                       env={"RCBENCH_HOME": str(home), **env})
        async with stdio_client(params, errlog=sys.__stderr__) as (r, w), ClientSession(r, w) as client:
            await client.initialize()
            return sorted(t.name for t in (await client.list_tools()).tools)

    assert asyncio.run(tools(RCBENCH_TOOLS="get_task,submit_answer")) == ["get_task", "submit_answer"]
    assert asyncio.run(tools()) == ["get_task", "read_pages", "submit_answer", "web_search"]


def test_a_run_is_solved_by_codex_processes(home, binary):
    run = open_run(home)
    assert run["harness"] == "codex" and run["config"]["harness"] == "codex" and "runs/" in run["run_dir"]
    assert "developer_instructions" in run["prompts"]["codex"]["config"]
    said = []
    counts = codex.solve(home, Path(run["run_dir"]), parallel=2, binary=binary, out=said.append)
    assert counts == {"answered": 4}
    assert any("preflight offline" in line and "nothing outside" in line for line in said)
    state = S.status(home, Path(run["run_dir"]))
    assert state["to_solve"] == [] and state["to_retry"] == [] and len(state["to_judge"]) == 4
    kept = json.loads((home / run["run_dir"] / "codex" / "prompt-input_offline.json").read_text(encoding="utf-8"))
    assert kept[0]["type"] == "additional_tools"

    row = rows(home, run)[run["solver_ids"][0]]
    assert row["status"] == "answered" and row["answer"]["place"] == "мост у ратуши" and row["flags"] == []
    seen = row["trace"]["solver"]
    assert seen["transcript"] == "transcripts/solver_closed_x2026_cp700.jsonl"
    assert seen["prompt"] == f"Номер задачи: {run['solver_ids'][0]}"
    assert seen["tools"] == ["mcp__rcbench__get_task", "mcp__rcbench__submit_answer"]
    assert seen["ids_used"] == [run["solver_ids"][0]] and seen["models"] == ["gpt-6.2-sol"] and seen["efforts"] == ["xhigh"]
    # Codex counts cached input inside its input tokens; the columns are those of the Claude transcripts
    assert (row["input_tokens"], row["cache_read_tokens"], row["output_tokens"], row["thinking_tokens"]) == (600, 400, 300, 250)
    assert row["seconds"] is not None and seen["exit_code"] == 0 and not seen["failed"]
    header = json.loads((home / run["run_dir"] / seen["transcript"]).read_text(encoding="utf-8").split("\n")[0])
    assert header["format"] == trace.CODEX_FORMAT and header["command"][1:3] == ["exec", "--json"]
    assert header["command"][-1] == "-"                                             # the prompt goes in on stdin
    # the effort is the one Codex's own session log names, and that log, a copy of the riddle, is gone
    assert seen["recorded_by_codex"] and seen["chatgpt_weekly_used_percent"] == 15.0
    assert not list((home / "codex-home" / "sessions").glob("**/*.jsonl"))

    # a second pass has nothing to do, and the judge's tools see the answer as for any other run
    assert codex.solve(home, Path(run["run_dir"]), binary=binary, out=said.append) == {}
    case = S.Session(home).get_case(run["solver_ids"][0])
    assert case["solver"]["place"] == "мост у ратуши"


def test_a_run_for_claude_subagents_is_not_solved_by_codex(home, binary):
    run = open_run(home, harness="claude", model="sonnet")
    assert run["harness"] == "claude"
    with pytest.raises(codex.CodexError, match="--harness codex"):
        codex.solve(home, Path(run["run_dir"]), binary=binary)


def test_no_solver_starts_unless_codex_is_signed_in_and_locked_in(home, binary, monkeypatch):
    run = open_run(home)
    for mode, message in (("signed-out", "codex-login"), ("api-key", "ChatGPT subscription only"), ("shell-offered", "outside the benchmark: exec_command"),
                          ("no-instructions", "instructions are not in")):
        monkeypatch.setenv("FAKE_CODEX", mode)
        with pytest.raises(codex.CodexError, match=message):
            codex.solve(home, Path(run["run_dir"]), binary=binary, out=lambda _: None)
    assert S.status(home, Path(run["run_dir"]))["to_solve"] == run["solver_ids"]
    monkeypatch.setenv("FAKE_CODEX", "answer")
    assert codex.solve(home, Path(run["run_dir"]), binary=binary, check_only=True, out=lambda _: None) == {"checked": True}
    assert S.status(home, Path(run["run_dir"]))["to_solve"] == run["solver_ids"]
    with pytest.raises(codex.CodexError, match="not on PATH"):
        monkeypatch.setenv("PATH", "")
        codex.find_binary()


def test_a_spent_subscription_pauses_the_run_and_costs_the_model_nothing(home, binary, monkeypatch):
    run = open_run(home)
    monkeypatch.setenv("FAKE_CODEX", "limit")
    counts = codex.solve(home, Path(run["run_dir"]), parallel=1, binary=binary, out=lambda _: None)
    assert counts == {"limit": 1}                                  # the pool stopped at the first refusal
    state = S.status(home, Path(run["run_dir"]))
    assert "ChatGPT subscription" in state["paused"] and state["to_retry"] == run["solver_ids"][:1]
    assert len(state["to_solve"]) == 3
    assert rows(home, run)[run["solver_ids"][0]]["status"] == "infra_error"
    # after the window resets: resume puts the id back, and the same command goes on
    monkeypatch.setenv("FAKE_CODEX", "answer")
    S.resume_run(home, Path(run["run_dir"]))
    assert codex.solve(home, Path(run["run_dir"]), binary=binary, out=lambda _: None) == {"answered": 4}
    assert all(r["status"] == "answered" for r in rows(home, run).values())


def test_a_solver_that_never_reached_the_tools_is_not_an_unsolved_riddle(home, binary, monkeypatch):
    run = open_run(home)
    monkeypatch.setenv("FAKE_CODEX", "silent")
    counts = codex.solve(home, Path(run["run_dir"]), parallel=1, binary=binary, out=lambda _: None)
    assert counts == {"interrupted": S.INTERRUPTED_BEFORE_PAUSE}    # and then the run paused itself
    state = S.status(home, Path(run["run_dir"]))
    assert "not the model's" in state["paused"] and len(state["to_retry"]) == 3 and len(state["to_solve"]) == 1
    assert "may not have started" in rows(home, run)[run["solver_ids"][0]]["error"]


def test_a_tool_call_codex_did_not_let_through_is_named_as_the_reason(home, binary, monkeypatch):
    run = open_run(home)
    monkeypatch.setenv("FAKE_CODEX", "unapproved")
    assert codex.solve(home, Path(run["run_dir"]), limit=1, binary=binary, out=lambda _: None) == {"interrupted": 1}
    row = rows(home, run)[run["solver_ids"][0]]
    assert row["status"] == "infra_error" and "requires approval" in row["error"]


def test_a_solver_that_gives_up_is_an_unsolved_riddle(home, binary, monkeypatch):
    run = open_run(home)
    monkeypatch.setenv("FAKE_CODEX", "gives-up")
    assert codex.solve(home, Path(run["run_dir"]), limit=1, binary=binary, out=lambda _: None) == {"no_answer": 1}
    assert rows(home, run)[run["solver_ids"][0]]["status"] == "no_answer"


def test_anything_codex_did_outside_the_tools_is_seen_in_the_transcript(home, binary, monkeypatch):
    run = open_run(home)
    first, second = run["solver_ids"][:2]
    monkeypatch.setenv("FAKE_CODEX", "shell")
    codex.solve(home, Path(run["run_dir"]), limit=1, binary=binary, out=lambda _: None)
    monkeypatch.setenv("FAKE_CODEX", "subagent")
    codex.solve(home, Path(run["run_dir"]), limit=1, binary=binary, out=lambda _: None)
    got = rows(home, run)
    assert got[first]["status"] == "invalid"
    assert "solver called a tool outside the benchmark: codex:command_execution" in got[first]["flags"]
    # a sub-agent has the same tools and nothing more: recorded, kept out of the clean score, not void
    assert got[second]["status"] == "answered"
    assert got[second]["flags"] == ["solver used a tool of the Codex harness: spawn_agent"]


def test_the_tools_that_come_with_codex_are_not_a_flag_until_called(home):
    header = {"type": "header", "format": trace.CODEX_FORMAT, "model": "gpt-6.2-sol", "effort": "xhigh",
              "prompt": "Номер задачи: r/closed/x/cp1", "started_at": "2026-12-01T10:00:00+00:00",
              "tools_offered": ["exec", "wait", "spawn_agent", "apply_patch", "exec_command"]}
    call = {"at": "2026-12-01T10:00:05+00:00", "event": {"type": "item.completed", "item": {
        "type": "mcp_tool_call", "server": "rcbench", "tool": "get_task", "arguments": '{"task_id": "r/closed/x/cp2"}'}}}
    done = {"type": "exit", "at": "2026-12-01T10:01:00+00:00", "code": 0, "stderr": ""}
    run_dir = home / "runs" / "r"
    (run_dir / "transcripts").mkdir(parents=True)
    (run_dir / "transcripts" / "solver_a.jsonl").write_text(
        "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in (header, call, "not json", done)), encoding="utf-8")
    info = trace.collect(run_dir, {"r/closed/x/cp1": "a"}, home / "none", 0.0, "gpt-6.2-sol", "xhigh")["r/closed/x/cp1"]
    assert info["solver"]["seconds"] == 60.0 and info["solver"]["tools"] == ["mcp__rcbench__get_task"]
    assert info["flags"] == ["solver was offered a tool outside the benchmark: exec_command",
                             "solver used an id that is not its own: r/closed/x/cp2"]


def test_the_run_pauses_while_a_reserve_of_the_weekly_limit_is_left(home, binary, monkeypatch):
    run = open_run(home)
    monkeypatch.setenv("FAKE_WEEK_USED", "71")                      # 29% left after the first solver
    said = []
    assert codex.solve(home, Path(run["run_dir"]), parallel=1, binary=binary, out=said.append) == {"answered": 1}
    state = S.status(home, Path(run["run_dir"]))
    assert "weekly limit has 29% left, below the 30%" in state["paused"] and "resets at 2100-01-01" in state["paused"]
    assert len(state["to_solve"]) == 3 and state["to_retry"] == []    # nothing was cut short for it
    assert any("71% used, 29% left" in line for line in said)
    limits = [json.loads(l) for l in (home / run["run_dir"] / "codex" / "limits.jsonl").read_text().split("\n") if l]
    assert [(r["weekly_used_percent"], r["plan"], r["credits"]) for r in limits] == [(71.0, "pro", "62500")]
    # no run starts a solver while the reserve is reached, this one or another
    S.resume_run(home, Path(run["run_dir"]))
    other = open_run(home, model="gpt-6-luna")
    for r in (run, other):
        with pytest.raises(codex.CodexError, match="no solver was started"):
            codex.solve(home, Path(r["run_dir"]), binary=binary, out=said.append)
    # the operator may lower the reserve, and a window that has ended says nothing about the new one
    assert codex.solve(home, Path(run["run_dir"]), limit=1, binary=binary, out=said.append, min_weekly_left=20) == {"answered": 1}
    record = json.loads((home / "codex-home" / codex.LIMITS_FILE).read_text())
    (home / "codex-home" / codex.LIMITS_FILE).write_text(json.dumps({**record, "weekly_resets_at": 1}))
    assert codex.weekly_left() is None


def test_an_effort_other_than_the_runs_is_flagged_from_codex_own_record(home, binary, monkeypatch):
    run = open_run(home)
    monkeypatch.setenv("FAKE_EFFORT", "low")
    codex.solve(home, Path(run["run_dir"]), limit=1, binary=binary, out=lambda _: None)
    assert "solver ran at effort low, the run is set to xhigh" in rows(home, run)[run["solver_ids"][0]]["flags"]


def test_a_picture_the_model_was_not_shown_is_flagged(home, binary, monkeypatch):
    """Under Codex the model is sent what its own script puts out: the picture, or only its base64 as text."""
    import hashlib
    import io

    from PIL import Image

    from rcbench import images
    from rcbench.tasks import load_tasks
    path = home / "data" / "tasks" / "x2026.jsonl"
    tasks = load_tasks(path)
    tasks[0].image_urls, tasks[0].media = ["https://img.runcity.org/storage/0/aa/a.jpg"], ["image"]
    save_tasks(tasks, path)
    raw = io.BytesIO()
    Image.new("RGB", (800, 600), "navy").save(raw, "JPEG")
    images.fetch_event(tasks, home, download=lambda url: raw.getvalue(), delay=0)
    cutoff = (datetime.now(timezone.utc) - timedelta(days=500)).date().isoformat()
    seen = {}
    for model, mode in (("gpt-blind", "answer"), ("gpt-looks", "shows-picture")):
        monkeypatch.setenv("FAKE_CODEX", mode)
        run = S.start_run(home, [path], model, arms=("closed",), guard_mode="off", model_cutoff=cutoff, harness="codex",
                          with_images=True, only=["x2026/cp700"])
        stored, = run["tasks"]["pictures"]["x2026/cp700"]
        assert codex.solve(home, Path(run["run_dir"]), binary=binary, out=lambda *_: None) == {"answered": 1}
        seen[model], = rows(home, run).values()
        kept = (home / run["run_dir"] / "transcripts" / "solver_closed_x2026_cp700.jsonl").read_text(encoding="utf-8")
        data = (home / stored["file"]).read_bytes()
        assert hashlib.sha256(data).hexdigest() == stored["sha256"] in kept          # the hash is kept, the bytes are not
        assert __import__("base64").b64encode(data).decode()[:200] not in kept
        assert not list((home / "codex-home" / "sessions").glob("**/rollout-*.jsonl"))
    assert seen["gpt-blind"]["trace"]["solver"]["pictures_shown"] == []
    assert seen["gpt-blind"]["flags"] == ["the solver's model was not shown the riddle's picture: 0 of 1 reached it as a picture"]
    assert seen["gpt-looks"]["trace"]["solver"]["pictures_shown"] == [{"sha256": stored["sha256"], "bytes": len(data)}]
    assert seen["gpt-looks"]["flags"] == []


def test_codex_is_started_without_an_api_key_in_reach(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("CODEX_API_KEY", "sk-test")
    env = codex._env()
    assert "OPENAI_API_KEY" not in env and "CODEX_API_KEY" not in env
    assert env["CODEX_HOME"] == str(codex.codex_home()) and "PATH" in env


def test_offered_reads_the_tools_inside_the_cell_too():
    rendered = [{"type": "additional_tools", "tools": [{"type": "namespace", "name": "functions", "tools": [
        {"type": "custom", "name": "exec", "description": "x\ndeclare const tools: { apply_patch(input: string): Promise<unknown>; };"
                                                         "\ndeclare const tools: { mcp__rcbench__get_task(args: {\n}): Promise<unknown>; };"},
        {"type": "function", "name": "wait"}]}]}]
    assert codex.offered(rendered) == ["exec", "apply_patch", "mcp__rcbench__get_task", "wait"]
    assert codex.offered([{"type": "message", "role": "user", "content": []}]) is None     # nothing to check against


def test_a_run_opened_on_another_machine_finds_its_tasks_here(home):
    run = open_run(home)
    stored = M.read(home / run["run_dir"])
    stored["task_files"] = ["D:\\Jupyter\\runcity-benchmark\\data\\tasks\\x2026.jsonl"]
    M.write(home / run["run_dir"], stored)
    assert S.Session(home).locate(run["solver_ids"][0])[2].id == "x2026/cp700"
    assert S.task_file(home, "/home/user/runcity-benchmark/data/tasks/x2026.jsonl") == home / "data" / "tasks" / "x2026.jsonl"


def test_the_report_shows_what_a_codex_solver_wrote(home, binary):
    from rcbench.html_report import _agent_notes
    run = open_run(home)
    codex.solve(home, Path(run["run_dir"]), limit=1, binary=binary, out=lambda _: None)
    notes, _ = _agent_notes(home / run["run_dir"] / "transcripts" / "solver_closed_x2026_cp700.jsonl")
    assert notes == ["мост у ратуши"]
