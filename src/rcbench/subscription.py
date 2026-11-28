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
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path

from . import grade as G
from . import trace
from .tasks import Task, load_tasks, select
from .timemachine import Quota, QuotaExceeded, TimeMachine

RUN_FILE = Path("data") / "run.json"
ARMS = ("closed", "snapshot", "live")
WEB_NOTE = {
    "snapshot": "web_search and read_pages show the internet as it was on {date}, before the game; nothing later exists there.",
    "live": "web_search and read_pages use the current internet.",
    "closed": "There is no web access for this task: web_search and read_pages are switched off. Rely on what you know.",
}
PLACE_VERDICTS = ("correct", "partial", "wrong")
REASONING_VERDICTS = ("matches", "partial", "different", "none")


class ToolError(Exception):
    """Shown to the subagent as a failed tool call."""


def start_run(home: Path, task_files: list[Path], model: str, arms: tuple[str, ...] = ("closed", "snapshot"),
              limit: int | None = None, margin_days: int = 1, quota: int = 50,
              max_searches: int = 6, max_reads: int = 4) -> dict:
    tasks = [t for f in task_files for t in load_tasks(f)]
    # The task set must be the same in every arm, so the strictest arm's filter applies to all.
    # Photo riddles wait until the solver can be shown the picture.
    strictest = "snapshot" if "snapshot" in arms else arms[0]
    picked, skipped = select(tasks, strictest, margin_days, limit, with_images=False)
    run_dir = Path("runs") / f"{datetime.now(timezone.utc):%Y%m%d-%H%M%S}-sub-{model}"
    (home / run_dir).mkdir(parents=True, exist_ok=True)
    run = {"run_dir": str(run_dir), "started_at": time.time(), "model": model, "arms": list(arms),
           "margin_days": margin_days, "quota": quota,
           "max_searches": max_searches, "max_reads": max_reads,
           "task_files": [str(Path(f).resolve()) for f in task_files], "task_ids": [t.id for t in picked],
           "solver_ids": [f"{arm}/{t.id}" for arm in arms for t in picked], "skipped": skipped}
    (home / RUN_FILE).parent.mkdir(parents=True, exist_ok=True)
    (home / RUN_FILE).write_text(json.dumps(run, ensure_ascii=False, indent=1), encoding="utf-8")
    return run


class Session:
    """Tool handlers. The run file is re-read on every call, so one server serves run after run."""

    def __init__(self, home: Path, client=None):
        self.home, self._client = home, client

    # --- run state -------------------------------------------------------------------------

    def run(self) -> dict:
        path = self.home / RUN_FILE
        if not path.exists():
            raise ToolError("no run is open")
        return json.loads(path.read_text(encoding="utf-8"))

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

    def _log(self, run: dict, solver_id: str, tool: str, args: dict, output, error: bool) -> None:
        path = self._path(run, "calls", solver_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "tool": tool,
                                "input": args, "output": output, "error": error}, ensure_ascii=False) + "\n")

    # --- solver tools ----------------------------------------------------------------------

    def call(self, tool: str, solver_id: str, **args):
        """Run one solver tool call and log it, whether it succeeds or fails."""
        run = self.run()
        arm, task = self.task(run, solver_id)
        try:
            output = getattr(self, f"_{tool}")(run, solver_id, arm, task, **args)
        except ToolError as e:
            self._log(run, solver_id, tool, args, str(e), True)
            raise
        except QuotaExceeded as e:
            (self.home / run["run_dir"] / "QUOTA_EXCEEDED").write_text(str(e))
            self._log(run, solver_id, tool, args, str(e), True)
            raise ToolError("The search budget of the whole run is spent. Submit your best answer.") from e
        self._log(run, solver_id, tool, args, output, False)
        return output

    def _get_task(self, run: dict, solver_id: str, arm: str, task: Task) -> dict:
        date = task.snapshot_as_of(run["margin_days"]).date().isoformat()
        closed = arm == "closed"
        return {"task_id": solver_id, "game": task.event_title, "web": WEB_NOTE[arm].format(date=date),
                "checkpoint_text": task.description, "on_site_question": task.question,
                "search_calls_allowed": 0 if closed else run["max_searches"],
                "read_calls_allowed": 0 if closed else run["max_reads"]}

    def _web(self, run: dict, solver_id: str, arm: str, task: Task, tool: str, limit: int) -> TimeMachine:
        if arm == "closed":
            raise ToolError("There is no web access for this task. Submit your best answer.")
        used = sum(1 for c in self.calls(run, solver_id) if c["tool"] == tool and not c["error"])
        if used >= limit:
            raise ToolError(f"No {tool} calls left for this task. Submit your best answer.")
        snapshot = task.snapshot_as_of(run["margin_days"]) if arm == "snapshot" else None
        return TimeMachine(snapshot, self.home / "data" / "cache", Quota(self.home / "data" / "quota.json", run["quota"]),
                           client=self._client)

    def _web_search(self, run: dict, solver_id: str, arm: str, task: Task, queries: list[str]) -> list[dict]:
        return self._web(run, solver_id, arm, task, "web_search", run["max_searches"]).search(queries)

    def _read_pages(self, run: dict, solver_id: str, arm: str, task: Task, urls: list[str]) -> list[dict]:
        return self._web(run, solver_id, arm, task, "read_pages", run["max_reads"]).read(urls)

    def _submit_answer(self, run: dict, solver_id: str, arm: str, task: Task, place: str, reasoning: str,
                       lat: float | None = None, lon: float | None = None) -> str:
        if self.stored(run, "answers", solver_id):
            raise ToolError("An answer for this task is already recorded.")
        if not place.strip() or not reasoning.strip():
            raise ToolError("Both place and reasoning are needed; submit again.")
        if (lat is None) != (lon is None) or (lat is not None and not (-90 <= lat <= 90 and -180 <= lon <= 180)):
            raise ToolError("Give both lat (-90..90) and lon (-180..180), or neither; submit again.")
        self._store(run, "answers", solver_id, {"place": place, "reasoning": reasoning, "lat": lat, "lon": lon})
        return "recorded"

    # --- judge tools -----------------------------------------------------------------------

    def get_case(self, case_id: str) -> dict:
        """Everything the judge needs: the riddle, the organisers' key, and what the solver did."""
        run = self.run()
        arm, task = self.task(run, case_id)
        answer = self.stored(run, "answers", case_id)
        if not answer:
            raise ToolError("No answer was submitted for this id; there is nothing to judge.")
        trail = [{"tool": c["tool"], "input": c["input"],
                  "results": [{"title": r.get("title"), "url": r.get("url")} for r in c["output"]]}
                 for c in self.calls(run, case_id) if c["tool"] in ("web_search", "read_pages") and not c["error"]]
        distance = None
        if answer["lat"] is not None:
            distance = round(G.haversine_m(answer["lat"], answer["lon"], task.lat, task.lon))
        return {
            "case_id": case_id, "game": task.event_title,
            "solver_had_web": arm != "closed",
            "checkpoint_text": task.description, "on_site_question": task.question,
            "key": {"organisers_explanation": task.explanation, "checkpoint_coordinates": [task.lat, task.lon],
                    "on_site_answers": task.answers},
            "solver": {"place": answer["place"], "reasoning": answer["reasoning"],
                       "coordinates": [answer["lat"], answer["lon"]] if answer["lat"] is not None else None,
                       "distance_to_checkpoint_m": distance, "web_trail": trail},
        }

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


def status(home: Path) -> dict[str, list[str]]:
    """Which ids still need a solver, and which answered ones still need a judge."""
    session = Session(home)
    run = session.run()
    answered = [i for i in run["solver_ids"] if session.stored(run, "answers", i)]
    return {"to_solve": [i for i in run["solver_ids"] if not session.calls(run, i)],
            "to_judge": [i for i in answered if not session.stored(run, "verdicts", i)]}


def finish_run(home: Path, transcripts_root: Path | None = None) -> tuple[Path, list[dict]]:
    """Collect the run from what the tools recorded; the subagents' own reports are not used.

    The session transcripts of the solvers and judges are copied into the run, and any call to a
    tool outside the benchmark's own turns into a flag on that id.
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
        ok = lambda tool: sum(1 for c in calls if c["tool"] == tool and not c["error"])  # noqa: E731
        row = {"task_id": task.id, "solver_id": solver_id, "model": run["model"], "mode": arm,
               "snapshot": task.snapshot_as_of(run["margin_days"]).date().isoformat() if arm == "snapshot" else None,
               "answer": answer, "verdict": verdict,
               "status": ("judged" if verdict else "answered") if answer else ("no_answer" if calls else "not_started"),
               "searches": ok("web_search"), "reads": ok("read_pages"), "transcript": calls,
               "trace": {role: traces[solver_id][role] for role in ("solver", "judge")}}
        row.update(G.grade(row, task))
        row["flags"] = G.audit(row, task) + traces[solver_id]["flags"]
        rows.append(row)
    out = run_dir / "results.jsonl"
    with out.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    return out, rows
