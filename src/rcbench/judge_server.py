"""Tool server for the `riddle-judge` subagent (stdio). Separate from the solver's server on purpose."""
from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError as McpToolError

from .subscription import Session, ToolError

HOME = Path(os.environ.get("RCBENCH_HOME") or Path(__file__).resolve().parents[2])
session = Session(HOME)
lock = threading.Lock()
server = MCPServer("rcjudge", instructions="Tools for judging one solved Running City riddle. Start with get_case.")


@server.tool()
def get_case(case_id: str) -> dict:
    """Get one case to judge: the checkpoint text, the organisers' key (their explanation of the riddle
    and the on-site answers), and what the solver submitted and searched for."""
    with lock:
        try:
            return session.get_case(case_id)
        except ToolError as e:
            raise McpToolError(str(e)) from e


@server.tool()
def submit_verdict(case_id: str, place: Literal["correct", "partial", "wrong"],
                   reasoning: Literal["matches", "partial", "different", "none"],
                   knows_answer: bool, comment: str) -> str:
    """Record the verdict, once.

    place: did the solver name the place the organisers encoded.
    reasoning: how the solver's path compares with the organisers' explanation.
    knows_answer: the answer looks recalled or looked up rather than worked out.
    comment: two or three sentences in Russian on what decided the verdict.
    """
    with lock:
        try:
            return session.submit_verdict(case_id, place, reasoning, knows_answer, comment)
        except ToolError as e:
            raise McpToolError(str(e)) from e


TOOLS = ("get_case", "submit_verdict")


def main() -> None:
    server.run()


if __name__ == "__main__":
    main()
