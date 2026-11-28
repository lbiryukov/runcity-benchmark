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

from .subscription import Session, ToolError

HOME = Path(os.environ.get("RCBENCH_HOME") or Path(__file__).resolve().parents[2])
session = Session(HOME)
lock = threading.Lock()  # budgets are counted from the call log, so calls must not interleave
server = MCPServer("rcbench", instructions="Tools for solving one Running City riddle. Start with get_task.")


def call(tool: str, task_id: str, **args):
    """A refusal has to reach the solver with its text; the library hides the text of any other exception."""
    with lock:
        try:
            return session.call(tool, task_id, **args)
        except ToolError as e:
            raise McpToolError(str(e)) from e


@server.tool()
def get_task(task_id: str) -> dict:
    """Get the riddle for a task id: the checkpoint text given to participants, the on-site question,
    whether there is web access for this task and what it can see, and how many web calls (searches
    and page reads together) are allowed."""
    return call("get_task", task_id)


@server.tool()
def web_search(task_id: str, queries: list[str]) -> list[dict]:
    """Search the web. Send up to 5 queries in one call: a call costs the same whatever the number of
    queries, and calls are limited, so group related queries. Returns title, url, snippet and the
    page's publication and last-update dates where known."""
    return call("web_search", task_id, queries=queries)


@server.tool()
def read_pages(task_id: str, urls: list[str]) -> list[dict]:
    """Read the text of web pages by URL. Send several URLs in one call; calls are limited.
    A page that cannot be shown comes back with a status instead of text: no_content (no stored
    copy), blocked, or not_in_your_search_results (this task only opens pages its searches found,
    and Wikipedia)."""
    return call("read_pages", task_id, urls=urls)


@server.tool()
def submit_answer(task_id: str, place: str, reasoning: str, onsite_answer: str = "") -> str:
    """Give the final answer, once.

    place: the one place the riddle encodes, named so that it cannot be confused with another: the
        name of the place, the street and house or crossing, the landmark.
    reasoning: how the checkpoint text leads to that place, clue by clue, including what you could
        not explain. Say plainly whether you identified the place or are submitting a guess. This is
        judged alongside the place.
    onsite_answer: the answer to the on-site question, only if you actually know it or found it: the
        answer alone, no explanation. Leave it out otherwise. It is not part of the score, so do not guess.
    """
    return call("submit_answer", task_id, place=place, reasoning=reasoning, onsite_answer=onsite_answer)


TOOLS = ("get_task", "web_search", "read_pages", "submit_answer")


def main() -> None:
    server.run()


if __name__ == "__main__":
    main()
