import json

from rcbench.html_report import build, collect, model_key


def _run(tmp_path, name, model, rows):
    d = tmp_path / name
    d.mkdir()
    (d / "run.json").write_text(json.dumps({"run_id": name, "model": model, "arms": ["closed", "dated"]}))
    (d / "results.jsonl").write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows))
    return d


def _row(model, mode, task, place, status="judged", human=0.5):
    return {"model": model, "mode": mode, "task_id": task, "status": status, "human_rate": human,
            "human_taken": 7, "human_teams": 14, "answer": {"place": "x", "reasoning": "r"} if place else None,
            "verdict": {"place": place, "reasoning": "matches", "knows_answer": False, "comment": "к"} if place else None,
            "transcript": [{"tool": "get_task", "output": {"checkpoint_text": "Загадка </script>", "game": "G"}},
                           {"tool": "web_search", "input": {"queries": ["q1", "q2"]}},
                           {"tool": "read_pages", "input": {"urls": ["https://a"]}}]}


def test_collect_and_render(tmp_path):
    a = _run(tmp_path, "r1", "haiku", [_row("haiku", "closed", "g/cp2", "wrong"),
                                       _row("haiku", "dated", "g/cp2", "correct"),
                                       _row("haiku", "dated", "g/cp10", None, status="infra_error")])
    b = _run(tmp_path, "r2", "claude-fable-5-2", [_row("fable", "closed", "g/cp10", "partial")])
    data = collect([a, b])
    assert data["models"] == ["haiku", "fable"] and data["arms"] == ["closed", "dated"]
    assert [t["id"] for t in data["tasks"]] == ["g/cp2", "g/cp10"]
    by = {(r["model"], r["arm"], r["task"]): r for r in data["results"]}
    assert by[("haiku", "dated", "g/cp10")]["outcome"] == "infra"
    assert by[("haiku", "dated", "g/cp2")]["web"] == [{"kind": "search", "items": ["q1", "q2"]},
                                                      {"kind": "read", "items": ["https://a"]}]
    out = tmp_path / "report.html"
    build([a, b], out)
    html = out.read_text(encoding="utf-8")
    assert "Загадка <\\/script>" in html and "/*DATA*/" not in html
    assert 'id="heat"' in html and 'id="pop"' in html


def test_canary_signals_are_counted_at_the_bottom_and_marked_in_the_table(tmp_path):
    flagged = {**_row("haiku", "dated", "g/cp2", "correct"), "canary": "strong"}
    a = _run(tmp_path, "r1", "haiku", [flagged, _row("haiku", "closed", "g/cp2", "wrong")])
    data = collect([a])
    assert [r["canary"] for r in data["results"]] == ["strong", None]
    out = tmp_path / "report.html"
    build([a], out)
    html = out.read_text(encoding="utf-8")
    assert html.index("Сигналы канарейки") > html.index('<table id="tasks">')      # below the table of riddles
    assert "drawCanary();" in html and '" canary"' in html


def test_model_key():
    assert model_key("claude-sonnet-5-5") == "sonnet" and model_key("Opus") == "opus" and model_key("x") == "x"


def test_games_and_run_order(tmp_path):
    old = _run(tmp_path, "r-old", "haiku", [_row("haiku", "closed", "g/cp2", "wrong")])
    new = _run(tmp_path, "r-new", "haiku", [_row("haiku", "closed", "g/cp2", "correct")])
    for d, at in ((old, "2026-01-01"), (new, "2026-02-01")):
        m = json.loads((d / "run.json").read_text()); m["created_at"] = at; (d / "run.json").write_text(json.dumps(m))
    data = collect([new, old])
    assert data["games"] == [{"id": "g", "title": "G"}]
    assert [r["id"] for r in data["runs"]] == ["r-old", "r-new"] and data["runs"][1]["games"] == ["g"]
    assert {r["game"] for r in data["results"]} == {"g"}
