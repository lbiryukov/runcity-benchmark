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
            "human_taken": 7, "human_teams": 14, "answer": {"place": "x", "clues": "r"} if place else None,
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


def test_models_stand_by_family_weakest_first(tmp_path):
    """Claude and GPT models are two ladders: each ordered weakest first, neither ranked against the other."""
    from rcbench.html_report import model_info
    runs = [_run(tmp_path, f"r{n}", m, [_row(m, "closed", "x/cp1", "correct")])
            for n, m in enumerate(["gpt-6.2-sol", "fable", "gpt-6-luna", "gpt-6.2-astra", "haiku", "gpt-6.1-terra", "gpt-6-sol"])]
    data = collect(runs)
    assert data["models"] == ["haiku", "fable", "gpt-6-luna", "gpt-6.1-terra", "gpt-6-sol", "gpt-6.2-sol", "gpt-6.2-astra"]
    info = data["model_info"]
    assert {m: info[m]["family"] for m in ("haiku", "gpt-6.2-sol")} == {"haiku": "Claude", "gpt-6.2-sol": "GPT"}
    assert (info["gpt-6.2-sol"]["label"], info["gpt-6.2-sol"]["short"]) == ("GPT-6.2 Sol", "6.2 Sol")
    assert info["fable"]["label"] == "Fable" and model_info("gpt-5.5")["label"] == "GPT-5.5"
    assert model_info("llama-9")["family"] == "Другие"       # an unknown model keeps its name and stands last
    page = build(runs, tmp_path / "report.html")
    html = (tmp_path / "report.html").read_text(encoding="utf-8")
    assert page["models"] == data["models"] and "heat-fam" in html
    # on the page the models stand by their share without the web, and no family has a colour of its own
    assert "const models = ranked(R);" in html and "--gpt-" not in html and "--fam-" not in html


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


def _task(task_id, routes):
    from rcbench.tasks import Task
    game, _, cp = task_id.partition("/")
    return Task(id=task_id, event=game, event_title="Бегущий Город 2026", event_date="2026-09-19", cp=cp[2:], kind="riddle",
                place_label="Загадка", description="д", question="в", answers=["о"], explanation="к", lat=0.0, lon=0.0,
                routes=routes)


def test_one_game_page_grades_riddles_by_the_easiest_category_and_drops_live(tmp_path):
    from rcbench.tasks import save_tasks
    save_tasks([_task("2026/cp1", ["lion-pro", "sphynx-pro", "sphynx-light"]), _task("2026/cp2", ["sphynx-pro", "sphynx-middle"]),
                _task("2026/cp3", ["sphynx-pro"]), _task("2026/cp4", ["angel"])], tmp_path / "tasks" / "2026.jsonl")
    spb = _run(tmp_path, "r1", "sonnet", [_row("sonnet", arm, f"2026/cp{n}", "correct")
                                         for n in (1, 2, 3, 4) for arm in ("closed", "dated", "live")])
    other = _run(tmp_path, "r2", "sonnet", [_row("sonnet", "closed", "g/cp2", "wrong")])
    data = collect([spb, other], "2026", tmp_path / "tasks", tmp_path)
    assert data["single"] == {"game": "2026", "title": "Бегущий Город 2026, Санкт-Петербург",
                              "levels": ["Sphinx Light", "Sphinx Middle", "Sphinx Pro"], "date": "2026-09-19"}
    assert [t["level"] for t in data["tasks"]] == ["Sphinx Light", "Sphinx Middle", "Sphinx Pro", None]
    assert data["arms"] == ["closed", "dated"] and [r["id"] for r in data["runs"]] == ["r1"] and len(data["results"]) == 8
    out = tmp_path / "spb.html"
    build([spb, other], out, "2026", tmp_path / "tasks", tmp_path)
    assert '"single": {"game": "2026"' in out.read_text(encoding="utf-8")
    assert "single" not in collect([spb, other]) and "level" not in collect([spb, other])["tasks"][0]


def test_public_page_links_the_riddles_and_keeps_no_text_key_or_answer(tmp_path):
    import pytest

    from rcbench.html_report import public
    from rcbench.tasks import save_tasks
    save_tasks([_task("2026/cp1", ["lion-pro", "sphynx-middle"]), _task("2026/cp2", ["angel"])], tmp_path / "tasks" / "2026.jsonl")
    rows = [_row("sonnet", "dated", f"2026/cp{n}", "correct") for n in (1, 2)]
    for r in rows:
        r["answer"] = {"place": "Тайное место решателя", "clues": "Тайные зацепки", "onsite_answer": "тайный ответ"}
        r["verdict"]["comment"] = "Тайный разбор судьи"
        r["transcript"][0]["output"]["checkpoint_text"] = "Тайный текст загадки"
        r["canary"] = "тайный ответ"
    run = _run(tmp_path, "r1", "sonnet", rows)
    out = tmp_path / "public.html"
    data = build([run], out, "2026", tmp_path / "tasks", tmp_path, publish=True)
    assert [t["url"] for t in data["tasks"]] == ["https://www.runcity.org/ru/events/2026/routes/sphynx-middle/#cp1",
                                                 "https://www.runcity.org/ru/events/2026/routes/angel/#cp2"]
    first = data["results"][0]
    assert first["outcome"] == "correct" and first["searches"] == 2 and first["reads"] == 1 and first["canary"] is True
    page = out.read_text(encoding="utf-8")
    assert "Тайн" not in page and "тайн" not in page and '"public": {"site": "https://www.runcity.org/ru/events/2026/"' in page
    with pytest.raises(ValueError):
        public(collect([run]))


def test_one_game_page_needs_the_game_s_task_file(tmp_path):
    import pytest
    run = _run(tmp_path, "r1", "sonnet", [_row("sonnet", "closed", "2026/cp1", "correct")])
    with pytest.raises(FileNotFoundError):
        collect([run], "2026", tmp_path / "nowhere")


def test_one_game_page_carries_the_riddles_pictures_scaled_down(tmp_path):
    import hashlib
    import io

    from PIL import Image

    from rcbench.tasks import save_tasks
    task = _task("2026/cp1", ["sphynx-light"])
    task.image_urls = ["https://img.example/1.jpg"]
    save_tasks([task, _task("2026/cp2", ["sphynx-pro"])], tmp_path / "data" / "tasks" / "2026.jsonl")
    buf = io.BytesIO(); Image.new("RGB", (2000, 1000), "red").save(buf, "JPEG")
    folder = tmp_path / "data" / "images" / "2026"; folder.mkdir(parents=True)
    (folder / "cp1_1.jpg").write_bytes(buf.getvalue())
    (folder / "index.json").write_text(json.dumps({"2026/cp1": [{"file": "cp1_1.jpg", "source": "https://img.example/1.jpg",
                                                                 "sha256": hashlib.sha256(buf.getvalue()).hexdigest()}]}))
    run = _run(tmp_path, "r1", "sonnet", [_row("sonnet", "closed", f"2026/cp{n}", "correct") for n in (1, 2)])
    data = collect([run], "2026", tmp_path / "data" / "tasks", tmp_path)
    one, two = data["tasks"]
    assert len(one["pictures"]) == 1 and one["pictures"][0].startswith("data:image/jpeg;base64,") and "pictures" not in two
    import base64
    with Image.open(io.BytesIO(base64.b64decode(one["pictures"][0].partition(",")[2]))) as img:
        assert max(img.size) == 720


def test_one_game_page_carries_the_teams_of_its_riddle_categories(tmp_path):
    from rcbench.tasks import save_tasks
    save_tasks([_task("2026/cp1", ["sphynx-pro"]), _task("2026/cp2", ["sphynx-pro"])], tmp_path / "data" / "tasks" / "2026.jsonl")
    (tmp_path / "data" / "teams").mkdir()
    (tmp_path / "data" / "teams" / "2026.json").write_text(json.dumps({"sphynx-pro": [
        {"team": "P1", "place": 1, "taken": 2, "members": 3, "missed": [], "missed_bonus": ["2"]},
        {"team": "P9", "place": None, "taken": 0, "members": 2, "missed": ["1", "2"], "missed_bonus": []}]}))
    run = _run(tmp_path, "r1", "sonnet", [_row("sonnet", "closed", f"2026/cp{n}", "correct") for n in (1, 2)])
    data = collect([run], "2026", tmp_path / "data" / "tasks", tmp_path)
    assert data["single"]["teams"] == [{"route": "sphynx-pro", "name": "Сфинкс-Про", "tasks": ["2026/cp1", "2026/cp2"], "bonus": ["2026/cp2"],
                                        "teams": [{"team": "P1", "place": 1, "members": 3, "missed": ["2026/cp2"]}]}]
