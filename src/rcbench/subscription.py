"""Subscription mode: riddles are solved by Claude Code subagents instead of API calls.

The orchestrating session opens a run (`rcbench sub-start`), starts one
`riddle-solver` subagent per task id, then grades (`rcbench sub-finish`).
The subagent has no tools except the four served from here, so everything it
learns about the task and the web passes through this module and is logged.
The orchestrator only ever handles task ids, never riddle texts or answers.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from . import grade as G
from .tasks import Task, load_tasks, select
from .timemachine import Quota, QuotaExceeded, TimeMachine

RUN_FILE = Path("data") / "run.json"
WEB_NOTE = {
    "snapshot": "web_search and read_pages show the internet as it was on {date}, before the game; nothing later exists there.",
    "live": "web_search and read_pages use the current internet.",
    "closed": "There is no web access in this run: web_search and read_pages are switched off. Rely on what you know.",
}


class ToolError(Exception):
    """Shown to the subagent as a failed tool call."""


def start_run(home: Path, task_files: list[Path], mode: str, model: str, limit: int | None = None,
              margin_days: int = 1, quota: int = 50, max_searches: int = 6, max_reads: int = 4) -> dict:
    tasks = [t for f in task_files for t in load_tasks(f)]
    # Photo riddles wait until the solver can be shown the picture.
    picked, skipped = select(tasks, mode, margin_days, limit, with_images=False)
    run_dir = Path("runs") / f"{datetime.now(timezone.utc):%Y%m%d-%H%M%S}-sub-{model}-{mode}"
    (home / run_dir).mkdir(parents=True, exist_ok=True)
    run = {"run_dir": str(run_dir), "mode": mode, "model": model, "margin_days": margin_days, "quota": quota,
           "max_searches": max_searches, "max_reads": max_reads,
           "task_files": [str(Path(f).resolve()) for f in task_files], "task_ids": [t.id for t in picked],
           "skipped": skipped}
    (home / RUN_FILE).parent.mkdir(parents=True, exist_ok=True)
    (home / RUN_FILE).write_text(json.dumps(run, ensure_ascii=False, indent=1), encoding="utf-8")
    return run


class Session:
    """Tool handlers. The run file is re-read on every call, so one server serves run after run."""

    def __init__(self, home: Path, client=None):
        self.home, self._client = home, client

    def _run(self) -> dict:
        path = self.home / RUN_FILE
        if not path.exists():
            raise ToolError("no run is open")
        return json.loads(path.read_text(encoding="utf-8"))

    def _task(self, run: dict, task_id: str) -> Task:
        if task_id not in run["task_ids"]:
            raise ToolError(f"unknown task id {task_id!r}")
        return next(t for f in run["task_files"] for t in load_tasks(Path(f)) if t.id == task_id)

    def _paths(self, run: dict, task_id: str) -> tuple[Path, Path]:
        slug = task_id.replace("/", "_")
        base = self.home / run["run_dir"]
        return base / "calls" / f"{slug}.jsonl", base / "answers" / f"{slug}.json"

    def _calls(self, run: dict, task_id: str) -> list[dict]:
        path = self._paths(run, task_id)[0]
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def _log(self, run: dict, task_id: str, tool: str, args: dict, output, error: bool) -> None:
        path = self._paths(run, task_id)[0]
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"tool": tool, "input": args, "output": output, "error": error}, ensure_ascii=False) + "\n")

    def _tm(self, run: dict, task: Task) -> TimeMachine:
        snapshot = task.snapshot_as_of(run["margin_days"]) if run["mode"] == "snapshot" else None
        return TimeMachine(snapshot, self.home / "data" / "cache", Quota(self.home / "data" / "quota.json", run["quota"]),
                           client=self._client)

    def call(self, tool: str, task_id: str, **args):
        """Run one tool call and log it, whether it succeeds or fails."""
        run = self._run()
        task = self._task(run, task_id)
        try:
            output = getattr(self, f"_{tool}")(run, task, **args)
        except ToolError as e:
            self._log(run, task_id, tool, args, str(e), True)
            raise
        except QuotaExceeded as e:
            (self.home / run["run_dir"] / "QUOTA_EXCEEDED").write_text(str(e))
            self._log(run, task_id, tool, args, str(e), True)
            raise ToolError("The search budget of the whole run is spent. Submit your best answer.") from e
        self._log(run, task_id, tool, args, output, False)
        return output

    def _get_task(self, run: dict, task: Task) -> dict:
        date = task.snapshot_as_of(run["margin_days"]).date().isoformat()
        closed = run["mode"] == "closed"
        return {"task_id": task.id, "game": task.event_title, "web": WEB_NOTE[run["mode"]].format(date=date),
                "checkpoint_text": task.description, "on_site_question": task.question,
                "search_calls_allowed": 0 if closed else run["max_searches"],
                "read_calls_allowed": 0 if closed else run["max_reads"]}

    def _budget(self, run: dict, task: Task, tool: str, limit: int) -> None:
        if run["mode"] == "closed":
            raise ToolError("There is no web access in this run. Submit your best answer.")
        used = sum(1 for c in self._calls(run, task.id) if c["tool"] == tool and not c["error"])
        if used >= limit:
            raise ToolError(f"No {tool} calls left for this task. Submit your best answer.")

    def _web_search(self, run: dict, task: Task, queries: list[str]) -> list[dict]:
        self._budget(run, task, "web_search", run["max_searches"])
        return self._tm(run, task).search(queries)

    def _read_pages(self, run: dict, task: Task, urls: list[str]) -> list[dict]:
        self._budget(run, task, "read_pages", run["max_reads"])
        return self._tm(run, task).read(urls)

    def _submit_answer(self, run: dict, task: Task, place: str, lat: float, lon: float) -> str:
        answer_path = self._paths(run, task.id)[1]
        if answer_path.exists():
            raise ToolError("An answer for this task is already recorded.")
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ToolError("lat must be within -90..90 and lon within -180..180; submit again")
        answer_path.parent.mkdir(parents=True, exist_ok=True)
        answer_path.write_text(json.dumps({"place": place, "lat": lat, "lon": lon}, ensure_ascii=False), encoding="utf-8")
        return "recorded"


def finish_run(home: Path) -> tuple[Path, list[dict]]:
    """Grade the open run from what the tools logged; the subagents' own reports are not used."""
    session = Session(home)
    run = session._run()
    rows = []
    for task_id in run["task_ids"]:
        task = session._task(run, task_id)
        calls = session._calls(run, task_id)
        answer_path = session._paths(run, task_id)[1]
        answer = json.loads(answer_path.read_text(encoding="utf-8")) if answer_path.exists() else None
        ok = lambda tool: sum(1 for c in calls if c["tool"] == tool and not c["error"])  # noqa: E731
        row = {"task_id": task_id, "model": run["model"], "mode": run["mode"],
               "snapshot": task.snapshot_as_of(run["margin_days"]).date().isoformat() if run["mode"] == "snapshot" else None,
               "answer": answer,
               "status": "answered" if answer else ("no_answer" if calls else "not_started"),
               "searches": ok("web_search"), "reads": ok("read_pages"), "transcript": calls}
        row.update(G.grade(row, task))
        row["flags"] = G.audit(row, task)
        rows.append(row)
    out = home / run["run_dir"] / "results.jsonl"
    with out.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    return out, rows
