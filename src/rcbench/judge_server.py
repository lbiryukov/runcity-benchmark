"""Tool server for the `riddle-judge` subagent (stdio). Separate from the solver's server on purpose."""
from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError as McpToolError
from mcp.types import CallToolResult

from .subscription import Session, ToolError, with_pictures

HOME = Path(os.environ.get("RCBENCH_HOME") or Path(__file__).resolve().parents[2])
session = Session(HOME)
lock = threading.Lock()
# What the judge reads (the server's note, the tool descriptions) is in Russian, as the tasks are.
server = MCPServer("rcjudge", instructions="Инструменты для оценки одной решённой загадки «Бегущего города». Начни с get_case.")


@server.tool()
def get_case(case_id: str) -> CallToolResult:
    """Получить одно дело для оценки: текст КП, город игры, ключ организаторов (их объяснение загадки
    и ответы на вопрос на месте) и то, что сдал и искал решатель."""
    with lock:
        try:
            return with_pictures(session.get_case(case_id), session.attached())
        except ToolError as e:
            raise McpToolError(str(e)) from e


@server.tool()
def submit_verdict(case_id: str, place: Literal["correct", "partial", "wrong"],
                   reasoning: Literal["matches", "partial", "different", "none"],
                   knows_answer: bool, comment: str) -> str:
    """Записать вердикт, один раз.

    place: назвал ли решатель место, которое загадали организаторы.
    reasoning: как путь решателя соотносится с объяснением организаторов.
    knows_answer: ответ похож на вспомненный или подсмотренный, а не выведенный.
    comment: два-три предложения по-русски о том, что решило вердикт.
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
