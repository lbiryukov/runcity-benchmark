"""rcbench scrape | teams | run | report | html-report | review | sub-start | sub-status | sub-resume | sub-infra | sub-declined |
sub-redo | sub-finish | codex-login | codex-solve | slim-transcripts | check-perplexity"""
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
from .filters import exclusion_reason, select
from .tasks import MIN_MARGIN_DAYS, load_tasks, save_tasks
from .timemachine import DENY, MAX_AGE, Quota, QuotaExceeded, TimeMachine, deny_for

EXIT_PAUSED = 75          # EX_TEMPFAIL: the run stopped early and can be resumed
# Everything that can change a result. Stored in run.json and restored from it on --resume.
CONFIG_KEYS = ("tasks", "model", "mode", "effort", "limit", "margin_days", "model_cutoff", "max_requests",
               "max_turns", "judge_model", "with_images", "allow_old_games", "no_cache", "data", "guard", "guard_model",
               "deny")


def _margin(text: str) -> int:
    """--margin-days: the web ends at least one day before the game, so nothing below 1 is accepted."""
    days = int(text)
    if days < MIN_MARGIN_DAYS:
        raise argparse.ArgumentTypeError(f"must be at least {MIN_MARGIN_DAYS}: the web a solver may see has to "
                                         f"end before the day of the game")
    return days


def cmd_scrape(a: argparse.Namespace) -> None:
    from .scrape import scrape_event
    for slug in a.events:
        out = a.data / "tasks" / f"{slug}.jsonl"
        earlier = [t for p in sorted((a.data / "tasks").glob("*.jsonl")) if p != out for t in load_tasks(p)]
        tasks = scrape_event(slug, a.data / "raw", earlier, refresh=a.refresh)
        save_tasks(tasks, out)
        reasons = Counter(exclusion_reason(t) or "TASK" for t in tasks)
        with_stats = sum(t.human_teams is not None for t in tasks)
        print(f"{slug}: {len(tasks)} checkpoints, game date {tasks[0].event_date} (run only models whose "
              f"knowledge cutoff is before it), "
              f"team statistics for {with_stats} -> {out}")
        for reason, n in reasons.most_common():
            print(f"  {n:4d}  {'benchmark tasks (text riddles)' if reason == 'TASK' else 'excluded: ' + reason}")
        age = datetime.now(timezone.utc) - tasks[0].snapshot_as_of()
        if age > MAX_AGE:
            print(f"  WARNING: the game is {age.days} days back, outside the 365-day Time Machine window. "
                  f"It cannot be run in snapshot mode, so its results cannot be told apart from leakage.")


def cmd_teams(a: argparse.Namespace) -> None:
    from .scrape import scrape_results
    for slug in a.events:
        tasks = load_tasks(a.data / "tasks" / f"{slug}.jsonl")
        routes = a.routes or sorted({r for t in tasks for r in t.routes}
                                    - {r for t in tasks if t.kind != "riddle" for r in t.routes})
        results = scrape_results(slug, routes, a.data / "raw", refresh=a.refresh)
        out = a.data / "teams" / f"{slug}.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(results, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        print(f"{slug}: results of {len(results)} categories -> {out}")
        for route, teams in results.items():
            ranked = [t for t in teams if t["place"] is not None]
            print(f"  {route}: {len(ranked)} teams in the standings ({sum(t['members'] or 0 for t in ranked)} people)"
                  f", {len(teams) - len(ranked)} out of them")


def cmd_images(a: argparse.Namespace) -> None:
    from .images import ROOT, fetch_event
    for path in a.tasks:
        tasks = load_tasks(path)
        got = fetch_event(tasks, a.home, refresh=a.refresh)
        print(f"{path.stem}: {got['riddles']} riddles with attachments -> {a.home / ROOT / path.stem}: "
              f"{got['stored']} pictures stored, {got['kept']} already there, "
              f"{got['skipped']} attachments that are not pictures")


def _select(tasks, mode: str, a: argparse.Namespace):
    picked, excluded, notes = select(tasks, mode, a.margin_days, a.limit, a.with_images, a.allow_old_games,
                                     a.model_cutoff)
    for note in notes:
        print(note)
    for reason, n in sorted(excluded.items(), key=lambda kv: -kv[1]):
        print(f"excluded {n:4d}: {reason}")
    if not picked:
        raise SystemExit("no tasks to run: every checkpoint was excluded (see the reasons above)")
    return picked, excluded


def _file_name(task_id: str) -> str:
    return task_id.replace("/", "__") + ".json"


def _conversation_done(path: Path) -> bool:
    return path.exists() and json.loads(path.read_text(encoding="utf-8")).get("done", False)


def cmd_run(a: argparse.Namespace) -> None:
    import anthropic

    from . import guard as guard_
    from .agent import SYSTEM, run_task, tools_for
    from .judge import API_SYSTEM, VERDICT_SCHEMA, judge

    resuming = a.resume is not None
    if resuming:
        run_dir = a.resume
        manifest = M.read(run_dir)
        a.guard, a.guard_model = "off", None            # a run from before the leak check goes on without it
        a.deny = list(DENY)                             # and one from before the live mode was opened, with the site cut out
        for key, value in manifest["config"].items():   # the run's own settings, not today's command line
            setattr(a, key, value)
        a.tasks, a.data = [Path(p) for p in a.tasks], Path(a.data)
    elif not a.tasks:
        raise SystemExit("give task files to run, or --resume RUN_DIR to continue a run")
    elif a.no_judge:
        a.judge_model = None
    if not resuming:
        a.deny = list(deny_for(a.mode))                 # the sites the agent can neither find nor open; none in live

    all_tasks = [t for path in a.tasks for t in load_tasks(path)]
    code = M.code_version()
    files = {str(p.resolve()): M.sha256_file(p) for p in a.tasks}
    prompts = {"system": SYSTEM, "tools": tools_for(a.mode), "judge_system": API_SYSTEM, "judge_schema": VERDICT_SCHEMA}
    guarded = a.guard != "off" and a.mode in guard_.GUARDED_ARMS
    if guarded:
        prompts["guard"] = {"prompt": guard_.PROMPT, "version": guard_.VERSION}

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
        try:
            tasks, excluded = _select(all_tasks, a.mode, a)
        except ValueError as e:
            raise SystemExit(f"run not started: {e}")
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
    checker = guard_.ApiClaude(client, a.guard_model) if guarded and a.guard == "model" else None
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
                    before = task.snapshot_as_of(a.margin_days).date() if a.mode == "dated" else None
                    # the game's date goes along: the request layer refuses a cutoff less than a day before it
                    game = date.fromisoformat(task.event_date) if a.mode != "live" else None
                    tm = None if a.mode == "closed" else TimeMachine(snapshot, a.data / "cache", quota,
                                                                    deny=tuple(a.deny), use_cache=not a.no_cache,
                                                                    published_before=before, game_date=game)
                    screen = None
                    if guarded:      # pages that give the game away are taken out before the agent sees them
                        def screen(tool, output, task=task):
                            return guard_.screen(task, tool, output, a.guard, a.data / "cache", checker)
                    result = run_task(task, a.model, a.mode, tm, client=client, effort=a.effort,
                                      max_requests=a.max_requests, max_turns=a.max_turns, state_path=state_path,
                                      screen=screen)
                result.update(G.grade(result, task))
                if a.judge_model and result.get("answer") and result["status"] not in G.NOT_SCORED:
                    result["verdict"] = judge(task, result, a.judge_model, client=client,
                                              log_path=run_dir / "judge" / _file_name(task.id))
                result["flags"] = G.audit(result, task)
                if any(flag.startswith("the web cutoff") for flag in result["flags"]):
                    result["status"] = "invalid"   # it saw a web that did not end before the game
                # A game played before the model's knowledge cutoff may be known from training.
                result["pre_cutoff"] = bool(cutoff and date.fromisoformat(task.event_date) <= cutoff)
                result.update(run_id=run_dir.name, config_sha=config_sha, finished_at=M.now(),
                              human_rate=task.human_rate, human_taken=task.human_taken, human_teams=task.human_teams,
                              game_age_days=(now.date() - date.fromisoformat(task.event_date)).days)
                out.write(json.dumps(result, ensure_ascii=False) + "\n")
                out.flush()
                done[task.id] = result
                verdict = (result.get("verdict") or {}).get("place")
                print(f"  {task.id}: {result['status']}, place {verdict or '-'}, "
                      f"{result.get('searches', 0)} searches, {result.get('reads', 0)} reads, "
                      f"{round(result.get('seconds') or 0)} s, {result.get('output_tokens', 0)} output tokens"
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
    """Nothing more to do for this task: it ran to an outcome and, if it has an answer to judge, has a verdict."""
    if not row or row["status"] == "infra_error":
        return False
    return not row.get("answer") or not judge_model or bool((row.get("verdict") or {}).get("place"))


def _print_summary(rows: list[dict]) -> None:
    summary = G.summarize(rows)
    if not summary:
        print("no results")
        return
    cols = list(summary[0])
    cell = lambda v: "-" if v is None else f"{v:.2f}" if isinstance(v, float) else str(v)  # noqa: E731
    print(" | ".join(cols))
    for s in summary:
        print(" | ".join(cell(s[c]) for c in cols))


def cmd_report(a: argparse.Namespace) -> None:
    paths = [p / "results.jsonl" if p.is_dir() else p for p in a.results]
    rows = G.latest([json.loads(line) for path in paths for line in path.open(encoding="utf-8") if line.strip()])
    _print_summary(rows)
    if a.per_task:
        print("\ntask | model | effort | mode | status | place | reasoning | seconds | output_tokens | teams credited on site")
        for row in sorted(rows, key=lambda r: (r["task_id"], r["model"], r.get("effort") or "", r["mode"])):
            human = f"{row['human_taken']}/{row['human_teams']} ({row['human_rate']:.0%})" if row.get("human_teams") else "-"
            v = row.get("verdict") or {}
            seconds = round(row["seconds"]) if row.get("seconds") is not None else "-"
            print(f"{row['task_id']} | {row['model']} | {row.get('effort') or '-'} | {row['mode']} | {row['status']} | "
                  f"{v.get('place') or '-'} | {v.get('reasoning') or '-'} | {seconds} | "
                  f"{row.get('output_tokens') or '-'} | {human}")
    for row in rows:
        for flag in G.flags_of(row):
            print(f"flag {row['task_id']} ({row['mode']}): {flag}")


def cmd_html_report(a: argparse.Namespace) -> None:
    from .html_report import build
    dirs = [p for given in a.runs for p in ([given] if (given / "results.jsonl").is_file()
                                            else sorted(d for d in given.iterdir() if (d / "results.jsonl").is_file()))]
    if a.public and not a.game:
        raise SystemExit("--public makes the page of one game: give --game")
    data = build(dirs, a.out, a.game, a.tasks, publish=a.public)
    print(f"{a.out}: {len(data['runs'])} runs, {len(data['tasks'])} riddles, {len(data['results'])} answers")
    if a.game:
        from collections import Counter
        levels = Counter(t["level"] or "no level" for t in data["tasks"])
        routes = Counter(r for t in data["tasks"] for r in t["routes"])
        print("levels: " + ", ".join(f"{name} {n}" for name, n in levels.items()))
        print("routes: " + ", ".join(f"{name} {n}" for name, n in sorted(routes.items())))
        pictures = sum(bool(t.get("pictures") or t.get("pics")) for t in data["tasks"])
        print(f"riddles with pictures: {pictures}")
        for route in data["single"].get("teams", []):
            print(f"teams of {route['route']}: {len(route['teams'])} in the standings, {len(route['tasks'])} riddles of the page")


def cmd_sub_start(a: argparse.Namespace) -> None:
    from .subscription import start_run
    arms = ["closed"] if a.offline else a.arms
    try:
        run = start_run(a.home, a.tasks, a.model, tuple(arms), a.limit, a.margin_days, a.quota, a.max_requests,
                        a.with_images, a.allow_old_games, a.effort, a.guard, a.guard_model,
                        model_cutoff=a.model_cutoff, harness=a.harness, only=a.only)
    except (ValueError, PauseRun) as e:
        raise SystemExit(f"run not started: {e}")
    for note in run["notes"]:
        print(note)
    for reason, n in sorted(run["skipped"].items(), key=lambda kv: -kv[1]):
        print(f"excluded {n:4d}: {reason}")
    code = run["code"]
    web = [arm for arm in run["arms"] if arm != "closed"]
    print(f"run {run['run_dir']}: model label {a.model}, effort {run['effort']}, arms {run['arms']}, "
          f"{len(run['task_ids'])} riddles, {len(run['solver_ids'])} solver ids, "
          + (f"up to {a.max_requests} web calls per solver" if web else "no web access at all")
          + f"; code {(code['git_commit'] or 'unknown')[:12]}{' with uncommitted changes' if code['git_dirty'] else ''}, "
          f"config {run['config_sha']}")
    if "snapshot" in run["arms"]:
        quota = Quota(a.home / "data" / "quota.json", a.quota)
        print(f"Time Machine requests left: search {quota.remaining('search')}, context {quota.remaining('context')}")
    if set(run["arms"]) & {"snapshot", "dated"}:
        print("Leak check: " + {"off": "off", "rules": "rules only (pages that name the game are withheld)",
                                "model": f"rules and the checking model {run['guard_model']}, on the subscription"}[run["guard"]])
    if run["harness"] == "codex":
        print(f"Solvers run on Codex, model {a.model}, effort {run['effort']}. Start them with: "
              f"rcbench codex-solve {run['run_dir']}")
        _print_ids("to_solve", run["solver_ids"], agents=False)
        return
    print(f"Start every solver with model {a.model} and effort {run['effort']}; the agent type is given with each id.")
    _print_ids("to_solve", run["solver_ids"])


def cmd_codex_solve(a: argparse.Namespace) -> None:
    from . import codex
    from .subscription import ToolError, status
    try:
        counts = codex.solve(a.home, a.run_dir, a.parallel, a.codex, a.limit, a.timeout_minutes, a.check,
                             min_weekly_left=a.min_weekly_left)
        state = status(a.home, a.run_dir)
    except (codex.CodexError, ToolError, ValueError) as e:
        raise SystemExit(str(e))
    if a.check:
        print("The Codex solvers of this run are locked in; nothing was solved.")
        return
    print("solvers finished: " + (", ".join(f"{n} {how}" for how, n in sorted(counts.items())) or "none started"))
    if state["paused"]:
        print(f"PAUSED: {state['paused']}")
    left = {k: len(state[k]) for k in ("to_solve", "to_retry", "to_judge") if state[k]}
    print(f"still open: {left or 'nothing'}")
    if state["to_retry"]:
        print("to_retry ids were cut short for reasons that are not the model's; `rcbench sub-resume` puts them back "
              "under to_solve, then run codex-solve again.")
    if state["to_judge"]:
        print("to_judge ids are judged by riddle-judge subagents in a Claude Code session, as for any other run.")


def cmd_codex_login(a: argparse.Namespace) -> None:
    """Sign the benchmark's own Codex home in to ChatGPT. Interactive: Codex opens the browser itself."""
    import subprocess
    from . import codex
    try:
        binary = codex.find_binary(a.codex)
    except codex.CodexError as e:
        raise SystemExit(str(e))
    into = codex.write_config(a.home)
    print(f"Signing Codex in for the benchmark; its home is {into} (your everyday Codex home is not touched).")
    done = subprocess.run([binary, "login", *(["--device-auth"] if a.device_auth else [])],
                          env=codex._env())
    ok, said = codex.signed_in(binary)
    print(said or ("signed in" if ok else "not signed in"))
    raise SystemExit(0 if ok and done.returncode == 0 else 1)


EXHAUSTED_NOTE = ("It counts as an unsolved riddle (no_answer) and is not run again: a solver that spent its output limit "
                  "without an answer failed the riddle, whatever stopped it afterwards. `rcbench sub-redo` puts the id back "
                  "if the attempt should not stand.")


DECLINED_NOTE = ("declined ids were stopped by a safety classifier before they answered. They score nothing and are not "
                 "run again under the same wording; once the solvers' instructions have changed, "
                 "`rcbench sub-resume --retry-declined` puts them back under to_solve.")


def _print_pause(state: dict) -> None:
    if not state["paused"]:
        return
    print(f"PAUSED: {state['paused']}")
    print(f"Start no more solvers{'' if state['paused_all_arms'] else ' on web arms'}. Tell the user, and continue "
          f"with `rcbench sub-resume` once it is fixed.")


def _print_ids(what: str, ids: list[str], agents: bool = True) -> None:
    from .subscription import solver_agent
    print(f"{what}: {len(ids)}")
    for i in ids:
        print(f"  {i}" + (f"  [{solver_agent(i)}]" if agents else ""))


def _run_dir(a: argparse.Namespace):
    """The run a command was pointed at, or None for the one the command line last opened or resumed."""
    return getattr(a, "run_dir", None)


def cmd_sub_status(a: argparse.Namespace) -> None:
    from .subscription import ToolError, finish_run, status
    try:
        # checkpoint: results and the transcripts written so far are kept with the run
        finish_run(a.home, a.transcripts, _run_dir(a), a.full_transcripts)
        state = status(a.home, _run_dir(a))
    except (ToolError, ValueError) as e:
        raise SystemExit(str(e))
    _print_pause(state)
    claude = state["harness"] == "claude"       # a Codex run's solvers are started by `rcbench codex-solve`
    _print_ids("to_solve", state["to_solve"], agents=claude)
    _print_ids("to_retry", state["to_retry"], agents=claude)
    _print_ids("to_judge", state["to_judge"], agents=False)
    if state["to_retry"]:
        print("to_retry ids were cut short by infrastructure failures; `rcbench sub-resume` puts them back under to_solve.")
    if state["declined"]:
        _print_ids("declined", state["declined"], agents=False)
        print(DECLINED_NOTE)
    if state["exhausted"]:
        _print_ids("exhausted", state["exhausted"], agents=False)
        print(f"exhausted ids ran into the output limit and gave no answer. {EXHAUSTED_NOTE}")
    _print_usage(a.home, _run_dir(a))


def _usage_dir(home: Path, run_dir: Path | None) -> Path:
    """Where the usage snapshots of a run live: in the run that was named, else in the one opened last."""
    from .subscription import _open
    return home / _open(home, run_dir)[1]["run_dir"]


def _print_usage(home: Path, run_dir: Path | None = None) -> None:
    from . import usage
    line = usage.describe(_usage_dir(home, run_dir))
    print(line or "subscription usage: no snapshots recorded (`rcbench sub-usage`)")


def cmd_sub_usage(a: argparse.Namespace) -> None:
    from . import usage
    from .subscription import ToolError
    try:
        run_dir = _usage_dir(a.home, _run_dir(a))
    except ToolError as e:
        raise SystemExit(f"not recorded: {e}")
    text = sys.stdin.read() if a.payload in (None, "-") else a.payload
    try:
        snap = usage.record(run_dir, text, a.label, a.observed_at)
    except (ValueError, json.JSONDecodeError) as e:
        raise SystemExit(f"not recorded: {e}")
    print(f"recorded {a.label}: 5-hour {snap['five_hour']['utilization'] * 100:.0f}%, "
          f"weekly {snap['seven_day']['utilization'] * 100:.0f}%")
    print(usage.describe(run_dir))


def cmd_sub_resume(a: argparse.Namespace) -> None:
    from .subscription import resume_run, status
    try:
        run = resume_run(a.home, a.run_dir, a.quota, a.retry_declined)
    except (ValueError, PauseRun) as e:
        raise SystemExit(f"not resumed: {e}")
    last = run["resumes"][-1]
    print(f"run {run['run_dir']} resumed; {len(last['retried'])} interrupted ids are back in the queue"
          + ("; NOTE: the code changed since the run started" if last["code_changed"] else "")
          + ("; NOTE: the task files changed since the run started" if last["tasks_changed"] else ""))
    if last["wording_changed"]:
        print("NOTE: the solvers' instructions or tool descriptions changed since the run started. Ids answered from "
              "now on are flagged as answered under another wording; compare them with the earlier ones with that in mind.")
    if last["retried_declined"]:
        print(f"{len(last['retried_declined'])} ids stopped by a safety classifier are back in the queue: the wording "
              f"the solvers read is no longer the one they were stopped under.")
    if last["declined_kept"]:
        print(f"{len(last['declined_kept'])} ids stopped by a safety classifier stay out of the queue"
              + (": the wording the solvers read has not changed since, and the same request ends the same way."
                 if a.retry_declined else "; --retry-declined puts them back once the wording has changed."))
    if run.get("effort"):
        print(f"Start every solver with model {run['model']} and effort {run['effort']}.")
    state = status(a.home)
    _print_ids("to_solve", state["to_solve"], agents=state["harness"] == "claude")
    _print_ids("to_judge", state["to_judge"], agents=False)


def cmd_sub_infra(a: argparse.Namespace) -> None:
    from .subscription import mark_infra
    try:
        exhausted = mark_infra(a.home, a.solver_id, a.reason, a.transcripts)
    except Exception as e:
        raise SystemExit(f"not marked: {e}")
    if exhausted:
        print(f"{a.solver_id}: not an infrastructure failure. {exhausted['reason']}. {EXHAUSTED_NOTE}")
        return
    print(f"{a.solver_id}: marked as an infrastructure failure; it scores nothing and `rcbench sub-resume` runs it again")


def cmd_sub_declined(a: argparse.Namespace) -> None:
    from .subscription import mark_declined
    try:
        state = mark_declined(a.home, a.solver_id, a.reason)
    except Exception as e:
        raise SystemExit(f"not marked: {e}")
    print(f"{a.solver_id}: marked as stopped by a safety classifier; it scores nothing and is not run again under "
          f"the same wording. Do not start it again and do not mark it with sub-infra.")
    _print_pause(state)


def cmd_sub_redo(a: argparse.Namespace) -> None:
    from .subscription import redo
    try:
        redo(a.home, a.solver_id, a.reason)
    except Exception as e:
        raise SystemExit(f"not put back: {e}")
    print(f"{a.solver_id}: its attempt is set aside under retries/ and the id is back under to_solve")


def cmd_sub_finish(a: argparse.Namespace) -> None:
    from .subscription import ToolError, finish_run, status
    try:
        path, rows = finish_run(a.home, a.transcripts, _run_dir(a), a.full_transcripts)
    except (ToolError, ValueError) as e:
        raise SystemExit(str(e))
    missing = [r["solver_id"] for r in rows if r["status"] not in ("not_started", "infra_error") and not r["trace"]["solver"]]
    if missing:
        print(f"no session transcript found for {len(missing)} solver(s): {', '.join(missing)}")
    for r in rows:
        v = r["verdict"]
        verdict = f"place {v['place']}, reasoning {v['reasoning']}" + (", knows answer" if v["knows_answer"] else "") if v else "-"
        spent = (f"{round(r['seconds'])} s" if r.get("seconds") is not None else "time unknown") \
            + (f", {r['output_tokens']} output tokens" if r.get("output_tokens") else "")
        print(f"  {r['solver_id']}: {r['status']}; {verdict}; {r['searches']} searches, {r['reads']} reads; {spent}"
              + (f" [{r['error']}]" if r.get("error") else "") + (" [flagged]" if r["flags"] else ""))
    state = status(a.home, _run_dir(a))
    left = {k: len(state[k]) for k in ("to_solve", "to_retry", "to_judge") if state[k]}
    if state["paused"] or left:
        print(f"NOT COMPLETE: {'paused: ' + state['paused'] + '; ' if state['paused'] else ''}still open: {left or 'nothing'}")
    if state["declined"]:
        print(f"declined: {len(state['declined'])}. {DECLINED_NOTE}")
    if state["exhausted"]:
        print(f"exhausted: {len(state['exhausted'])}, ran into the output limit and gave no answer. {EXHAUSTED_NOTE}")
    print(f"-> {path}")
    _print_usage(a.home, _run_dir(a))
    _print_summary(rows)


def cmd_check_perplexity(a: argparse.Namespace) -> None:
    """One ordinary (not Time Machine) search with a publication-date filter: it shows that the key works
    and that the API keeps to the date, which the `dated` arm relies on."""
    from datetime import timedelta
    cutoff = (datetime.now(timezone.utc) - timedelta(days=180)).date()
    tm = TimeMachine(None, a.data / "cache-check", use_cache=False, retries=0, published_before=cutoff)
    try:
        results = tm.search(["Berlin news"], max_results=5)
    except Exception as e:  # any failure here is the answer the caller wants
        print(f"Perplexity search failed: {type(e).__name__}: {str(e)[:300]}")
        raise SystemExit(1)
    newest = max((r["date"] for r in results), default="-")
    print(f"Perplexity search works. Publication-date filter (before {cutoff}): {len(results)} results, newest "
          f"{newest}, {tm.last_dropped} returned outside the date and dropped here.")
    quota = Quota(a.data / "quota.json", a.quota)
    spent = quota._load()
    print(f"Time Machine requests spent by the local count: search {spent.get('search', 0)}, "
          f"context {spent.get('context', 0)}" + (f"; the limit for this check is {a.quota} per API" if a.quota else ""))


def cmd_slim_transcripts(a: argparse.Namespace) -> None:
    """Rewrite the transcripts of earlier runs as new runs store them: the conversation without the harness's records."""
    from . import trace
    for run_dir in a.run_dirs:
        files = sorted((run_dir / "transcripts").glob("*.jsonl"))
        before = sum(f.stat().st_size for f in files)
        for f in files:
            trace.keep(f, f)
        after = sum(f.stat().st_size for f in files)
        print(f"{run_dir}: {len(files)} transcripts, {before / 1024:.0f} KB -> {after / 1024:.0f} KB")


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
    s.add_argument("--refresh", action="store_true", help="download the pages again instead of using data/raw")
    s.set_defaults(func=cmd_scrape)

    tm = sub.add_parser("teams", help="download the teams' results of a game's riddle categories into data/teams/<event>.json")
    tm.add_argument("events", nargs="+", help="event slugs, e.g. 2026; the task file data/tasks/<event>.jsonl must exist")
    tm.add_argument("--routes", nargs="*", help="categories to take (default: those whose checkpoints are all riddles)")
    tm.add_argument("--refresh", action="store_true", help="download the pages again instead of using data/raw")
    tm.set_defaults(func=cmd_teams)

    im = sub.add_parser("images", help="download the pictures attached to riddles into data/images/<event>/")
    im.add_argument("tasks", nargs="+", type=Path, help="task files, e.g. data/tasks/kazan2026.jsonl")
    im.add_argument("--refresh", action="store_true", help="download again what is already stored")
    im.add_argument("--home", type=Path, default=Path.cwd(), help="repository root (where data/ lives)")
    im.set_defaults(func=cmd_images)

    r = sub.add_parser("run", help="run a model over the riddles")
    r.add_argument("tasks", nargs="*", type=Path)
    r.add_argument("--resume", type=Path, metavar="RUN_DIR",
                   help="continue a paused or crashed run from where it stopped, with the settings it was started with")
    r.add_argument("--force", action="store_true", help="resume even though the code, prompts or task files changed")
    r.add_argument("--model", default="claude-opus-5-5")
    r.add_argument("--mode", choices=["snapshot", "dated", "live", "closed"], default="snapshot",
                   help="what web the agent gets: snapshot (Time Machine, the day before the game), dated (ordinary "
                        "search limited to pages published before the game), live, or closed (none)")
    r.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"], default="xhigh",
                   help="reasoning effort the model is asked for; recorded in every result")
    r.add_argument("--limit", type=int, help="run only the first N tasks")
    r.add_argument("--margin-days", type=_margin, default=1,
                   help="how many days before the game the web is cut off; at least 1")
    r.add_argument("--max-requests", type=int, default=100,
                   help="web requests (searches and page reads together) the agent may make per task")
    r.add_argument("--max-turns", type=int, help="model turns per task (default: --max-requests + 20)")
    r.add_argument("--judge-model", default="claude-opus-5-5", help="model that compares the answer with the published solution")
    r.add_argument("--no-judge", action="store_true", help="skip the judge; such runs have answers but no score")
    r.add_argument("--guard", choices=["off", "rules", "model"], default="model",
                   help="snapshot and dated modes: keep pages that give the game away from the agent. rules: pages "
                        "that name the game; model: also ask a checking model about every other page")
    r.add_argument("--guard-model", default="claude-haiku-5-5", help="the checking model for --guard model")
    r.add_argument("--with-images", action="store_true", help="also run riddles that need a picture (sent to the model by URL)")
    r.add_argument("--allow-old-games", action="store_true",
                   help="closed and live modes only: run games older than the 365-day snapshot window")
    r.add_argument("--no-cache", action="store_true", help="do not reuse stored Perplexity answers (costs quota)")
    r.add_argument("--quota", type=int, default=None,
                    help="stop after this many Time Machine requests per API, in total; default: no local limit")
    r.add_argument("--max-infra-streak", type=int, default=3,
                   help="pause the run after this many tasks in a row fail on infrastructure")
    r.add_argument("--notify-url", default=os.environ.get("RCBENCH_NOTIFY_URL"),
                   help="webhook that receives a plain-text message when the run pauses or completes "
                        "(default: $RCBENCH_NOTIFY_URL)")
    r.add_argument("--model-cutoff", help="required for a new run: the model's knowledge cutoff, YYYY-MM-DD; "
                                          "only games played after it are run")
    r.add_argument("--out", type=Path, default=Path("runs"))
    r.set_defaults(func=cmd_run)

    rep = sub.add_parser("report", help="summarize runs")
    rep.add_argument("results", nargs="+", type=Path, help="run directories or results.jsonl files")
    rep.add_argument("--per-task", action="store_true", help="list every task with the teams' result on site")
    rep.set_defaults(func=cmd_report)

    hr = sub.add_parser("html-report", help="one HTML page over runs: filter, charts, every riddle with its cards")
    hr.add_argument("runs", nargs="*", type=Path, default=[Path("runs")],
                    help="run directories, or a directory of runs (default: runs)")
    hr.add_argument("--out", type=Path, default=Path("report.html"),
                    help="where to write the page (default: report.html); it holds the organisers' keys")
    hr.add_argument("--game", help="a page about this one game (its slug, e.g. 2026): no filter, no live arm, "
                                   "riddles graded by the game's categories")
    hr.add_argument("--tasks", type=Path, default=Path("data/tasks"),
                    help="where the games' task files are; --game reads the riddles' categories there")
    hr.add_argument("--public", action="store_true",
                    help="with --game: a page to publish, with links to the riddles on runcity.org instead of their "
                         "texts and pictures, and without keys or the solvers' answers")
    hr.set_defaults(func=cmd_html_report)

    ss = sub.add_parser("sub-start", help="subscription mode: open a run for Claude Code subagents")
    ss.add_argument("tasks", nargs="+", type=Path)
    ss.add_argument("--model", required=True, help="label of the model the solvers will run on, e.g. sonnet")
    ss.add_argument("--harness", choices=["claude", "codex"], default="claude",
                    help="who runs the solvers. claude: subagents of a Claude Code session, on the Claude "
                         "subscription; codex: `rcbench codex-solve`, on the ChatGPT subscription, and --model is "
                         "then the exact Codex model, e.g. gpt-6.2-sol")
    ss.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max"], default="xhigh",
                    help="reasoning effort the solvers are started with; recorded in the run and in every result")
    ss.add_argument("--arms", nargs="+", choices=["closed", "dated", "snapshot", "live"], default=["closed", "snapshot"],
                    help="what web the solvers get; every riddle is solved once per arm. closed: none; dated: ordinary "
                         "search limited to pages published before the game (no Time Machine); snapshot: Time Machine, "
                         "the day before the game; live: the current web")
    ss.add_argument("--guard", choices=["off", "rules", "model"], default="model",
                    help="snapshot and dated arms: keep pages that give the game away from the solvers. rules: pages "
                         "that name the game; model: also ask a checking model about every other page")
    ss.add_argument("--guard-model", default="haiku",
                    help="the checking model for --guard model; it is called headless on this installation's login")
    ss.add_argument("--offline", action="store_true",
                    help="no web at all: the same as --arms closed. Needs no Perplexity key and spends no quota")
    ss.add_argument("--limit", type=int, help="take only the first N riddles")
    ss.add_argument("--margin-days", type=_margin, default=1,
                    help="how many days before the game the web is cut off; at least 1")
    ss.add_argument("--quota", type=int, default=None,
                    help="stop after this many Time Machine requests per API, in total; default: no local limit")
    ss.add_argument("--max-requests", type=int, default=100,
                    help="web calls (searches and page reads together) one solver may make")
    ss.add_argument("--model-cutoff", required=True,
                    help="knowledge cutoff of the solvers' model, YYYY-MM-DD; only games played after it are taken")
    ss.add_argument("--with-images", action="store_true",
                    help="also take riddles that have a picture; the pictures must be in data/images/ (rcbench images)")
    ss.add_argument("--only", nargs="+", metavar="ID",
                    help="take only these checkpoints, e.g. kazan2026/cp304; one that a rule excludes is refused")
    ss.add_argument("--allow-old-games", action="store_true",
                    help="closed and live arms only: take games older than the 365-day snapshot window")
    ss.set_defaults(func=cmd_sub_start)

    st = sub.add_parser("sub-status", help="subscription mode: is the run paused, ids still to solve and to judge")
    st.add_argument("run_dir", nargs="?", type=Path, help="run directory; default: the run last opened or resumed")
    st.set_defaults(func=cmd_sub_status)
    sr = sub.add_parser("sub-resume", help="subscription mode: continue a paused, crashed or earlier run")
    sr.add_argument("run_dir", nargs="?", type=Path, help="run directory, e.g. runs/<run>; default: the open run")
    sr.add_argument("--quota", type=int, help="the account's Time Machine limit per API, if it was raised")
    sr.add_argument("--retry-declined", action="store_true",
                    help="also put back the ids a safety classifier stopped, those whose wording has changed since")
    sr.set_defaults(func=cmd_sub_resume)
    si = sub.add_parser("sub-infra", help="subscription mode: record that a solver died for reasons that are not the model's")
    si.add_argument("solver_id")
    si.add_argument("reason")
    si.set_defaults(func=cmd_sub_infra)
    sd = sub.add_parser("sub-declined",
                        help="subscription mode: record that a safety classifier stopped a solver before it answered")
    sd.add_argument("solver_id")
    sd.add_argument("reason", help="the error the subagent ended with, as it is; the category is read from it")
    sd.set_defaults(func=cmd_sub_declined)
    sx = sub.add_parser("sub-redo", help="subscription mode: set a finished attempt aside and solve the id again")
    sx.add_argument("solver_id")
    sx.add_argument("reason", help="why the attempt does not stand, e.g. a safety classifier stopped it mid-way")
    sx.set_defaults(func=cmd_sub_redo)
    su = sub.add_parser("sub-usage", help="subscription mode: record the account's 5-hour and weekly usage for a run")
    su.add_argument("payload", nargs="?", help="JSON of a rate_limit_event (or its unifiedWindows); '-' or none: stdin")
    su.add_argument("--run", dest="run_dir", type=Path,
                    help="run directory; default: the run last opened or resumed")
    su.add_argument("--label", choices=["start", "batch", "end"], default="batch",
                    help="start: first snapshot of this session's work on the run (time before it is not counted)")
    su.add_argument("--observed-at", help="created_at of the event the numbers come from")
    su.set_defaults(func=cmd_sub_usage)
    sf = sub.add_parser("sub-finish", help="subscription mode: collect a run into results.jsonl")
    sf.add_argument("run_dir", nargs="?", type=Path, help="run directory; default: the run last opened or resumed")
    sf.set_defaults(func=cmd_sub_finish)
    cs = sub.add_parser("codex-solve", help="Codex solvers: solve what is left of a run opened with --harness codex")
    cs.add_argument("run_dir", nargs="?", type=Path, help="run directory; default: the run last opened or resumed")
    cs.add_argument("--parallel", type=int, default=3, help="solvers at work at a time")
    cs.add_argument("--limit", type=int, help="start at most this many solvers, then stop")
    cs.add_argument("--timeout-minutes", type=int, default=120, help="stop a solver that is still working after this long")
    cs.add_argument("--min-weekly-left", type=float, default=30.0,
                    help="pause the run once less than this percent of the ChatGPT weekly limit is left")
    cs.add_argument("--check", action="store_true",
                    help="only write the configuration and show that the solvers are locked in; solve nothing")
    cs.set_defaults(func=cmd_codex_solve)
    cl = sub.add_parser("codex-login", help="Codex solvers: sign the benchmark's own Codex home in to ChatGPT, once")
    cl.add_argument("--device-auth", action="store_true", help="sign in with a code instead of a browser on this machine")
    cl.set_defaults(func=cmd_codex_login)
    for sp in (cs, cl):
        sp.add_argument("--codex", help="path to the codex command; default: the one on PATH")
    for sp in (ss, st, sr, si, sd, sx, su, sf, cs, cl):
        sp.add_argument("--home", type=Path, default=Path.cwd(), help="repository root (where data/ and runs/ live)")
    for sp in (st, sf, si):
        sp.add_argument("--transcripts", type=Path,
                        help="where Claude Code keeps subagent transcripts (default: ~/.claude/projects)")
    for sp in (st, sf):
        sp.add_argument("--full-transcripts", action="store_true",
                        help="keep the raw transcripts, with the harness's own records, instead of the conversation only")

    sl = sub.add_parser("slim-transcripts",
                        help="rewrite stored transcripts of earlier runs without the harness's own records")
    sl.add_argument("run_dirs", nargs="+", type=Path)
    sl.set_defaults(func=cmd_slim_transcripts)

    rv = sub.add_parser("review", help="write review.md next to results.jsonl for checking the judge by hand")
    rv.add_argument("results", type=Path)
    rv.add_argument("tasks", nargs="+", type=Path)
    rv.set_defaults(func=cmd_review)

    cp = sub.add_parser("check-perplexity", help="make one ordinary search to see that the Perplexity key works")
    cp.add_argument("--quota", type=int, default=None,
                    help="stop after this many Time Machine requests per API, in total; default: no local limit")
    cp.set_defaults(func=cmd_check_perplexity)

    a = p.parse_args()
    a.func(a)


if __name__ == "__main__":
    main()
