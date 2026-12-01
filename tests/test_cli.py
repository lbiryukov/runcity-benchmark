"""The whole `rcbench run` loop with both APIs faked: manifest, pause on a spent budget, resume, guardrails."""
import json
import sys

import pytest

from fakes import CUTOFF, EVENT_DAY, OLD_DAY, FakePerplexity, RoutedClaude, make_task
from rcbench import cli
from rcbench import manifest as M
from rcbench.tasks import save_tasks
from rcbench.timemachine import TimeMachine


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A data directory with one task file, and handles on the fakes."""
    tasks = [make_task("700"), make_task("701", description="совсем другая загадка про башню и часы на площади",
                                         explanation="Загадана Часовая башня на Ратушной площади, построенная в 1900 году."),
             make_task("101", kind="address", place_label="ул. Выдуманная, 7"),
             make_task("702", media=["video"]), make_task("703", media=["image"])]
    path = tmp_path / "data" / "tasks" / "x2026.jsonl"
    save_tasks(tasks, path)
    box = type("Box", (), {})()
    box.tmp, box.tasks_file, box.pplx, box.notes = tmp_path, path, FakePerplexity(), []
    box.use = lambda claude: monkeypatch.setattr("anthropic.Anthropic", lambda **kw: claude)
    monkeypatch.setattr(TimeMachine, "client", property(lambda self: box.pplx))
    monkeypatch.setattr(M, "notify", lambda url, text: box.notes.append(text))

    def run(*args, cutoff=CUTOFF):
        extra = [] if "--resume" in args or cutoff is None else ["--model-cutoff", cutoff]
        monkeypatch.setattr(sys, "argv", ["rcbench", "--data", str(tmp_path / "data"), "run", *map(str, args), *extra,
                                          "--out", str(tmp_path / "runs")])
        try:
            cli.main()
            return 0
        except SystemExit as e:
            return e.code
    box.run = run
    box.run_dir = lambda: next((tmp_path / "runs").iterdir())
    box.rows = lambda: [json.loads(line) for line in (box.run_dir() / "results.jsonl").open(encoding="utf-8")]
    return box


def test_a_run_records_what_produced_it(env):
    claude = RoutedClaude()
    env.use(claude)
    assert env.run(env.tasks_file, "--mode", "closed", "--model", "m", "--effort", "low") == 0
    manifest = M.read(env.run_dir())
    assert manifest["status"] == "completed" and manifest["code"]["git_commit"]
    assert manifest["config"]["model"] == "m" and manifest["config"]["max_requests"] == 100
    assert manifest["config"]["judge_model"] == "claude-opus-5-5" and manifest["config"]["effort"] == "low"
    assert "Бегущий город" in manifest["prompts"]["system"] and manifest["prompts"]["judge_system"]
    assert manifest["environment"]["packages"]["anthropic"]
    assert list(manifest["tasks"]["files"].values())[0] == M.sha256_file(env.tasks_file)
    assert manifest["tasks"]["selected"] == ["x2026/cp700", "x2026/cp701"]
    assert manifest["tasks"]["excluded"] == {"address is given, no riddle": 1, "needs a video": 1, "needs a picture": 1}

    rows = env.rows()
    assert [r["status"] for r in rows] == ["answered", "answered"] and (claude.agent_calls, claude.judge_calls) == (2, 2)
    assert all(r["verdict"]["place"] == "correct" and r["config_sha"] and r["run_id"] == manifest["run_id"] for r in rows)
    assert rows[0]["human_rate"] == 0.75 and rows[0]["game_age_days"] == 40
    assert rows[0]["effort"] == "low" and rows[0]["seconds"] >= 0 and rows[0]["output_tokens"] == 5
    assert "distance_m" not in rows[0] and set(rows[0]["answer"]) == {"place", "clues", "onsite_answer"}
    for folder in ("conversations", "judge"):
        assert sorted(p.name for p in (env.run_dir() / folder).iterdir()) == ["x2026__cp700.json", "x2026__cp701.json"]
    assert "the game left" not in env.notes[-1] and "completed" in env.notes[-1]


def test_spent_budget_pauses_notifies_and_the_run_resumes_where_it_stopped(env):
    claude = RoutedClaude()
    env.use(claude)
    assert env.run(env.tasks_file, "--model", "m", "--quota", "1") == cli.EXIT_PAUSED
    manifest = M.read(env.run_dir())
    assert manifest["status"] == "paused" and "budget is spent" in manifest["pause"]["reason"]
    assert "paused" in env.notes[-1] and "--resume" in env.notes[-1]
    assert [r["task_id"] for r in env.rows()] == ["x2026/cp700"] and claude.agent_calls == 2

    assert env.run("--resume", env.run_dir(), "--quota", "50") == 0
    rows = env.rows()
    assert [r["task_id"] for r in rows] == ["x2026/cp700", "x2026/cp701"]      # the finished task was not run again
    assert claude.agent_calls == 4 and claude.judge_calls == 2
    manifest = M.read(env.run_dir())
    assert manifest["status"] == "completed" and "pause" not in manifest and len(manifest["resumes"]) == 1
    assert manifest["config"]["model"] == "m"                                 # settings come from the run, not the CLI


def test_infrastructure_failure_is_kept_apart_and_the_task_continues_mid_conversation(env, capsys):
    env.use(RoutedClaude(fail_agent_calls={2}))                # the model API dies after the first task's search
    assert env.run(env.tasks_file, "--model", "m", "--limit", "1") == cli.EXIT_PAUSED
    row = env.rows()[0]
    assert row["status"] == "infra_error" and "500" in row["error"] and "verdict" not in row
    assert M.read(env.run_dir())["status"] == "incomplete"
    monkey_report(env, capsys, expect={"tasks": "1", "infra": "1", "graded": "0", "place_correct": "-"})

    claude = RoutedClaude()
    env.use(claude)
    assert env.run("--resume", env.run_dir()) == 0
    assert claude.agent_calls == 1 and len(env.pplx.search_calls) == 1   # went on from the stored search result
    assert env.rows()[-1]["status"] == "answered" and env.rows()[-1]["searches"] == 1
    monkey_report(env, capsys, expect={"tasks": "1", "infra": "0", "graded": "1", "place_correct": "1.00"})


def monkey_report(env, capsys, expect):
    capsys.readouterr()
    sys.argv = ["rcbench", "report", str(env.run_dir()), "--per-task"]
    cli.main()
    lines = capsys.readouterr().out.splitlines()
    table = dict(zip(lines[0].split(" | "), lines[1].split(" | ")))
    assert {k: table[k] for k in expect} == expect
    assert any("30/40 (75%)" in line for line in lines)


def test_repeated_infrastructure_failures_pause_the_run(env):
    env.use(RoutedClaude(fail_agent_calls=range(1, 10)))
    assert env.run(env.tasks_file, "--mode", "closed", "--max-infra-streak", "2") == cli.EXIT_PAUSED
    assert M.read(env.run_dir())["status"] == "paused" and len(env.rows()) == 2
    assert "in a row failed on infrastructure" in env.notes[-1]


def test_resume_refuses_changed_task_files_unless_forced(env):
    env.use(RoutedClaude(fail_agent_calls={2}))
    env.run(env.tasks_file, "--mode", "closed")
    save_tasks([make_task("700", description="загадку переписали"), make_task("701")], env.tasks_file)
    env.use(RoutedClaude())
    assert "task files changed" in env.run("--resume", env.run_dir())
    assert env.run("--resume", env.run_dir(), "--force") == 0
    assert M.read(env.run_dir())["resumes"][-1]["changed"] == ["task files"]


def test_games_older_than_a_year_are_refused(env, capsys):
    save_tasks([make_task("700", event_date=OLD_DAY)], env.tasks_file)
    env.use(RoutedClaude())
    for mode in ("snapshot", "closed", "live"):
        assert "no tasks to run" in env.run(env.tasks_file, "--mode", mode)
    assert "GUARDRAIL" in capsys.readouterr().out
    assert "no tasks to run" in env.run(env.tasks_file, "--mode", "snapshot", "--allow-old-games")   # never in snapshot
    assert env.run(env.tasks_file, "--mode", "closed", "--allow-old-games") == 0
    import time; time.sleep(1.1)                       # run directories are named by the second
    assert env.run(env.tasks_file, "--mode", "dated") == 0                 # a publication date has no such window


def test_dated_mode_searches_by_publication_date_at_the_default_effort(env):
    env.use(RoutedClaude())
    assert env.run(env.tasks_file, "--mode", "dated", "--model", "m", "--limit", "1") == 0
    sent = env.pplx.search_calls[0]
    assert "search_before_date_filter" in sent and "snapshot_as_of" not in sent
    row = env.rows()[0]
    assert (row["mode"], row["effort"], row["searches"]) == ("dated", "xhigh", 1)
    assert M.read(env.run_dir())["config"]["effort"] == "xhigh"
    assert not (env.tmp / "data" / "quota.json").exists()                  # no Time Machine request was counted


def test_live_mode_is_denied_nothing_and_dated_mode_keeps_the_site_cut_out(env):
    env.use(RoutedClaude())
    denied = lambda mode: M.read(next((env.tmp / "runs").glob(f"*-{mode}")))["config"]["deny"]  # noqa: E731
    assert env.run(env.tasks_file, "--mode", "live", "--model", "m", "--limit", "1") == 0
    assert denied("live") == [] and "search_domain_filter" not in env.pplx.search_calls[0]
    assert env.run(env.tasks_file, "--mode", "dated", "--model", "m", "--limit", "1") == 0
    assert denied("dated") == ["runcity.org"]
    assert env.pplx.search_calls[-1]["search_domain_filter"] == ["-runcity.org"]


def test_the_leak_check_runs_in_api_mode_and_can_be_switched_off(env):
    claude = RoutedClaude()
    env.use(claude)
    assert env.run(env.tasks_file, "--model", "m", "--limit", "1") == 0
    manifest = M.read(env.run_dir())
    assert manifest["config"]["guard"] == "model" and manifest["config"]["guard_model"] == "claude-haiku-5-5"
    assert "Ты — фильтр" in manifest["prompts"]["guard"]["prompt"]
    step = env.rows()[0]["transcript"][0]
    assert claude.guard_calls == 1 and step["guard"]["checked"] == 2 and step["guard"]["withheld"] == []
    assert len(step["results"]) == 2                                       # what was shown after the date and deny checks

    import shutil, time
    shutil.rmtree(env.tmp / "data" / "cache"); time.sleep(1.1)
    claude = RoutedClaude()
    env.use(claude)
    assert env.run(env.tasks_file, "--model", "m", "--limit", "1", "--guard", "off") == 0
    assert claude.guard_calls == 0
    newest = sorted((env.tmp / "runs").iterdir())[-1]
    assert "guard" not in M.read(newest)["prompts"] and "guard" not in json.loads((newest / "results.jsonl").read_text())["transcript"][0]
    time.sleep(1.1)
    claude = RoutedClaude()
    env.use(claude)
    assert env.run(env.tasks_file, "--model", "m", "--limit", "1", "--mode", "closed") == 0 and claude.guard_calls == 0


def test_a_margin_below_one_day_is_refused_on_the_command_line(env, monkeypatch, capsys):
    env.use(RoutedClaude())
    for args in (["run", env.tasks_file, "--margin-days", "0"],
                 ["sub-start", env.tasks_file, "--model", "sonnet", "--margin-days", "0", "--home", env.tmp]):
        monkeypatch.setattr(sys, "argv", ["rcbench", *map(str, args)])
        with pytest.raises(SystemExit):
            cli.main()
        assert "must be at least 1" in capsys.readouterr().err
    assert not (env.tmp / "runs").exists()


def test_subscription_commands_name_their_run(env, monkeypatch, capsys):
    def sub(*args):
        monkeypatch.setattr(sys, "argv", ["rcbench", *map(str, args), "--home", str(env.tmp)])
        cli.main()
        return capsys.readouterr().out

    out = sub("sub-start", env.tasks_file, "--model", "sonnet", "--offline", "--model-cutoff", CUTOFF)
    run_dir = next((env.tmp / "runs").iterdir())
    manifest = M.read(run_dir)
    assert manifest["arms"] == ["closed"] and manifest["effort"] == "xhigh" and "no web access at all" in out
    assert "effort xhigh" in out and f"{run_dir.name}/closed/x2026/cp700  [riddle-solver-offline]" in out
    out = sub("sub-status", f"runs/{run_dir.name}", "--transcripts", env.tmp / "none")
    assert "to_solve: 2" in out and "[riddle-solver-offline]" in out
    out = sub("sub-finish", f"runs/{run_dir.name}", "--transcripts", env.tmp / "none")
    assert "NOT COMPLETE" in out and "not_started" in out and "subscription usage: no snapshots" in out

    # usage snapshots go to the run that is named, not to whichever run was opened last
    import time; time.sleep(1.1)
    sub("sub-start", env.tasks_file, "--model", "haiku", "--offline", "--model-cutoff", CUTOFF)
    windows = '{"five_hour": {"utilization": 0.10, "resetsAt": 2000000000}, "seven_day": {"utilization": 0.20, "resetsAt": 2000500000}}'
    sub("sub-usage", windows, "--run", f"runs/{run_dir.name}", "--label", "start")
    assert (run_dir / "usage.jsonl").exists()
    other = next(p for p in (env.tmp / "runs").iterdir() if p != run_dir)
    assert not (other / "usage.jsonl").exists()


def test_a_new_run_starts_from_nothing_but_the_search_cache(env):
    env.use(RoutedClaude())
    assert env.run(env.tasks_file, "--model", "m", "--limit", "1") == 0
    first = env.run_dir()
    claude = RoutedClaude(verdict="wrong")
    env.use(claude)
    import time; time.sleep(1.1)                       # run directories are named by the second
    assert env.run(env.tasks_file, "--model", "m", "--limit", "1") == 0
    second = next(p for p in (env.tmp / "runs").iterdir() if p != first)
    row = json.loads((second / "results.jsonl").read_text(encoding="utf-8"))
    assert claude.agent_calls == 2 and claude.judge_calls == 1     # the model and the judge were asked again
    assert row["verdict"]["place"] == "wrong" and row["cache_hits"] == 1 and row["transcript"][0]["cached"] is True
    assert len(env.pplx.search_calls) == 1                         # only the identical search was replayed


def test_only_games_after_the_model_cutoff_are_run(env, capsys):
    env.use(RoutedClaude())
    assert "knowledge cutoff is not given" in env.run(env.tasks_file, "--mode", "closed", cutoff=None)
    for cutoff in (EVENT_DAY, "2099-01-01"):                                  # the game day itself counts as known
        for mode in ("snapshot", "closed", "live"):
            assert "no tasks to run" in env.run(env.tasks_file, "--mode", mode, "--allow-old-games", cutoff=cutoff)
    assert "knowledge cutoff" in capsys.readouterr().out
