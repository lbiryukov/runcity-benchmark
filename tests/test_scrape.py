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
