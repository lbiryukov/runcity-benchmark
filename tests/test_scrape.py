from pathlib import Path

from rcbench.scrape import parse_categories, parse_event, parse_route, parse_stats

HTML = (Path(__file__).parent / "fixture_route.html").read_text(encoding="utf-8")


def test_event_title_and_date():
    assert parse_event(HTML, "testgrad2026") == ("Бегущий Город Тестоград 2026", "2026-09-05")


def test_categories_skip_service_pages():
    assert parse_categories(HTML, "testgrad2026") == ["lion", "rider"]


def test_route_parsing():
    tasks = {t.cp: t for t in parse_route(HTML, "testgrad2026", "T", "2026-09-05", "lion")}
    assert set(tasks) == {"101", "700", "701"}          # the registration point has no answer
    addr, riddle, video = tasks["101"], tasks["700"], tasks["701"]
    assert addr.kind == "address" and addr.place_label == "ул. Выдуманная, 7"
    assert addr.answers == ["1901", "1902"] and addr.explanation == ""
    assert riddle.kind == "riddle" and riddle.id == "testgrad2026/cp700"
    assert riddle.description == "Первая строка загадки\nвторая строка.\nФонарь у моста. Номер на столбе"
    assert riddle.question == "Номер" and riddle.answers == ["42"]
    assert riddle.explanation == "Загадан Выдуманный мост."
    assert (riddle.lat, riddle.lon) == (10.002, 20.002)
    assert riddle.image_urls == ["https://img.runcity.org/storage/0/aa/test.jpg"]
    assert riddle.media == ["image"] and video.media == ["video"] and addr.media == []


STATS = """<table class="team-list"><tr><th>КП</th><th>Все</th><th><a href="../lion/">Лев</a></th></tr>
<tr><td><a href="../cp700/">700</a></td><td>
    69/74
    (93%)
</td><td> 44/46 (96%) </td></tr>
<tr><td><a href="../cp701/">701</a></td><td> 9/28 (32%) </td><td></td></tr></table>"""


def test_team_statistics():
    assert parse_stats(STATS) == {"700": (69, 74), "701": (9, 28)}


RESULTS = """<table class="team-list result">
<tr class="small"><th>Место</th></tr>
<tr class="team-list-item" id="P1"><td class="place"><span class="place">1</span></td><td class="quant format-num"><a>3</a></td></tr>
<tr class="result-details"><td><div class="players"><div class="newline"><a>A</a></div><div class="newline"><a>B</a></div></div></td>
<td><span class="string" data-id="events.result.all_cps_taken">Все КП взяты.</span></td></tr>
<tr class="team-list-item" id="P2"><td class="place"><span class="place">2</span></td><td class="quant format-num"><a>2</a></td></tr>
<tr class="result-details"><td><div class="players"><div class="newline"><a>C</a></div></div></td>
<td><div class="incorrect-cps"><h4><span class="string" data-id="events.result.incorrect_cps">Невзятые КП</span></h4>
<ul><li><strong class="cp-num"><a href="/ru/events/2026/routes/cp702/"> 702 </a></strong>
<a class="incorrect-cp-expander"><span class="string" data-id="events.result.correct_answer">Правильный ответ</span></a> ключ</li></ul></div>
<div class="incorrect-cps"><h4><span class="string" data-id="events.result.incorrect_bonuses">Невзятые бонусы</span></h4>
<ul><li><strong class="cp-num"><a> 714 </a></strong></li></ul></div></td></tr>
<tr class="team-list-item" id="M3"><td class="place"><span class="place">Вне зачета</span></td><td class="quant format-num"><a>1</a></td></tr>
</table>"""


def test_parse_results_keeps_numbers_not_names_or_answers():
    from rcbench.scrape import parse_results
    teams = parse_results(RESULTS)
    assert teams == [
        {"team": "P1", "place": 1, "taken": 3, "members": 2, "missed": [], "missed_bonus": []},
        {"team": "P2", "place": 2, "taken": 2, "members": 1, "missed": ["702"], "missed_bonus": ["714"]},
        {"team": "M3", "place": None, "taken": 1, "members": None, "missed": [], "missed_bonus": []}]
    assert "ключ" not in str(teams) and "A" not in {t["team"] for t in teams}
