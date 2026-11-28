"""rcbench scrape | run | report"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path

from . import grade as G
from . import manifest as M
from .errors import PauseRun
from .filters import exclusion_reason, mark_duplicates
from .tasks import Task, load_tasks, save_tasks
from .timemachine import MAX_AGE, Quota, QuotaExceeded, TimeMachine

EXIT_PAUSED = 75          # EX_TEMPFAIL: the run stopped early and `--resume` continues it
WINDOW_WARNING_DAYS = 14
# Everything that can change a result. Stored in run.json and restored from it on --resume.
CONFIG_KEYS = ("tasks", "model", "mode", "effort", "limit", "margin_days", "model_cutoff", "max_requests",
               "max_turns", "judge_model", "with_images", "allow_old_games", "no_cache", "data")


def cmd_scrape(a: argparse.Namespace) -> None:
    from .scrape import scrape_event
    for slug in a.events:
        out = a.data / "tasks" / f"{slug}.jsonl"
        earlier = [t for p in sorted((a.data / "tasks").glob("*.jsonl")) if p != out for t in load_tasks(p)]
        tasks = scrape_event(slug, a.data / "raw", earlier, refresh=a.refresh)
        save_tasks(tasks, out)
        reasons = Counter(exclusion_reason(t) or "TASK" for t in tasks)
        with_stats = sum(t.human_teams is not None for t in tasks)
        print(f"{slug}: {len(tasks)} checkpoints, game date {tasks[0].event_date}, "
              f"team statistics for {with_stats} -> {out}")
        for reason, n in reasons.most_common():
            print(f"  {n:4d}  {'benchmark tasks (text riddles)' if reason == 'TASK' else 'excluded: ' + reason}")
        age = datetime.now(timezone.utc) - tasks[0].snapshot_as_of()
        if age > MAX_AGE:
            print(f"  WARNING: the game is {age.days} days back, outside the 365-day Time Machine window. "
                  f"It cannot be run in snapshot mode, so its results cannot be told apart from leakage.")


def select(tasks: list[Task], a: argparse.Namespace) -> tuple[list[Task], dict[str, int]]:
    """The tasks a run covers, and how many checkpoints each rule left out."""
    mark_duplicates(tasks)   # again, across everything loaded: the files may come from separate scrapes
    excluded: Counter = Counter()
    picked = []
    for t in tasks:
        reason = exclusion_reason(t, a.with_images)
        if reason:
            excluded[reason] += 1
        else:
            picked.append(t)

    # Guardrail: the web snapshot reaches 365 days back. An older game has no snapshot arm at all, and a closed
    # or live result for it means nothing without one.
    now = datetime.now(timezone.utc)
    too_old = [t for t in picked if now - t.snapshot_as_of(a.margin_days) > MAX_AGE]
    not_yet = [t for t in picked if t.snapshot_as_of(a.margin_days) > now]
    if too_old and (a.mode == "snapshot" or not a.allow_old_games):
        games = sorted({f"{t.event} ({t.event_date})" for t in too_old})
        print(f"GUARDRAIL: {len(too_old)} tasks left out, their games are more than 365 days back and cannot be "
              f"processed correctly: {', '.join(games)}"
              + ("" if a.mode == "snapshot" else ". --allow-old-games runs them anyway, without a snapshot to compare with"))
        excluded["game older than the 365-day snapshot window"] = len(too_old)
        picked = [t for t in picked if t not in too_old]
    if not_yet:
        excluded["snapshot date is in the future"] = len(not_yet)
        picked = [t for t in picked if t not in not_yet]
    for event in sorted({t.event for t in picked}):
        left = min((MAX_AGE - (now - t.snapshot_as_of(a.margin_days))).days for t in picked if t.event == event)
        if left <= WINDOW_WARNING_DAYS:
            print(f"WARNING: {event} leaves the 365-day snapshot window in {left} days; finish its runs before that")

    for reason, n in excluded.most_common():
        print(f"excluded {n:4d}: {reason}")
    picked = picked[:a.limit] if a.limit else picked
    if not picked:
        raise SystemExit("no tasks to run: every checkpoint was excluded (see the reasons above)")
    return picked, dict(excluded)


def _file_name(task_id: str) -> str:
    return task_id.replace("/", "__") + ".json"


def _conversation_done(path: Path) -> bool:
    return path.exists() and json.loads(path.read_text(encoding="utf-8")).get("done", False)


def cmd_run(a: argparse.Namespace) -> None:
    import anthropic

    from .agent import SYSTEM, run_task, tools_for
    from .judge import JUDGE_SYSTEM, VERDICT_SCHEMA, judge

    resuming = a.resume is not None
    if resuming:
        run_dir = a.resume
        manifest = M.read(run_dir)
        for key, value in manifest["config"].items():   # the run's own settings, not today's command line
            setattr(a, key, value)
        a.tasks, a.data = [Path(p) for p in a.tasks], Path(a.data)
    elif not a.tasks:
        raise SystemExit("give task files to run, or --resume RUN_DIR to continue a run")
    elif a.no_judge:
        a.judge_model = None

    all_tasks = [t for path in a.tasks for t in load_tasks(path)]
    code = M.code_version()
    files = {str(p.resolve()): M.sha256_file(p) for p in a.tasks}
    prompts = {"system": SYSTEM, "tools": tools_for(a.mode), "judge_system": JUDGE_SYSTEM, "judge_schema": VERDICT_SCHEMA}

    if resuming:
        changed = [what for what, then, today in (("code", manifest["code"]["git_commit"], code["git_commit"]),
                                                  ("task files", manifest["tasks"]["files"], files),
                                                  ("prompts", manifest["prompts"], prompts)) if then != today]
        if changed and not a.force:
            raise SystemExit(f"cannot resume {run_dir}: {', '.join(changed)} changed since the run started, so the "
                             f"remaining tasks would not be comparable with the finished ones. "
                             f"--force resumes anyway and records the change.")
        by_id = {t.id: t for t in all_tasks}
        tasks = [by_id[i] for i in manifest["tasks"]["selected"] if i in by_id]
        manifest.setdefault("resumes", []).append({"at": M.now(), "code": code, "changed": changed})
    else:
        tasks, excluded = select(all_tasks, a)
        run_dir = a.out / f"{datetime.now(timezone.utc):%Y%m%d-%H%M%S}-{a.model}-{a.mode}"
        run_dir.mkdir(parents=True, exist_ok=False)   # a new run never inherits another run's files
        config = {k: getattr(a, k) for k in CONFIG_KEYS}
        config.update(tasks=[str(p.resolve()) for p in a.tasks], data=str(a.data.resolve()))   # resume from any directory
        manifest = {"run_id": run_dir.name, "created_at": M.now(), "config": config, "code": code,
                    "environment": M.environment(), "prompts": prompts,
                    "tasks": {"files": files, "selected": [t.id for t in tasks], "excluded": excluded}}
    config_sha = M.fingerprint(manifest["config"], code, prompts)
    manifest["status"] = "running"
    manifest.pop("pause", None)
    M.write(run_dir, manifest)

    results_path = run_dir / "results.jsonl"
    rows = [json.loads(line) for line in results_path.open(encoding="utf-8") if line.strip()] if results_path.exists() else []
    done = {r["task_id"]: r for r in G.latest(rows)}
    quota = Quota(a.data / "quota.json", a.quota)
    cutoff = date.fromisoformat(a.model_cutoff) if a.model_cutoff else None
    client = anthropic.Anthropic(max_retries=4)
    print(f"{len(tasks)} tasks, model {a.model}, mode {a.mode}, judge {a.judge_model or 'off'}, "
          f"up to {a.max_requests} web requests per task -> {run_dir}"
          + (f" (resuming, {len(done)} tasks have a result)" if resuming else ""))

    def stop(status: str, reason: str) -> None:
        manifest.update(status=status, pause={"reason": reason, "at": M.now()})
        M.write(run_dir, manifest)
        finished = sum(_settled(r, a.judge_model) for r in done.values())
        text = (f"rcbench run {run_dir.name} is {status}: {reason}. {finished} of {len(tasks)} tasks are finished. "
                f"Continue with: rcbench run --resume {run_dir}")
        print(text, file=sys.stderr)
        M.notify(a.notify_url, text)
        sys.exit(EXIT_PAUSED)

    infra_streak = 0
    try:
        with results_path.open("a", encoding="utf-8") as out:
            for task in tasks:
                row = done.get(task.id)
                if row and _settled(row, a.judge_model):
                    continue
                now = datetime.now(timezone.utc)
                snapshot = task.snapshot_as_of(a.margin_days) if a.mode == "snapshot" else None
                state_path = run_dir / "conversations" / _file_name(task.id)
                if row and row["status"] not in G.NOT_SCORED:
                    result = dict(row)                    # the agent finished earlier; only the verdict is missing
                elif snapshot and now - snapshot > MAX_AGE:
                    result = {"task_id": task.id, "model": a.model, "mode": a.mode, "answer": None,
                              "status": "out_of_window", "error": "the game left the 365-day snapshot window"}
                else:
                    if snapshot and not _conversation_done(state_path) \
                            and min(quota.remaining("search"), quota.remaining("context")) <= 0:
                        raise QuotaExceeded(f"the Time Machine budget is spent ({a.quota} requests per API)")
                    tm = None if a.mode == "closed" else TimeMachine(snapshot, a.data / "cache", quota,
                                                                    use_cache=not a.no_cache)
                    result = run_task(task, a.model, a.mode, tm, client=client, effort=a.effort,
                                      max_requests=a.max_requests, max_turns=a.max_turns, state_path=state_path)
                result.update(G.grade(result, task))
                if a.judge_model and result["status"] not in G.NOT_SCORED:
                    result["judge"] = judge(task, result, a.judge_model, client=client,
                                            log_path=run_dir / "judge" / _file_name(task.id))
                result["flags"] = G.audit(result, task)
                # A game played before the model's knowledge cutoff may be known from training.
                result["pre_cutoff"] = bool(cutoff and date.fromisoformat(task.event_date) <= cutoff)
                result.update(run_id=run_dir.name, config_sha=config_sha, finished_at=M.now(),
                              human_rate=task.human_rate, human_taken=task.human_taken, human_teams=task.human_teams,
                              game_age_days=(now.date() - date.fromisoformat(task.event_date)).days)
                out.write(json.dumps(result, ensure_ascii=False) + "\n")
                out.flush()
                done[task.id] = result
                verdict = (result.get("judge") or {}).get("verdict")
                print(f"  {task.id}: {result['status']}, verdict {verdict}, {result.get('distance_m')} m, "
                      f"{result.get('searches', 0)} searches, {result.get('reads', 0)} reads"
                      + (f" [{result['error']}]" if result.get("error") else "")
                      + (" [flagged]" if result["flags"] else ""))
                infra_streak = infra_streak + 1 if result["status"] == "infra_error" else 0
                if infra_streak >= a.max_infra_streak:
                    raise PauseRun(f"{infra_streak} tasks in a row failed on infrastructure, last error: {result['error']}")
    except PauseRun as e:
        stop("paused", str(e))
    except KeyboardInterrupt:
        stop("interrupted", "stopped from the keyboard")

    if a.mode == "snapshot":
        print(f"Time Machine requests left: search {quota.remaining('search')}, context {quota.remaining('context')}")
    unsettled = [t.id for t in tasks if not _settled(done.get(t.id), a.judge_model)]
    if unsettled:
        stop("incomplete", f"{len(unsettled)} tasks hit infrastructure failures and are not scored: "
                           f"{', '.join(unsettled[:5])}{'...' if len(unsettled) > 5 else ''}")
    manifest["status"] = "completed"
    M.write(run_dir, manifest)
    M.notify(a.notify_url, f"rcbench run {run_dir.name} is completed: {len(tasks)} tasks")
    _print_summary(list(done.values()))


def _settled(row: dict | None, judge_model: str | None) -> bool:
    """Nothing more to do for this task: it ran to an outcome and, if judging is on, has a verdict."""
    if not row or row["status"] == "infra_error":
        return False
    return row["status"] == "out_of_window" or not judge_model or bool((row.get("judge") or {}).get("verdict"))


def _print_summary(rows: list[dict]) -> None:
    summary = G.summarize(rows)
    if not summary:
        print("no results")
        return
    cols = list(summary[0])
    cell = lambda v: "-" if v is None else f"{v:.2f}" if isinstance(v, float) else str(v)
    print(" | ".join(cols))
    for s in summary:
        print(" | ".join(cell(s[c]) for c in cols))


def cmd_report(a: argparse.Namespace) -> None:
    paths = [p / "results.jsonl" if p.is_dir() else p for p in a.results]
    rows = G.latest([json.loads(line) for path in paths for line in path.open(encoding="utf-8") if line.strip()])
    _print_summary(rows)
    if a.per_task:
        print("\ntask | model | mode | status | verdict | distance_m | teams credited on site")
        for row in sorted(rows, key=lambda r: (r["task_id"], r["model"], r["mode"])):
            human = f"{row['human_taken']}/{row['human_teams']} ({row['human_rate']:.0%})" if row.get("human_teams") else "-"
            print(f"{row['task_id']} | {row['model']} | {row['mode']} | {row['status']} | "
                  f"{(row.get('judge') or {}).get('verdict') or '-'} | {row.get('distance_m') or '-'} | {human}")
    for row in rows:
        for flag in row.get("flags", []):
            print(f"flag {row['task_id']} ({row['mode']}): {flag}")


def main() -> None:
    p = argparse.ArgumentParser(prog="rcbench")
    p.add_argument("--data", type=Path, default=Path("data"))
    sub = p.add_subparsers(required=True)

    s = sub.add_parser("scrape", help="download a finished game's routes into data/tasks/<event>.jsonl")
    s.add_argument("events", nargs="+", help="event slugs from runcity.org URLs, e.g. berlin2026")
    s.add_argument("--refresh", action="store_true", help="download the pages again instead of using data/raw")
    s.set_defaults(func=cmd_scrape)

    r = sub.add_parser("run", help="run a model over the riddles")
    r.add_argument("tasks", nargs="*", type=Path)
    r.add_argument("--resume", type=Path, metavar="RUN_DIR",
                   help="continue a paused or crashed run from where it stopped, with the settings it was started with")
    r.add_argument("--force", action="store_true", help="resume even though the code, prompts or task files changed")
    r.add_argument("--model", default="claude-opus-5-5")
    r.add_argument("--mode", choices=["snapshot", "live", "closed"], default="snapshot")
    r.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"])
    r.add_argument("--limit", type=int, help="run only the first N tasks")
    r.add_argument("--margin-days", type=int, default=1, help="how many days before the game the web is frozen")
    r.add_argument("--max-requests", type=int, default=100,
                   help="web requests (searches and page reads together) the agent may make per task")
    r.add_argument("--max-turns", type=int, help="model turns per task (default: --max-requests + 20)")
    r.add_argument("--judge-model", default="claude-opus-5-5", help="model that compares the answer with the published solution")
    r.add_argument("--no-judge", action="store_true", help="skip the judge; such runs have distances but no score")
    r.add_argument("--with-images", action="store_true", help="also run riddles that need a picture (sent to the model by URL)")
    r.add_argument("--allow-old-games", action="store_true",
                   help="closed and live modes only: run games older than the 365-day snapshot window")
    r.add_argument("--no-cache", action="store_true", help="do not reuse stored Perplexity answers (costs quota)")
    r.add_argument("--quota", type=int, default=50, help="Time Machine requests allowed per API, in total")
    r.add_argument("--max-infra-streak", type=int, default=3,
                   help="pause the run after this many tasks in a row fail on infrastructure")
    r.add_argument("--notify-url", default=os.environ.get("RCBENCH_NOTIFY_URL"),
                   help="webhook that receives a plain-text message when the run pauses or completes "
                        "(default: $RCBENCH_NOTIFY_URL)")
    r.add_argument("--model-cutoff", help="the model's knowledge cutoff, YYYY-MM-DD, to mark games it may remember")
    r.add_argument("--out", type=Path, default=Path("runs"))
    r.set_defaults(func=cmd_run)

    rep = sub.add_parser("report", help="summarize runs")
    rep.add_argument("results", nargs="+", type=Path, help="run directories or results.jsonl files")
    rep.add_argument("--per-task", action="store_true", help="list every task with the teams' result on site")
    rep.set_defaults(func=cmd_report)

    a = p.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()
