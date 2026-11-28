import json
from types import SimpleNamespace as NS

import anthropic
import httpx2

from fakes import FakeClaude, make_task
from rcbench.judge import judge

TASK = make_task()
ANSWER = {"place": "Выдуманный мост через Примерную", "reasoning": "фонарь и мост", "lat": 52.51711, "lon": 13.41012,
          "onsite_answer": ""}


def verdict(v):
    return ("end_turn", [NS(type="text", text=json.dumps({"reason": "совпадает", "verdict": v}, ensure_ascii=False))])


def test_judge_compares_the_place_with_the_published_solution_and_never_sees_coordinates(tmp_path):
    claude = FakeClaude([verdict("correct")])
    out = judge(TASK, {"answer": ANSWER}, "judge-model", client=claude, log_path=tmp_path / "j" / "t.json")
    assert out == {"verdict": "correct", "reason": "совпадает", "model": "judge-model"}
    prompt = claude.requests[0]["messages"][0]["content"]
    assert TASK.explanation in prompt and TASK.description in prompt and ANSWER["place"] in prompt
    for hidden in ("52.51", "13.41", str(TASK.lat), "Яма"):          # no coordinates, no on-site answer
        assert hidden not in prompt
    assert claude.requests[0]["output_config"]["format"]["type"] == "json_schema"
    assert "tool_choice" not in claude.requests[0]
    logged = json.loads((tmp_path / "j" / "t.json").read_text(encoding="utf-8"))
    assert logged["request"]["system"] and logged["judge"]["verdict"] == "correct"


def test_no_answer_is_incorrect_without_a_call():
    claude = FakeClaude([])
    assert judge(TASK, {"answer": None}, "judge-model", client=claude)["verdict"] == "incorrect"
    assert not claude.requests


def test_a_judge_outage_leaves_the_task_ungraded_not_wrong():
    response = httpx2.Response(529, request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages"))
    claude = FakeClaude([anthropic.APIStatusError("overloaded", response=response, body=None)])
    out = judge(TASK, {"answer": ANSWER}, "judge-model", client=claude)
    assert out["verdict"] is None and "529" in out["error"]
    out = judge(TASK, {"answer": ANSWER}, "judge-model", client=FakeClaude([("refusal", [])]))
    assert out["verdict"] is None and "refusal" in out["error"]
