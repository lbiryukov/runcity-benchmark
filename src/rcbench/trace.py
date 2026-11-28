"""Keep each subagent's session transcript with the run, and check it for tools it should not have.

Claude Code writes a transcript per subagent (`agent-<id>.jsonl`): the prompt, every tool call
with its input and result, the text the agent wrote, timestamps and the model that served each
turn. The model's internal reasoning is not in it (those blocks arrive empty), so the trace shows
what the agent did and said, not what it thought. For catching a cheating agent that is the part
that counts: an agent can only reach an answer it did not work out by calling something, and every
call is here.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

HANDBACK = "SubagentHandback"   # the harness's own tool for returning the report
ALLOWED = {
    "solver": {"mcp__rcbench__get_task", "mcp__rcbench__web_search", "mcp__rcbench__read_pages",
               "mcp__rcbench__submit_answer", HANDBACK},
    "judge": {"mcp__rcjudge__get_case", "mcp__rcjudge__submit_verdict", HANDBACK},
}
PROMPT = {"solver": "Task id: {id}", "judge": "Case id: {id}"}


def _lines(path: Path) -> list[dict]:
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue  # a transcript still being written can end mid-line
    return out


def first_prompt(path: Path) -> str:
    """The text the subagent was started with."""
    for entry in _lines(path)[:3]:
        content = (entry.get("message") or {}).get("content")
        if entry.get("type") == "user":
            if isinstance(content, str):
                return content.strip()
            return " ".join(b.get("text", "") for b in content or [] if b.get("type") == "text").strip()
    return ""


def describe(path: Path) -> dict:
    """Models that served the transcript and the tools it called, in order of first use."""
    models, tools = [], []
    for entry in _lines(path):
        msg = entry.get("message") or {}
        if msg.get("role") != "assistant":
            continue
        if msg.get("model") and msg["model"] not in models:
            models.append(msg["model"])
        for block in msg.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") not in tools:
                tools.append(block["name"])
    return {"models": models, "tools": tools}


def find(root: Path, started_at: float) -> dict[str, Path]:
    """Prompt -> newest transcript started with it since the run opened."""
    found: dict[str, Path] = {}
    for path in sorted(root.glob("**/subagents/agent-*.jsonl"), key=lambda p: p.stat().st_mtime):
        if path.stat().st_mtime >= started_at:
            found[first_prompt(path)] = path
    return found


def collect(run_dir: Path, ids: list[str], root: Path, started_at: float, model_label: str) -> dict[str, dict]:
    """Copy the transcripts of this run's solvers and judges into the run and summarise each id."""
    by_prompt = find(root, started_at) if root.exists() else {}
    out: dict[str, dict] = {}
    for sid in ids:
        info: dict = {"flags": []}
        for role in ("solver", "judge"):
            src = by_prompt.get(PROMPT[role].format(id=sid))
            if not src:
                info[role] = None
                continue
            dst = run_dir / "transcripts" / f"{role}_{sid.replace('/', '_')}.jsonl"
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dst)
            seen = describe(dst)
            info[role] = {"transcript": str(dst.relative_to(run_dir)), "prompt": first_prompt(dst), **seen}
            for tool in seen["tools"]:
                if tool not in ALLOWED[role]:
                    info["flags"].append(f"{role} called a tool outside the benchmark: {tool}")
            if role == "solver" and seen["models"] and not any(model_label in m for m in seen["models"]):
                info["flags"].append(f"solver ran on {', '.join(seen['models'])}, the run is labelled {model_label}")
        out[sid] = info
    return out
