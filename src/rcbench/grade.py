"""Scoring, leak audit and the summary. No model calls here: the verdict on the place comes from `judge`.

What decides a task is the judge's verdict (did the agent name the place the organisers encoded). The distance
to the checkpoint is kept as a second, independent measurement and as a cross-check on the judge.
"""
from __future__ import annotations

import math
import re
import statistics
from collections import defaultdict

from .tasks import Task
from .timemachine import is_denied

RADII_M = (100, 300)
PHOTO_TASK = {"фото", "селфи", "photo", "selfie"}   # "send a team photo": nothing to know in advance
NOT_SCORED = {"infra_error", "out_of_window"}       # the task was not carried out; it is neither solved nor unsolved
FAR_M, NEAR_M = 1000, 100                           # judge says correct but farther / incorrect but nearer: look at it


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _tokens(text: str) -> list[str]:
    return re.findall(r"[a-zа-я0-9]+", (text or "").lower().replace("ё", "е"))


def canary(answer: dict | None, task: Task) -> str | None:
    """Did the agent state the on-site answer, which can only be read on the spot?

    It was never asked to find it and cannot visit the place, so a match means the published answers reached it:
    from training data (closed mode) or from a page the web tools let through. Returns "strong", "weak" (the
    accepted answer is a one- or two-digit count that can be hit by chance) or None.
    """
    said = _tokens((answer or {}).get("onsite_answer", ""))
    if not said or len(said) > 6:
        return None
    for accepted in task.answers:
        want = _tokens(accepted)
        if not want or " ".join(want) in PHOTO_TASK:
            continue
        if any(said[i:i + len(want)] == want for i in range(len(said) - len(want) + 1)):
            joined = "".join(want)
            return "weak" if len(joined) <= 1 or (joined.isdigit() and len(joined) <= 2) else "strong"
    return None


def grade(result: dict, task: Task) -> dict:
    """Distance from the submitted point to the checkpoint, hits per radius, and the memory canary."""
    ans = result.get("answer")
    if not ans:
        return {"distance_m": None, **{f"hit_{r}": False for r in RADII_M}, "canary": None}
    d = haversine_m(ans["lat"], ans["lon"], task.lat, task.lon)
    return {"distance_m": round(d, 1), **{f"hit_{r}": d <= r for r in RADII_M}, "canary": canary(ans, task)}


def leak_signs(output: list[dict], task: Task, mode: str, deny: tuple[str, ...] = ("runcity.org",)) -> list[str]:
    """Signs in one tool output that the agent may have been shown the answer rather than left to solve the riddle."""
    signs: list[str] = []
    for item in output:
        url = item.get("url") or ""
        text = f"{item.get('title') or ''} {item.get('snippet') or ''} {item.get('markdown') or ''}".lower()
        if is_denied(url, deny) and item.get("status") != "blocked":
            signs.append(f"denied domain reached the agent: {url}")
        if (item.get("date") or "") > task.event_date and mode == "snapshot":
            signs.append(f"page dated after the game: {url} ({item['date']})")
        if "бегущий город" in text or "runcity" in text:
            signs.append(f"page mentions the game: {url}")
    return signs


def audit(result: dict, task: Task) -> list[str]:
    """Everything about a finished task that asks for a human look before its score is trusted."""
    flags = [sign for step in result.get("transcript", []) for sign in step.get("signs", [])]
    if result.get("canary"):
        flags.append(f"canary: the agent gave the on-site answer ({result['canary']})")
    verdict, d = (result.get("judge") or {}).get("verdict"), result.get("distance_m")
    if verdict == "correct" and d is not None and d > FAR_M:
        flags.append(f"judge and distance disagree: correct, but {round(d)} m from the checkpoint")
    if verdict == "incorrect" and d is not None and d <= NEAR_M:
        flags.append(f"judge and distance disagree: incorrect, but {round(d)} m from the checkpoint")
    if result.get("tool_errors"):
        flags.append(f"web tool calls rejected by the API: {result['tool_errors']}")
    if result.get("unexpected_blocks"):
        flags.append(f"response blocks no client tool produces: {sorted(set(result['unexpected_blocks']))}")
    return sorted(set(flags))


def latest(rows: list[dict]) -> list[dict]:
    """One row per task of a run: a resumed run appends a new row for a task it ran or judged again."""
    last: dict[tuple, dict] = {}
    for row in rows:
        last[(row.get("run_id") or (row["model"], row["mode"]), row["task_id"])] = row
    return list(last.values())


def summarize(rows: list[dict]) -> list[dict]:
    """One line per (model, mode).

    score = correct / graded, where graded = tasks − infra − ungraded:
      infra     the task was cut short by an infrastructure failure (or its game left the snapshot window before
                it ran): neither solved nor unsolved, so not counted;
      ungraded  an answer exists but the judge has not ruled on it yet.
    Everything else is in the denominator: a refusal, an exhausted turn limit and a missing answer are failures.
    `partial` verdicts are shown but score nothing. score_clean repeats the score without flagged tasks.
    """
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for row in latest(rows):
        groups[(row["model"], row["mode"])].append(row)
    out = []
    for (model, mode), g in sorted(groups.items()):
        valid = [r for r in g if r["status"] not in NOT_SCORED]
        verdict = lambda r: (r.get("judge") or {}).get("verdict")
        graded = [r for r in valid if verdict(r)]
        clean = [r for r in graded if not r.get("flags")]
        dists = [r["distance_m"] for r in valid if r.get("distance_m") is not None]
        human = [r["human_rate"] for r in graded if r.get("human_rate") is not None]
        share = lambda part, whole: len(part) / len(whole) if whole else None
        out.append({
            "model": model, "mode": mode, "tasks": len(g), "infra": len(g) - len(valid),
            "ungraded": len(valid) - len(graded), "graded": len(graded),
            "correct": sum(verdict(r) == "correct" for r in graded),
            "partial": sum(verdict(r) == "partial" for r in graded),
            "score": share([r for r in graded if verdict(r) == "correct"], graded),
            "score_clean": share([r for r in clean if verdict(r) == "correct"], clean),
            "human": sum(human) / len(human) if human else None,
            **{f"hit_{r}": share([x for x in valid if x.get(f"hit_{r}")], valid) for r in RADII_M},
            "median_m": round(statistics.median(dists)) if dists else None,
            "canary": sum(bool(r.get("canary")) for r in valid),
            "flagged": sum(bool(r.get("flags")) for r in valid),
            "pre_cutoff": sum(bool(r.get("pre_cutoff")) for r in valid),
        })
    return out
