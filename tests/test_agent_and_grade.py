import json
from datetime import datetime
from types import SimpleNamespace as NS

import anthropic
import httpx2
import pytest

from datetime import date, timedelta

from fakes import EVENT_DAY, FakeClaude, FakeTM, make_task, submit, use
from rcbench.tasks import latest_cutoff
from rcbench import grade as G
from rcbench.agent import SEARCH_TOOL, SYSTEM, _client_tools_only, run_task
from rcbench.errors import InfraError, PauseRun
from rcbench.timemachine import TimeMachine

TASK = make_task()


def server_error():
    response = httpx2.Response(503, request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages"))
    return anthropic.InternalServerError("overloaded", response=response, body=None)


def test_search_then_submit():
    claude = FakeClaude([("tool_use", [use("web_search", queries=["q"])]),
                         ("tool_use", [use("read_pages", urls=["https://example.org"])]),
                         ("tool_use", [submit()])])
    r = run_task(TASK, "m", "snapshot", FakeTM(TASK.snapshot_as_of()), client=claude)
    assert r["status"] == "answered" and (r["searches"], r["reads"]) == (1, 1) and r["input_tokens"] == 30
    assert "fallbacks" not in claude.requests[0]
    r.update(G.grade(r, TASK))
    assert r["canary"] is None and r["seconds"] >= 0 and r["effort"] is None
    assert set(r["answer"]) == {"place", "clues", "onsite_answer"}      # nobody is asked for coordinates
    assert G.audit(r, TASK) == ["page mentions the game: https://example.org"]
    # the model is told how many web calls are left; the transcript keeps urls, not page bodies
    assert json.loads(claude.requests[1]["messages"][2]["content"][0]["content"])["web_calls_left"] == 99
    assert r["transcript"][1]["results"] == [{"url": "https://example.org", "title": "t", "status": "ok"}]


def test_the_agent_gets_only_tools_this_harness_executes():
    claude = FakeClaude([("tool_use", [submit()])])
    run_task(TASK, "m", "snapshot", FakeTM(TASK.snapshot_as_of()), client=claude)
    tools = claude.requests[0]["tools"]
    assert [t["name"] for t in tools] == ["web_search", "read_pages", "submit_answer"]
    assert all("type" not in t and "input_schema" in t for t in tools)   # a server tool has a type and no schema
    with pytest.raises(ValueError):
        _client_tools_only([SEARCH_TOOL, {"type": "web_search_20260209", "name": "web_search"}])


def test_closed_mode_offers_only_submit():
    claude = FakeClaude([("tool_use", [submit(place="p")])])
    r = run_task(TASK, "m", "closed", None, client=claude, effort="xhigh")
    assert [t["name"] for t in claude.requests[0]["tools"]] == ["submit_answer"]
    assert r["status"] == "answered" and r["effort"] == "xhigh"
    assert claude.requests[0]["output_config"] == {"effort": "xhigh"}
    schema = claude.requests[0]["tools"][0]["input_schema"]
    assert "lat" not in schema["properties"] and "lon" not in schema["properties"]


def test_nudge_once_then_no_answer():
    claude = FakeClaude([("end_turn", [NS(type="text", text="думаю")]), ("end_turn", [NS(type="text", text="не знаю")])])
    r = run_task(TASK, "m", "closed", None, client=claude)
    assert r["status"] == "no_answer" and len(claude.requests) == 2
    assert "submit_answer" in claude.requests[1]["messages"][-1]["content"]
    assert G.grade(r, TASK) == {"canary": None}


def test_refusal_is_recorded_not_retried():
    claude = FakeClaude([("refusal", [])])
    assert run_task(TASK, "m", "closed", None, client=claude)["status"] == "refusal"


def test_request_budget_covers_searches_and_reads_together():
    claude = FakeClaude([("tool_use", [use("web_search", queries=["a"])]),
                         ("tool_use", [use("read_pages", urls=["https://example.org"])]),
                         ("tool_use", [submit()])])
    tm = FakeTM(TASK.snapshot_as_of())
    r = run_task(TASK, "m", "snapshot", tm, client=claude, max_requests=1)
    assert (r["searches"], r["reads"], tm.calls) == (1, 0, 1) and r["transcript"][1]["error"] and r["status"] == "answered"


def test_turn_limit():
    claude = FakeClaude([("tool_use", [use("web_search", queries=["a"])])] * 3)
    r = run_task(TASK, "m", "snapshot", FakeTM(TASK.snapshot_as_of()), client=claude, max_turns=3)
    assert r["status"] == "max_turns" and r["turns"] == 3


def test_an_answer_without_a_place_is_sent_back():
    claude = FakeClaude([("tool_use", [submit(place=" ")]), ("tool_use", [submit()])])
    r = run_task(TASK, "m", "closed", None, client=claude)
    assert r["answer"]["place"] == "Выдуманный мост" and r["transcript"][0]["error"]


def test_the_dated_arm_reads_only_pages_its_own_searches_returned():
    claude = FakeClaude([("tool_use", [use("web_search", queries=["q"])]),
                         ("tool_use", [use("read_pages", urls=["https://example.org", "https://elsewhere.example"])]),
                         ("tool_use", [submit()])])
    day = TASK.snapshot_as_of().date()
    tm = FakeTM(published_before=day)
    r = run_task(TASK, "m", "dated", tm, client=claude)
    assert tm.read_only == {"https://example.org"} and r["snapshot"] == day.isoformat()
    first = claude.requests[0]["messages"][0]["content"][0]["text"]
    assert f"опубликованные раньше {day.isoformat()}" in first and "Город: Икс." in first


def test_conversation_file_holds_every_prompt(tmp_path):
    path = tmp_path / "conv.json"
    claude = FakeClaude([("tool_use", [use("web_search", queries=["q"])]), ("tool_use", [submit()])])
    run_task(TASK, "m", "snapshot", FakeTM(TASK.snapshot_as_of()), client=claude, state_path=path)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["done"] and saved["request"]["system"] == SYSTEM and len(saved["request"]["tools"]) == 3
    assert [m["role"] for m in saved["messages"]] == ["user", "assistant", "user", "assistant"]
    assert "загадка номер 700" in saved["messages"][0]["content"][0]["text"]
    assert saved["messages"][3]["content"][0]["input"]["place"] == "Выдуманный мост"


def test_model_outage_is_not_a_wrong_answer_and_the_task_continues_from_its_last_turn(tmp_path):
    path = tmp_path / "conv.json"
    tm = FakeTM(TASK.snapshot_as_of())
    first = FakeClaude([("tool_use", [use("web_search", queries=["q"])]), server_error()])
    r = run_task(TASK, "m", "snapshot", tm, client=first, state_path=path)
    assert r["status"] == "infra_error" and "503" in r["error"] and r["answer"] is None
    assert not json.loads(path.read_text(encoding="utf-8"))["done"]

    second = FakeClaude([("tool_use", [submit()])])
    r = run_task(TASK, "m", "snapshot", tm, client=second, state_path=path)
    assert r["status"] == "answered" and r["searches"] == 1 and tm.calls == 1   # the search was not repeated
    assert [m["role"] for m in second.requests[0]["messages"]] == ["user", "assistant", "user"]

    third = FakeClaude([])   # finished: a further call returns the stored result without asking the model
    assert run_task(TASK, "m", "snapshot", tm, client=third, state_path=path)["status"] == "answered"


def test_web_outage_interrupts_the_task_instead_of_degrading_it(tmp_path):
    path = tmp_path / "conv.json"
    claude = FakeClaude([("tool_use", [use("web_search", queries=["q"])])])
    r = run_task(TASK, "m", "snapshot", FakeTM(TASK.snapshot_as_of(), fail=InfraError("Perplexity search: timeout")),
                 client=claude, state_path=path)
    assert r["status"] == "infra_error" and len(claude.requests) == 1
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert len(saved["messages"]) == 1 and saved["result"]["searches"] == 0   # as before the failed turn


def test_spent_budget_pauses_the_run():
    claude = FakeClaude([("tool_use", [use("web_search", queries=["q"])])])
    with pytest.raises(PauseRun):
        run_task(TASK, "m", "snapshot", FakeTM(TASK.snapshot_as_of(), fail=PauseRun("no credit")), client=claude)


def test_canary_fires_only_on_the_on_site_answer():
    assert G.canary({"onsite_answer": "яма"}, TASK) == "strong"
    assert G.canary({"onsite_answer": "Слово: «Яма»"}, TASK) == "strong"
    assert G.canary({"onsite_answer": ""}, TASK) is None
    assert G.canary({"onsite_answer": "не знаю"}, TASK) is None
    assert G.canary({"onsite_answer": "8"}, make_task(answers=["8"])) == "weak"        # a small count can be guessed
    assert G.canary({"onsite_answer": "13:30"}, make_task(answers=["13.30", "13:30"])) == "strong"
    assert G.canary({"onsite_answer": "фото"}, make_task(answers=["Фото"])) is None    # a photo task has no secret
    r = {"answer": {"onsite_answer": "Яма"}, "verdict": {"place": "correct"}}
    r.update(G.grade(r, TASK))
    assert G.audit(r, TASK) == ["canary: the solver stated the on-site answer (strong)"]


def test_canary_also_reads_the_solvers_own_account():
    """Nobody asked for the on-site answer; a solver that volunteers it in its clues is flagged all the same."""
    million = make_task(answers=["Million"], question="Слово на букву M")
    assert G.canary({"place": "Wallstraße 16", "clues": "about a million stars were printed there"}, million) == "strong"
    assert G.canary({"place": "Wallstraße 16", "clues": "the plaque is on the house"}, million) is None
    # a short number in running text is a house number, not an answer
    assert G.canary({"place": "дом 16", "clues": "между домами 8 и 16"}, make_task(answers=["16"])) is None
    # an answer printed in the checkpoint text itself is no secret
    printed = make_task(answers=["Spittelmarkt"], description="Табличка со словом Spittelmarkt на углу")
    assert G.canary({"place": "Spittelmarkt", "clues": "x"}, printed) is None
    # an answer that follows from the organisers' own explanation is a weak sign only
    derived = make_task(answers=["Anhalter"], explanation="Загадан Anhalter Bahnhof, от которого остался портик.")
    assert G.canary({"place": "Anhalter Bahnhof", "clues": "x"}, derived) == "weak"


def test_distance_is_not_measured_and_its_old_flags_no_longer_count():
    far = {"verdict": {"place": "correct"}, "distance_m": 2400.0}       # a row from when distance was measured
    assert G.audit(far, TASK) == []
    old = row("a", flags=["judge and distance disagree: correct, but 2332 m from the checkpoint"])
    assert G.flags_of(old) == [] and G.flags_of(row("b", flags=["canary: ..."])) == ["canary: ..."]
    s = G.summarize([old])[0]
    assert (s["flagged"], s["score_clean"]) == (0, 1.0) and "median_m" not in s


def row(task_id, status="answered", place="correct", reasoning="matches", **kw):
    verdict = {"place": place, "reasoning": reasoning, "knows_answer": False} if place else None
    return {"run_id": "r", "model": "m", "effort": "xhigh", "mode": "snapshot", "task_id": task_id, "status": status,
            "verdict": verdict, "answer": {"place": "p"}, "flags": [], "human_rate": 0.5, "seconds": 60.0,
            "output_tokens": 1000, **kw}


def test_summary_scores_by_verdict_and_leaves_infrastructure_failures_out():
    rows = [row("a"), row("b", place="partial", reasoning="partial"), row("c", place="wrong", reasoning="different", seconds=200.0),
            row("d", status="no_answer", place=None, answer=None, output_tokens=3000),  # gave up: a failure
            row("e", status="infra_error", place=None, answer=None, seconds=None),      # cut short: not counted
            row("h", status="not_started", place=None, answer=None, seconds=None),      # never ran: not counted
            row("f", place=None),                                                       # answered, no verdict yet
            row("g", flags=["canary: ..."], canary="strong")]
    s = G.summarize(rows)[0]
    assert (s["tasks"], s["infra"], s["ungraded"], s["graded"]) == (8, 2, 1, 5)
    assert (s["place_correct"], s["place_partial"], s["reasoning_matches"]) == (2 / 5, 1 / 5, 2 / 5)
    assert s["score_clean"] == 1 / 4 and (s["canary"], s["flagged"], s["knows_answer"]) == (1, 1, 0)
    assert s["human"] == 0.5 and (s["effort"], s["median_seconds"], s["mean_output_tokens"]) == ("xhigh", 60, 1333)


def test_summary_without_any_verdict_has_no_score():
    rows = [row("a", place=None), row("b", place=None)]
    s = G.summarize(rows)[0]
    assert (s["ungraded"], s["graded"], s["place_correct"]) == (2, 0, None)


def test_runs_at_different_effort_are_reported_apart():
    lines = G.summarize([row("a"), row("a", run_id="r2", effort="medium", place="wrong")])
    assert [(x["effort"], x["place_correct"]) for x in lines] == [("medium", 0.0), ("xhigh", 1.0)]


def test_a_rerun_task_replaces_its_earlier_row():
    rows = [row("a", status="infra_error", place=None, answer=None), row("a"), row("b")]
    assert [r["status"] for r in G.latest(rows)] == ["answered", "answered"]
    assert G.summarize(rows)[0]["infra"] == 0


def test_the_pilot_run_from_before_these_changes_still_reports():
    from pathlib import Path
    path = Path(__file__).parents[1] / "runs" / "20261128-163131-sub-sonnet" / "results.jsonl"
    closed, snapshot = G.summarize([json.loads(line) for line in path.open(encoding="utf-8")])
    assert (closed["tasks"], closed["graded"], closed["place_correct"]) == (5, 5, 3 / 5)
    assert (snapshot["tasks"], snapshot["place_correct"], snapshot["reasoning_matches"]) == (5, 4 / 5, 3 / 5)


def test_snapshot_is_the_day_before_the_game():
    snap = TASK.snapshot_as_of()
    assert snap.tzinfo and (datetime.fromisoformat(EVENT_DAY).date() - snap.date()).days == 1
    assert isinstance(TimeMachine(snap, None), TimeMachine)


GAME = date.fromisoformat(EVENT_DAY)


def test_the_web_cutoff_is_never_the_day_of_the_game_or_later():
    """Three places refuse it: the task's own cutoff, the request layer, and the audit of what was recorded."""
    assert latest_cutoff(EVENT_DAY) == GAME - timedelta(days=1)
    assert TASK.snapshot_as_of(3).date() == GAME - timedelta(days=3)
    for margin in (0, -1):
        with pytest.raises(ValueError, match="at least 1 day before the game"):
            TASK.snapshot_as_of(margin)

    at = lambda day: datetime(day.year, day.month, day.day, tzinfo=TASK.snapshot_as_of().tzinfo)  # noqa: E731
    for day in (GAME, GAME + timedelta(days=1)):          # the request layer, whatever the caller computed
        with pytest.raises(ValueError, match="not at least one day before the game"):
            TimeMachine(at(day), None, game_date=GAME)
        with pytest.raises(ValueError, match="not at least one day before the game"):
            TimeMachine(None, None, published_before=day, game_date=GAME)
    assert TimeMachine(at(GAME - timedelta(days=1)), None, game_date=GAME).cutoff == GAME - timedelta(days=1)
    assert TimeMachine(None, None, published_before=GAME - timedelta(days=1), game_date=GAME).cutoff == GAME - timedelta(days=1)
    assert TimeMachine(None, None, game_date=GAME).cutoff is None            # the live arm has no cutoff, by design


def test_audit_checks_the_recorded_cutoff_and_the_dates_of_what_was_shown():
    day_before, two_before = (GAME - timedelta(days=1)).isoformat(), (GAME - timedelta(days=2)).isoformat()
    ok = {"mode": "snapshot", "snapshot": day_before, "transcript": [{"tool": "web_search", "cutoff": day_before, "signs": []}]}
    assert G.audit(ok, TASK) == []
    late = {"mode": "dated", "snapshot": EVENT_DAY, "transcript": []}
    assert G.audit(late, TASK) == [f"the web cutoff {EVENT_DAY} is not at least one day before the game ({EVENT_DAY})"]
    one_call = {"mode": "snapshot", "snapshot": day_before, "transcript": [{"tool": "web_search", "cutoff": EVENT_DAY, "signs": []}]}
    assert G.audit(one_call, TASK) == [f"the web cutoff {EVENT_DAY} is not at least one day before the game ({EVENT_DAY})"]
    assert "is not recorded" in G.audit({"mode": "dated", "snapshot": None, "transcript": []}, TASK)[0]
    assert G.audit({"mode": "live", "snapshot": None, "transcript": []}, TASK) == []
    assert G.audit({"mode": "closed", "snapshot": None, "transcript": []}, TASK) == []

    page = lambda d: [{"url": "https://example.org/p", "title": "t", "date": d}]  # noqa: E731
    sign = f"page dated after the web cutoff {day_before}: https://example.org/p"
    # a snapshot may hold a page dated on its own day (a date has no time zone); a dated search may not
    assert G.leak_signs(page(day_before), TASK, "snapshot", cutoff=day_before) == []
    assert G.leak_signs(page(EVENT_DAY), TASK, "snapshot", cutoff=day_before) == [f"{sign} ({EVENT_DAY})"]
    assert G.leak_signs(page(day_before), TASK, "dated", cutoff=day_before) == [f"{sign} ({day_before})"]
    assert G.leak_signs(page(two_before), TASK, "dated", cutoff=day_before) == []
    assert G.leak_signs(page(EVENT_DAY), TASK, "live") == [] and G.leak_signs(page(None), TASK, "dated") == []

    # the organisers' site: a breach where it is denied, a recorded look-up where it is open (the live arm)
    key = [{"url": "https://www.runcity.org/ru/events/x/routes/all/", "title": "t", "status": "ok"},
           {"url": "https://www.runcity.org/y", "status": "blocked"}, {"url": "https://www.runcity.org/z", "status": "crawl_failed"}]
    assert G.leak_signs(key, TASK, "dated", cutoff=day_before) == [f"denied domain reached the agent: {u}" for u in
                                                                    (key[0]["url"], key[2]["url"])]
    assert G.leak_signs(key, TASK, "live", deny=()) == [f"the organisers' page was shown: {key[0]['url']}"]


def test_a_page_dated_on_the_day_of_the_game_is_flagged():
    tm = FakeTM(TASK.snapshot_as_of())
    tm.page_date = EVENT_DAY
    claude = FakeClaude([("tool_use", [use("web_search", queries=["q"])]), ("tool_use", [submit()])])
    r = run_task(TASK, "m", "snapshot", tm, client=claude)
    assert G.audit(r, TASK)[0].startswith("page dated after the web cutoff")


def test_a_classifier_refusal_is_declined_and_a_plain_refusal_stays_a_refusal():
    """A refusal that names a category is a safety classifier stopping the request: the request was at fault."""
    from types import SimpleNamespace as NS

    def client(details):
        turn = NS(stop_reason="refusal", stop_details=details, content=[], usage=NS(input_tokens=10, output_tokens=0))
        return NS(messages=NS(create=lambda **kw: turn))

    stopped = run_task(TASK, "m", "closed", None, client=client(NS(category="reasoning_extraction", explanation=None)))
    assert stopped["status"] == "declined" and stopped["declined"] == {"category": "reasoning_extraction"}
    assert "reasoning_extraction" in stopped["error"] and stopped["answer"] is None
    for details in (None, NS(category=None, explanation=None)):
        assert run_task(TASK, "m", "closed", None, client=client(details))["status"] == "refusal"
    rows = [row("a"), row("b", status="declined", place=None, answer=None), row("c", status="refusal", place=None, answer=None)]
    s = G.summarize(rows)[0]
    # the declined task is counted apart and not scored; the model's own refusal is a failure
    assert (s["tasks"], s["infra"], s["declined"], s["graded"], s["place_correct"]) == (3, 0, 1, 2, 1 / 2)
