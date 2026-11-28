import json
from pathlib import Path
from types import SimpleNamespace as NS

import anthropic
import httpx2

from fakes import FakeClaude, make_task
from rcbench.judge import RUBRIC, build_case, judge

TASK = make_task()
ANSWER = {"place": "Выдуманный мост через Примерную", "reasoning": "фонарь и мост", "lat": 52.51711, "lon": 13.41012,
          "onsite_answer": ""}
RESULT = {"task_id": TASK.id, "mode": "snapshot", "answer": ANSWER,
          "transcript": [{"tool": "web_search", "input": {"queries": ["мост"]}, "error": False,
                          "results": [{"url": "https://example.org", "title": "t"}]}]}


def verdict(place):
    data = {"comment": "совпадает", "place": place, "reasoning": "matches", "knows_answer": False}
    return ("end_turn", [NS(type="text", text=json.dumps(data, ensure_ascii=False))])


def test_the_case_holds_the_key_and_the_answer_but_no_coordinates():
    case = build_case("snapshot/x2026/cp700", TASK, ANSWER, True, [])
    assert case["key"] == {"organisers_explanation": TASK.explanation, "on_site_answers": ["Яма"]}
    assert case["solver"]["place"] == ANSWER["place"] and case["checkpoint_text"] == TASK.description
    text = json.dumps(case, ensure_ascii=False)
    for hidden in ("52.51", "13.41", "distance", "coordinates", "lat"):
        assert hidden not in text


def test_judge_compares_the_place_with_the_published_solution(tmp_path):
    claude = FakeClaude([verdict("correct")])
    out = judge(TASK, RESULT, "judge-model", client=claude, log_path=tmp_path / "j" / "t.json")
    assert out == {"place": "correct", "reasoning": "matches", "knows_answer": False, "comment": "совпадает",
                   "model": "judge-model"}
    request = claude.requests[0]
    prompt = request["messages"][0]["content"]
    assert TASK.explanation in prompt and TASK.description in prompt and ANSWER["place"] in prompt
    assert "https://example.org" in prompt                       # the judge sees what the solver searched
    assert "52.51" not in prompt and "13.41" not in prompt       # and never where the point was put
    assert RUBRIC in request["system"]
    assert request["output_config"]["format"]["type"] == "json_schema" and "tool_choice" not in request
    logged = json.loads((tmp_path / "j" / "t.json").read_text(encoding="utf-8"))
    assert logged["request"]["system"] and logged["verdict"]["place"] == "correct"


def test_a_judge_outage_leaves_the_task_ungraded_not_wrong():
    response = httpx2.Response(529, request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages"))
    claude = FakeClaude([anthropic.APIStatusError("overloaded", response=response, body=None)])
    out = judge(TASK, RESULT, "judge-model", client=claude)
    assert out["place"] is None and "529" in out["error"]
    out = judge(TASK, RESULT, "judge-model", client=FakeClaude([("refusal", [])]))
    assert out["place"] is None and "refusal" in out["error"]


def test_the_subagent_judge_works_under_the_same_rubric():
    agent = (Path(__file__).parents[1] / ".claude" / "agents" / "riddle-judge.md").read_text(encoding="utf-8")
    assert RUBRIC in agent
    assert "coordinates" not in agent.replace("You are not shown coordinates", "")
