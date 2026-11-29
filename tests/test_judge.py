import json
from pathlib import Path
from types import SimpleNamespace as NS

import anthropic
import httpx2

from fakes import FakeClaude, make_task
from rcbench.judge import RUBRIC, build_case, judge

TASK = make_task()
ANSWER = {"place": "Выдуманный мост через Примерную", "reasoning": "фонарь и мост", "onsite_answer": ""}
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
    for hidden in ("52.51", "13.41", "distance", "coordinates", "lat"):   # the checkpoint's own position stays out too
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
    assert "52.51" not in prompt and "13.41" not in prompt       # and never where the checkpoint is on the map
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
    assert "координат" not in agent and "расстоян" not in agent


def test_an_answer_that_gives_the_riddle_back_is_wrong():
    """The rules the rubric was tightened for. `correct` needs an identified place; a description of the place,
    or the riddle's words turned into a name with no real spot behind it, is an unsolved riddle, not a near miss."""
    for rule in ("остановился на одном конкретном месте", "Ответ, который возвращает загадку обратно, — это никакое место",
                 "описание того, каким должно быть место, вместо самого места",
                 "его слова переставлены, переформулированы, переведены", "что место не установлено",
                 "привязал\nего к реальной точке", "ставь нижний"):
        assert rule in RUBRIC
    back = RUBRIC[RUBRIC.index("Ответ, который возвращает загадку обратно"):RUBRIC.index("Название, которое следует")]
    assert "он `wrong`, как бы близко его\nслова ни совпадали с ключом" in back
    partial = RUBRIC[RUBRIC.index("- `partial`"):RUBRIC.index("- `wrong`")]
    assert "нашёл реальное место" in partial and "не установлено" not in partial and "описание" not in partial


def test_a_right_place_called_a_guess_is_solved_and_a_right_path_short_of_the_place_is_partial():
    """Without the web a solver cannot check anything, and an honest one says so. Its doubt is not the score:
    the right place with the right reasoning is solved; the right reasoning that names no single place is not."""
    correct = RUBRIC[RUBRIC.index("- `correct`"):RUBRIC.index("- `partial`")]
    partial = RUBRIC[RUBRIC.index("- `partial`"):RUBRIC.index("- `wrong`")]
    assert "о собственной уверенности оценку не меняют" in correct and "«это догадка»" in correct
    assert "догадк" not in partial
    assert "не доведённый до точки" in partial and "не выбрал между гипотезами" in partial
    assert "ответ без единого конкретного места" in RUBRIC


def test_the_judge_weighs_the_answer_by_the_city_of_the_game():
    case = build_case("r/snapshot/x2026/cp700", TASK, ANSWER, True, [])
    assert case["city"] == "Икс" and case["game"] == "Бегущий Город Икс 2026"
    city = RUBRIC[RUBRIC.index("Игра проходит в городе"):RUBRIC.index("- `correct`")]
    for rule in ("поле `city`", "Оценивай ответ с учётом города", "Место в другом городе, пусть и с тем же названием, — `wrong`",
                 "несколько мест с таким названием"):
        assert rule in city


def test_instructions_for_the_agents_are_in_russian():
    from rcbench import guard
    from rcbench.agent import SYSTEM
    from rcbench.judge import API_SYSTEM
    agents = Path(__file__).parents[1] / ".claude" / "agents"
    texts = [(agents / f"{n}.md").read_text(encoding="utf-8").split("---\n", 2)[2]
             for n in ("riddle-solver", "riddle-solver-offline", "riddle-judge")] + [SYSTEM, API_SYSTEM, RUBRIC, guard.PROMPT]
    for text in texts:
        letters = [c for c in text if c.isalpha()]
        assert sum("а" <= c.lower() <= "я" or c in "ёЁ" for c in letters) / len(letters) > 0.85   # the rest: field names
    for text in texts[:2] + [SYSTEM]:
        assert "город" in text and "в другом городе" in text


def test_the_two_solver_agents_differ_only_in_their_tools():
    agents = Path(__file__).parents[1] / ".claude" / "agents"
    web, offline = ((agents / f"{name}.md").read_text(encoding="utf-8").split("---\n", 2)[1:]
                    for name in ("riddle-solver", "riddle-solver-offline"))
    assert web[1] == offline[1]                                    # the same instructions, word for word
    assert "tools: mcp__rcbench__get_task, mcp__rcbench__submit_answer\n" in offline[0]
    for head in (web[0], offline[0]):
        assert "effort: xhigh\n" in head and "mcp__rcjudge__*" in head
    assert "координат" not in web[1] and "оценивается как нерешённая загадка" in web[1]
    assert "поле `city`" in web[1]                                 # the solver is pointed at the city of the game


def test_a_long_web_trail_fits_a_tool_result():
    from rcbench.judge import TRAIL_BUDGET, compact_trail
    trail = [{"tool": "web_search", "input": {"queries": [f"запрос {i}"]},
              "results": [{"title": "очень длинный заголовок " * 20, "url": f"https://example.org/{i}/{j}"}
                          for j in range(30)] + [{"title": "t", "url": "https://example.org/0/0"}]}
             for i in range(100)]
    short = compact_trail(trail)
    assert [c["input"] for c in short] == [c["input"] for c in trail]          # every call is kept
    assert len(json.dumps(short, ensure_ascii=False)) < TRAIL_BUDGET + 20_000
    assert short[0]["results"][0]["url"] == "https://example.org/0/0" and len(short[0]["results"][0]["title"]) <= 100
    assert short[1]["уже_были_выше"] == 1 and short[-1]["не_показано_ради_размера"] == 30
    small = [{"tool": "web_search", "input": {"queries": ["мост"]}, "results": [{"title": "t", "url": "u"}]}]
    assert compact_trail(small) == small                                       # a short trail is unchanged
