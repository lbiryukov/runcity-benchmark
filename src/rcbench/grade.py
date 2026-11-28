"""Scoring and leak audit. No model calls here."""
from __future__ import annotations

import math
import statistics
from collections import defaultdict

from .tasks import Task
from .timemachine import is_denied

RADII_M = (100, 300)


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def grade(result: dict, task: Task) -> dict:
    """Distance from the submitted point to the checkpoint, where a point was submitted.

    In subscription mode this is side information for the judge and the report; the score there is
    the judge's verdict. In API mode it is still the score.
    """
    ans = result.get("answer")
    if not ans or ans.get("lat") is None:
        return {"distance_m": None, **{f"hit_{r}": False for r in RADII_M}}
    d = haversine_m(ans["lat"], ans["lon"], task.lat, task.lon)
    return {"distance_m": round(d, 1), **{f"hit_{r}": d <= r for r in RADII_M}}


def audit(result: dict, task: Task, deny: tuple[str, ...] = ("runcity.org",)) -> list[str]:
    """Signs in the transcript that the agent may have seen the answer rather than solved the riddle."""
    flags: list[str] = []
    for step in result.get("transcript", []):
        output = step.get("output")
        for item in output if isinstance(output, list) else []:
            url = item.get("url") or ""
            text = f"{item.get('title') or ''} {item.get('snippet') or ''} {item.get('markdown') or ''}".lower()
            if is_denied(url, deny) and item.get("status") != "blocked":
                flags.append(f"denied domain reached the agent: {url}")
            if (item.get("date") or "") > task.event_date and result.get("mode") == "snapshot":
                flags.append(f"page dated after the game: {url} ({item['date']})")
            if "бегущий город" in text or "runcity" in text:
                flags.append(f"page mentions the game: {url}")
    return sorted(set(flags))


def summarize(rows: list[dict]) -> list[dict]:
    """One line per (model, mode).

    Judged runs: share of tasks where the answer leads to the place, where the reasoning matches the
    organisers', and how many answers look recalled. Rates are over all tasks, so an unanswered
    task counts against the model. Runs without verdicts fall back to distance hits.
    """
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for row in rows:
        groups[(row["model"], row["mode"])].append(row)
    out = []
    for (model, mode), g in sorted(groups.items()):
        n = len(g)
        verdicts = [r["verdict"] for r in g if r.get("verdict")]
        dists = [r["distance_m"] for r in g if r.get("distance_m") is not None]
        line = {"model": model, "mode": mode, "tasks": n, "answered": sum(bool(r.get("answer")) for r in g)}
        if verdicts:
            line.update({
                "judged": len(verdicts),
                "place_correct": sum(v["place"] == "correct" for v in verdicts) / n,
                "place_partial": sum(v["place"] == "partial" for v in verdicts) / n,
                "reasoning_matches": sum(v["reasoning"] == "matches" for v in verdicts) / n,
                "knows_answer": sum(v["knows_answer"] for v in verdicts),
            })
        else:
            line.update({f"hit_{r}": sum(x[f"hit_{r}"] for x in g) / n for r in RADII_M})
        line.update({"median_m": round(statistics.median(dists)) if dists else None,
                     "flagged": sum(bool(x.get("flags")) for x in g)})
        out.append(line)
    return out
