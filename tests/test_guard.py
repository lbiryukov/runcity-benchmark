"""The leak check: pages that give the game away do not reach a solver. No real model is called here."""
import json
from types import SimpleNamespace as NS

import pytest

from fakes import CUTOFF, make_task
from rcbench import guard
from rcbench import grade as G
from rcbench.errors import InfraError, PauseRun
from rcbench.subscription import Session, finish_run, start_run
from rcbench.tasks import save_tasks

TASK = make_task(description="Найдите сквер такого рода, а в нём лавку с изображением знаков для записи таких текстов",
                 question="сколько знаков на лавке")


class FakeChecker:
    """Calls a page a leak when its text says «отчёт участника»; remembers what it was asked."""
    model = "haiku"

    def __init__(self, fail=None, forget=False):
        self.asked, self.fail, self.forget = [], fail, forget

    def ask(self, system, user, schema):
        if self.fail:
            raise self.fail
        case = json.loads(user)
        self.asked.append((system, case))
        pages = [{"n": p["n"], "leak": "отчёт участника" in p["text"], "reason": "участник описывает КП"
                  if "отчёт участника" in p["text"] else "независимый источник"} for p in case["pages"]]
        return {"pages": pages[:-1] if self.forget else pages}, {"seconds": 2.0, "input_tokens": 900, "output_tokens": 40,
                                                                 "models": ["claude-haiku-5-5"]}


def results():
    return [{"title": "Сквер в Казани", "url": "https://example.org/skver", "snippet": "лавки в виде нот", "date": "2025-01-01"},
            {"title": "Анонс: Бегущий город в Казани", "url": "https://example.org/anons", "snippet": "скоро игра"},
            {"title": "Как мы бегали", "url": "https://blog.example/kp", "snippet": "отчёт участника: лавка с нотами"},
            {"title": "Бегущий город — Википедия", "url": "https://ru.wikipedia.org/wiki/Бегущий_город", "snippet": "игра"}]


def test_the_game_is_recognised_in_any_case_and_by_its_site():
    for text in ("Отчёт о Бегущем городе", "маршруты бегущего города", "БЕГУЩИЙ  ГОРОД", "runcity.org", "RunCity", "Running City"):
        assert guard.mentions_game(text)
    for text in ("бегущий по лезвию город", "город бегущий", "running in the city", ""):
        assert not guard.mentions_game(text)


def test_a_run_of_words_from_the_task_is_found_as_a_quotation():
    task = f"{TASK.description} {TASK.question}"
    assert guard.quoted(task, "Задание КП: «лавку с изображением знаков для записи ТАКИХ текстов» — что это?") \
        == "лавку с изображением знаков для записи таких текстов"
    assert guard.quoted(task, "В сквере стоит лавка с изображением нот") is None
    assert guard.quoted("коротко", "коротко") is None


def test_rules_withhold_pages_that_name_the_game_and_the_model_judges_the_rest(tmp_path):
    checker = FakeChecker()
    shown, report = guard.screen(TASK, "web_search", results(), "model", tmp_path, checker)
    # the announcement names the game (rule), the blog is a participant's report (model); Wikipedia is not checked
    assert [r["url"] for r in shown] == ["https://example.org/skver", "https://ru.wikipedia.org/wiki/Бегущий_город"]
    assert [(w["url"], w["by"]) for w in report["withheld"]] == [("https://example.org/anons", "rule: names the game"),
                                                               ("https://blog.example/kp", "model")]
    assert report["withheld"][1]["reason"] == "участник описывает КП"
    assert (report["checked"], report["calls"], report["cached"], report["output_tokens"]) == (2, 1, 0, 40)
    # the checker is told the game, the city and the task, never the key
    system, case = checker.asked[0]
    assert system == guard.PROMPT and (case["city"], case["game_date"], case["checkpoint"]) == ("Икс", TASK.event_date, "700")
    assert case["checkpoint_text"] == TASK.description and [p["url"] for p in case["pages"]] == \
        ["https://example.org/skver", "https://blog.example/kp"]
    text = json.dumps(case, ensure_ascii=False)
    assert TASK.explanation not in text and "Яма" not in text and "52.5" not in text


def test_a_verdict_is_given_once_per_page_and_task(tmp_path):
    first, second = FakeChecker(), FakeChecker()
    guard.screen(TASK, "web_search", results(), "model", tmp_path, first)
    shown, report = guard.screen(TASK, "web_search", results(), "model", tmp_path, second)
    assert not second.asked and (report["cached"], report["calls"], report["checked"]) == (2, 0, 0)
    assert [w["by"] for w in report["withheld"]] == ["rule: names the game", "model"] and len(shown) == 2
    other = make_task(cp="701")                                         # another riddle asks again: its text differs
    guard.screen(other, "web_search", results(), "model", tmp_path, second)
    assert len(second.asked) == 1
    stored = [json.loads(p.read_text(encoding="utf-8")) for p in (tmp_path / "guard").glob("*.json")]
    assert len(stored) == 4 and {s["model"] for s in stored} == {"haiku"} and all(s["version"] == guard.VERSION for s in stored)


def test_a_withheld_page_reads_as_a_page_with_no_copy_and_a_quotation_is_passed_as_a_hint(tmp_path):
    pages = [{"url": "https://blog.example/kp", "status": "ok", "title": "Блог", "markdown": "отчёт участника: нашли лавку"},
             {"url": "https://lib.example/poem", "status": "ok", "title": "Стихи",
              "markdown": "…лавку с изображением знаков для записи таких текстов…"},
             {"url": "https://www.runcity.org/x", "status": "blocked", "title": None, "markdown": ""}]
    checker = FakeChecker()
    shown, report = guard.screen(TASK, "read_pages", pages, "model", tmp_path, checker)
    assert shown[0] == {"url": "https://blog.example/kp", "status": "no_content", "title": None, "markdown": ""}
    assert shown[1]["markdown"] and shown[2]["status"] == "blocked"      # nothing tells the solver why a page is empty
    hints = {p["url"]: p["quotes_task"] for p in checker.asked[0][1]["pages"]}
    assert hints == {"https://blog.example/kp": None,                      # the overlap is a hint for the model, not a verdict:
                     "https://lib.example/poem": "лавку с изображением знаков для записи таких текстов"}   # this page was let through
    assert "quotes_task" in guard.PROMPT


def test_rules_alone_ask_no_model_and_off_does_nothing(tmp_path):
    shown, report = guard.screen(TASK, "web_search", results(), "rules", tmp_path, None)
    assert [r["url"] for r in shown] == ["https://example.org/skver", "https://blog.example/kp",
                                         "https://ru.wikipedia.org/wiki/Бегущий_город"]
    assert report["calls"] == 0 and [w["by"] for w in report["withheld"]] == ["rule: names the game"]
    shown, report = guard.screen(TASK, "web_search", results(), "off")
    assert shown == results() and report == {"mode": "off", "withheld": []}


def test_an_unchecked_page_is_never_shown(tmp_path):
    for failure in (InfraError("the leak check failed"), PauseRun("limit reached")):
        with pytest.raises(type(failure)):
            guard.screen(TASK, "web_search", results(), "model", tmp_path, FakeChecker(fail=failure))
    with pytest.raises(InfraError, match="no verdict for 1 of 2"):
        guard.screen(TASK, "web_search", results(), "model", tmp_path, FakeChecker(forget=True))
    assert not list((tmp_path / "guard").glob("*.json")) if (tmp_path / "guard").exists() else True


def test_long_output_is_checked_in_several_requests(tmp_path, monkeypatch):
    monkeypatch.setattr(guard, "BATCH_CHARS", 50)
    checker = FakeChecker()
    pages = [{"url": f"https://example.org/{n}", "status": "ok", "title": "t", "markdown": "о" * 40} for n in range(3)]
    shown, report = guard.screen(TASK, "read_pages", pages, "model", tmp_path, checker)
    assert (report["calls"], report["checked"], len(shown)) == (3, 3, 3) and report["seconds"] == 6.0


def test_the_headless_checker_runs_claude_without_tools_on_the_installations_login(monkeypatch):
    seen = {}

    def run(command, input, cwd, capture_output, text, timeout):
        seen.update(command=command, input=input, system=open(f"{cwd}/system.txt", encoding="utf-8").read())
        return NS(returncode=0, stderr="", stdout=json.dumps({
            "is_error": False, "structured_output": {"pages": [{"n": 1, "leak": False, "reason": "ок"}]},
            "usage": {"input_tokens": 2, "cache_creation_input_tokens": 2000, "output_tokens": 50},
            "modelUsage": {"claude-haiku-5-5": {}}}))

    monkeypatch.setattr(guard.subprocess, "run", run)
    checker = guard.HeadlessClaude(binary="/usr/bin/claude")
    answer, cost = checker.ask("система", "страницы", guard.SCHEMA)
    command = seen["command"]
    assert command[:2] == ["/usr/bin/claude", "-p"] and command[command.index("--model") + 1] == "haiku"
    assert command[command.index("--tools") + 1] == "" and command[command.index("--disallowedTools") + 1] == "mcp__*"
    for flag in ("--safe-mode", "--strict-mcp-config", "--no-session-persistence"):
        assert flag in command
    assert "--bare" not in command                      # bare mode would not use the subscription login
    assert command[command.index("--effort") + 1] == guard.EFFORT and json.loads(command[-1]) == guard.SCHEMA
    assert seen["system"] == "система" and seen["input"] == "страницы"
    assert answer["pages"][0]["leak"] is False
    assert cost["models"] == ["claude-haiku-5-5"] and (cost["input_tokens"], cost["output_tokens"]) == (2002, 50)

    def refused(*a, **kw):
        return NS(returncode=1, stderr="", stdout=json.dumps({"is_error": True, "api_error_status": 429, "result": "limit"}))
    monkeypatch.setattr(guard.subprocess, "run", refused)
    with pytest.raises(PauseRun, match="limit"):
        checker.ask("s", "u", guard.SCHEMA)
    monkeypatch.setattr(guard.subprocess, "run", lambda *a, **kw: NS(returncode=1, stderr="boom", stdout="not json"))
    with pytest.raises(InfraError, match="leak check failed"):
        checker.ask("s", "u", guard.SCHEMA)
    monkeypatch.setattr(guard.shutil, "which", lambda name: None)
    with pytest.raises(PauseRun, match="not installed"):                # no Claude Code here: say so, do not skip the check
        guard.HeadlessClaude().ask("s", "u", guard.SCHEMA)


class Pages:
    """Perplexity for a run: every search returns a clean page, the game's announcement and a participant's blog."""

    def __init__(self, day):
        self.day, self.calls = day, []
        self.search = NS(create=self._search)
        self.context = NS(create=self._context)

    def _search(self, **kw):
        self.calls.append(kw)
        return NS(results=[NS(title="Сквер", url="https://example.org/skver", snippet="лавки в виде нот", date=self.day),
                           NS(title="Анонс: Бегущий город", url="https://example.org/anons", snippet="скоро", date=self.day),
                           NS(title="Блог", url="https://blog.example/kp", snippet="отчёт участника", date=self.day)])

    def _context(self, **kw):
        self.calls.append(kw)
        return NS(results=[NS(url=u, status=NS(type="ok"), metadata=NS(title="t"),
                              markdown="отчёт участника" if "tail" in u else "о сквере") for u in kw["urls"]])


@pytest.fixture
def home(tmp_path):
    save_tasks([make_task("700"), make_task("701", description="совсем другая загадка про башню и часы на площади",
                                             explanation="Загадана Часовая башня на Ратушной площади, построенная в 1900 году.")],
               tmp_path / "data" / "tasks" / "x2026.jsonl")
    return tmp_path


def test_a_run_withholds_leaks_before_the_solver_sees_them(home, monkeypatch):
    monkeypatch.setattr("rcbench.manifest.notify", lambda url, text: None)
    run = start_run(home, [home / "data" / "tasks" / "x2026.jsonl"], "sonnet", arms=("closed", "dated", "live"),
                    model_cutoff=CUTOFF)
    assert (run["guard"], run["guard_model"], run["config"]["guard"]) == ("model", "haiku", "model")
    assert "Ты — фильтр" in run["prompts"]["guard"]["prompt"]
    rid = run["run_id"]
    D, L = f"{rid}/dated/x2026/cp700", f"{rid}/live/x2026/cp700"
    from datetime import date, timedelta
    early = (date.fromisoformat(make_task().event_date) - timedelta(days=30)).isoformat()
    checker = FakeChecker()
    s = Session(home, client=Pages(early), checker=checker)

    found = s.call("web_search", D, queries=["сквер"])
    assert [r["url"] for r in found] == ["https://example.org/skver"]      # two of three never reached the solver
    # a withheld page was not "returned by the solver's search", so it cannot be opened either
    out = s.call("read_pages", D, urls=["https://example.org/skver", "https://blog.example/kp"])
    assert {p["url"]: p["status"] for p in out} == {"https://example.org/skver": "ok",
                                                   "https://blog.example/kp": "not_in_your_search_results"}
    s.call("submit_answer", D, place="сквер у дома 5", reasoning="ноты")
    assert len(s.call("web_search", L, queries=["сквер"])) == 3            # the live arm is the leak baseline: untouched

    _, rows = finish_run(home, home / "none")
    by_id = {r["solver_id"]: r for r in rows}
    row = by_id[D]
    assert row["flags"] == []                                              # nothing left for the audit to flag
    assert row["guard"]["withheld"] == 2 and row["guard"]["calls"] == 2 and row["guard"]["model"] == "haiku"
    assert row["guard"]["models"] == ["claude-haiku-5-5"] and row["guard"]["output_tokens"] == 80
    step = row["transcript"][0]["guard"]
    assert step["withheld"] == [{"url": "https://example.org/anons", "by": "rule: names the game"},
                                {"url": "https://blog.example/kp", "by": "model"}]
    log = [json.loads(x) for x in (home / run["run_dir"] / row["calls"]).read_text(encoding="utf-8").splitlines()]
    assert log[0]["guard"]["withheld"][1]["reason"] == "участник описывает КП"   # the reason stays in the call log
    assert "отчёт участника" not in json.dumps(log[0]["output"], ensure_ascii=False)
    assert by_id[L]["guard"] is None and by_id[f"{rid}/closed/x2026/cp700"]["guard"] is None
    assert any("page mentions the game" in f for f in by_id[L]["flags"])   # there the audit still speaks
    assert {x["mode"]: x["withheld"] for x in G.summarize(rows)} == {"closed": None, "dated": 2, "live": None}


def test_a_failed_check_interrupts_the_task_instead_of_showing_the_page(home, monkeypatch):
    monkeypatch.setattr("rcbench.manifest.notify", lambda url, text: None)
    run = start_run(home, [home / "data" / "tasks" / "x2026.jsonl"], "sonnet", arms=("dated",), model_cutoff=CUTOFF)
    D = f"{run['run_id']}/dated/x2026/cp700"
    s = Session(home, client=Pages("2020-01-01"), checker=FakeChecker(fail=InfraError("the leak check failed: timeout")))
    from rcbench.subscription import ToolError, status
    with pytest.raises(ToolError, match="не сдавай ответ"):
        s.call("web_search", D, queries=["сквер"])
    assert status(home)["to_retry"] == [D] and status(home)["paused"] is None
    assert not (home / "data" / "cache" / "guard").exists()


def test_a_run_from_before_the_check_goes_on_without_it(home):
    run = start_run(home, [home / "data" / "tasks" / "x2026.jsonl"], "sonnet", arms=("dated",), guard_mode="off",
                    model_cutoff=CUTOFF)
    path = home / run["run_dir"] / "run.json"
    old = {k: v for k, v in json.loads(path.read_text(encoding="utf-8")).items() if k not in ("guard", "guard_model")}
    path.write_text(json.dumps(old), encoding="utf-8")
    s = Session(home, client=Pages("2020-01-01"), checker=FakeChecker(fail=AssertionError("must not be asked")))
    assert len(s.call("web_search", f"{run['run_id']}/dated/x2026/cp700", queries=["q"])) == 3
