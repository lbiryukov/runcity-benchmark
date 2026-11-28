from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

from rcbench import grade as G
from rcbench.agent import run_task
from rcbench.tasks import Task
from rcbench.timemachine import TimeMachine

EVENT_DAY = (datetime.now(timezone.utc) - timedelta(days=40)).date().isoformat()
TASK = Task(id="x2026/cp700", event="x2026", event_title="Бегущий Город Икс 2026", event_date=EVENT_DAY, cp="700",
            kind="riddle", place_label="Загадка", description="загадка", question="номер", answers=["42"],
            explanation="мост", lat=52.5170, lon=13.4100)


def use(name, **inp):
    return NS(type="tool_use", id=f"id_{name}", name=name, input=inp)


class FakeClaude:
    """Replays scripted turns; each turn is (stop_reason, [blocks])."""

    def __init__(self, turns):
        self.turns, self.requests = list(turns), []
        self.messages = NS(create=self._create)

    def _create(self, **kw):
        self.requests.append(kw)
        stop, content = self.turns.pop(0)
        return NS(stop_reason=stop, content=content, usage=NS(input_tokens=10, output_tokens=5))


class FakeTM:
    snapshot_as_of = TASK.snapshot_as_of()

    def search(self, queries):
        return [{"title": "t", "url": "https://example.org", "snippet": "s", "date": EVENT_DAY}]

    def read(self, urls):
        return [{"url": u, "status": "ok", "title": "t", "markdown": "отчёт об игре Бегущий город"} for u in urls]


def test_search_then_submit():
    claude = FakeClaude([("tool_use", [use("web_search", queries=["q"])]),
                         ("tool_use", [use("read_pages", urls=["https://example.org"])]),
                         ("tool_use", [use("submit_answer", place="мост", lat=52.5171, lon=13.4101)])])
    r = run_task(TASK, "m", "snapshot", FakeTM(), client=claude)
    assert r["status"] == "answered" and (r["searches"], r["reads"]) == (1, 1) and r["input_tokens"] == 30
    assert [t["name"] for t in claude.requests[0]["tools"]] == ["web_search", "read_pages", "submit_answer"]
    assert "fallbacks" not in claude.requests[0]
    g = G.grade(r, TASK)
    assert g["hit_100"] and g["distance_m"] < 20
    assert G.audit({**r, "mode": "snapshot"}, TASK) == ["page mentions the game: https://example.org"]


def test_closed_mode_offers_only_submit():
    claude = FakeClaude([("tool_use", [use("submit_answer", place="p", lat=0.0, lon=0.0)])])
    r = run_task(TASK, "m", "closed", None, client=claude)
    assert [t["name"] for t in claude.requests[0]["tools"]] == ["submit_answer"]
    assert r["status"] == "answered" and not G.grade(r, TASK)["hit_300"]


def test_nudge_once_then_no_answer():
    claude = FakeClaude([("end_turn", [NS(type="text", text="думаю")]), ("end_turn", [NS(type="text", text="не знаю")])])
    r = run_task(TASK, "m", "closed", None, client=claude)
    assert r["status"] == "no_answer" and len(claude.requests) == 2
    # the message list is shared across requests, so look for the nudge anywhere in it
    assert any(m["content"] == "Call submit_answer with your best guess." for m in claude.requests[1]["messages"])
    assert G.grade(r, TASK) == {"distance_m": None, "hit_100": False, "hit_300": False}


def test_refusal_is_recorded_not_retried():
    claude = FakeClaude([("refusal", [])])
    assert run_task(TASK, "m", "closed", None, client=claude)["status"] == "refusal"


def test_search_budget_is_enforced():
    claude = FakeClaude([("tool_use", [use("web_search", queries=["a"])]), ("tool_use", [use("web_search", queries=["b"])]),
                         ("tool_use", [use("submit_answer", place="p", lat=1.0, lon=1.0)])])
    r = run_task(TASK, "m", "snapshot", FakeTM(), client=claude, max_searches=1)
    assert r["searches"] == 1 and r["transcript"][1]["error"] and r["status"] == "answered"


def test_out_of_range_coordinates_are_sent_back():
    claude = FakeClaude([("tool_use", [use("submit_answer", place="p", lat=952.0, lon=13.0)]),
                         ("tool_use", [use("submit_answer", place="p", lat=52.0, lon=13.0)])])
    r = run_task(TASK, "m", "closed", None, client=claude)
    assert r["answer"]["lat"] == 52.0 and r["transcript"][0]["error"]


def test_haversine_and_distance_summary():
    assert abs(G.haversine_m(52.0, 13.0, 52.0, 13.001) - 68.5) < 1
    rows = [{"model": "m", "mode": "snapshot", "answer": {"lat": 1, "lon": 1}, "distance_m": 50.0,
             "hit_100": True, "hit_300": True, "flags": []},
            {"model": "m", "mode": "snapshot", "answer": None, "distance_m": None, "hit_100": False, "hit_300": False,
             "flags": ["x"]}]
    s = G.summarize(rows)[0]                     # no verdicts: the API-mode summary by distance
    assert (s["tasks"], s["answered"], s["hit_100"], s["median_m"], s["flagged"]) == (2, 1, 0.5, 50, 1)


def test_snapshot_is_the_day_before_the_game():
    snap = TASK.snapshot_as_of()
    assert snap.tzinfo and (datetime.fromisoformat(EVENT_DAY).date() - snap.date()).days == 1
    assert isinstance(TimeMachine(snap, None), TimeMachine)
