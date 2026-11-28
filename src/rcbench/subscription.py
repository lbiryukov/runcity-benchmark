"""Subscription mode: riddles are solved and judged by Claude Code subagents instead of API calls.

One run covers the same riddles in several arms (by default `closed` and
`snapshot`). The orchestrating session opens the run (`rcbench sub-start`),
starts a `riddle-solver` subagent per solver id, then a `riddle-judge` subagent
per answered id, and collects the result (`rcbench sub-finish`).

A solver id is `<arm>/<event>/<checkpoint>`, e.g. `snapshot/berlin2026/cp761`;
the arm in the id decides what web the solver gets. Solvers and judges have no
tools except the ones served from here, and the two sets are served by separate
servers, so a solver cannot reach the answer key the judge works from. The
orchestrator only ever handles ids.

Everything a run is lives in its own directory: `run.json` (settings, code
revision, prompts, state), the tool-call log, answers and verdicts per id. So a
run that stopped, for whatever reason, is continued from that directory
(`rcbench sub-resume`), and what was done is not done again.

Three things are kept apart from "the solver failed":
- an infrastructure failure of the web tools interrupts the id; it is run again later and scores nothing;
- a spent budget or a rejected key pauses the whole run and notifies the operator;
- a subagent that never started is `not_started`.
"""
from __future__ import annotations

import inspect
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from . import grade as G
from . import manifest as M
from . import usage as U
from . import trace
from .errors import InfraError, PauseRun
from .filters import SNAPSHOT_WINDOW, select
from .judge import PLACE_VERDICTS, REASONING_VERDICTS, RUBRIC, build_case
from .tasks import Task, load_tasks
from .timemachine import Quota, TimeMachine
from .timemachine import ToolError as RequestRejected

RUN_FILE = Path("data") / "run.json"     # pointer to the open run; the run itself is in its directory
ARMS = ("closed", "snapshot", "live")
WEB_TOOLS = ("web_search", "read_pages")
WEB_NOTE = {
    "snapshot": "web_search and read_pages show the internet as it was on {date}, before the game; nothing later exists there.",
    "live": "web_search and read_pages use the current internet.",
    "closed": "There is no web access for this task: web_search and read_pages are switched off. Rely on what you know.",
}
STOP = ("The web tools are unavailable right now, and this is not something you can fix. Stop here and do not "
        "submit an answer: this task will be run again later.")
INTERRUPTED_BEFORE_PAUSE = 3   # this many ids interrupted and waiting means the web is down, not one request
PROMPT_FILES = (".claude/agents/riddle-solver.md", ".claude/agents/riddle-judge.md",
                ".claude/skills/run-benchmark/SKILL.md")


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
    return {"files": files, "launch": dict(trace.PROMPT), "tools": tools, "judge_rubric": RUBRIC}


def start_run(home: Path, task_files: list[Path], model: str, arms: tuple[str, ...] = ("closed", "snapshot"),
              limit: int | None = None, margin_days: int = 1, quota: int = 50, max_requests: int = 100,
              with_images: bool = False, allow_old_games: bool = False, model_cutoff: str | None = None) -> dict:
    tasks = [t for f in task_files for t in load_tasks(f)]
    # The task set must be the same in every arm, so the strictest arm's filter applies to all.
    # Photo riddles wait until the solver can be shown the picture.
    strictest = "snapshot" if "snapshot" in arms else arms[0]
    picked, excluded, notes = select(tasks, strictest, margin_days, limit, with_images, allow_old_games,
                                     model_cutoff)
    if not picked:
        raise ValueError("no tasks to run: every checkpoint was excluded. " + " ".join(notes))
    if "snapshot" in arms:
        spent = Quota(home / "data" / "quota.json", quota)
        if min(spent.remaining("search"), spent.remaining("context")) <= 0:
            raise PauseRun(f"the Time Machine budget is spent ({quota} requests per API); a snapshot arm cannot search")
    run_dir = Path("runs") / f"{datetime.now(timezone.utc):%Y%m%d-%H%M%S}-sub-{model}"
    (home / run_dir).mkdir(parents=True, exist_ok=False)   # a new run never inherits another run's files
    code, prompts = M.code_version(), _prompts(home)
    files = {str(Path(f).resolve()): M.sha256_file(Path(f)) for f in task_files}
    config = {"model": model, "arms": list(arms), "margin_days": margin_days, "max_requests": max_requests,
              "with_images": with_images, "allow_old_games": allow_old_games, "limit": limit,
              "model_cutoff": str(model_cutoff),
              "judge_model": "opus (pinned in .claude/agents/riddle-judge.md)"}
    run = {"run_id": run_dir.name, "run_dir": str(run_dir), "created_at": M.now(), "started_at": time.time(),
           "status": "running", **config, "quota": quota,
           "config": config, "config_sha": M.fingerprint(config, code, prompts, files),
           "code": code, "environment": M.environment(), "prompts": prompts,
           "task_files": list(files), "tasks": {"files": files, "selected": [t.id for t in picked], "excluded": excluded},
           "task_ids": [t.id for t in picked], "solver_ids": [f"{arm}/{t.id}" for arm in arms for t in picked],
           "skipped": excluded, "notes": notes}
    M.write(home / run_dir, run)
    _point(home, run_dir)
    return run


def _point(home: Path, run_dir: Path) -> None:
    (home / RUN_FILE).parent.mkdir(parents=True, exist_ok=True)
    (home / RUN_FILE).write_text(json.dumps({"run_dir": str(run_dir)}), encoding="utf-8")


class Session:
    """Tool handlers. The run file is re-read on every call, so one server serves run after run."""

    def __init__(self, home: Path, client=None):
        self.home, self._client = home, client

    # --- run state -------------------------------------------------------------------------

    def run(self) -> dict:
        path = self.home / RUN_FILE
        if not path.exists():
            raise ToolError("no run is open")
        pointer = json.loads(path.read_text(encoding="utf-8"))
        own = self.home / pointer["run_dir"] / "run.json"
        return json.loads(own.read_text(encoding="utf-8")) if own.exists() else pointer   # else: a run from before run.json

    def task(self, run: dict, solver_id: str) -> tuple[str, Task]:
        if solver_id not in run["solver_ids"]:
            raise ToolError(f"unknown id {solver_id!r}")
        arm, task_id = solver_id.split("/", 1)
        return arm, next(t for f in run["task_files"] for t in load_tasks(Path(f)) if t.id == task_id)

    def _path(self, run: dict, kind: str, solver_id: str) -> Path:
        ext = "jsonl" if kind == "calls" else "json"
        return self.home / run["run_dir"] / kind / f"{solver_id.replace('/', '_')}.{ext}"

    def calls(self, run: dict, solver_id: str) -> list[dict]:
        path = self._path(run, "calls", solver_id)
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def stored(self, run: dict, kind: str, solver_id: str) -> dict | None:
        path = self._path(run, kind, solver_id)
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def _store(self, run: dict, kind: str, solver_id: str, value: dict) -> None:
        path = self._path(run, kind, solver_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")

    def _log(self, run: dict, solver_id: str, tool: str, args: dict, output, error: bool, **more) -> None:
        path = self._path(run, "calls", solver_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"at": M.now(), "tool": tool, "input": args, "output": output, "error": error, **more},
                               ensure_ascii=False) + "\n")

    def interrupt(self, run: dict, solver_id: str, reason: str) -> None:
        """This id was cut short by something that is not the solver's doing; it will be run again."""
        self._store(run, "interrupted", solver_id, {"reason": reason, "at": M.now()})

    def pause(self, run: dict, reason: str) -> None:
        """Stop handing out web access until a person has dealt with the cause, and tell them."""
        if run.get("pause"):
            return
        run.update(status="paused", pause={"reason": reason, "at": M.now()})
        M.write(self.home / run["run_dir"], run)
        M.notify(os.environ.get("RCBENCH_NOTIFY_URL"),
                 f"rcbench run {run.get('run_id', run['run_dir'])} is paused: {reason}. "
                 f"Continue with: rcbench sub-resume {run['run_dir']}")

    # --- solver tools ----------------------------------------------------------------------

    def call(self, tool: str, solver_id: str, **args):
        """Run one solver tool call and log it, whether it succeeds or fails."""
        run = self.run()
        arm, task = self.task(run, solver_id)
        if run.get("pause") and arm != "closed" and tool != "submit_answer":
            # A solver turned away at the door has not started the task; one caught mid-way is interrupted.
            if self.calls(run, solver_id) and not self.stored(run, "answers", solver_id):
                self.interrupt(run, solver_id, f"the run was paused: {run['pause']['reason']}")
            raise ToolError(STOP)
        self._more: dict = {}
        try:
            output = getattr(self, f"_{tool}")(run, solver_id, arm, task, **args)
        except (ToolError, RequestRejected, ValueError) as e:   # the solver's own doing; it may try again
            self._log(run, solver_id, tool, args, str(e), True)
            raise ToolError(str(e)) from e
        except (PauseRun, InfraError) as e:
            self.interrupt(run, solver_id, str(e))
            self._log(run, solver_id, tool, args, str(e), True)
            waiting = sum(1 for i in run["solver_ids"] if self.stored(run, "interrupted", i))
            if isinstance(e, PauseRun):
                self.pause(run, str(e))
            elif waiting >= INTERRUPTED_BEFORE_PAUSE:
                self.pause(run, f"{waiting} tasks were interrupted by infrastructure failures, last: {e}")
            raise ToolError(STOP) from e
        self._log(run, solver_id, tool, args, output, False, **self._more)
        return output

    def _get_task(self, run: dict, solver_id: str, arm: str, task: Task) -> dict:
        date = task.snapshot_as_of(run["margin_days"]).date().isoformat()
        return {"task_id": solver_id, "game": task.event_title, "web": WEB_NOTE[arm].format(date=date),
                "checkpoint_text": task.description, "on_site_question": task.question,
                "web_calls_allowed": 0 if arm == "closed" else _max_requests(run)}

    def _web(self, run: dict, solver_id: str, arm: str, task: Task, tool: str, **args) -> list[dict]:
        if arm == "closed":
            raise ToolError("There is no web access for this task. Submit your best answer.")
        if self.stored(run, "interrupted", solver_id):
            raise ToolError(STOP)
        used = sum(1 for c in self.calls(run, solver_id) if c["tool"] in WEB_TOOLS and not c["error"])
        if used >= _max_requests(run):
            raise ToolError("No web calls left for this task. Submit your best answer.")
        snapshot = task.snapshot_as_of(run["margin_days"]) if arm == "snapshot" else None
        if snapshot and datetime.now(timezone.utc) - snapshot > SNAPSHOT_WINDOW:
            raise InfraError("the game left the 365-day snapshot window while the run was open")
        tm = TimeMachine(snapshot, self.home / "data" / "cache", Quota(self.home / "data" / "quota.json", run["quota"]),
                         client=self._client)
        output = tm.search(**args) if tool == "web_search" else tm.read(**args)
        self._more = {"cached": tm.last_from_cache}
        return output

    def _web_search(self, run: dict, solver_id: str, arm: str, task: Task, queries: list[str]) -> list[dict]:
        return self._web(run, solver_id, arm, task, "web_search", queries=queries)

    def _read_pages(self, run: dict, solver_id: str, arm: str, task: Task, urls: list[str]) -> list[dict]:
        return self._web(run, solver_id, arm, task, "read_pages", urls=urls)

    def _submit_answer(self, run: dict, solver_id: str, arm: str, task: Task, place: str, reasoning: str,
                       lat: float | None = None, lon: float | None = None, onsite_answer: str = "") -> str:
        if self.stored(run, "interrupted", solver_id):
            raise ToolError("This task was interrupted by an infrastructure failure and will be run again. "
                            "No answer is recorded.")
        if self.stored(run, "answers", solver_id):
            raise ToolError("An answer for this task is already recorded.")
        if not place.strip() or not reasoning.strip():
            raise ToolError("Both place and reasoning are needed; submit again.")
        if (lat is None) != (lon is None) or (lat is not None and not (-90 <= lat <= 90 and -180 <= lon <= 180)):
            raise ToolError("Give both lat (-90..90) and lon (-180..180), or neither; submit again.")
        self._store(run, "answers", solver_id, {"place": place, "reasoning": reasoning, "lat": lat, "lon": lon,
                                                "onsite_answer": (onsite_answer or "").strip()})
        return "recorded"

    # --- judge tools -----------------------------------------------------------------------

    def get_case(self, case_id: str) -> dict:
        """Everything the judge needs: the riddle, the organisers' key, and what the solver did. No coordinates."""
        run = self.run()
        arm, task = self.task(run, case_id)
        answer = self.stored(run, "answers", case_id)
        if not answer:
            raise ToolError("No answer was submitted for this id; there is nothing to judge.")
        trail = [{"tool": c["tool"], "input": c["input"],
                  "results": [{"title": r.get("title"), "url": r.get("url")} for r in c["output"]]}
                 for c in self.calls(run, case_id) if c["tool"] in WEB_TOOLS and not c["error"]]
        return build_case(case_id, task, answer, arm != "closed", trail)

    def submit_verdict(self, case_id: str, place: str, reasoning: str, knows_answer: bool, comment: str) -> str:
        run = self.run()
        self.task(run, case_id)
        if not self.stored(run, "answers", case_id):
            raise ToolError("No answer was submitted for this id; there is nothing to judge.")
        if self.stored(run, "verdicts", case_id):
            raise ToolError("A verdict for this case is already recorded.")
        if place not in PLACE_VERDICTS or reasoning not in REASONING_VERDICTS:
            raise ToolError(f"place must be one of {PLACE_VERDICTS} and reasoning one of {REASONING_VERDICTS}")
        self._store(run, "verdicts", case_id, {"place": place, "reasoning": reasoning,
                                               "knows_answer": bool(knows_answer), "comment": comment})
        return "recorded"


def _max_requests(run: dict) -> int:
    """Web calls one solver may make, searches and page reads together."""
    return run["max_requests"] if "max_requests" in run else run["max_searches"] + run["max_reads"]


def status(home: Path) -> dict:
    """Where the run stands: is it paused, which ids need a solver (new or again), which answers need a judge."""
    session = Session(home)
    run = session.run()
    interrupted = [i for i in run["solver_ids"] if session.stored(run, "interrupted", i)]
    answered = [i for i in run["solver_ids"] if session.stored(run, "answers", i)]
    return {"paused": (run.get("pause") or {}).get("reason"),
            "to_solve": [i for i in run["solver_ids"] if not session.calls(run, i) and i not in interrupted],
            "to_retry": interrupted,
            "to_judge": [i for i in answered if not session.stored(run, "verdicts", i)]}


def mark_infra(home: Path, solver_id: str, reason: str) -> None:
    """The orchestrator's way to say a subagent died for reasons that are not the model's (usage limit, crash)."""
    session = Session(home)
    run = session.run()
    session.task(run, solver_id)
    if session.stored(run, "answers", solver_id):
        raise ValueError(f"{solver_id} has a recorded answer; it is not an infrastructure failure")
    session.interrupt(run, solver_id, reason)


def resume_run(home: Path, run_dir: Path | None = None, quota: int | None = None) -> dict:
    """Continue a run: point the tools at it again, lift the pause, and put interrupted ids back in the queue.

    An interrupted id starts over with a fresh solver; its earlier calls are kept under `retries/`, and what
    it already searched is served from the cache without spending quota.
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
    retried = []
    for solver_id in run["solver_ids"]:
        marker = session._path(run, "interrupted", solver_id)
        if not marker.exists():
            continue
        calls = session._path(run, "calls", solver_id)
        archive = home / run["run_dir"] / "retries"
        archive.mkdir(exist_ok=True)
        n = len(list(archive.glob(f"{marker.stem}.*.jsonl"))) + 1
        if calls.exists():
            calls.replace(archive / f"{marker.stem}.{n}.jsonl")
        marker.replace(archive / f"{marker.stem}.{n}.json")
        retried.append(solver_id)
    run.setdefault("resumes", []).append({"at": M.now(), "code": code, "retried": retried,
                                          "code_changed": code["git_commit"] != (run.get("code") or {}).get("git_commit")})
    run["status"] = "running"
    run.pop("pause", None)
    M.write(home / run["run_dir"], run)
    return run


def finish_run(home: Path, transcripts_root: Path | None = None) -> tuple[Path, list[dict]]:
    """Collect the run from what the tools recorded; the subagents' own reports are not used.

    The session transcripts of the solvers and judges are copied into the run, and any call to a
    tool outside the benchmark's own turns into a flag on that id. Safe to call at any point of a
    run: it rewrites results.jsonl from the files, so it also serves as a checkpoint.
    """
    session = Session(home)
    run = session.run()
    run_dir = home / run["run_dir"]
    traces = trace.collect(run_dir, run["solver_ids"], transcripts_root or Path.home() / ".claude" / "projects",
                           run.get("started_at", 0.0), run["model"])
    rows = []
    for solver_id in run["solver_ids"]:
        arm, task = session.task(run, solver_id)
        calls = session.calls(run, solver_id)
        answer = session.stored(run, "answers", solver_id)
        verdict = session.stored(run, "verdicts", solver_id)
        interrupted = session.stored(run, "interrupted", solver_id)
        ok = lambda tool: sum(1 for c in calls if c["tool"] == tool and not c["error"])  # noqa: E731
        if interrupted:
            state = "infra_error"
        elif answer:
            state = "judged" if verdict else "answered"
        else:
            state = "no_answer" if calls else "not_started"
        row = {"run_id": run.get("run_id"), "config_sha": run.get("config_sha"),
               "task_id": task.id, "solver_id": solver_id, "model": run["model"], "mode": arm,
               "snapshot": task.snapshot_as_of(run["margin_days"]).date().isoformat() if arm == "snapshot" else None,
               "answer": answer, "verdict": verdict, "status": state,
               "searches": ok("web_search"), "reads": ok("read_pages"),
               "cache_hits": sum(bool(c.get("cached")) for c in calls), "transcript": calls,
               "trace": {role: traces[solver_id][role] for role in ("solver", "judge")},
               "human_rate": task.human_rate, "human_taken": task.human_taken, "human_teams": task.human_teams}
        if interrupted:
            row["error"] = interrupted["reason"]
        row.update(G.grade(row, task))
        row["flags"] = G.audit(row, task) + traces[solver_id]["flags"]
        if any(flag.startswith("solver called a tool outside") for flag in row["flags"]):
            row["status"] = "invalid"   # it had a way to the answer that the benchmark does not allow
        rows.append(row)
    out = run_dir / "results.jsonl"
    with out.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    if (run_dir / "run.json").exists():
        left = status(home)
        run = session.run()   # read again: a tool server may have paused the run while the rows were built
        if not run.get("pause"):
            run["status"] = "completed" if not (left["to_solve"] or left["to_retry"] or left["to_judge"]) else "incomplete"
        snaps = U.load(run_dir)
        if snaps:
            run["usage"] = U.spent(snaps)
        if snaps or not run.get("pause"):
            M.write(run_dir, run)
    return out, rows
