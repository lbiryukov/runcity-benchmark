"""Solvers on the ChatGPT subscription: one `codex exec` process per solver id.

The run is opened as usual (`rcbench sub-start ... --harness codex`), and the solver ids, the tools and the
judge are the same as for the Claude solvers. What differs is who starts a solver: here it is this module,
not an orchestrating session. `rcbench codex-solve runs/<run>` keeps a pool of `codex exec` processes going,
each with the `rcbench` tool server attached and nothing else to work with, and stores what each printed as
its transcript. Judging is unchanged: a `riddle-judge` subagent per answered id.

Codex runs with a home of its own (`RCBENCH_CODEX_HOME`, by default `~/.codex-rcbench`), signed in once with
`rcbench codex-login`. The operator's everyday Codex home is not used: its `AGENTS.md`, plugins, skills and
memories would all reach the solver. The configuration is written into that home before every use, so it is
always the one this code describes.

What keeps a Codex solver inside the benchmark, checked on codex-cli 0.172.0:
- the shell, the built-in web search, image tools, plugins, apps, memories and skills are switched off
  (`config_text`), and the sandbox is read-only with an empty working directory;
- some tools cannot be switched off (`HARNESS_TOOLS`): the JavaScript cell a model of this generation calls
  its tools from, which has no file system and no network, sub-agents with the same tools, a clock, a prompt
  to the user that nobody answers. None of them reads a file or reaches the web;
- before any solver starts, `codex debug prompt-input` renders what the model would be sent, and the run does
  not start if it offers a tool outside that list or lacks the solver's instructions (`preflight`);
- afterwards every item of the transcript that is not a call to an `rcbench` tool is a flag (`trace.describe`).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from . import manifest as M
from . import subscription as S
from . import trace

FORMAT = trace.CODEX_FORMAT
SERVER = "rcbench"
INSTRUCTIONS = S.SOLVER_PROMPT_FILES
OFFLINE_TOOLS = ("get_task", "submit_answer")
ALL_TOOLS = ("get_task", "web_search", "read_pages", "submit_answer")
# Every feature of Codex that gives the model something to act with, read from `codex features list`.
FEATURES_OFF = ("shell_tool", "unified_exec", "view_image", "image_generation", "apps", "plugins", "memories",
                "browser_use", "computer_use", "skill_search", "tool_suggest", "goals", "hooks", "sleep_tool")
HARNESS_TOOLS = trace.CODEX_HARNESS      # what Codex offers whatever the configuration says
SUBSCRIPTION = "Logged in using ChatGPT"   # what `codex login status` prints for a ChatGPT sign-in, and only for it
API_KEYS = ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL")
PROBE = "preflight"                       # the prompt of the rendering: plain ASCII, it is never sent to a model
LIMIT = re.compile(r"usage limit|usage_limit|rate limit reached", re.I)
STDERR_KEPT = 4000
WEEK = 7 * 24 * 60                         # minutes in the window Codex reports for the weekly limit
MIN_WEEKLY_LEFT = 30.0                     # percent of the ChatGPT weekly limit a run leaves untouched
LIMITS_FILE = "rcbench-limits.json"        # in the Codex home: what the account's limits were at the last solver


class CodexError(Exception):
    """Codex cannot be used as it is set up; the message says what to do."""


def codex_home() -> Path:
    return Path(os.environ.get("RCBENCH_CODEX_HOME") or Path.home() / ".codex-rcbench")


def find_binary(binary: str | None = None) -> str:
    found = binary or shutil.which("codex")
    if not found:
        raise CodexError("the `codex` command is not on PATH; install the Codex CLI or pass --codex <path>")
    return found


def instructions(home: Path) -> str:
    """What the solver is told: the body of the subagent files the Claude solvers read.

    The two files, for solvers with and without the web, say the same; the tools differ. Codex is given the
    text once, in the configuration all its solvers share, so it has to stay that way.
    """
    bodies = [re.sub(r"\A---\n.*?\n---\n", "", (home / name).read_text(encoding="utf-8"), flags=re.S).strip()
              for name in INSTRUCTIONS]
    if bodies[0] != bodies[1]:
        raise CodexError(f"{INSTRUCTIONS[0]} and {INSTRUCTIONS[1]} no longer say the same below their headers; "
                         f"a Codex solver gets one text for both kinds")
    return bodies[0] + "\n"


def _toml(value) -> str:
    """A string or a list of strings as TOML. A JSON string is a valid TOML basic string."""
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml(v) for v in value) + "]"
    return json.dumps(value, ensure_ascii=False)


def config_text(home: Path, python: str | None = None) -> str:
    """`config.toml` of the benchmark's Codex home: nothing to act with except the `rcbench` server."""
    lines = [
        "# Written by rcbench before every use; edits are lost. See src/rcbench/codex.py.",
        'web_search = "disabled"',
        'approval_policy = "never"',
        'sandbox_mode = "read-only"',
        "project_doc_max_bytes = 0",
        # a developer message next to Codex's own instructions, as an agent file is added to Claude Code's
        f"developer_instructions = {_toml(instructions(home))}",
        "",
        "[features]",
        *(f"{name} = false" for name in FEATURES_OFF),
        "",
        "[skills.bundled]",
        "enabled = false",
        "",
        f"[mcp_servers.{SERVER}]",
        f"command = {_toml(python or sys.executable)}",
        f"args = {_toml(['-m', 'rcbench.mcp_server'])}",
        "startup_timeout_sec = 120",
        "tool_timeout_sec = 1800",         # a web call waits for the search and then for the leak check
        # Codex asks a person before a tool call of a server it does not know, and `codex exec` has nobody to
        # ask: without this every call ends with "requires approval, but approval policy is never".
        'default_tools_approval_mode = "approve"',
        f"env_vars = {_toml(['PERPLEXITY_API_KEY', 'RCBENCH_NOTIFY_URL'])}",
        "",
        f"[mcp_servers.{SERVER}.env]",
        f"RCBENCH_HOME = {_toml(str(home))}",
        'PYTHONIOENCODING = "utf-8"',
        'PYTHONUTF8 = "1"',
    ]
    return "\n".join(lines) + "\n"


def write_config(home: Path, into: Path | None = None) -> Path:
    into = into or codex_home()
    into.mkdir(parents=True, exist_ok=True)
    M.write_whole(into / "config.toml", config_text(home))
    return into


def overrides(model: str, effort: str, offline: bool) -> list[str]:
    """What differs between solvers, as `-c` arguments. Short and without spaces or double quotes, so that it
    survives the `codex.cmd` wrapper on Windows; the instructions are in the configuration file for that reason."""
    tools = OFFLINE_TOOLS if offline else ALL_TOOLS
    listed = "[" + ",".join(f"'{t}'" for t in tools) + "]"
    return ["-c", f"model='{model}'", "-c", f"model_reasoning_effort='{effort}'",
            # asked of Codex and, independently, of our own server, which then does not register the rest
            "-c", f"mcp_servers.{SERVER}.enabled_tools={listed}",
            "-c", f"mcp_servers.{SERVER}.env.RCBENCH_TOOLS='{','.join(tools)}'"]


def _env() -> dict:
    """The environment Codex is started in: the benchmark's own Codex home, and no API key. With a key in
    reach Codex could bill the API by the token; the solvers are to run on the ChatGPT subscription only."""
    env = {k: v for k, v in os.environ.items() if k.upper() not in API_KEYS}
    return {**env, "CODEX_HOME": str(codex_home())}


def _run(command: list[str], cwd: Path, timeout: int = 120, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(command, cwd=cwd, env=_env(), capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=timeout, **kw)


def version(binary: str) -> str | None:
    try:
        return _run([binary, "--version"], Path.cwd(), 30).stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def signed_in(binary: str) -> tuple[bool, str]:
    """Whether Codex is signed in with a ChatGPT account, and what it said. A sign-in of any other kind (an
    API key, an access token) does not count: it is billed by the token, not covered by the subscription."""
    done = _run([binary, "login", "status"], Path.cwd(), 60)
    text = (done.stdout + done.stderr).strip()
    return done.returncode == 0 and SUBSCRIPTION in text, text


def offered(rendered: list[dict]) -> list[str] | None:
    """Names of the tools in a `codex debug prompt-input` rendering; None if it does not list tools at all."""
    names: list[str] = []
    seen = False

    def walk(tools: list[dict]) -> None:
        for tool in tools:
            if tool.get("type") == "namespace":
                walk(tool.get("tools") or [])
                continue
            if tool.get("name") and tool["name"] not in names:
                names.append(tool["name"])
            # the tools a model reaches from inside the JavaScript cell are declared in the cell's description
            for nested in re.findall(r"declare const tools: \{\s*([A-Za-z0-9_]+)\(", tool.get("description") or ""):
                if nested not in names:
                    names.append(nested)

    for item in rendered:
        if item.get("type") == "additional_tools":
            seen = True
            walk(item.get("tools") or [])
    return names if seen else None


def preflight(home: Path, binary: str, model: str, effort: str, offline: bool) -> dict:
    """What a solver of this kind would be sent, rendered by Codex itself without calling the model.

    Raises CodexError unless the solver's instructions are in it and every tool it offers is either one of
    ours or one of those Codex cannot be made to drop.
    """
    text = instructions(home)
    with tempfile.TemporaryDirectory(prefix="rcbench-codex-") as empty:
        done = _run([binary, "debug", "prompt-input", *overrides(model, effort, offline), PROBE], Path(empty))
    if done.returncode != 0:
        raise CodexError(f"`codex debug prompt-input` failed for {model}: {done.stderr.strip()[-600:]}")
    try:
        rendered = json.loads(done.stdout)
    except json.JSONDecodeError as e:
        raise CodexError(f"`codex debug prompt-input` did not print JSON for {model}: {e}") from e
    tools = offered(rendered)
    if tools is None:
        raise CodexError(f"Codex does not show which tools {model} is offered, so the solver cannot be shown to "
                         f"be locked in; this model is not supported")
    allowed = HARNESS_TOOLS | {f"mcp__{SERVER}__{t}" for t in (OFFLINE_TOOLS if offline else ALL_TOOLS)}
    extra = [t for t in tools if t not in allowed]
    if extra:
        raise CodexError(f"Codex offers {model} tools outside the benchmark: {', '.join(extra)}. The run is not "
                         f"started; switch them off in rcbench.codex.config_text")
    said = [c.get("text") or "" for item in rendered if item.get("type") == "message"
            for c in item.get("content") or [] if isinstance(c, dict)]
    if not any(text.strip() in s for s in said):
        raise CodexError(f"the solver's instructions are not in what Codex would send to {model}")
    return {"model": model, "effort": effort, "offline": offline, "tools": tools, "rendered": rendered,
            # everything the model is told besides our instructions and the probe: Codex's own notes on the session
            "other_messages": [s[:200] for s in said if text.strip() not in s and s.strip() != PROBE]}


def prepare(home: Path, run: dict, binary: str, out=print) -> dict[bool, list[str]]:
    """Write the configuration, check the sign-in, and prove both kinds of solver the run needs are locked in.
    Returns the tools Codex offers each kind; the full renderings are kept with the run."""
    into = write_config(home)
    kinds = sorted({arm == "closed" for arm in run["arms"]})
    ok, said = signed_in(binary)
    if not ok:
        raise CodexError(f"Codex is not signed in with a ChatGPT account in {into} ({said or 'no answer'}). The "
                         f"solvers run on the ChatGPT subscription only. Sign in once with `rcbench codex-login`: "
                         f"it opens the ChatGPT sign-in for the benchmark's own Codex home")
    tools = {}
    keep = home / run["run_dir"] / "codex"
    keep.mkdir(exist_ok=True)
    for offline in kinds:
        seen = preflight(home, binary, run["model"], run["effort"], offline)
        name = "offline" if offline else "web"
        M.write_whole(keep / f"prompt-input_{name}.json", json.dumps(seen["rendered"], ensure_ascii=False, indent=1))
        tools[offline] = seen["tools"]
        out(f"preflight {name}: {run['model']} is offered {', '.join(seen['tools'])}; nothing outside the benchmark")
    return tools


def session_facts(thread_id: str | None) -> dict:
    """What Codex itself recorded about a solver's session: the model and the effort the turn ran with, the
    state of the subscription's limits after it, and the pictures that were put before the model. Read from
    the session log Codex keeps in its home, which is then removed: it repeats the transcript, riddle and
    answer included.

    A picture a tool returns does not reach a model under Codex by itself. The model calls its tools from a
    JavaScript cell and is sent what the cell's script puts out: the picture only if the script passes the
    block on with `image(...)`, otherwise its base64 as text, cut short. Only the session log shows which it
    was: the output of a tool call as the model was sent it, where a picture is an `input_image` item.
    """
    logs = list((codex_home() / "sessions").glob(f"**/rollout-*{thread_id}.jsonl")) if thread_id else []
    facts: dict = {"pictures_shown": []} if logs else {}
    for log in logs:
        for line in log.read_text(encoding="utf-8", errors="replace").split("\n"):
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            payload = entry.get("payload") if isinstance(entry, dict) else None
            if not isinstance(payload, dict):
                continue
            if entry.get("type") == "turn_context":
                facts.update({k: payload[k] for k in ("model", "effort") if payload.get(k)})
            if isinstance(payload.get("rate_limits"), dict):
                facts["rate_limits"] = payload["rate_limits"]
            if entry.get("type") == "response_item" and str(payload.get("type")).endswith("_output"):
                for item in payload["output"] if isinstance(payload.get("output"), list) else []:
                    if isinstance(item, dict) and item.get("type") == "input_image":
                        shown = trace.picture_shown(item.get("image_url"))
                        if shown not in facts["pictures_shown"]:
                            facts["pictures_shown"].append(shown)
        try:
            log.unlink()
        except OSError:
            pass
    return facts


def weekly(rate_limits: dict | None) -> dict | None:
    """The weekly window among the limits Codex reports: {"used_percent", "window_minutes", "resets_at"}."""
    windows = [w for w in ((rate_limits or {}).get("primary"), (rate_limits or {}).get("secondary"))
               if isinstance(w, dict) and w.get("used_percent") is not None]
    return next((w for w in windows if (w.get("window_minutes") or 0) >= WEEK), None)


def note_limits(run_dir: Path, solver_id: str, rate_limits: dict | None) -> None:
    """Keep the limits a solver ended with: in the run, one line per solver, and in the Codex home, where the
    next solver of any run looks before it starts."""
    week = weekly(rate_limits)
    if not week:
        return
    record = {"at": M.now(), "solver_id": solver_id, "weekly_used_percent": week["used_percent"],
              "weekly_resets_at": week.get("resets_at"), "plan": rate_limits.get("plan_type"),
              "credits": (rate_limits.get("credits") or {}).get("balance")}
    (run_dir / "codex").mkdir(exist_ok=True)
    with (run_dir / "codex" / "limits.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")
    M.write_whole(codex_home() / LIMITS_FILE, json.dumps(record))


def weekly_left() -> tuple[float, dict] | None:
    """Percent of the ChatGPT weekly limit still unused, by the last solver that reported it; None when nothing
    is known: no solver has run yet, or the window it reported has ended since."""
    path = codex_home() / LIMITS_FILE
    if not path.exists():
        return None
    record = json.loads(path.read_text(encoding="utf-8"))
    if record.get("weekly_resets_at") and record["weekly_resets_at"] <= time.time():
        return None
    return 100.0 - float(record["weekly_used_percent"]), record


def _reserve_reached(min_weekly_left: float) -> str | None:
    """Why no more solvers may start, if the weekly limit is down to the reserve."""
    known = weekly_left()
    if known is None or known[0] >= min_weekly_left:
        return None
    left, record = known
    resets = (datetime.fromtimestamp(record["weekly_resets_at"], timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
              if record.get("weekly_resets_at") else "an unknown time")
    return (f"the ChatGPT weekly limit has {left:.0f}% left, below the {min_weekly_left:.0f}% this run keeps in "
            f"reserve; the window resets at {resets}")


def _lines(pipe, path: Path, lock: threading.Lock) -> None:
    with path.open("a", encoding="utf-8") as f:
        for raw in pipe:
            line = raw.rstrip("\r\n")
            if not line:
                continue
            try:
                event = trace.codex_without_pictures(json.loads(line))    # a picture is kept as its hash
            except json.JSONDecodeError:
                event = line                      # Codex printed something that is not an event; keep it as it is
            with lock:
                f.write(json.dumps({"at": M.now(), "event": event}, ensure_ascii=False) + "\n")
                f.flush()


def _kill(process: subprocess.Popen) -> None:
    """Stop a solver and whatever it started. On Windows `codex` is a wrapper script, and killing the wrapper
    alone would leave Codex itself and the tool server running."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)], capture_output=True)
    process.kill()


def solve_one(home: Path, run: dict, solver_id: str, binary: str, tools: list[str] | None, timeout: int) -> str:
    """Run one solver to the end, keep what it printed, and say how it ended: `answered`, `no_answer`,
    `interrupted` (not the model's doing; the id is run again) or `limit` (the subscription is spent)."""
    session = S.Session(home)
    arm = S.split_id(solver_id)[1]
    offline = arm == "closed"
    prompt = trace.PROMPT["solver"].format(id=solver_id)
    path = home / run["run_dir"] / "transcripts" / f"solver_{S.local_name(solver_id)}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    # Not --ephemeral: the session log Codex keeps is where it says what the turn ran with and what is left of
    # the subscription's limits. It is read and removed as soon as the solver ends (session_facts).
    command = [binary, "exec", "--json", "--skip-git-repo-check", "--color", "never",
               "-s", "read-only", *overrides(run["model"], run["effort"], offline), "-"]
    header = {"type": "header", "format": FORMAT, "agent": "codex", "codex": version(binary), "solver_id": solver_id,
              "model": run["model"], "effort": run["effort"], "prompt": prompt, "command": command,
              "tools_offered": tools, "started_at": M.now()}
    M.write_whole(path, json.dumps(header, ensure_ascii=False) + "\n")
    lock, stderr = threading.Lock(), []
    with tempfile.TemporaryDirectory(prefix="rcbench-codex-") as empty:     # nothing to read where the solver stands
        try:
            process = subprocess.Popen(command, cwd=empty, env=_env(),
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       text=True, encoding="utf-8", errors="replace")
        except OSError as e:
            session.interrupt(run, solver_id, f"codex did not start: {e}")
            return "interrupted"
        readers = [threading.Thread(target=_lines, args=(process.stdout, path, lock), daemon=True),
                   threading.Thread(target=lambda: stderr.extend(process.stderr), daemon=True)]
        for reader in readers:
            reader.start()
        try:
            process.stdin.write(prompt)
            process.stdin.close()
        except OSError:
            pass                                   # it died at once; the exit code and stderr say why
        try:
            code = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill(process)
            code = process.wait()
            stderr.append(f"\nrcbench: stopped after {timeout} seconds")
        for reader in readers:
            reader.join(timeout=30)
    said = "".join(stderr)[-STDERR_KEPT:]
    facts = session_facts(trace.describe(trace._lines(path)).get("thread_id"))
    note_limits(home / run["run_dir"], solver_id, facts.get("rate_limits"))
    with lock, path.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"type": "exit", "at": M.now(), "code": code, "stderr": said, "codex_session": facts},
                           ensure_ascii=False) + "\n")
    seen = trace.describe(trace._lines(path))
    problem = "; ".join(seen["errors"][-2:]) or said.strip()[-400:]      # the last word, not the first retry
    if session.stored(run, "answers", solver_id) or session.stored(run, "interrupted", solver_id):
        return "answered" if session.stored(run, "answers", solver_id) else "interrupted"
    if LIMIT.search(problem):
        session.interrupt(run, solver_id, f"the ChatGPT subscription's limit was reached: {problem[:300]}")
        return "limit"
    if code != 0 or seen["failed"]:
        session.interrupt(run, solver_id, f"codex exec ended with code {code}: {problem[:300] or 'no message'}")
        return "interrupted"
    if not session.started(run, solver_id):
        why = "; ".join(seen["tool_errors"][:2]) or "the rcbench server may not have started under Codex"
        session.interrupt(run, solver_id, f"the solver ended without a tool call reaching the rcbench server: {why}")
        return "interrupted"
    return "no_answer"


def solve(home: Path, run_dir: Path | None = None, parallel: int = 3, binary: str | None = None,
          limit: int | None = None, timeout_minutes: int = 120, check_only: bool = False, out=print,
          min_weekly_left: float = MIN_WEEKLY_LEFT) -> dict:
    """Solve what is left of a Codex run with a rolling pool of `codex exec` processes.

    Stops handing out ids as soon as the run is paused: by the tools (the web is down), by a spent
    subscription, or by several solvers in a row failing for reasons that are not the model's. It also pauses
    the run itself once less than `min_weekly_left` percent of the ChatGPT weekly limit is left, by what the
    last finished solver of any run reported: the solvers at work finish, no new one starts. An account with
    credits is not told when its plan's limit ends and the credits begin, so the reserve is what keeps a run
    inside the subscription.
    """
    session, run = S._open(home, run_dir)
    if run.get("harness") != "codex":
        raise CodexError(f"{run['run_dir']} was not opened for Codex solvers; open one with "
                         f"`rcbench sub-start ... --harness codex`")
    binary = find_binary(binary)
    tools = prepare(home, run, binary, out)
    if check_only:
        return {"checked": True}
    low = _reserve_reached(min_weekly_left)
    if low:
        raise CodexError(f"no solver was started: {low}. Wait for the reset, or lower --min-weekly-left")
    queue = S.status(home, Path(run["run_dir"]))["to_solve"][:limit]
    counts: dict[str, int] = {}
    stop = threading.Event()
    said = threading.Lock()

    def work(solver_id: str) -> None:
        if stop.is_set() or M.read(home / run["run_dir"]).get("pause"):
            return
        low = _reserve_reached(min_weekly_left)          # another run's solver may have reported it meanwhile
        if low:
            with said:
                if not stop.is_set():
                    stop.set()
                    session.pause(run, f"{low}. Continue with `rcbench sub-resume` and `rcbench codex-solve` "
                                       f"after the reset", soft=True)
            return
        how = solve_one(home, run, solver_id, binary, tools[S.split_id(solver_id)[1] == "closed"], timeout_minutes * 60)
        with said:
            counts[how] = counts.get(how, 0) + 1
            out(f"  {solver_id}: {how}")
            if how == "limit":
                stop.set()
                session.pause(run, "the ChatGPT subscription's limit was reached; continue with `rcbench sub-resume` "
                                   "and `rcbench codex-solve` when the window resets", soft=True)
            elif how == "interrupted":
                waiting = sum(1 for i in run["solver_ids"] if session.stored(run, "interrupted", i))
                if waiting >= S.INTERRUPTED_BEFORE_PAUSE:
                    stop.set()
                    session.pause(run, f"{waiting} Codex solvers were cut short for reasons that are not the model's; "
                                       f"see `rcbench sub-status`", soft=True)

    out(f"{len(queue)} solver ids to solve on {run['model']} at effort {run['effort']}, {parallel} at a time")
    with ThreadPoolExecutor(max_workers=max(1, parallel)) as pool:
        list(pool.map(work, queue))
    S.finish_run(home, run_dir=Path(run["run_dir"]))          # a checkpoint: results.jsonl from what was recorded
    known = weekly_left()
    if known:
        out(f"ChatGPT weekly limit: {100 - known[0]:.0f}% used, {known[0]:.0f}% left "
            f"(the run pauses below {min_weekly_left:.0f}% left)")
    return counts
