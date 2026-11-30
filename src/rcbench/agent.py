"""One task, one model, one conversation.

The model gets the riddle as participants got it and must name the place it encodes. Its only tools are the
ones built here, so what it can see of the web is exactly what `TimeMachine` lets through: the request carries
no server-side tool (no hosted web search, web fetch or code execution), and `_client_tools_only` refuses to
send one.

The loop is hand-written on the Messages API (not a hosted agent) because a benchmark has to own the tool
surface and log every tool result. Server-side refusal fallbacks are deliberately not enabled: a fallback would
answer with a different model than the one being measured, so a refusal is recorded as such. A refusal that
names a category is a safety classifier of the API stopping the request; it is recorded as `declined` and is
not scored. Nothing here asks the model for its reasoning: the documentation names a `reasoning` field in a
tool input as what brings the `reasoning_extraction` classifier down on a request, so the answer has `clues`.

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

# Everything the model reads from this harness is in Russian, as the tasks are: the instructions, the tool
# descriptions, the notes and refusals of the tools. The names of tools and their fields stay as they are.
SYSTEM = """Ты разгадываешь загадку контрольного пункта (КП) игры «Бегущий город» — городского ориентирования. \
Участники получают текст (иногда с картинкой), в котором зашифровано место в городе, идут туда и находят описанный \
объект. Твоя часть — первая половина: понять, какое место зашифровано в тексте. Побывать на месте ты не можешь, \
поэтому ответа на вопрос, который задают на месте, от тебя не ждут.

В задании назван город, где проходит игра. Загаданное место находится в этом городе или в его ближайших \
окрестностях: ищи его там и называй место именно этого города. Одноимённое место в другом городе ответом не является.

Загадки строятся на игре слов, местной истории, названиях улиц, цитатах и культурных отсылках, чаще всего \
по-русски. Сначала исходи из самого текста; инструментами проверяй факты и уточняй место.

Когда определишься с местом, один раз вызови submit_answer. Отдельный судья сравнит место и расшифровку с \
объяснением организаторов. Загадка считается решённой, только если ты установил одно конкретное, реально \
существующее место (улицу, здание, памятник, парк), поэтому назови его однозначно и коротко объясни, какие слова \
текста на него указывают. Описание того, каким должно быть место, или слова самой загадки, переставленные \
либо переформулированные в название, которое ты не смог привязать к реальной точке, — это пересказ загадки, а не \
решение, и оценивается как нерешённая загадка; так же оценивается список вариантов. Работай, пока не сможешь \
назвать место и сказать, где оно; если не получилось, сдай лучший вариант и прямо напиши, что это догадка."""

WEB_NOTE = {
    "snapshot": "Веб-инструменты показывают интернет таким, каким он был {date}, до игры; ничего более позднего "
                "там нет. На этот КП у тебя не больше {calls} веб-вызовов, web_search и read_pages вместе.",
    "dated": "web_search возвращает только страницы, опубликованные раньше {date}; игра прошла позже. read_pages "
             "открывает только страницы, которые вернул твой собственный поиск, поэтому сначала найди страницу, "
             "потом читай. Исключение — Википедия: её страницы открываются по адресу. На этот КП у тебя не больше "
             "{calls} веб-вызовов, web_search и read_pages вместе.",
    "live": "Веб-инструменты работают с сегодняшним интернетом. На этот КП у тебя не больше {calls} веб-вызовов, "
            "web_search и read_pages вместе.",
    "closed": "В этом прогоне у тебя нет доступа в интернет; опирайся на то, что знаешь.",
}

SEARCH_TOOL = {
    "name": "web_search",
    "description": "Поиск в интернете. В одном вызове можно отправить до 5 запросов: вызов стоит одинаково при любом "
                   "их числе, а число вызовов ограничено, поэтому объединяй близкие запросы. Возвращает для каждого "
                   "результата заголовок, адрес, фрагмент и даты публикации и последнего обновления, а также число "
                   "оставшихся веб-вызовов.",
    "strict": True,
    "input_schema": {
        "type": "object",
        "properties": {"queries": {"type": "array", "items": {"type": "string"},
                                   "description": "От 1 до 5 поисковых запросов, на любом языке"}},
        "required": ["queries"], "additionalProperties": False,
    },
}
READ_TOOL = {
    "name": "read_pages",
    "description": "Прочитать текст веб-страниц по адресам. Отправляй несколько адресов в одном вызове: число вызовов "
                   "ограничено. Страница, которую нельзя показать, возвращается со статусом вместо текста: "
                   "no_content (сохранённой копии нет), blocked (адрес запрещён) или not_in_your_search_results "
                   "(в прогоне, где открываются только страницы, найденные собственным поиском, и Википедия).",
    "strict": True,
    "input_schema": {
        "type": "object",
        "properties": {"urls": {"type": "array", "items": {"type": "string"}, "description": "Адреса страниц"}},
        "required": ["urls"], "additionalProperties": False,
    },
}
SUBMIT_TOOL = {
    "name": "submit_answer",
    "description": "Сдать окончательный ответ. Вызови один раз, когда определишься.",
    "strict": True,
    "input_schema": {
        "type": "object",
        "properties": {
            "place": {"type": "string", "description": "Одно место, зашифрованное в загадке: его название и адрес"},
            "clues": {"type": "string",
                      "description": "Расшифровка, коротко, обычно 3–6 предложений: какие слова текста на что "
                                     "указывают и чем это подтверждается, что объяснить не удалось, установлено "
                                     "место или это догадка. Нужен итог, а не ход поиска."},
            "onsite_answer": {"type": "string",
                              "description": "Ответ на вопрос, который задают на месте, только если ты действительно "
                                             "его знаешь или нашёл: один ответ, без пояснений. Иначе пустая строка. В "
                                             "оценку он не входит, поэтому не угадывай."},
        },
        "required": ["place", "clues", "onsite_answer"], "additionalProperties": False,
    },
}
NUDGE = "Вызови submit_answer с лучшим вариантом, какой у тебя есть."
WEB_TOOLS = ("web_search", "read_pages")
MODEL_BLOCKS = {"text", "thinking", "redacted_thinking", "tool_use"}   # all a client-tools-only request can return
FINAL = {"answered", "no_answer", "refusal", G.DECLINED, "max_tokens", "max_turns", "context_overflow"}


def tools_for(mode: str) -> list[dict]:
    return _client_tools_only([SUBMIT_TOOL] if mode == "closed" else [SEARCH_TOOL, READ_TOOL, SUBMIT_TOOL])


def _client_tools_only(tools: list[dict]) -> list[dict]:
    """Server tools are declared with a `type` and no schema; the agent must never be handed one."""
    for tool in tools:
        if "type" in tool or "input_schema" not in tool:
            raise ValueError(f"{tool.get('name')}: only tools executed by this harness may be given to the agent")
    return tools


def task_message(task: Task, mode: str, snapshot_date: str | None, max_requests: int) -> list[dict]:
    text = (f"Игра: {task.event_title}. Город: {task.city}.\n"
            f"{WEB_NOTE[mode].format(date=snapshot_date, calls=max_requests)}\n\n"
            f"Текст КП, как его получили участники:\n<checkpoint>\n{task.description}\n</checkpoint>\n\n"
            f"На месте участников спрашивают: {task.question}")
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
             state_path: Path | None = None, screen: Any = None) -> dict:
    """Run one conversation, or continue the one stored at `state_path`.

    `mode` is snapshot | dated | live | closed; `tm` is None in closed mode. `max_requests` caps web_search and read_pages
    calls together. Returns the result; status `infra_error` means the task was cut short by a failure that is
    not the model's and can be continued later. `PauseRun` propagates. `screen(tool, output)` is the leak
    check: it returns what of a web tool's output the model may see, and a report for the transcript.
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
        if resp.stop_reason == "refusal":
            category = _refusal_category(resp)
            if category:       # a classifier stopped the request: the request was at fault, not the model
                return finish(G.DECLINED, declined={"category": category},
                              error=f"stopped by a safety classifier: {category}")
            return finish("refusal")
        if resp.stop_reason == "max_tokens":
            return finish("max_tokens")
        calls = [b for b in content if b["type"] == "tool_use"]

        if not calls:  # the model stopped talking without submitting
            if state["nudged"]:
                return finish("no_answer")
            state["nudged"] = True
            messages.append({"role": "user", "content": NUDGE})
            _save(state_path, state)
            continue

        tool_results = []
        for call in calls:
            try:
                step, content_for_model = _execute(call["name"], call["input"], tm, task, result, max_requests, screen)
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


def _refusal_category(resp: Any) -> str | None:
    """The policy area a classifier named when it stopped the response; None when the refusal names none."""
    details = getattr(resp, "stop_details", None)
    category = details.get("category") if isinstance(details, dict) else getattr(details, "category", None)
    return category or None


def _execute(name: str, args: dict, tm: TimeMachine | None, task: Task, result: dict,
             max_requests: int, screen: Any = None) -> tuple[dict, str]:
    """Run one tool call. Returns (transcript step, text for the model).

    The step keeps what the audit needs (urls, dates, leak signs); the full tool output lives once, in the
    conversation. InfraError and PauseRun propagate.
    """
    step: dict = {"tool": name, "input": args, "error": False}

    def fail(message: str) -> tuple[dict, str]:
        step.update(error=True, message=message)
        return step, message

    if name == "submit_answer":
        if not str(args.get("place", "")).strip() or not str(args.get("clues", "")).strip():
            return fail("Нужны и place, и clues; сдай ответ ещё раз.")
        result["answer"] = {k: args.get(k, "") for k in ("place", "clues", "onsite_answer")}
        return step, "recorded"
    if name not in WEB_TOOLS:
        return fail(f"неизвестный инструмент {name}")
    if tm is None:
        return fail(f"в этом прогоне {name} недоступен")
    if result["searches"] + result["reads"] >= max_requests:
        return fail("Веб-вызовы закончились. Сдай лучший ответ, какой можешь.")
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
        return fail(f"запрос не выполнен: {e}")
    cached = getattr(tm, "last_from_cache", None)
    if screen is not None:
        output, report = screen(name, output)
        step["guard"] = {**{k: report[k] for k in ("mode", "checked", "cached", "calls") if k in report},
                         "withheld": report["withheld"]}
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
