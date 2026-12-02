"""Tool server for the `riddle-solver` subagent (stdio). All logic lives in subscription.Session.

The judge's tools are served by judge_server.py, a separate server, so that a solver allowed
`mcp__rcbench__*` cannot reach the answer key.

The server holds no notion of a current run: every call names its task id, the id names its run,
and the call is carried out in that run's directory.
"""
from __future__ import annotations

import os
import threading
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError as McpToolError
from mcp.types import CallToolResult

from .subscription import Session, ToolError, with_pictures

HOME = Path(os.environ.get("RCBENCH_HOME") or Path(__file__).resolve().parents[2])
session = Session(HOME)
# A solver's budget is counted from its own call log, so the calls of one id must not interleave. Calls of
# different ids share only the cache and the quota file, which look after themselves, and must not wait for
# each other: a web call takes seconds (the search, then the leak check), and with one lock for everything
# every solver of every run stood in one queue, down to a closed solver's get_task.
_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def lock_for(task_id: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(task_id, threading.Lock())

# What the solver reads (the server's note, the tool descriptions) is in Russian, as the tasks are.
server = MCPServer("rcbench", instructions="Инструменты для решения одной загадки «Бегущего города». Начни с get_task.")


def call(tool: str, task_id: str, **args):
    """A refusal has to reach the solver with its text; the library hides the text of any other exception."""
    with lock_for(task_id):
        try:
            return session.call(tool, task_id, **args)
        except ToolError as e:
            raise McpToolError(str(e)) from e


def get_task(task_id: str) -> CallToolResult:
    """Получить загадку по номеру задачи: текст КП, который получили участники, вопрос, который задают
    на месте, город игры, есть ли у задачи доступ в интернет и что он видит, и сколько веб-вызовов
    разрешено (поиски и чтения страниц считаются вместе)."""
    task = call("get_task", task_id)
    return with_pictures(task, session.attached())   # same thread as the call: the pictures are its own


def web_search(task_id: str, queries: list[str]) -> list[dict]:
    """Поиск в интернете. В одном вызове можно отправить до 5 запросов: вызов стоит одинаково при любом
    их числе, а число вызовов ограничено, поэтому объединяй близкие запросы. Возвращает заголовок,
    адрес, фрагмент и даты публикации и последнего обновления страницы, если они известны."""
    return call("web_search", task_id, queries=queries)


def read_pages(task_id: str, urls: list[str]) -> list[dict]:
    """Прочитать текст веб-страниц по адресам. Отправляй несколько адресов в одном вызове: число вызовов
    ограничено. Страница, которую нельзя показать, возвращается со статусом вместо текста: no_content
    (сохранённой копии нет), blocked (адрес запрещён) или not_in_your_search_results (в этой задаче
    открываются только страницы, найденные её собственным поиском, и Википедия)."""
    return call("read_pages", task_id, urls=urls)


def submit_answer(task_id: str, place: str, clues: str, onsite_answer: str = "") -> str:
    """Сдать окончательный ответ, один раз.

    place: одно место, зашифрованное в загадке, названное так, чтобы его нельзя было спутать с другим:
        название места, улица и дом или перекрёсток, ориентир.
    clues: расшифровка, коротко, обычно 3–6 предложений: какие слова текста КП на что указывают и чем
        это подтверждается, что объяснить не удалось, установлено место или это догадка. Нужен итог,
        а не ход поиска. Оценивается вместе с местом.
    onsite_answer: ответ на вопрос, который задают на месте, только если ты действительно его знаешь
        или нашёл: один ответ, без пояснений. Иначе не заполняй. В оценку он не входит, поэтому не
        угадывай.
    """
    return call("submit_answer", task_id, place=place, clues=clues, onsite_answer=onsite_answer)


TOOLS = ("get_task", "web_search", "read_pages", "submit_answer")
# A harness that cannot itself keep a tool from a solver (Codex) starts the server with the tools the solver
# may have, and the server then does not have the others at all: RCBENCH_TOOLS=get_task,submit_answer.
OFFERED = tuple(t for t in TOOLS if t in (os.environ.get("RCBENCH_TOOLS") or ",".join(TOOLS)).split(","))
for _name in OFFERED:
    server.tool()(globals()[_name])


def main() -> None:
    server.run()


if __name__ == "__main__":
    main()
