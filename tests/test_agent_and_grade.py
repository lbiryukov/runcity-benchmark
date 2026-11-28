import json
from datetime import datetime
from types import SimpleNamespace as NS

import anthropic
import httpx2
import pytest

from fakes import EVENT_DAY, FakeClaude, FakeTM, make_task, submit, use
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
    assert r["hit_100"] and r["distance_m"] < 20 and r["canary"] is None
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
    claude = FakeClaude([("tool_use", [submit(place="p", lat=0.0, lon=0.0)])])
    r = run_task(TASK, "m", "closed", None, client=claude)
    assert [t["name"] for t in claude.requests[0]["tools"]] == ["submit_answer"]
    assert r["status"] == "answered" and not G.grade(r, TASK)["hit_300"]


def test_nudge_once_then_no_answer():
    claude = FakeClaude([("end_turn", [NS(type="text", text="думаю")]), ("end_turn", [NS(type="text", text="не знаю")])])
    r = run_task(TASK, "m", "closed", None, client=claude)
    assert r["status"] == "no_answer" and len(claude.requests) == 2
    assert claude.requests[1]["messages"][-1]["content"] == "Call submit_answer with your best guess."
    assert G.grade(r, TASK) == {"distance_m": None, "hit_100": False, "hit_300": False, "canary": None}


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


def test_out_of_range_coordinates_are_sent_back():
    claude = FakeClaude([("tool_use", [submit(lat=952.0, lon=13.0)]), ("tool_use", [submit(lat=52.0, lon=13.0)])])
    r = run_task(TASK, "m", "closed", None, client=claude)
    assert r["answer"]["lat"] == 52.0 and r["transcript"][0]["error"]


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
    r = {"answer": {"lat": 52.5171, "lon": 13.4101, "onsite_answer": "Яма"}, "verdict": {"place": "correct"}}
    r.update(G.grade(r, TASK))
    assert G.audit(r, TASK) == ["canary: the solver stated the on-site answer (strong)"]


def test_canary_also_reads_the_solvers_own_account():
    """Nobody asked for the on-site answer; a solver that volunteers it in its reasoning is flagged all the same."""
    million = make_task(answers=["Million"], question="Слово на букву M")
    assert G.canary({"place": "Wallstraße 16", "reasoning": "about a million stars were printed there"}, million) == "strong"
    assert G.canary({"place": "Wallstraße 16", "reasoning": "the plaque is on the house"}, million) is None
    # a short number in running text is a house number, not an answer
    assert G.canary({"place": "дом 16", "reasoning": "между домами 8 и 16"}, make_task(answers=["16"])) is None
    # an answer printed in the checkpoint text itself is no secret
    printed = make_task(answers=["Spittelmarkt"], description="Табличка со словом Spittelmarkt на углу")
    assert G.canary({"place": "Spittelmarkt", "reasoning": "x"}, printed) is None
    # an answer that follows from the organisers' own explanation is a weak sign only
    derived = make_task(answers=["Anhalter"], explanation="Загадан Anhalter Bahnhof, от которого остался портик.")
    assert G.canary({"place": "Anhalter Bahnhof", "reasoning": "x"}, derived) == "weak"


def test_audit_flags_judge_and_distance_disagreeing():
    far = {"verdict": {"place": "correct"}, "distance_m": 2400.0}
    near = {"verdict": {"place": "wrong"}, "distance_m": 30.0}
    assert "correct, but 2400 m" in G.audit(far, TASK)[0] and "wrong, but 30 m" in G.audit(near, TASK)[0]
    assert G.audit({"verdict": {"place": "correct"}, "distance_m": 400.0}, TASK) == []


def row(task_id, status="answered", place="correct", reasoning="matches", **kw):
    verdict = {"place": place, "reasoning": reasoning, "knows_answer": False} if place else None
    return {"run_id": "r", "model": "m", "mode": "snapshot", "task_id": task_id, "status": status, "verdict": verdict,
            "answer": {"place": "p"}, "distance_m": 50.0, "hit_100": True, "hit_300": True, "flags": [],
            "human_rate": 0.5, **kw}


def test_summary_scores_by_verdict_and_leaves_infrastructure_failures_out():
    rows = [row("a"), row("b", place="partial", reasoning="partial"), row("c", place="wrong", reasoning="different", distance_m=900.0),
            row("d", status="no_answer", place=None, answer=None, distance_m=None),     # gave up: a failure
            row("e", status="infra_error", place=None, answer=None, distance_m=None),   # cut short: not counted
            row("h", status="not_started", place=None, answer=None, distance_m=None),   # never ran: not counted
            row("f", place=None),                                                       # answered, no verdict yet
            row("g", flags=["canary: ..."], canary="strong")]
    s = G.summarize(rows)[0]
    assert (s["tasks"], s["infra"], s["ungraded"], s["graded"]) == (8, 2, 1, 5)
    assert (s["place_correct"], s["place_partial"], s["reasoning_matches"]) == (2 / 5, 1 / 5, 2 / 5)
    assert s["score_clean"] == 1 / 4 and (s["canary"], s["flagged"], s["knows_answer"]) == (1, 1, 0)
    assert s["median_m"] == 50 and s["human"] == 0.5 and "hit_100" not in s


def test_summary_without_any_verdict_falls_back_to_distance():
    rows = [row("a", place=None), row("b", place=None, hit_100=False, distance_m=250.0)]
    s = G.summarize(rows)[0]
    assert (s["ungraded"], s["graded"], s["hit_100"], s["hit_300"]) == (2, 0, 0.5, 1.0) and "place_correct" not in s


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


def test_haversine():
    assert abs(G.haversine_m(52.0, 13.0, 52.0, 13.001) - 68.5) < 1


def test_snapshot_is_the_day_before_the_game():
    snap = TASK.snapshot_as_of()
    assert snap.tzinfo and (datetime.fromisoformat(EVENT_DAY).date() - snap.date()).days == 1
    assert isinstance(TimeMachine(snap, None), TimeMachine)
