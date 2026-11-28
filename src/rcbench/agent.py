"""One task, one model, one conversation.

The model gets the riddle as participants got it and must name the place it encodes. Its only tools are the
ones built here, so what it can see of the web is exactly what `TimeMachine` lets through: the request carries
no server-side tool (no hosted web search, web fetch or code execution), and `_client_tools_only` refuses to
send one.

The loop is hand-written on the Messages API (not a hosted agent) because a benchmark has to own the tool
surface and log every tool result. Server-side refusal fallbacks are deliberately not enabled: a fallback would
answer with a different model than the one being measured, so a refusal is recorded as such.

The conversation is kept as plain JSON and written to `state_path` after every completed turn. That file is
both the full prompt log (system prompt, tool definitions, every message in both directions) and the point a
resumed run continues from.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import anthropic

from . import grade as G
from .errors import ContextOverflow, InfraError, call_claude
from .tasks import Task
from .timemachine import TimeMachine, ToolError

SYSTEM = """You are solving a checkpoint riddle from Running City (Бегущий город), an urban orienteering game. \
Participants receive a text (sometimes with a picture) that encodes a place in the city, then go there and find a described object. Your job \
is the first half: work out which place the text encodes. You cannot visit the place, so you are not expected to \
answer the on-site question.

The riddles lean on wordplay, local history, street names, quotes and cultural references, mostly in Russian. \
Reason from the text itself first; use the tools to check facts and to pin down the exact spot.

When you have settled on a place, call submit_answer once. A separate judge compares the place and your account \
with the organisers' own explanation. The riddle counts as solved only if you identified one specific place (the \
street, building, monument or park), so name it unambiguously and say how the text leads to it, clue by clue. A \
description of what the place should be like, or the riddle's own words rearranged or rephrased into a name that \
you could not tie to a real spot, gives the riddle back instead of solving it and is scored as unsolved; so is a \
list of candidates. Keep working until you can name the place and say where it is; if you cannot, submit your best \
candidate and say plainly that it is a guess."""

WEB_NOTE = {
    "snapshot": "The web tools show the internet as it was on {date}, before the game took place; nothing later "
                "exists there. You have at most {calls} web tool calls for this checkpoint, web_search and "
                "read_pages together.",
    "dated": "web_search returns only pages published before {date}; the game was played later. read_pages opens "
             "only pages that your own searches returned, so search for a page before you read it; Wikipedia is "
             "the exception, any of its pages can be read by address. You have at most "
             "{calls} web tool calls for this checkpoint, web_search and read_pages together.",
    "live": "The web tools search the current internet. You have at most {calls} web tool calls for this "
            "checkpoint, web_search and read_pages together.",
    "closed": "You have no web access in this run; rely on what you know.",
}

SEARCH_TOOL = {
    "name": "web_search",
    "description": "Search the web. Send up to 5 queries in one call: one call costs the same whatever the number of "
                   "queries, and calls are limited, so group related queries together. Returns title, url, snippet and "
                   "the publication and last-update dates for each result, and how many web tool calls you have left.",
    "strict": True,
    "input_schema": {
        "type": "object",
        "properties": {"queries": {"type": "array", "items": {"type": "string"},
                                   "description": "1 to 5 search queries, in any language"}},
        "required": ["queries"], "additionalProperties": False,
    },
}
READ_TOOL = {
    "name": "read_pages",
    "description": "Read the text of web pages by URL. Send several URLs in one call; calls are limited. "
                   "A page that cannot be shown comes back with a status instead of text: no_content (no stored "
                   "copy), blocked, or not_in_your_search_results (in a run that only opens pages its searches found, "
                   "and Wikipedia).",
    "strict": True,
    "input_schema": {
        "type": "object",
        "properties": {"urls": {"type": "array", "items": {"type": "string"}, "description": "Page URLs"}},
        "required": ["urls"], "additionalProperties": False,
    },
}
SUBMIT_TOOL = {
    "name": "submit_answer",
    "description": "Give the final answer. Call it once, when you have decided.",
    "strict": True,
    "input_schema": {
        "type": "object",
        "properties": {
            "place": {"type": "string", "description": "The one place the riddle encodes: its name and address"},
            "reasoning": {"type": "string",
                          "description": "How the riddle text leads to this place, clue by clue, including what you could "
                                         "not explain, and whether you identified the place or are submitting a guess"},
            "onsite_answer": {"type": "string",
                              "description": "The answer to the on-site question, only if you actually know it or found "
                                             "it: the answer alone, no explanation. Otherwise an empty string. It is not "
                                             "part of the score, so do not guess."},
        },
        "required": ["place", "reasoning", "onsite_answer"], "additionalProperties": False,
    },
}
WEB_TOOLS = ("web_search", "read_pages")
MODEL_BLOCKS = {"text", "thinking", "redacted_thinking", "tool_use"}   # all a client-tools-only request can return
FINAL = {"answered", "no_answer", "refusal", "max_tokens", "max_turns", "context_overflow"}


def tools_for(mode: str) -> list[dict]:
    return _client_tools_only([SUBMIT_TOOL] if mode == "closed" else [SEARCH_TOOL, READ_TOOL, SUBMIT_TOOL])


def _client_tools_only(tools: list[dict]) -> list[dict]:
    """Server tools are declared with a `type` and no schema; the agent must never be handed one."""
    for tool in tools:
        if "type" in tool or "input_schema" not in tool:
            raise ValueError(f"{tool.get('name')}: only tools executed by this harness may be given to the agent")
    return tools


def task_message(task: Task, mode: str, snapshot_date: str | None, max_requests: int) -> list[dict]:
    city = task.event_title.removeprefix("Бегущий Город").strip() or task.event
    text = (f"Game: {task.event_title} (city/event: {city}).\n"
            f"{WEB_NOTE[mode].format(date=snapshot_date, calls=max_requests)}\n\n"
            f"Checkpoint text, as given to participants:\n<checkpoint>\n{task.description}\n</checkpoint>\n\n"
            f"On site they are asked: {task.question}")
    images = [{"type": "image", "source": {"type": "url", "url": u}} for u in task.image_urls]
    return [*images, {"type": "text", "text": text}]


def _dump(block: Any) -> dict:
    """A response block as the JSON the SDK itself would send back, so it can be stored and replayed unchanged."""
    if hasattr(block, "model_dump"):
        return block.model_dump(mode="json", by_alias=True, exclude_unset=True)
    return dict(vars(block))


def _save(path: Path | None, state: dict) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)   # a crash mid-write leaves the previous turn's file intact


def run_task(task: Task, model: str, mode: str, tm: TimeMachine | None, client: Any = None,
             effort: str | None = None, max_requests: int = 100, max_turns: int | None = None,
             state_path: Path | None = None) -> dict:
    """Run one conversation, or continue the one stored at `state_path`.

    `mode` is snapshot | dated | live | closed; `tm` is None in closed mode. `max_requests` caps web_search and read_pages
    calls together. Returns the result; status `infra_error` means the task was cut short by a failure that is
    not the model's and can be continued later. `PauseRun` propagates.
    """
    client = client or anthropic.Anthropic()
    tools = tools_for(mode)
    max_turns = max_turns or max_requests + 20
    snapshot = None      # the day the web is cut off at, for the two arms that have one
    if tm and tm.snapshot_as_of:
        snapshot = tm.snapshot_as_of.date().isoformat()
    elif tm and getattr(tm, "published_before", None):
        snapshot = tm.published_before.isoformat()
    request = {"model": model, "max_tokens": 16000, "system": SYSTEM, "tools": tools, "effort": effort}
    state = json.loads(state_path.read_text(encoding="utf-8")) if state_path and state_path.exists() else None
    if state and state["request"] != request:
        state = None                      # the prompt or the model changed: the old conversation is not this task
    if state and state["done"]:
        return state["result"]            # finished before the crash, only the results row was lost
    if state is None:
        state = {"task_id": task.id, "request": request, "done": False, "nudged": False,
                 "messages": [{"role": "user", "content": task_message(task, mode, snapshot, max_requests)}],
                 "result": {"task_id": task.id, "model": model, "effort": effort, "mode": mode, "snapshot": snapshot,
                            "answer": None, "status": "running", "turns": 0, "searches": 0, "reads": 0, "cache_hits": 0,
                            "tool_errors": 0, "seconds": 0.0, "input_tokens": 0, "output_tokens": 0,
                            "cache_read_tokens": 0, "cache_write_tokens": 0, "unexpected_blocks": [], "transcript": []}}
        _save(state_path, state)
    messages, result = state["messages"], state["result"]
    extra = {"output_config": {"effort": effort}} if effort else {}

    clock = time.monotonic()

    def spent() -> None:
        """Add the time since the last mark to the task's total: model turns and tool calls, across resumes."""
        nonlocal clock
        now = time.monotonic()
        result["seconds"] = round(result.get("seconds", 0.0) + now - clock, 1)
        clock = now

    def finish(status: str, **more) -> dict:
        spent()
        result.update(status=status, **more)
        state["done"] = True
        _save(state_path, state)
        return result

    def interrupted(error: Exception) -> dict:
        # The file still holds the last completed turn; only the returned copy says the task was cut short.
        return {**result, "status": "infra_error", "error": str(error)}

    while result["turns"] < max_turns:
        spent()
        try:
            resp = call_claude(client, model=model, max_tokens=request["max_tokens"], system=SYSTEM, tools=tools,
                               messages=messages, cache_control={"type": "ephemeral"}, **extra)
        except InfraError as e:
            return interrupted(e)
        except ContextOverflow as e:
            return finish("context_overflow", error=str(e))
        result["turns"] += 1
        usage = resp.usage
        result["input_tokens"] += usage.input_tokens
        result["output_tokens"] += usage.output_tokens
        result["cache_read_tokens"] += getattr(usage, "cache_read_input_tokens", 0) or 0
        result["cache_write_tokens"] += getattr(usage, "cache_creation_input_tokens", 0) or 0

        content = [_dump(b) for b in resp.content]
        result["unexpected_blocks"] += sorted({b["type"] for b in content} - MODEL_BLOCKS)
        messages.append({"role": "assistant", "content": content})
        if resp.stop_reason in ("refusal", "max_tokens"):
            return finish(resp.stop_reason)
        calls = [b for b in content if b["type"] == "tool_use"]

        if not calls:  # the model stopped talking without submitting
            if state["nudged"]:
                return finish("no_answer")
            state["nudged"] = True
            messages.append({"role": "user", "content": "Call submit_answer with your best guess."})
            _save(state_path, state)
            continue

        tool_results = []
        for call in calls:
            try:
                step, content_for_model = _execute(call["name"], call["input"], tm, task, result, max_requests)
            except InfraError as e:
                return interrupted(e)
            result["transcript"].append(step)
            tool_results.append({"type": "tool_result", "tool_use_id": call["id"], "is_error": step["error"],
                                 "content": content_for_model})
        if result["answer"]:
            return finish("answered")
        messages.append({"role": "user", "content": tool_results})
        _save(state_path, state)
    return finish("max_turns")


def _execute(name: str, args: dict, tm: TimeMachine | None, task: Task, result: dict,
             max_requests: int) -> tuple[dict, str]:
    """Run one tool call. Returns (transcript step, text for the model).

    The step keeps what the audit needs (urls, dates, leak signs); the full tool output lives once, in the
    conversation. InfraError and PauseRun propagate.
    """
    step: dict = {"tool": name, "input": args, "error": False}

    def fail(message: str) -> tuple[dict, str]:
        step.update(error=True, message=message)
        return step, message

    if name == "submit_answer":
        if not str(args.get("place", "")).strip() or not str(args.get("reasoning", "")).strip():
            return fail("Both place and reasoning are needed; submit again.")
        result["answer"] = {k: args.get(k, "") for k in ("place", "reasoning", "onsite_answer")}
        return step, "recorded"
    if name not in WEB_TOOLS:
        return fail(f"unknown tool {name}")
    if tm is None:
        return fail(f"{name} is not available in this run")
    if result["searches"] + result["reads"] >= max_requests:
        return fail("No web tool calls left. Submit your best answer.")
    counter = "searches" if name == "web_search" else "reads"
    result[counter] += 1
    try:
        if name == "web_search":
            output = tm.search(args["queries"])
        elif getattr(tm, "published_before", None):   # dated arm: only pages this task's own searches returned
            found = {r["url"] for s in result["transcript"] if s["tool"] == "web_search" and not s["error"]
                     for r in s.get("results", [])}
            output = tm.read(args["urls"], only=found)
        else:
            output = tm.read(args["urls"])
    except (ToolError, ValueError) as e:      # this request was rejected; the web is still there
        result["tool_errors"] += 1
        return fail(f"request failed: {e}")
    cached = getattr(tm, "last_from_cache", None)
    result["cache_hits"] += bool(cached)
    if getattr(tm, "cutoff", None):
        step["cutoff"] = tm.cutoff.isoformat()            # what the request was actually limited to
    step.update(cached=cached,
                results=[{k: item.get(k) for k in ("url", "title", "date", "last_updated", "status")
                          if item.get(k) is not None} for item in output],
                signs=G.leak_signs(output, task, result["mode"], getattr(tm, "deny", ("runcity.org",)),
                                   step.get("cutoff")))
    left = max_requests - result["searches"] - result["reads"]
    return step, json.dumps({"web_calls_left": left, "results": output}, ensure_ascii=False)
