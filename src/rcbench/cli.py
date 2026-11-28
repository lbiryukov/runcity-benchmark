"""rcbench scrape | run | report | review | sub-start | sub-status | sub-finish | check-perplexity"""
from __future__ import annotations

import argparse
import json
from datetime import date, datetime, timezone
from pathlib import Path

from . import grade as G
from .tasks import load_tasks, save_tasks, select
from .timemachine import Quota, QuotaExceeded, TimeMachine


def cmd_scrape(a: argparse.Namespace) -> None:
    from .scrape import scrape_event
    for slug in a.events:
        tasks = scrape_event(slug, a.data / "raw")
        out = a.data / "tasks" / f"{slug}.jsonl"
        save_tasks(tasks, out)
        riddles = [t for t in tasks if t.kind == "riddle"]
        print(f"{slug}: {len(tasks)} checkpoints, {len(riddles)} riddles "
              f"({sum(bool(t.image_urls) for t in riddles)} with a photo, {sum(t.has_video for t in riddles)} with a video), "
              f"game date {tasks[0].event_date} -> {out}")


def cmd_run(a: argparse.Namespace) -> None:
    from .agent import run_task
    tasks, skipped = select([t for path in a.tasks for t in load_tasks(path)], a.mode, a.margin_days, a.limit)
    if skipped:
        print(f"left out: {skipped}")
    run_dir = a.out / f"{datetime.now(timezone.utc):%Y%m%d-%H%M%S}-{a.model}-{a.mode}"
    run_dir.mkdir(parents=True, exist_ok=True)
    quota = Quota(a.data / "quota.json", a.quota)
    cutoff = date.fromisoformat(a.model_cutoff) if a.model_cutoff else None
    print(f"{len(tasks)} tasks, model {a.model}, mode {a.mode} -> {run_dir}")
    with (run_dir / "results.jsonl").open("w", encoding="utf-8") as out:
        for task in tasks:
            tm = None
            if a.mode != "closed":
                tm = TimeMachine(task.snapshot_as_of(a.margin_days) if a.mode == "snapshot" else None,
                                 a.data / "cache", quota)
            try:
                result = run_task(task, a.model, a.mode, tm, effort=a.effort)
            except QuotaExceeded as e:
                print(f"stopped: {e}")
                break
            result.update(G.grade(result, task))
            result["flags"] = G.audit(result, task)
            # A game played before the model's knowledge cutoff may be known from training.
            result["pre_cutoff"] = bool(cutoff and date.fromisoformat(task.event_date) <= cutoff)
            out.write(json.dumps(result, ensure_ascii=False) + "\n")
            out.flush()
            print(f"  {task.id}: {result['status']}, {result['distance_m']} m, "
                  f"{result['searches']} searches, {result['reads']} reads" + (" [flagged]" if result["flags"] else ""))
    if a.mode == "snapshot":
        print(f"Time Machine requests left: search {quota.remaining('search')}, context {quota.remaining('context')}")


def cmd_report(a: argparse.Namespace) -> None:
    rows = [json.loads(line) for path in a.results for line in path.open(encoding="utf-8") if line.strip()]
    summary = G.summarize(rows)
    if not summary:
        print("no results")
        return
    cols = list(summary[0])
    print(" | ".join(cols))
    for s in summary:
        print(" | ".join(f"{s[c]:.2f}" if isinstance(s[c], float) else str(s[c]) for c in cols))
    for row in rows:
        for flag in row.get("flags", []):
            print(f"flag {row['task_id']} ({row['mode']}): {flag}")


def cmd_sub_start(a: argparse.Namespace) -> None:
    from .subscription import start_run
    run = start_run(a.home, a.tasks, a.model, tuple(a.arms), a.limit, a.margin_days, a.quota,
                    a.max_searches, a.max_reads)
    if run["skipped"]:
        print(f"left out: {run['skipped']}")
    print(f"run {run['run_dir']}: model label {a.model}, arms {run['arms']}, "
          f"{len(run['task_ids'])} riddles, {len(run['solver_ids'])} solver ids")
    for solver_id in run["solver_ids"]:
        print(solver_id)


def cmd_sub_status(a: argparse.Namespace) -> None:
    from .subscription import status
    for what, ids in status(a.home).items():
        print(f"{what}: {len(ids)}")
        for i in ids:
            print(f"  {i}")


def cmd_sub_finish(a: argparse.Namespace) -> None:
    from .subscription import finish_run
    path, rows = finish_run(a.home, a.transcripts)
    missing = [r["solver_id"] for r in rows if r["status"] != "not_started" and not r["trace"]["solver"]]
    if missing:
        print(f"no session transcript found for {len(missing)} solver(s): {', '.join(missing)}")
    for r in rows:
        v = r["verdict"]
        verdict = f"place {v['place']}, reasoning {v['reasoning']}" + (", knows answer" if v["knows_answer"] else "") if v else "-"
        print(f"  {r['solver_id']}: {r['status']}; {verdict}; {r['searches']} searches, {r['reads']} reads"
              + (" [flagged]" if r["flags"] else ""))
    print(f"-> {path}")


def cmd_check_perplexity(a: argparse.Namespace) -> None:
    """One ordinary (not Time Machine) search, to see that the key works before a run depends on it."""
    tm = TimeMachine(None, a.data / "cache-check")
    try:
        results = tm.search(["Berlin"], max_results=1)
    except Exception as e:  # any failure here is the answer the caller wants
        print(f"Perplexity search failed: {type(e).__name__}: {str(e)[:300]}")
        raise SystemExit(1)
    print(f"Perplexity search works ({len(results)} result)")


def cmd_review(a: argparse.Namespace) -> None:
    from .review import build
    out = a.results.parent / "review.md"
    out.write_text(build(a.results, a.tasks), encoding="utf-8")
    print(f"-> {out}")


def main() -> None:
    p = argparse.ArgumentParser(prog="rcbench")
    p.add_argument("--data", type=Path, default=Path("data"))
    sub = p.add_subparsers(required=True)

    s = sub.add_parser("scrape", help="download a finished game's routes into data/tasks/<event>.jsonl")
    s.add_argument("events", nargs="+", help="event slugs from runcity.org URLs, e.g. berlin2026")
    s.set_defaults(func=cmd_scrape)

    r = sub.add_parser("run", help="run a model over the riddles")
    r.add_argument("tasks", nargs="+", type=Path)
    r.add_argument("--model", default="claude-opus-5-5")
    r.add_argument("--mode", choices=["snapshot", "live", "closed"], default="snapshot")
    r.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"])
    r.add_argument("--limit", type=int, help="run only the first N tasks")
    r.add_argument("--margin-days", type=int, default=1, help="how many days before the game the web is frozen")
    r.add_argument("--quota", type=int, default=50, help="Time Machine requests allowed per API")
    r.add_argument("--model-cutoff", help="the model's knowledge cutoff, YYYY-MM-DD, to mark games it may remember")
    r.add_argument("--out", type=Path, default=Path("runs"))
    r.set_defaults(func=cmd_run)

    rep = sub.add_parser("report", help="summarize results.jsonl files")
    rep.add_argument("results", nargs="+", type=Path)
    rep.set_defaults(func=cmd_report)

    ss = sub.add_parser("sub-start", help="subscription mode: open a run for Claude Code subagents")
    ss.add_argument("tasks", nargs="+", type=Path)
    ss.add_argument("--model", required=True, help="label of the model the solvers will run on, e.g. sonnet")
    ss.add_argument("--arms", nargs="+", choices=["closed", "snapshot", "live"], default=["closed", "snapshot"],
                    help="what web the solvers get; every riddle is solved once per arm")
    ss.add_argument("--limit", type=int, help="take only the first N riddles")
    ss.add_argument("--margin-days", type=int, default=1)
    ss.add_argument("--quota", type=int, default=50, help="Time Machine requests allowed per API")
    ss.add_argument("--max-searches", type=int, default=6, help="web_search calls one solver may make")
    ss.add_argument("--max-reads", type=int, default=4, help="read_pages calls one solver may make")
    ss.add_argument("--home", type=Path, default=Path.cwd(), help="repository root (where data/ and runs/ live)")
    ss.set_defaults(func=cmd_sub_start)

    for name, func, text in (("sub-status", cmd_sub_status, "ids still to solve and to judge"),
                             ("sub-finish", cmd_sub_finish, "collect the open run into results.jsonl")):
        sp = sub.add_parser(name, help=f"subscription mode: {text}")
        sp.add_argument("--home", type=Path, default=Path.cwd())
        if name == "sub-finish":
            sp.add_argument("--transcripts", type=Path,
                            help="where Claude Code keeps subagent transcripts (default: ~/.claude/projects)")
        sp.set_defaults(func=func)

    rv = sub.add_parser("review", help="write review.md next to results.jsonl for checking the judge by hand")
    rv.add_argument("results", type=Path)
    rv.add_argument("tasks", nargs="+", type=Path)
    rv.set_defaults(func=cmd_review)

    cp = sub.add_parser("check-perplexity", help="make one ordinary search to see that the Perplexity key works")
    cp.set_defaults(func=cmd_check_perplexity)

    a = p.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()
