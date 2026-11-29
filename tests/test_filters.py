from fakes import make_task
from rcbench.filters import detect_media, exclusion_reason, mark_duplicates

RIDDLE = ("Если бы некоторый Волк с берегов Гудзона попал на берега Шпрее, то он отправился бы на эту улицу. "
          "И название её написано идентично, и история происхождения этого названия схожа. ")


def test_media_is_what_the_riddle_needs_not_what_stands_on_site():
    assert detect_media("См. рисунок. Найдите подарок.", ["https://img.runcity.org/x.jpg"]) == ["image"]
    assert detect_media("См.фото. Газон со скульптурами", []) == ["image_missing"]
    assert detect_media("См. фрагмент старой карты. Мост", []) == ["image_missing"]
    assert detect_media("См. видео\nhttps://youtu.be/xzI_q_PjIHQ\nДерево рядом", []) == ["video"]
    assert detect_media("Послушайте запись https://example.org/a.mp3 и найдите улицу", []) == ["audio"]
    assert detect_media("Подробности на https://example.org/page", []) == ["link"]
    # objects the team finds on site are not media of the riddle
    assert detect_media("Зелёная зона. Музыкальные инструменты на детской площадке.", []) == []
    assert detect_media("Камера видеонаблюдения на фасаде. Фотоателье в доме 5.", []) == []
    assert detect_media("Смотровая площадка. Фотография города на стенде.", []) == []
    assert detect_media("Посмотрите на фасад здания. Фото делать не нужно. Аудиогид у входа.", []) == []
    assert detect_media("See the picture. Guess the street.", []) == ["image_missing"]
    assert detect_media("См рисунок. Место, скрытое за знаком вопроса.", []) == ["image_missing"]


def test_exclusion_reasons():
    assert exclusion_reason(make_task()) is None
    assert exclusion_reason(make_task(kind="address")) == "address is given, no riddle"
    assert exclusion_reason(make_task(description=" ")) == "no riddle text"
    assert exclusion_reason(make_task(explanation="")) == "no published solution to grade against"
    assert exclusion_reason(make_task(media=["video"])) == "needs a video"
    assert exclusion_reason(make_task(media=["audio"])) == "needs audio"
    assert exclusion_reason(make_task(media=["image"])) == "needs a picture"
    assert exclusion_reason(make_task(media=["image"]), with_images=True) is None
    assert exclusion_reason(make_task(media=["image_missing"]), with_images=True) is not None
    assert exclusion_reason(make_task(duplicate_of="x2026/cp1")) == "duplicate of an earlier task"


def test_same_riddle_with_another_object_is_a_duplicate():
    a = make_task("701", description=RIDDLE + "Дом 86 по этой улице. Табличка на углу здания", explanation="Загадана Wallstrasse, как Уолл-стрит.")
    b = make_task("702", description=RIDDLE + "Дом 16 по улице. Табличка с историей дома.", explanation="Другой текст отгадки, длинный и непохожий на первый.")
    c = make_task("703", description="Совсем другая загадка про двух полководцев и трактир у площади.")
    tasks = [a, b, c]
    mark_duplicates(tasks)
    assert [t.duplicate_of for t in tasks] == ["", "x2026/cp701", ""]


def test_same_solution_is_a_duplicate_even_when_the_texts_differ():
    solution = "На кадре сцена из фильма «Небо над Берлином», снятая в государственной библиотеке на Potsdamer Str. 33."
    a = make_task("707", description="См. кадр из фильма. Отправляйтесь к этому зданию. Дерево у велопарковки.", explanation=solution)
    b = make_task("770", description="Кадр. Макет здания в фойе, справа от входа, считайте автомобили.", explanation=solution)
    mark_duplicates([a, b])
    assert b.duplicate_of == a.id


def test_duplicates_across_games_and_marks_that_survive_a_second_pass():
    old = make_task("5", id="old2025/cp5", event="old2025", description=RIDDLE + "Дом 1.")
    new = make_task("9", description=RIDDLE + "Дом 2.")
    mark_duplicates([new], known=[old])
    assert new.duplicate_of == "old2025/cp5"
    mark_duplicates([new])             # the other game is not loaded this time
    assert new.duplicate_of == "old2025/cp5"


def test_a_usable_riddle_is_not_dropped_for_an_excluded_twin():
    video = make_task("1", description=RIDDLE + "Дом 1.", media=["video"])
    text = make_task("2", description=RIDDLE + "Дом 2.")
    mark_duplicates([video, text])
    assert text.duplicate_of == "" and exclusion_reason(text) is None


def test_short_texts_are_not_compared():
    a = make_task("1", description="См. рисунок. Найдите подарок.", explanation="Загадана Wallstraße")
    b = make_task("2", description="См. рисунок. Найдите памятник.", explanation="Загадана Waldstraße")
    mark_duplicates([a, b])
    assert b.duplicate_of == ""


def test_city_from_title_and_the_st_petersburg_main_game():
    assert make_task(event="kazan2026", event_title="Бегущий Город Казань 2026").city == "Казань"
    # the main St Petersburg game names no city: title "Бегущий Город 2026", slug "2026"
    assert make_task(event="2026", event_title="Бегущий Город 2026").city == "Санкт-Петербург"
    assert make_task(event="neva2026", event_title="Города на Неве").city == "Города на Неве"
