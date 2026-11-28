"""Distance, memory canary, leak audit and the summary. No model calls here: the verdict comes from the judge.

What decides a task is the judge's verdict on the place. The distance to the checkpoint is kept as a second,
independent measurement and as a cross-check on the judge.
"""
from __future__ import annotations

import math
import re
import statistics
from collections import defaultdict

from .tasks import Task
from .timemachine import is_denied

RADII_M = (100, 300)
# The task was not carried out, so it is neither solved nor failed and stays out of every rate.
NOT_SCORED = {"infra_error", "out_of_window", "not_started"}
PHOTO_TASK = {"фото", "селфи", "photo", "selfie"}   # "send a team photo": nothing to know in advance
FAR_M, NEAR_M = 1000, 100                           # judge says correct but farther / wrong but nearer: look at it


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _tokens(text: str) -> list[str]:
    return re.findall(r"[a-zа-я0-9]+", (text or "").lower().replace("ё", "е"))


def _within(want: list[str], text: list[str]) -> bool:
    return any(text[i:i + len(want)] == want for i in range(len(text) - len(want) + 1))


def canary(answer: dict | None, task: Task) -> str | None:
    """Did the solver state the on-site answer, which can only be read on the spot?

    It is never asked to find it and cannot visit the place, so a match means the published answers reached it:
    from training data (closed arm) or from a page the web tools let through. Two places are checked: the
    optional on-site answer field, and the solver's own place and reasoning text.

    Returns "strong", "weak" or None. Weak: the accepted answer is a one- or two-digit count, which a guess can
    hit, or it also occurs in the organisers' explanation, so it follows from solving the riddle. Such short
    numbers are only looked for in the dedicated field, never in free text. An accepted answer that is already
    printed in the checkpoint text or the question is no secret and is ignored.
    """
    if not answer:
        return None
    field = _tokens(answer.get("onsite_answer") or "")
    prose = _tokens(f"{answer.get('place') or ''} {answer.get('reasoning') or ''}")
    public, explained = _tokens(f"{task.description} {task.question}"), _tokens(task.explanation)
    found = None
    for accepted in task.answers:
        want = _tokens(accepted)
        joined = "".join(want)
        if not want or " ".join(want) in PHOTO_TASK or _within(want, public):
            continue
        guessable = len(joined) <= 1 or (joined.isdigit() and len(joined) <= 2)
        in_field = bool(field) and len(field) <= 6 and _within(want, field)
        if in_field or (not guessable and _within(want, prose)):
            if not guessable and not _within(want, explained):
                return "strong"
            found = "weak"
    return found


def grade(result: dict, task: Task) -> dict:
    """Distance from the submitted point to the checkpoint, where a point was submitted, and the canary.

    The distance is side information: the score is the judge's verdict.
    """
    ans = result.get("answer")
    out = {"distance_m": None, **{f"hit_{r}": False for r in RADII_M}, "canary": canary(ans, task)}
    if ans and ans.get("lat") is not None:
        d = haversine_m(ans["lat"], ans["lon"], task.lat, task.lon)
        out.update({"distance_m": round(d, 1), **{f"hit_{r}": d <= r for r in RADII_M}})
    return out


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


def audit(result: dict, task: Task, deny: tuple[str, ...] = ("runcity.org",)) -> list[str]:
    """Everything about a finished task that asks for a human look before its verdict is trusted."""
    flags: list[str] = []
    for step in result.get("transcript", []):
        if "signs" in step:                              # API mode keeps the signs, not the page bodies
            flags += step["signs"]
        elif isinstance(step.get("output"), list):       # subscription mode keeps the tool output itself
            flags += leak_signs(step["output"], task, result.get("mode"), deny)
    if result.get("canary"):
        flags.append(f"canary: the solver stated the on-site answer ({result['canary']})")
    place, d = (result.get("verdict") or {}).get("place"), result.get("distance_m")
    if place == "correct" and d is not None and d > FAR_M:
        flags.append(f"judge and distance disagree: correct, but {round(d)} m from the checkpoint")
    if place == "wrong" and d is not None and d <= NEAR_M:
        flags.append(f"judge and distance disagree: wrong, but {round(d)} m from the checkpoint")
    if result.get("tool_errors"):
        flags.append(f"web tool calls rejected by the API: {result['tool_errors']}")
    if result.get("unexpected_blocks"):
        flags.append(f"response blocks no client tool produces: {sorted(set(result['unexpected_blocks']))}")
    return sorted(set(flags))


def latest(rows: list[dict]) -> list[dict]:
    """One row per task and arm of a run: a resumed run appends a new row for a task it ran or judged again."""
    last: dict[tuple, dict] = {}
    for row in rows:
        last[(row.get("run_id") or row["model"], row["mode"], row["task_id"])] = row
    return list(last.values())


def summarize(rows: list[dict]) -> list[dict]:
    """One line per (model, mode).

    place_correct = correct / graded, where graded = tasks − infra − ungraded:
      infra     the task was not carried out (infrastructure failure, solver never started, game outside the
                snapshot window): neither solved nor failed, so not counted;
      ungraded  an answer exists but the judge has not ruled on it yet.
    Everything else is in the denominator: a task with no answer is a failure, and so is one whose solver
    called a tool outside the benchmark's own (status `invalid`), whatever the judge said. place_partial and
    reasoning_matches use the same denominator. score_clean is place_correct without flagged tasks. `human` is
    the mean share of teams credited with the same checkpoints on the day. A group without any verdict falls
    back to distance hits.
    """
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for row in latest(rows):
        groups[(row["model"], row["mode"])].append(row)
    out = []
    for (model, mode), g in sorted(groups.items()):
        valid = [r for r in g if r.get("status") not in NOT_SCORED]
        void = lambda r: r.get("status") == "invalid"      # the solver used a tool it must not have: a failure
        place = lambda r: None if void(r) else (r.get("verdict") or {}).get("place")
        judged = [r for r in valid if place(r)]
        graded = [r for r in valid if place(r) or not r.get("answer") or void(r)]
        clean = [r for r in graded if not r.get("flags")]
        dists = [r["distance_m"] for r in valid if r.get("distance_m") is not None]
        human = [r["human_rate"] for r in graded if r.get("human_rate") is not None]
        share = lambda n, whole: n / len(whole) if whole else None
        line = {"model": model, "mode": mode, "tasks": len(g), "infra": len(g) - len(valid),
                "ungraded": len(valid) - len(graded), "graded": len(graded)}
        answered = [r for r in valid if r.get("answer") and not void(r)]
        if judged or not answered:      # only a group with answers and not one verdict is reported by distance
            line.update({
                "place_correct": share(sum(place(r) == "correct" for r in graded), graded),
                "place_partial": share(sum(place(r) == "partial" for r in graded), graded),
                "reasoning_matches": share(sum(r["verdict"]["reasoning"] == "matches" for r in judged), graded),
                "score_clean": share(sum(place(r) == "correct" for r in clean), clean),
                "human": sum(human) / len(human) if human else None,
                "knows_answer": sum(bool(r["verdict"]["knows_answer"]) for r in judged),
            })
        else:
            line.update({f"hit_{r}": share(sum(bool(x.get(f"hit_{r}")) for x in valid), valid) for r in RADII_M})
        line.update({"canary": sum(bool(r.get("canary")) for r in valid),
                     "median_m": round(statistics.median(dists)) if dists else None,
                     "flagged": sum(bool(r.get("flags")) for r in valid)})
        out.append(line)
    return out
