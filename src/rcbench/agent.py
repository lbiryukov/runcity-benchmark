"""One task, one model, one conversation.

The model gets the riddle as participants got it and must name the place by
coordinates. Its only tools are the ones built here, so what it can see of
the web is exactly what `TimeMachine` lets through.

The loop is hand-written on the Messages API (not a hosted agent) because a
benchmark has to own the tool surface and log every tool result. Server-side
refusal fallbacks are deliberately not enabled: a fallback would answer with a
different model than the one being measured, so a refusal is recorded as such.
"""
from __future__ import annotations

import json
from typing import Any

import anthropic

from .tasks import Task
from .timemachine import TimeMachine

SYSTEM = """You are solving a checkpoint riddle from Running City (Бегущий город), an urban orienteering game. \
Participants receive a text (sometimes with a photo) that encodes a place in the city, then go there and find a \
described object. Your job is the first half: work out which place the text encodes and where the described object \
stands, and report it as coordinates. You cannot visit the place, so you are not expected to answer the on-site question.

The riddles lean on wordplay, local history, street names, quotes and cultural references, mostly in Russian. \
Reason from the text itself first; use the tools to check facts and to pin down the exact spot.

When you have settled on a place, call submit_answer once with the coordinates of the described object, as precisely \
as you can place it. A best guess is better than no answer: the result is scored by distance to the real checkpoint."""

WEB_NOTE = {
    "snapshot": "The web tools show the internet as it was on {date}, before the game took place; nothing later exists there.",
    "live": "The web tools search the current internet.",
    "closed": "You have no web access in this run; rely on what you know.",
}

SEARCH_TOOL = {
    "name": "web_search",
    "description": "Search the web. Send up to 5 queries in one call: one call costs the same whatever the number of "
                   "queries, and calls are limited, so group related queries together. Returns title, url, snippet and "
                   "date for each result.",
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
                   "A page with no stored copy comes back with status no_content.",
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
            "place": {"type": "string", "description": "The place the riddle encodes: name and address"},
            "lat": {"type": "number", "description": "Latitude of the described object, decimal degrees"},
            "lon": {"type": "number", "description": "Longitude of the described object, decimal degrees"},
        },
        "required": ["place", "lat", "lon"], "additionalProperties": False,
    },
}


def task_message(task: Task, mode: str, snapshot_date: str | None) -> list[dict]:
    city = task.event_title.removeprefix("Бегущий Город").strip() or task.event
    text = (f"Game: {task.event_title} (city/event: {city}).\n"
            f"{WEB_NOTE[mode].format(date=snapshot_date)}\n\n"
            f"Checkpoint text, as given to participants:\n<checkpoint>\n{task.description}\n</checkpoint>\n\n"
            f"On site they are asked: {task.question}")
    images = [{"type": "image", "source": {"type": "url", "url": u}} for u in task.image_urls]
    return [*images, {"type": "text", "text": text}]


def run_task(task: Task, model: str, mode: str, tm: TimeMachine | None, client: Any = None,
             effort: str | None = None, max_turns: int = 14, max_searches: int = 6, max_reads: int = 4) -> dict:
    """Run one conversation. `mode` is snapshot | live | closed; `tm` is None in closed mode."""
    client = client or anthropic.Anthropic()
    tools = [SUBMIT_TOOL] if mode == "closed" else [SEARCH_TOOL, READ_TOOL, SUBMIT_TOOL]
    snapshot = tm.snapshot_as_of.date().isoformat() if tm and tm.snapshot_as_of else None
    messages: list[dict] = [{"role": "user", "content": task_message(task, mode, snapshot)}]
    extra = {"output_config": {"effort": effort}} if effort else {}
    result: dict = {"task_id": task.id, "model": model, "mode": mode, "snapshot": snapshot, "answer": None,
                    "status": "max_turns", "searches": 0, "reads": 0, "input_tokens": 0, "output_tokens": 0,
                    "transcript": []}
    nudged = False

    for _ in range(max_turns):
        try:
            resp = client.messages.create(model=model, max_tokens=16000, system=SYSTEM, tools=tools,
                                          messages=messages, **extra)
        except anthropic.APIConnectionError as e:
            result["status"], result["error"] = "error", f"connection: {e}"
            break
        except anthropic.APIStatusError as e:
            result["status"], result["error"] = "error", f"HTTP {e.status_code}: {e.message}"
            break
        result["input_tokens"] += resp.usage.input_tokens
        result["output_tokens"] += resp.usage.output_tokens

        if resp.stop_reason in ("refusal", "max_tokens"):
            result["status"] = resp.stop_reason
            break
        messages.append({"role": "assistant", "content": resp.content})
        calls = [b for b in resp.content if b.type == "tool_use"]

        if not calls:  # the model stopped talking without submitting
            if nudged:
                result["status"] = "no_answer"
                break
            nudged = True
            messages.append({"role": "user", "content": "Call submit_answer with your best guess."})
            continue

        tool_results = []
        for call in calls:
            output, is_error = _execute(call.name, call.input, tm, result, max_searches, max_reads)
            result["transcript"].append({"tool": call.name, "input": call.input, "output": output, "error": is_error})
            tool_results.append({"type": "tool_result", "tool_use_id": call.id, "is_error": is_error,
                                 "content": json.dumps(output, ensure_ascii=False)})
        if result["answer"]:
            result["status"] = "answered"
            break
        messages.append({"role": "user", "content": tool_results})
    return result


def _execute(name: str, args: dict, tm: TimeMachine | None, result: dict,
             max_searches: int, max_reads: int) -> tuple[Any, bool]:
    """Run one tool call. Returns (output, is_error); QuotaExceeded propagates and stops the run."""
    if name == "submit_answer":
        if not (-90 <= args["lat"] <= 90 and -180 <= args["lon"] <= 180):
            return "lat must be within -90..90 and lon within -180..180; submit again", True
        result["answer"] = {"place": args["place"], "lat": args["lat"], "lon": args["lon"]}
        return "recorded", False
    if tm is None:
        return f"{name} is not available in this run", True
    if name == "web_search":
        if result["searches"] >= max_searches:
            return "No search calls left. Submit your best answer.", True
        result["searches"] += 1
        return tm.search(args["queries"]), False
    if name == "read_pages":
        if result["reads"] >= max_reads:
            return "No read calls left. Submit your best answer.", True
        result["reads"] += 1
        return tm.read(args["urls"]), False
    return f"unknown tool {name}", True
