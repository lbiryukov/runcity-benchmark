"""Memory canary, leak audit and the summary. No model calls here: the verdict comes from the judge.

What decides a task is the judge's verdict on the place the solver named. Nothing here looks at a map:
solvers are not asked for coordinates and no distance is measured.
"""
from __future__ import annotations

import re
import statistics
from collections import defaultdict

from .guard import mentions_game
from .tasks import Task, latest_cutoff
from .timemachine import DENY, is_denied

# The task was not carried out, so it is neither solved nor failed and stays out of every rate. `declined` is a
# solver that a safety classifier of the API stopped before it answered: the request was at fault, not the model.
DECLINED = "declined"
NOT_SCORED = {"infra_error", "out_of_window", "not_started", DECLINED}
PHOTO_TASK = {"фото", "селфи", "photo", "selfie"}   # "send a team photo": nothing to know in advance
DATED_MODES = {"snapshot", "dated"}                 # arms whose web must not reach past the game
# Flags that results written by earlier versions may carry and that no longer mean anything.
RETIRED_FLAGS = ("judge and distance disagree",)


def _tokens(text: str) -> list[str]:
    return re.findall(r"[a-zа-я0-9]+", (text or "").lower().replace("ё", "е"))


def _within(want: list[str], text: list[str]) -> bool:
    return any(text[i:i + len(want)] == want for i in range(len(text) - len(want) + 1))


def clues_of(answer: dict | None) -> str:
    """The solver's account of which words of the riddle point where. Answers recorded before the field was
    renamed keep it under `reasoning`."""
    return (answer or {}).get("clues") or (answer or {}).get("reasoning") or ""


def canary(answer: dict | None, task: Task) -> str | None:
    """Did the solver state the on-site answer, which can only be read on the spot?

    It is never asked to find it and cannot visit the place, so a match means the published answers reached it:
    from training data (closed arm) or from a page the web tools let through. Two places are checked: the
    optional on-site answer field, and the solver's own place and clues text.

    Returns "strong", "weak" or None. Weak: the accepted answer is a one- or two-digit count, which a guess can
    hit, or it also occurs in the organisers' explanation, so it follows from solving the riddle. Such short
    numbers are only looked for in the dedicated field, never in free text. An accepted answer that is already
    printed in the checkpoint text or the question is no secret and is ignored.
    """
    if not answer:
        return None
    field = _tokens(answer.get("onsite_answer") or "")
    prose = _tokens(f"{answer.get('place') or ''} {clues_of(answer)}")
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
    """What the program itself can tell about an answer: the canary. The score is the judge's verdict."""
    return {"canary": canary(result.get("answer"), task)}


def leak_signs(output: list[dict], task: Task, mode: str, deny: tuple[str, ...] = DENY,
               cutoff: str | None = None) -> list[str]:
    """Signs in one tool output that the agent may have been shown the answer rather than left to solve the riddle.

    `cutoff` is the day the web was cut off at for this call; without it, the latest day allowed for the game.
    A snapshot may hold a page dated on its own day (a date carries no time zone); a dated search may not.
    `deny` is what this solver was denied. Where the organisers' site was open to it (the live arm), a page
    of that site is no breach, but it is recorded: it tells an answer looked up from an answer worked out.
    """
    signs: list[str] = []
    cutoff = cutoff or latest_cutoff(task.event_date).isoformat()
    for item in output:
        url = item.get("url") or ""
        text = f"{item.get('title') or ''} {item.get('snippet') or ''} {item.get('markdown') or ''}"
        if is_denied(url, deny) and item.get("status") != "blocked":
            signs.append(f"denied domain reached the agent: {url}")
        elif is_denied(url, DENY) and not is_denied(url, deny) and item.get("status") in (None, "ok"):
            signs.append(f"the organisers' page was shown: {url}")
        day = (item.get("date") or "")[:10]
        if mode in DATED_MODES and day and (day > cutoff if mode == "snapshot" else day >= cutoff):
            signs.append(f"page dated after the web cutoff {cutoff}: {url} ({day})")
        if mentions_game(text):
            signs.append(f"page mentions the game: {url}")
    return signs


def audit(result: dict, task: Task, deny: tuple[str, ...] = DENY) -> list[str]:
    """Everything about a finished task that asks for a human look before its verdict is trusted."""
    flags: list[str] = []
    mode = result.get("mode")
    for step in result.get("transcript", []):
        if "signs" in step:                              # the row keeps the signs, not the page bodies
            flags += step["signs"]
        elif isinstance(step.get("output"), list):       # a row from before that: the tool output itself
            flags += leak_signs(step["output"], task, mode, deny, result.get("snapshot"))
    if mode in DATED_MODES:
        # The web a solver saw must end at least a day before the game. The cutoff is checked when a run is
        # opened and again before every request; this reads what was actually recorded, per task and per call.
        limit = latest_cutoff(task.event_date).isoformat()
        used = {result.get("snapshot")} | {step.get("cutoff") for step in result.get("transcript", [])}
        for cutoff in sorted(c for c in used if c and c > limit):
            flags.append(f"the web cutoff {cutoff} is not at least one day before the game ({task.event_date})")
        if "snapshot" in result and not result["snapshot"]:
            flags.append(f"the web cutoff of this {mode} task is not recorded")
    if result.get("canary"):
        flags.append(f"canary: the solver stated the on-site answer ({result['canary']})")
    if result.get("tool_errors"):
        flags.append(f"web tool calls rejected by the API: {result['tool_errors']}")
    if result.get("unexpected_blocks"):
        flags.append(f"response blocks no client tool produces: {sorted(set(result['unexpected_blocks']))}")
    return sorted(set(flags))


def flags_of(row: dict) -> list[str]:
    """A row's flags that still stand. Rows written when distance was measured carry flags about it."""
    return [f for f in row.get("flags") or [] if not f.startswith(RETIRED_FLAGS)]


def latest(rows: list[dict]) -> list[dict]:
    """One row per task and arm of a run: a resumed run appends a new row for a task it ran or judged again."""
    last: dict[tuple, dict] = {}
    for row in rows:
        last[(row.get("run_id") or row["model"], row["mode"], row["task_id"])] = row
    return list(last.values())


def summarize(rows: list[dict]) -> list[dict]:
    """One line per (model, effort, mode).

    place_correct = correct / graded, where graded = tasks − infra − declined − ungraded:
      infra     the task was not carried out (infrastructure failure, solver never started, game outside the
                snapshot window): neither solved nor failed, so not counted;
      declined  a safety classifier of the API stopped the solver before it answered: not counted either,
                and shown apart because the cure is a change of the request, not another try;
      ungraded  an answer exists but the judge has not ruled on it yet.
    Everything else is in the denominator: a task with no answer is a failure, and so is one whose solver
    called a tool outside the benchmark's own (status `invalid`), whatever the judge said. place_partial and
    reasoning_matches use the same denominator. score_clean is place_correct without flagged tasks. `human` is
    the mean share of teams credited with the same checkpoints on the day. `median_seconds` and
    `mean_output_tokens` are what a solver spent on one riddle; output tokens include its thinking.
    """
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for row in latest(rows):
        groups[(row["model"], row.get("effort") or "", row["mode"])].append(row)
    out = []
    for (model, effort, mode), g in sorted(groups.items()):
        valid = [r for r in g if r.get("status") not in NOT_SCORED]
        void = lambda r: r.get("status") == "invalid"      # the solver used a tool it must not have: a failure
        place = lambda r: None if void(r) else (r.get("verdict") or {}).get("place")
        judged = [r for r in valid if place(r)]
        graded = [r for r in valid if place(r) or not r.get("answer") or void(r)]
        clean = [r for r in graded if not flags_of(r)]
        human = [r["human_rate"] for r in graded if r.get("human_rate") is not None]
        seconds = [r["seconds"] for r in valid if r.get("seconds") is not None]
        tokens = [r["output_tokens"] for r in valid if r.get("output_tokens")]
        share = lambda n, whole: n / len(whole) if whole else None
        out.append({
            "model": model, "effort": effort or None, "mode": mode, "tasks": len(g),
            "infra": sum(r.get("status") in NOT_SCORED - {DECLINED} for r in g),
            "declined": sum(r.get("status") == DECLINED for r in g),
            "ungraded": len(valid) - len(graded), "graded": len(graded),
            "place_correct": share(sum(place(r) == "correct" for r in graded), graded),
            "place_partial": share(sum(place(r) == "partial" for r in graded), graded),
            "reasoning_matches": share(sum(r["verdict"]["reasoning"] == "matches" for r in judged), graded),
            "score_clean": share(sum(place(r) == "correct" for r in clean), clean),
            "human": sum(human) / len(human) if human else None,
            "knows_answer": sum(bool(r["verdict"]["knows_answer"]) for r in judged),
            "canary": sum(bool(r.get("canary")) for r in valid),
            "flagged": sum(bool(flags_of(r)) for r in valid),
            # pages the leak check kept from the solvers; None where it did not run
            "withheld": sum(r["guard"]["withheld"] for r in valid if r.get("guard")) if any(r.get("guard") for r in valid) else None,
            "median_seconds": round(statistics.median(seconds)) if seconds else None,
            "mean_output_tokens": round(sum(tokens) / len(tokens)) if tokens else None,
        })
    return out
