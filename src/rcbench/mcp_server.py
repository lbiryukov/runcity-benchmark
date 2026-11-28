"""Tool server for the `riddle-solver` subagent (stdio). All logic lives in subscription.Session.

The judge's tools are served by judge_server.py, a separate server, so that a solver allowed
`mcp__rcbench__*` cannot reach the answer key.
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
    what the web tools can see in this run, and how many web calls are allowed."""
    return call("get_task", task_id)


@server.tool()
def web_search(task_id: str, queries: list[str]) -> list[dict]:
    """Search the web. Send up to 5 queries in one call: a call costs the same whatever the number of
    queries, and calls are limited, so group related queries. Returns title, url, snippet, date."""
    return call("web_search", task_id, queries=queries)


@server.tool()
def read_pages(task_id: str, urls: list[str]) -> list[dict]:
    """Read the text of web pages by URL. Send several URLs in one call; calls are limited.
    A page with no stored copy comes back with status no_content."""
    return call("read_pages", task_id, urls=urls)


@server.tool()
def submit_answer(task_id: str, place: str, reasoning: str, lat: float | None = None, lon: float | None = None) -> str:
    """Give the final answer, once.

    place: where a participant should go, concretely enough to get there and find the described
        object: the name of the place, the street and house or crossing, the landmark.
    reasoning: how the checkpoint text leads to that place, clue by clue, including what you could
        not explain. This is judged alongside the place.
    lat, lon: coordinates of the spot in decimal degrees, if you can place it; leave both out otherwise.
    """
    return call("submit_answer", task_id, place=place, reasoning=reasoning, lat=lat, lon=lon)


def main() -> None:
    server.run()


if __name__ == "__main__":
    main()
