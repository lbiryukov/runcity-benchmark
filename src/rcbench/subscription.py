"""Subscription mode: riddles are solved and judged by Claude Code subagents instead of API calls.

One run covers the same riddles in one or several arms (by default `closed` and
`snapshot`). The orchestrating session opens the run (`rcbench sub-start`),
starts a solver subagent per solver id, then a `riddle-judge` subagent per
answered id, and collects the result (`rcbench sub-finish`).

A solver id is `<run>/<arm>/<event>/<checkpoint>`, e.g.
`20261128-174759-sub-sonnet/snapshot/berlin2026/cp761`. The run in the id decides
which run a tool call belongs to, and the arm decides what web the solver gets:

- `closed`    no web at all;
- `dated`     ordinary search limited to pages published before the game, no Time Machine;
- `snapshot`  the web as it was stored the day before the game (Time Machine);
- `live`      the current web, the organisers' site included: what looking the answer up is worth.

Solvers and judges have no tools except the ones served from here, and the two
sets are served by separate servers, so a solver cannot reach the answer key the
judge works from. The orchestrator only ever handles ids.

Runs are kept apart by construction. Everything a run is lives in its own
directory: `run.json` (settings, code revision, prompts, state), the tool-call
log, answers and verdicts per id. A tool call finds its run by the id it was
given and never by "the run that is open now", so two runs can be worked on at
the same time, or one after another in the same session, without an answer, a
verdict or a transcript landing in the wrong one. `data/run.json` only tells the
command line which run to use when none is named. What runs do share is the
search cache, which replays the answer to an identical request, and the count of
Time Machine requests, which belongs to the account. A run that stopped, for
whatever reason, is continued from its directory (`rcbench sub-resume`), and what
was done is not done again.

A solver that ran into its output limit and gave no answer has failed the riddle, whatever stopped it
afterwards: a turn that ends on the limit is told to go on, so such a solver thinks until a usage limit or the
operator ends it, and that end is not what kept the answer from coming. It is recorded as `exhausted`, scores
as an unsolved riddle (`no_answer`) and is not run again.

Four things are kept apart from "the solver failed":
- an infrastructure failure of the web tools interrupts the id; it is run again later and scores nothing;
- a spent budget or a rejected key pauses the whole run and notifies the operator;
- a subagent that never started is `not_started`;
- a solver that a safety classifier of the API stopped before it answered is `declined`. It scores nothing
  and is not run again as it is: the same request meets the same classifier, and such a stop is billed. It
  goes back in the queue only once the wording the solvers read has changed (`sub-resume --retry-declined`).

The classifier that has stopped solvers here is `reasoning_extraction`, which reads a request for the model's
reasoning in its output as an attempt to extract it; the documentation names a `reasoning` field in a tool
input among the usual causes. So a solver is asked for `clues`, a short account of which words of the riddle
point where, and nothing a solver reads asks it to write its thinking down.
"""
from __future__ import annotations

import inspect
import json
import os
import re
import threading
import time
from datetime import date, datetime, timezone
from pathlib import Path, PureWindowsPath

from . import grade as G
from . import guard
from . import manifest as M
from . import images
from . import usage as U
from . import trace
from .errors import InfraError, PauseRun
from .filters import SNAPSHOT_WINDOW, select
from .judge import PLACE_VERDICTS, REASONING_VERDICTS, RUBRIC, build_case
from .tasks import MIN_MARGIN_DAYS, Task, load_tasks
from .timemachine import DENY, Quota, TimeMachine, deny_for
from .timemachine import ToolError as RequestRejected

RUN_FILE = Path("data") / "run.json"     # which run the command line means when none is named; tools never read it
SCHEMA = 2                               # 2: ids carry the run, no coordinates, effort and usage are recorded
ARMS = ("closed", "dated", "snapshot", "live")
WEB_ARMS = ("dated", "snapshot", "live")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
# Who starts the solvers: an orchestrating Claude Code session (subagents on the Claude subscription), or
# `rcbench codex-solve` (`codex exec` processes on the ChatGPT subscription, see codex.py).
HARNESSES = ("claude", "codex")
RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
# Which subagent solves an id. A closed id goes to an agent that has no web tools at all.
SOLVER_AGENT = {"closed": "riddle-solver-offline", "dated": "riddle-solver", "snapshot": "riddle-solver",
                "live": "riddle-solver"}
WEB_TOOLS = ("web_search", "read_pages")
# Everything a subagent reads from the tools is in Russian, as the tasks are: notes, refusals, tool descriptions.
WEB_NOTE = {
    "snapshot": "web_search и read_pages показывают интернет таким, каким он был {date}, до игры; ничего более "
                "позднего там нет.",
    "dated": "web_search возвращает только страницы, опубликованные раньше {date}; игра прошла позже. read_pages "
             "открывает только страницы, которые вернул твой собственный поиск, поэтому сначала найди страницу, "
             "потом читай. Исключение — Википедия: её страницы открываются по адресу.",
    "live": "web_search и read_pages работают с сегодняшним интернетом.",
    "closed": "У этой задачи нет доступа в интернет. Опирайся на то, что знаешь.",
}
STOP = ("Веб-инструменты сейчас недоступны, и исправить это ты не можешь. Остановись и не сдавай ответ: эту "
        "задачу запустят заново позже.")
# Present in what get_task returns only for a riddle that has pictures; a riddle without them reads as before.
PICTURE_NOTE = ("К тексту КП приложено картинок: {n}. Они часть загадки: участники получили их вместе с текстом. "
                "Картинки показаны ниже, сразу после этого описания.")
NO_WEB = "У этой задачи нет доступа в интернет. Сдай лучший ответ, какой можешь."
NO_CALLS_LEFT = "Веб-вызовы для этой задачи закончились. Сдай лучший ответ, какой можешь."
NOTHING_TO_JUDGE = "По этому номеру ответ не сдан; судить нечего."
INTERRUPTED_BEFORE_PAUSE = 3   # this many ids interrupted and waiting means the web is down, not one request
DECLINED_BEFORE_PAUSE = 3      # this many solvers in a row stopped by a classifier means the wording, not the riddle
SOLVER_PROMPT_FILES = (".claude/agents/riddle-solver.md", ".claude/agents/riddle-solver-offline.md")
PROMPT_FILES = (*SOLVER_PROMPT_FILES, ".claude/agents/riddle-judge.md", ".claude/skills/run-benchmark/SKILL.md")
# The categories a classifier stop can name, as the API documents them; read from the error text a subagent ends with.
CLASSIFIER_CATEGORY = re.compile(r"\b(reasoning_extraction|frontier_llm|general_harms|cyber|bio)\b")


class ToolError(Exception):
    """Shown to the subagent as a failed tool call."""


def _prompts(home: Path) -> dict:
    """Every instruction a subagent of this run works under, copied so the run keeps it."""
    files = {name: (home / name).read_text(encoding="utf-8") for name in PROMPT_FILES if (home / name).exists()}
    tools: dict[str, str | None] = {}
    try:
        from . import judge_server, mcp_server
        for module in (mcp_server, judge_server):
            for name in module.TOOLS:
                tools[f"{module.server.name}.{name}"] = inspect.getdoc(getattr(module, name))
    except ImportError:          # the mcp package is only needed where the servers run
        pass
    return {"files": files, "launch": dict(trace.PROMPT), "tools": tools, "judge_rubric": RUBRIC,
            "guard": {"prompt": guard.PROMPT, "version": guard.VERSION, "effort": guard.EFFORT}}


def solver_wording(prompts: dict) -> str:
    """Short id of everything a solver reads from the harness: its instructions and its tools' descriptions.

    A classifier stop depends on this text, so a stopped id records it, and the id is run again only under
    another one. An answer records it too: answers of one run given under different wordings are told apart.
    """
    files, tools = prompts.get("files") or {}, prompts.get("tools") or {}
    return M.fingerprint({name: files.get(name) for name in SOLVER_PROMPT_FILES},
                         {name: text for name, text in tools.items() if name.startswith("rcbench.")})


def task_file(home: Path, recorded: str) -> Path:
    """A task file of a run. A run records the path it was opened with; in another copy of the repository,
    on another machine or system, the same file is the one of that name under `data/tasks`."""
    path = Path(recorded)
    return path if path.exists() else home / "data" / "tasks" / PureWindowsPath(recorded).name


def split_id(solver_id: str) -> tuple[str | None, str, str]:
    """(run id, arm, task id) of a solver id. The run id is None for an id from before ids carried it."""
    parts = solver_id.split("/")
    if parts[0] in ARMS and len(parts) > 1:
        return None, parts[0], "/".join(parts[1:])
    if len(parts) < 3 or parts[1] not in ARMS or not RUN_ID.fullmatch(parts[0]):
        raise ToolError(f"неизвестный номер {solver_id!r}")
    return parts[0], parts[1], "/".join(parts[2:])


def local_name(solver_id: str) -> str:
    """File name of an id inside its run's directory: the arm and the task, without the run."""
    _, arm, task_id = split_id(solver_id)
    return f"{arm}/{task_id}".replace("/", "_")


def start_run(home: Path, task_files: list[Path], model: str, arms: tuple[str, ...] = ("closed", "snapshot"),
              limit: int | None = None, margin_days: int = 1, quota: int | None = None, max_requests: int = 100,
              with_images: bool = False, allow_old_games: bool = False, effort: str = "xhigh",
              guard_mode: str = "model", guard_model: str = guard.DEFAULT_MODEL,
              model_cutoff: str | None = None, harness: str = "claude", only: list[str] | None = None) -> dict:
    if effort not in EFFORTS:
        raise ValueError(f"effort must be one of {EFFORTS}")
    if harness not in HARNESSES:
        raise ValueError(f"harness must be one of {HARNESSES}")
    if guard_mode not in guard.MODES:
        raise ValueError(f"guard must be one of {guard.MODES}")
    if margin_days < MIN_MARGIN_DAYS:
        raise ValueError(f"the web must be cut off at least {MIN_MARGIN_DAYS} day before the game; "
                         f"margin_days={margin_days} is not allowed")
    arms = tuple(dict.fromkeys(arms))
    tasks = [t for f in task_files for t in load_tasks(f)]
    # The task set must be the same in every arm, so the strictest arm's filter applies to all.
    # Photo riddles wait until the solver can be shown the picture.
    strictest = next((arm for arm in ("snapshot", "dated") if arm in arms), arms[0])
    picked, excluded, notes = select(tasks, strictest, margin_days, limit, with_images, allow_old_games,
                                     model_cutoff, only)
    if not picked:
        raise ValueError("no tasks to run: every checkpoint was excluded. " + " ".join(notes))
    # A picture riddle is shown from the repository, never from the site: the files and their hashes are fixed
    # here, so every solver and judge of the run gets the same bytes.
    pictures = {t.id: images.of_task(home, t) for t in picked if "image" in t.media}
    absent = sorted(i for i, found in pictures.items() if not found)
    if absent:
        raise ValueError(f"the pictures of {len(absent)} riddles are not in data/images/ (download them with "
                         f"`rcbench images <task files>`): {', '.join(absent)}")
    pictures = {i: [{"file": p["file"], "format": p["format"], "sha256": p["sha256"]} for p in found]
                for i, found in pictures.items()}
    if "snapshot" in arms:
        spent = Quota(home / "data" / "quota.json", quota)
        if min(spent.remaining("search"), spent.remaining("context")) <= 0:
            raise PauseRun(f"the Time Machine budget is spent ({quota} requests per API); a snapshot arm cannot search")
    run_id = f"{datetime.now(timezone.utc):%Y%m%d-%H%M%S}-sub-{model}"
    if not RUN_ID.fullmatch(run_id):
        raise ValueError(f"the model label {model!r} cannot be part of a run id: use letters, digits, '.', '_' and '-'")
    run_dir = Path("runs") / run_id
    (home / run_dir).mkdir(parents=True, exist_ok=False)   # a new run never inherits another run's files
    code, prompts = M.code_version(), _prompts(home)
    if harness == "codex":
        from . import codex                 # what a Codex solver is given besides the tools: its configuration
        prompts["codex"] = {"config": codex.config_text(home)}
    files = {str(Path(f).resolve()): M.sha256_file(Path(f)) for f in task_files}
    config = {"model": model, "harness": harness, "effort": effort, "arms": list(arms), "margin_days": margin_days,
              "max_requests": max_requests, "with_images": with_images, "allow_old_games": allow_old_games,
              "limit": limit, "model_cutoff": str(model_cutoff), **({"only": sorted(only)} if only else {}),
              "judge_model": "opus (pinned in .claude/agents/riddle-judge.md)",
              # what keeps the game's own pages from the solvers of the snapshot and dated arms
              "guard": guard_mode, "guard_model": guard_model if guard_mode == "model" else None,
              # the sites a solver of each web arm can neither find nor open; none in the live arm
              "deny": {arm: list(deny_for(arm)) for arm in arms if arm in WEB_ARMS}}
    run = {"schema": SCHEMA, "run_id": run_id, "run_dir": run_dir.as_posix(), "created_at": M.now(), "started_at": time.time(),
           "status": "running", **config, "quota": quota,
           "config": config, "config_sha": M.fingerprint(config, code, prompts, files, *([pictures] if pictures else [])),
           "code": code, "environment": M.environment(), "prompts": prompts,
           "task_files": list(files), "tasks": {"files": files, "selected": [t.id for t in picked], "excluded": excluded,
                                                **({"pictures": pictures} if pictures else {})},
           "task_ids": [t.id for t in picked],
           "solver_ids": [f"{run_id}/{arm}/{t.id}" for arm in arms for t in picked],
           "skipped": excluded, "notes": notes}
    M.write(home / run_dir, run)
    _point(home, run_dir)
    return run


def _point(home: Path, run_dir: Path) -> None:
    (home / RUN_FILE).parent.mkdir(parents=True, exist_ok=True)
    (home / RUN_FILE).write_text(json.dumps({"run_dir": Path(run_dir).as_posix()}), encoding="utf-8")


class Session:
    """Tool handlers. The run is found from the id of each call and its file is re-read every time, so one
    server serves any number of runs, and none of them through shared state."""

    def __init__(self, home: Path, client=None, checker=None):
        self.home, self._client, self._checker = home, client, checker
        # The tool server calls in from several threads at once, one per solver id at most.
        self._local = threading.local()        # what the call in progress adds to its log record
        self._pausing = threading.Lock()

    # --- run state -------------------------------------------------------------------------

    def run(self, run_id: str | None = None) -> dict:
        """The run with this id. Without an id: the run the command line last opened or resumed, which is
        also where an id from before ids carried their run is looked up."""
        if run_id is not None:
            own = self.home / "runs" / run_id / "run.json"
            if not RUN_ID.fullmatch(run_id) or not own.exists():
                raise ToolError(f"неизвестный номер: запуска {run_id!r} нет")
            return json.loads(own.read_text(encoding="utf-8"))
        path = self.home / RUN_FILE
        if not path.exists():
            raise ToolError("no run is open")
        pointer = json.loads(path.read_text(encoding="utf-8"))
        own = self.home / pointer["run_dir"] / "run.json"
        return json.loads(own.read_text(encoding="utf-8")) if own.exists() else pointer   # else: a run from before run.json

    def locate(self, solver_id: str) -> tuple[dict, str, Task]:
        """The run, the arm and the task an id stands for."""
        run_id, arm, task_id = split_id(solver_id)
        run = self.run(run_id)
        if solver_id not in run["solver_ids"]:
            raise ToolError(f"неизвестный номер {solver_id!r}")
        return run, arm, self.task(run, solver_id)[1]

    def task(self, run: dict, solver_id: str) -> tuple[str, Task]:
        if solver_id not in run["solver_ids"]:
            raise ToolError(f"неизвестный номер {solver_id!r}")
        _, arm, task_id = split_id(solver_id)
        return arm, next(t for f in run["task_files"] for t in load_tasks(task_file(self.home, f)) if t.id == task_id)

    def _path(self, run: dict, kind: str, solver_id: str) -> Path:
        ext = "jsonl" if kind == "calls" else "json"
        return self.home / run["run_dir"] / kind / f"{local_name(solver_id)}.{ext}"

    def calls(self, run: dict, solver_id: str) -> list[dict]:
        path = self._path(run, "calls", solver_id)
        # split on "\n" only: str.splitlines() also breaks on U+2028 and the like, which pages carry and json.dumps keeps raw
        return [json.loads(line) for line in path.read_text(encoding="utf-8").split("\n") if line] if path.exists() else []

    def started(self, run: dict, solver_id: str) -> bool:
        path = self._path(run, "calls", solver_id)
        return path.exists() and path.stat().st_size > 0

    def stored(self, run: dict, kind: str, solver_id: str) -> dict | None:
        path = self._path(run, kind, solver_id)
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def _store(self, run: dict, kind: str, solver_id: str, value: dict) -> None:
        path = self._path(run, kind, solver_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        M.write_whole(path, json.dumps(value, ensure_ascii=False))   # other ids' calls read these files meanwhile

    def _log(self, run: dict, solver_id: str, tool: str, args: dict, output, error: bool, **more) -> None:
        path = self._path(run, "calls", solver_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"at": M.now(), "tool": tool, "input": args, "output": output, "error": error, **more},
                               ensure_ascii=False) + "\n")

    def interrupt(self, run: dict, solver_id: str, reason: str) -> None:
        """This id was cut short by something that is not the solver's doing; it will be run again."""
        self._store(run, "interrupted", solver_id, {"reason": reason, "at": M.now()})

    def pause(self, run: dict, reason: str, soft: bool = False) -> None:
        """Stop handing out web access until a person has dealt with the cause, and tell them.

        A soft pause only tells the orchestrator to start no more solvers: the tools go on serving the
        solvers already at work, which have done nothing to be cut short for. A hard pause replaces a soft one.
        """
        with self._pausing:                       # two solvers can hit the same wall at the same moment
            run_dir = self.home / run["run_dir"]
            now = json.loads((run_dir / "run.json").read_text(encoding="utf-8")) if (run_dir / "run.json").exists() else run
            if now.get("pause") and (soft or not now["pause"].get("soft")):
                return
            now.update(status="paused", pause={"reason": reason, "at": M.now(), **({"soft": True} if soft else {})})
            M.write(run_dir, now)
        M.notify(os.environ.get("RCBENCH_NOTIFY_URL"),
                 f"rcbench run {run.get('run_id', run['run_dir'])} is paused: {reason}. "
                 f"Continue with: rcbench sub-resume {run['run_dir']}")

    # --- solver tools ----------------------------------------------------------------------

    def call(self, tool: str, solver_id: str, **args):
        """Run one solver tool call and log it, whether it succeeds or fails."""
        run, arm, task = self.locate(solver_id)
        if run.get("pause") and not run["pause"].get("soft") and arm != "closed" and tool != "submit_answer":
            # A solver turned away at the door has not started the task; one caught mid-way is interrupted.
            if self.calls(run, solver_id) and not self.stored(run, "answers", solver_id):
                self.interrupt(run, solver_id, f"the run was paused: {run['pause']['reason']}")
            raise ToolError(STOP)
        self._local.more, self._local.attached = {}, []
        handler = getattr(self, f"_{tool}")
        inspect.signature(handler).bind(run, solver_id, arm, task, **args)   # a call with the wrong arguments is the caller's fault
        try:
            output = handler(run, solver_id, arm, task, **args)
        except (ToolError, RequestRejected) as e:   # the solver's own doing; it may try again
            self._log(run, solver_id, tool, args, str(e), True)
            raise ToolError(str(e)) from e
        except Exception as e:
            # Anything else is not the solver's doing: the web or a budget (InfraError, PauseRun), or a fault of
            # the harness itself, such as a log or cache file it cannot read. A solver left to go on would answer
            # without the tools it was promised, so the id is interrupted and run again.
            reason = str(e) if isinstance(e, (PauseRun, InfraError)) else f"harness fault in {tool}: {type(e).__name__}: {e}"
            self.interrupt(run, solver_id, reason)
            self._log(run, solver_id, tool, args, reason, True)
            waiting = sum(1 for i in run["solver_ids"] if self._marked(run, i))
            if isinstance(e, PauseRun):
                self.pause(run, reason)
            elif waiting >= INTERRUPTED_BEFORE_PAUSE:
                self.pause(run, f"{waiting} tasks were interrupted by infrastructure failures, last: {reason}")
            raise ToolError(STOP) from e
        self._log(run, solver_id, tool, args, output, False, **self._local.more)
        return output

    def _marked(self, run: dict, solver_id: str) -> bool:
        return self._path(run, "interrupted", solver_id).exists()

    def _cutoff(self, run: dict, task: Task) -> datetime:
        """The instant this run's web ends for this task. A run whose margin is below a day stops here."""
        try:
            return task.snapshot_as_of(run["margin_days"])
        except ValueError as e:
            raise PauseRun(str(e)) from e

    def _get_task(self, run: dict, solver_id: str, arm: str, task: Task) -> dict:
        day = self._cutoff(run, task).date().isoformat() if arm != "closed" else None
        shown = self._attach(run, task)
        if shown:
            self._local.more = {"pictures": shown}      # the call log says which files went out, not their bytes
        return {"task_id": solver_id, "game": task.event_title, "city": task.city, "web": WEB_NOTE[arm].format(date=day),
                "checkpoint_text": task.description, **({"pictures": PICTURE_NOTE.format(n=len(shown))} if shown else {}),
                "on_site_question": task.question,
                "web_calls_allowed": 0 if arm == "closed" else _max_requests(run)}

    def _attach(self, run: dict, task: Task) -> list[dict]:
        """Read the pictures the run recorded for this riddle and hold them for the tool server to send
        beside the text. Returns what was attached: file and hash. A file that is gone or has changed is a
        fault of the harness, not of the caller."""
        recorded = (run.get("tasks") or {}).get("pictures", {}).get(task.id, [])
        self._local.attached = [(images.read(self.home, p), p["format"]) for p in recorded]
        return [{"file": p["file"], "sha256": p["sha256"]} for p in recorded]

    def attached(self) -> list[tuple[bytes, str]]:
        """The pictures of the call this thread has just made, as (bytes, format); each is handed out once."""
        out, self._local.attached = getattr(self._local, "attached", []), []
        return out

    def _web(self, run: dict, solver_id: str, arm: str, task: Task, tool: str, **args) -> list[dict]:
        if arm == "closed":
            raise ToolError(NO_WEB)
        if self.stored(run, "interrupted", solver_id):
            raise ToolError(STOP)
        used = sum(1 for c in self.calls(run, solver_id) if c["tool"] in WEB_TOOLS and not c["error"])
        if used >= _max_requests(run):
            raise ToolError(NO_CALLS_LEFT)
        cutoff = self._cutoff(run, task)
        snapshot = cutoff if arm == "snapshot" else None
        if snapshot and datetime.now(timezone.utc) - snapshot > SNAPSHOT_WINDOW:
            raise InfraError("the game left the 365-day snapshot window while the run was open")
        try:
            # The live arm has no cutoff and no denied site by design; for the other two the game's date goes
            # along, and the request is refused there unless the cutoff is at least a day before it.
            tm = TimeMachine(snapshot, self.home / "data" / "cache", Quota(self.home / "data" / "quota.json", run["quota"]),
                             deny=_deny(run, arm), client=self._client, published_before=cutoff.date() if arm == "dated" else None,
                             game_date=date.fromisoformat(task.event_date) if arm != "live" else None)
        except ValueError as e:
            raise PauseRun(f"the web tools refused to work: {e}") from e
        stamp = {"cutoff": tm.cutoff.isoformat()} if tm.cutoff else {}   # what the request was actually limited to
        if tool == "web_search":
            output = tm.search(**args)
            more = {"cached": tm.last_from_cache, **stamp}
            if tm.cutoff:
                more["dropped_by_date"] = tm.last_dropped
        else:
            found = None
            if arm == "dated":      # a page may be read only if one of this solver's dated searches returned it
                found = {r["url"] for c in self.calls(run, solver_id) if c["tool"] == "web_search" and not c["error"]
                         for r in c["output"]}
            output = tm.read(**args, only=found)
            more = {"cached": tm.last_from_cache, **stamp}
        # Pages that give the game away are taken out before the solver sees them. A run from before this
        # check existed has no setting for it and goes on as it was started.
        mode = run.get("guard", "off") if arm in guard.GUARDED_ARMS else "off"
        if mode != "off":
            output, report = guard.screen(task, tool, output, mode, self.home / "data" / "cache", self._check_with(run))
            more["guard"] = report
        self._local.more = more
        return output

    def _check_with(self, run: dict):
        """The checking model of this run; built on first use, and only for a run that asks for one."""
        if run.get("guard") != "model":
            return None
        if self._checker is None:
            self._checker = guard.HeadlessClaude(run.get("guard_model") or guard.DEFAULT_MODEL)
        return self._checker

    def _web_search(self, run: dict, solver_id: str, arm: str, task: Task, queries: list[str]) -> list[dict]:
        if arm != "closed" and not any(q.strip() for q in queries):
            raise ToolError("поиску нужен хотя бы один запрос")
        return self._web(run, solver_id, arm, task, "web_search", queries=queries)

    def _read_pages(self, run: dict, solver_id: str, arm: str, task: Task, urls: list[str]) -> list[dict]:
        return self._web(run, solver_id, arm, task, "read_pages", urls=urls)

    def _submit_answer(self, run: dict, solver_id: str, arm: str, task: Task, place: str, clues: str,
                       onsite_answer: str = "") -> str:
        if self.stored(run, "interrupted", solver_id):
            raise ToolError("Эта задача прервана из-за сбоя инфраструктуры и будет запущена заново. "
                            "Ответ не записан.")
        if self.stored(run, "answers", solver_id):
            raise ToolError("Ответ на эту задачу уже записан.")
        if not place.strip() or not clues.strip():
            raise ToolError("Нужны и place, и clues; сдай ответ ещё раз.")
        self._store(run, "answers", solver_id, {"place": place, "clues": clues,
                                                "onsite_answer": (onsite_answer or "").strip(), "at": M.now(),
                                                "wording": solver_wording(_prompts(self.home))})
        return "recorded"

    # --- judge tools -----------------------------------------------------------------------

    def get_case(self, case_id: str) -> dict:
        """Everything the judge needs: the riddle, the organisers' key, and what the solver did."""
        self._local.attached = []
        run, arm, task = self.locate(case_id)
        answer = self.stored(run, "answers", case_id)
        if not answer:
            raise ToolError(NOTHING_TO_JUDGE)
        trail = [{"tool": c["tool"], "input": c["input"],
                  "results": [{"title": r.get("title"), "url": r.get("url")} for r in c["output"]]}
                 for c in self.calls(run, case_id) if c["tool"] in WEB_TOOLS and not c["error"]]
        return build_case(case_id, task, answer, arm != "closed", trail, pictures=len(self._attach(run, task)))

    def submit_verdict(self, case_id: str, place: str, reasoning: str, knows_answer: bool, comment: str) -> str:
        run, _, _ = self.locate(case_id)
        if not self.stored(run, "answers", case_id):
            raise ToolError(NOTHING_TO_JUDGE)
        if self.stored(run, "verdicts", case_id):
            raise ToolError("Вердикт по этому делу уже записан.")
        if place not in PLACE_VERDICTS or reasoning not in REASONING_VERDICTS:
            raise ToolError(f"place должно быть одним из {PLACE_VERDICTS}, reasoning — одним из {REASONING_VERDICTS}")
        self._store(run, "verdicts", case_id, {"place": place, "reasoning": reasoning,
                                               "knows_answer": bool(knows_answer), "comment": comment, "at": M.now()})
        return "recorded"


def with_pictures(value: dict, pictures: list[tuple[bytes, str]]):
    """What a tool server sends for a task or a case: the JSON text, then the riddle's pictures, if it has any.

    Without pictures the result is what it always was, the text and the same value as structured content.
    With pictures it carries no structured content: a client that is given one may show it instead of the
    content blocks, and the pictures would be lost on the way.
    """
    import base64

    import pydantic_core
    from mcp.types import CallToolResult, ImageContent, TextContent

    text = TextContent(type="text", text=pydantic_core.to_json(value, fallback=str, indent=2).decode())
    if not pictures:
        return CallToolResult(content=[text], structured_content=value)
    shown = [ImageContent(type="image", data=base64.b64encode(data).decode(), mime_type=f"image/{fmt}")
             for data, fmt in pictures]
    return CallToolResult(content=[text, *shown])


def _max_requests(run: dict) -> int:
    """Web calls one solver may make, searches and page reads together."""
    return run["max_requests"] if "max_requests" in run else run["max_searches"] + run["max_reads"]


def _open(home: Path, run_dir: Path | None) -> tuple[Session, dict]:
    """The run a command means: the one named, else the one the command line last opened or resumed."""
    session = Session(home)
    if run_dir is None:
        return session, session.run()
    own = home / Path(run_dir) / "run.json"      # an absolute path stays as it is
    if not own.exists():
        raise ToolError(f"{run_dir} has no run.json")
    return session, json.loads(own.read_text(encoding="utf-8"))


def status(home: Path, run_dir: Path | None = None) -> dict:
    """Where the run stands: is it paused, which ids need a solver (new or again), which answers need a judge."""
    session, run = _open(home, run_dir)
    interrupted = [i for i in run["solver_ids"] if session.stored(run, "interrupted", i)]
    answered = [i for i in run["solver_ids"] if session.stored(run, "answers", i)]
    declined = [i for i in run["solver_ids"] if session.stored(run, "declined", i) and i not in interrupted]
    exhausted = [i for i in run["solver_ids"] if session.stored(run, "exhausted", i)
                 and i not in interrupted and i not in answered]
    return {"harness": run.get("harness", "claude"),       # who starts the solvers of this run
            "paused": (run.get("pause") or {}).get("reason"),
            "paused_all_arms": bool((run.get("pause") or {}).get("soft")),
            # whether an id was started is asked of the file, not of its records: a log that cannot be read
            # must not take the status of the whole run down with it
            "to_solve": [i for i in run["solver_ids"]
                         if not session.started(run, i) and i not in interrupted and i not in declined
                         and i not in exhausted],
            "to_retry": interrupted,
            "to_judge": [i for i in answered if not session.stored(run, "verdicts", i)],
            # stopped by a safety classifier before an answer: not solved again under the same wording
            "declined": declined,
            # ran into the output limit and gave no answer: an unsolved riddle, not solved again
            "exhausted": exhausted}


def solver_agent(solver_id: str) -> str:
    """The subagent type that solves this id."""
    return SOLVER_AGENT[split_id(solver_id)[1]]


def _exhaust(session: Session, run: dict, solver_id: str, stops: int, then: str | None = None) -> dict:
    """Record that the solver ran into its output limit and gave no answer: the riddle is unsolved, the id is
    not run again, and whatever ended the solver afterwards is kept as a note, not as the cause."""
    marker = session._path(run, "interrupted", solver_id)
    if marker.exists():
        marker.unlink()
    record = {"kind": "exhausted", "stops": stops, "at": M.now(),
              "reason": f"the solver ran into its output limit {stops} time(s) and gave no answer"
                        + (f"; it was then stopped: {then}" if then else "")}
    session._store(run, "exhausted", solver_id, record)
    return record


def mark_infra(home: Path, solver_id: str, reason: str, transcripts_root: Path | None = None) -> dict | None:
    """The orchestrator's way to say a subagent died for reasons that are not the model's (usage limit, crash).

    A solver that had run into its output limit by then did not lose its answer to that death: it is recorded
    as exhausted, an unsolved riddle, and the record is returned. Otherwise the id is interrupted and run again.
    """
    session = Session(home)
    run, _, _ = session.locate(solver_id)
    if session.stored(run, "answers", solver_id):
        raise ValueError(f"{solver_id} has a recorded answer; it is not an infrastructure failure")
    stops = trace.output_limit_stops(home / run["run_dir"], solver_id, local_name(solver_id),
                                     transcripts_root or Path.home() / ".claude" / "projects", run.get("started_at", 0.0))
    if stops:
        return _exhaust(session, run, solver_id, stops, reason)
    session.interrupt(run, solver_id, reason)
    return None


def mark_declined(home: Path, solver_id: str, reason: str) -> dict:
    """The orchestrator's way to say a safety classifier of the API stopped a solver before it answered.

    The id scores nothing and stays out of the queue: the same request would meet the same classifier, and
    such a stop is billed. Several in a row mean the wording is at fault and not one riddle, so the run is
    paused for a person to change it. Returns the run's status.
    """
    session = Session(home)
    run, _, _ = session.locate(solver_id)
    if session.stored(run, "answers", solver_id):
        raise ValueError(f"{solver_id} has a recorded answer; a solver that went on to answer is not declined")
    found = CLASSIFIER_CATEGORY.search(reason)
    session._store(run, "declined", solver_id, {"kind": "declined", "reason": reason, "at": M.now(),
                                               "category": found.group(1) if found else None,
                                               "wording": solver_wording(_prompts(home))})
    streak = _declined_in_a_row(session, run)
    if streak >= DECLINED_BEFORE_PAUSE:
        session.pause(run, f"{streak} solvers in a row were stopped by a safety classifier, last: {reason}. Another "
                           f"try with the same request ends the same way: the wording the solvers read has to change",
                      soft=True)
    return status(home, Path(run["run_dir"]))


def _declined_in_a_row(session: Session, run: dict) -> int:
    """How many of the run's latest solver outcomes, answers and classifier stops taken together, are stops."""
    outcomes = []
    for solver_id in run["solver_ids"]:
        for kind in ("answers", "declined"):
            record = session.stored(run, kind, solver_id)
            if record:
                outcomes.append((record.get("at") or "", kind))
    streak = 0
    for _, kind in sorted(outcomes, reverse=True):
        if kind != "declined":
            break
        streak += 1
    return streak


def _set_aside(session: Session, run: dict, solver_id: str, record: Path | dict) -> None:
    """Move an attempt out of the way so that the id starts over: its calls, its answer and verdict if it got
    that far, its transcripts, and the record of why it does not stand, all under `retries/` with the number
    of the attempt."""
    archive = session.home / run["run_dir"] / "retries"
    archive.mkdir(exist_ok=True)
    stem = local_name(solver_id)
    earlier = [int(m.group(1)) for p in archive.iterdir() if (m := re.fullmatch(re.escape(stem) + r"\.(\d+)\..+", p.name))]
    n = max(earlier, default=0) + 1
    moves = [(session._path(run, "calls", solver_id), "jsonl"), (session._path(run, "answers", solver_id), "answer.json"),
             (session._path(run, "verdicts", solver_id), "verdict.json")]
    moves += [(session.home / run["run_dir"] / "transcripts" / f"{role}_{stem}.jsonl", f"{role}.jsonl")
              for role in ("solver", "judge")]
    for path, suffix in moves:
        if path.exists():
            path.replace(archive / f"{stem}.{n}.{suffix}")
    if isinstance(record, Path):
        record.replace(archive / f"{stem}.{n}.json")
    else:
        M.write_whole(archive / f"{stem}.{n}.json", json.dumps(record, ensure_ascii=False))


def redo(home: Path, solver_id: str, reason: str) -> None:
    """Set a finished attempt aside and put its id back in the queue: the operator's decision that the attempt
    does not stand, for example an answer given after a safety classifier had stopped the solver mid-way."""
    session = Session(home)
    run, _, _ = session.locate(solver_id)
    if not session.started(run, solver_id) and not session.stored(run, "exhausted", solver_id):
        raise ValueError(f"{solver_id} has no attempt to set aside")
    for kind in ("interrupted", "declined", "exhausted"):
        marker = session._path(run, kind, solver_id)
        if marker.exists():
            marker.unlink()         # the record written below says why the attempt was set aside
    _set_aside(session, run, solver_id, {"kind": "redo", "reason": reason, "at": M.now(),
                                         "wording": solver_wording(_prompts(home))})


def resume_run(home: Path, run_dir: Path | None = None, quota: int | None = None,
               retry_declined: bool = False) -> dict:
    """Continue a run: make it the command line's run again, lift the pause, and put interrupted ids back in
    the queue.

    An interrupted id starts over with a fresh solver; its earlier calls are kept under `retries/`, and what
    it already searched is served from the cache without spending quota. An id stopped by a safety classifier
    stays where it is unless `retry_declined`, and even then goes back only if the wording the solvers read
    is no longer the one it was stopped under.
    """
    if run_dir is not None:
        if not (home / run_dir / "run.json").exists():
            raise ValueError(f"{run_dir} has no run.json to resume from")
        _point(home, run_dir)
    session = Session(home)
    run = session.run()
    if quota is not None:
        run["quota"] = quota
    if "snapshot" in run["arms"]:
        spent = Quota(home / "data" / "quota.json", run["quota"])
        if min(spent.remaining("search"), spent.remaining("context")) <= 0:
            raise PauseRun(f"the Time Machine budget is still spent ({run['quota']} requests per API); "
                           f"pass --quota with the account's new limit once it is raised")
    code = M.code_version()
    wording = solver_wording(_prompts(home))
    retried, retried_declined, declined_kept = [], [], []
    for solver_id in run["solver_ids"]:
        declined = session.stored(run, "declined", solver_id)
        if declined and (not retry_declined or declined.get("wording") == wording):
            declined_kept.append(solver_id)
        elif declined:
            _set_aside(session, run, solver_id, session._path(run, "declined", solver_id))
            retried_declined.append(solver_id)
        marker = session._path(run, "interrupted", solver_id)
        if marker.exists():
            _set_aside(session, run, solver_id, marker)
            session._path(run, "exhausted", solver_id).unlink(missing_ok=True)   # noted before the interruption
            retried.append(solver_id)
    files = (run.get("tasks") or {}).get("files") or {}
    tasks_changed = sorted(f for f, sha in files.items()
                           if not task_file(home, f).exists() or M.sha256_file(task_file(home, f)) != sha)
    run.setdefault("resumes", []).append({"at": M.now(), "code": code, "retried": retried,
                                          "retried_declined": retried_declined, "declined_kept": declined_kept,
                                          "wording": wording,
                                          "wording_changed": "prompts" in run and wording != solver_wording(run["prompts"]),
                                          "code_changed": code["git_commit"] != (run.get("code") or {}).get("git_commit"),
                                          "tasks_changed": tasks_changed})
    run["status"] = "running"
    run.pop("pause", None)
    M.write(home / run["run_dir"], run)
    return run


def _deny(run: dict, arm: str) -> tuple[str, ...]:
    """The sites denied to this run's solvers of this arm. A run opened when the organisers' site was
    cut out of every arm, the live one too, has no setting for it and goes on as it was started."""
    return tuple(run.get("deny", {}).get(arm, DENY))


def _step(call: dict, task: Task, arm: str, deny: tuple[str, ...] = DENY) -> dict:
    """One tool call as a results row keeps it: what was asked and what came back by title, address and
    date, with the leak signs already read from the full output. The page text stays in `calls/`."""
    step = {k: call[k] for k in ("at", "tool", "input", "error", "cached", "cutoff", "dropped_by_date") if k in call}
    if call["error"]:
        step["message"] = call["output"]
    elif call["tool"] in WEB_TOOLS:
        step["results"] = [{k: item[k] for k in ("url", "title", "date", "last_updated", "status") if item.get(k) is not None}
                           for item in call["output"]]
        step["signs"] = G.leak_signs(call["output"], task, arm, deny, cutoff=call.get("cutoff"))
    if call.get("guard"):       # what the leak check did on this call; the reasons are in the call log
        report = call["guard"]
        step["guard"] = {**{k: report[k] for k in ("mode", "checked", "cached", "calls") if k in report},
                         "withheld": [{"url": w["url"], "by": w["by"]} for w in report["withheld"]]}
    return step


def _guard_total(run: dict, arm: str, calls: list[dict]) -> dict | None:
    """What the leak check did for one solver: pages withheld, requests to the checking model and their cost."""
    if arm not in guard.GUARDED_ARMS or run.get("guard", "off") == "off":
        return None
    reports = [c["guard"] for c in calls if c.get("guard")]
    total = {"mode": run["guard"], "model": run.get("guard_model"),
             "withheld": sum(len(r["withheld"]) for r in reports)}
    for name in ("checked", "cached", "calls", "seconds", "input_tokens", "output_tokens"):
        total[name] = round(sum(r.get(name, 0) for r in reports), 1)
    total["models"] = sorted({m for r in reports for m in r.get("models", [])})
    return total


def _seconds(calls: list[dict]) -> float | None:
    """From the solver's first tool call to its answer, by the tool log: the fallback when no transcript is at hand."""
    done = [c["at"] for c in calls if c["tool"] == "submit_answer" and not c["error"]]
    if not calls or not done:
        return None
    return (datetime.fromisoformat(done[-1]) - datetime.fromisoformat(calls[0]["at"])).total_seconds()


def finish_run(home: Path, transcripts_root: Path | None = None, run_dir: Path | None = None,
               full_transcripts: bool = False) -> tuple[Path, list[dict]]:
    """Collect the run from what the tools recorded; the subagents' own reports are not used.

    The session transcripts of the solvers and judges are brought into the run, and any call to a tool
    outside the benchmark's own, or with an id that is not the subagent's own, turns into a flag on that id.
    Safe to call at any point of a run: it rewrites results.jsonl from the files, so it also serves as a
    checkpoint.
    """
    session, run = _open(home, run_dir)
    run_dir = home / run["run_dir"]
    effort = run.get("effort")
    started_under = solver_wording(run["prompts"]) if run.get("prompts") else None
    traces = trace.collect(run_dir, {i: local_name(i) for i in run["solver_ids"]},
                           transcripts_root or Path.home() / ".claude" / "projects",
                           run.get("started_at", 0.0), run["model"], effort, full_transcripts)
    rows = []
    for solver_id in run["solver_ids"]:
        arm, task = session.task(run, solver_id)
        calls = session.calls(run, solver_id)
        answer = session.stored(run, "answers", solver_id)
        verdict = session.stored(run, "verdicts", solver_id)
        interrupted = session.stored(run, "interrupted", solver_id)
        declined = session.stored(run, "declined", solver_id)
        exhausted = session.stored(run, "exhausted", solver_id)
        solver = traces[solver_id]["solver"] or {}
        # A solver that ran into its output limit and has no answer failed the riddle, also when nothing
        # recorded how it ended (the operator stopped it, or its calls were set aside for another try).
        if not (answer or declined or interrupted or exhausted) and solver.get("output_limit_stops"):
            exhausted = _exhaust(session, run, solver_id, solver["output_limit_stops"])
        ok = lambda tool: sum(1 for c in calls if c["tool"] == tool and not c["error"])  # noqa: E731
        if interrupted:
            state = "infra_error"
        elif answer:
            state = "judged" if verdict else "answered"
        elif declined:
            state = G.DECLINED
        elif exhausted:
            state = "no_answer"
        else:
            state = "no_answer" if calls else "not_started"
        seconds = solver.get("seconds")
        row = {"run_id": run.get("run_id"), "config_sha": run.get("config_sha"),
               "task_id": task.id, "solver_id": solver_id, "model": run["model"], "effort": effort, "mode": arm,
               # the day the web ended for this task, and the game's day it has to precede
               "snapshot": task.snapshot_as_of(run["margin_days"]).date().isoformat() if arm in G.DATED_MODES else None,
               "game_date": task.event_date,
               "deny": list(_deny(run, arm)) if arm in WEB_ARMS else None,   # the sites this solver could not reach
               "answer": answer, "verdict": verdict, "status": state,
               "searches": ok("web_search"), "reads": ok("read_pages"),
               "cache_hits": sum(bool(c.get("cached")) for c in calls),
               # time and tokens of the solver; the judge's are under trace.judge
               "seconds": seconds if seconds is not None else _seconds(calls),
               "turns": solver.get("turns"),
               **{name: solver.get(name) for name in (*trace.TOKENS.values(), "thinking_tokens")},
               "calls": session._path(run, "calls", solver_id).relative_to(run_dir).as_posix() if calls else None,
               "guard": _guard_total(run, arm, calls),
               "transcript": [_step(c, task, arm, _deny(run, arm)) for c in calls],
               "trace": {role: traces[solver_id][role] for role in ("solver", "judge")},
               "human_rate": task.human_rate, "human_taken": task.human_taken, "human_teams": task.human_teams}
        if interrupted:
            row["error"] = interrupted["reason"]
        elif exhausted and not answer:
            row["error"] = exhausted["reason"]
            row["exhausted"] = {k: exhausted.get(k) for k in ("stops", "at")}
        elif state == G.DECLINED:
            row["error"] = declined["reason"]
            row["declined"] = {k: declined.get(k) for k in ("category", "wording", "at")}
        row.update(G.grade(row, task))
        row["flags"] = G.audit(row, task) + traces[solver_id]["flags"]
        # Under Codex a picture reaches the model only if the model's own script passes it on (see
        # codex.session_facts). An answer given without the picture is an answer to half a riddle: say so.
        expected = [p["sha256"] for p in (run.get("tasks") or {}).get("pictures", {}).get(task.id, [])]
        if expected and answer and solver.get("harness") == "codex":
            shown = solver.get("pictures_shown")
            if shown is None:
                row["flags"].append("whether the solver's model was shown the riddle's picture was not recorded")
            elif not {p["sha256"] for p in shown} >= set(expected):
                seen = sum(1 for sha in expected if sha in {p["sha256"] for p in shown})
                row["flags"].append(f"the solver's model was not shown the riddle's picture: {seen} of {len(expected)} "
                                    f"reached it as a picture")
        # Answers of one run are comparable when the solvers read the same instructions. An id solved again
        # after the wording changed says so; an answer from before the wording was recorded says nothing.
        if answer and answer.get("wording") and started_under and answer["wording"] != started_under:
            row["flags"].append(f"answered under solver instructions changed since the run started "
                                f"({started_under} -> {answer['wording']})")
        if any(flag.startswith(("solver called a tool outside", "solver used an id that is not its own",
                                "the web cutoff"))
               for flag in row["flags"]):
            row["status"] = "invalid"   # it had a way to the answer that the benchmark does not allow
        rows.append(row)
    out = run_dir / "results.jsonl"
    tmp = out.with_name(out.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    tmp.replace(out)
    if (run_dir / "run.json").exists():
        left = status(home, run_dir)
        run = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))   # again: a tool server may have paused it meanwhile
        if not run.get("pause"):
            run["status"] = "completed" if not (left["to_solve"] or left["to_retry"] or left["to_judge"]) else "incomplete"
        snaps = U.load(run_dir)
        if snaps:
            run["usage"] = U.spent(snaps)
        if snaps or not run.get("pause"):
            M.write(run_dir, run)
    return out, rows
