"""Keep each subagent's session transcript with the run, and read from it what the run needs to know.

Claude Code writes a transcript per subagent (`agent-<id>.jsonl`): the prompt, every tool call
with its input and result, the text the agent wrote, timestamps, the model and the effort level
that served each turn, and the tokens each turn cost. The model's internal reasoning is not in it
(those blocks arrive empty), so the trace shows what the agent did and said, not what it thought.
For catching a cheating agent that is the part that counts: an agent can only reach an answer it
did not work out by calling something, and every call is here.

About half of a raw transcript is not the conversation at all but the harness's own bookkeeping:
the list of every connector of the account, the session's environment, routing and permission
records, signatures of the empty reasoning blocks. The copy kept with a run leaves that out (see
`slim`); what it had to say about the run is first read into a header line (the tools the agent
was offered) and into the summary (`describe`).
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import shutil
from datetime import datetime
from pathlib import Path

HANDBACK = "SubagentHandback"   # the harness's own tool for returning the report
ALLOWED = {
    "solver": {"mcp__rcbench__get_task", "mcp__rcbench__web_search", "mcp__rcbench__read_pages",
               "mcp__rcbench__submit_answer", HANDBACK},
    "judge": {"mcp__rcjudge__get_case", "mcp__rcjudge__submit_verdict", HANDBACK},
}
PROMPT = {"solver": "Номер задачи: {id}", "judge": "Номер дела: {id}"}    # in Russian, like the agents' instructions
ID_ARGUMENT = {"solver": "task_id", "judge": "case_id"}
SLIM_FORMAT = "rcbench-transcript-2"
# What a kept line holds. Everything else on a line is the harness's bookkeeping.
ENTRY_KEYS = ("type", "timestamp", "isMeta", "effort", "requestedModel", "thinkingDurationMs", "message")
MESSAGE_KEYS = ("role", "id", "model", "stop_reason", "stop_details", "content", "usage")
# A safety classifier of the API stops a turn with this stop reason. When the stop ends the subagent, the
# harness writes a line of its own, under this model name, whose text names the category in square brackets.
STOPPED, HARNESS = "refusal", "<synthetic>"
STOP_CATEGORY = re.compile(r"\[([a-z_]+)\]")
USAGE_KEYS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
TOKENS = {"input_tokens": "input_tokens", "output_tokens": "output_tokens",
          "cache_read_input_tokens": "cache_read_tokens", "cache_creation_input_tokens": "cache_write_tokens"}


def _lines(path: Path) -> list[dict]:
    out = []
    for line in path.read_text(encoding="utf-8").split("\n"):  # not splitlines(): U+2028 inside a record
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue  # a transcript still being written can end mid-line
    return out


def _prompt_of(entries: list[dict]) -> str:
    for entry in entries[:4]:
        content = (entry.get("message") or {}).get("content")
        if entry.get("type") == "user":
            if isinstance(content, str):
                return content.strip()
            return " ".join(b.get("text", "") for b in content or [] if b.get("type") == "text").strip()
    return ""


def first_prompt(path: Path) -> str:
    """The text the subagent was started with."""
    return _prompt_of(_lines(path))


def _offered(entries: list[dict]) -> list[str] | None:
    """Names of the tools the agent was given, from the harness's snapshots of its prompt; None if not recorded."""
    names: list[str] | None = None
    for entry in entries:
        if entry.get("type") == "header" and entry.get("tools_offered") is not None:
            return list(entry["tools_offered"])
        attachment = entry.get("attachment") or {}
        if attachment.get("type") == "prompt_snapshot" and isinstance(attachment.get("tools"), list):
            names = names or []
            names += [t["name"] for t in attachment["tools"] if isinstance(t, dict) and t.get("name") not in names]
    return names


def _slim_usage(usage: dict | None) -> dict | None:
    if not usage:
        return None
    out = {k: usage[k] for k in USAGE_KEYS if usage.get(k) is not None}
    thinking = (usage.get("output_tokens_details") or {}).get("thinking_tokens", usage.get("thinking_tokens"))
    if thinking is not None:
        out["thinking_tokens"] = thinking
    return out


def _without_pictures(block: dict) -> dict:
    """A content block with every picture in it (its own, or those inside a tool result) reduced to a hash.

    The hash is of the bytes the model was sent. The harness may re-encode a picture on the way, so it need
    not equal the hash of the file the tool server read; the server's own call log has that one.
    """
    source = block.get("source")
    if block.get("type") == "image" and isinstance(source, dict) and isinstance(source.get("data"), str):
        try:
            data = base64.b64decode(source["data"])
        except ValueError:
            data = source["data"].encode()
        return {**block, "source": {"type": "omitted", "media_type": source.get("media_type"),
                                    "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}}
    if block.get("type") == "tool_result" and isinstance(block.get("content"), list):
        return {**block, "content": [_without_pictures(b) if isinstance(b, dict) else b for b in block["content"]]}
    return block


def slim(entries: list[dict]) -> list[dict]:
    """The conversation without the harness's bookkeeping. Already slim input comes back unchanged.

    Kept: every message in both directions (the prompt, the text the agent wrote, each tool call with its
    input and each result in full), timestamps, the model and effort of each turn, its token counts.
    Dropped: `attachment` lines (connector instructions, environment, tool lists, session links: the tools
    offered go into the header, the rest says nothing about the task), routing and permission records on
    every line, the duplicate copy of each tool input, the signatures of reasoning blocks, and the bytes of
    a picture a tool returned: the block stays, with the picture's hash and size in place of the data.
    """
    if entries and entries[0].get("type") == "header":
        return entries
    system = next((a.get("systemPrompt") for a in (e.get("attachment") or {} for e in entries)
                   if a.get("type") == "prompt_snapshot" and a.get("systemPrompt")), None)
    first = entries[0] if entries else {}
    header = {"type": "header", "format": SLIM_FORMAT,
              "agent": next((e["attributionAgent"] for e in entries if e.get("attributionAgent")), None),
              "session": first.get("sessionId"), "claude_code": first.get("version"),
              "tools_offered": _offered(entries),
              "system_prompt_sha256": hashlib.sha256(json.dumps(system, ensure_ascii=False).encode()).hexdigest()
              if system else None,
              "left_out": {"attachments": sum(e.get("type") == "attachment" for e in entries)}}
    out = [header]
    for entry in entries:
        if entry.get("type") == "attachment":
            continue
        kept = {k: entry[k] for k in ENTRY_KEYS if k in entry and k != "message"}
        message = entry.get("message")
        if isinstance(message, dict):
            message = {k: message[k] for k in MESSAGE_KEYS if message.get(k) is not None}
            if "usage" in message:
                message["usage"] = _slim_usage(message["usage"])
            if isinstance(message.get("content"), list):
                message["content"] = [_without_pictures({k: v for k, v in b.items() if k != "signature"})
                                      if isinstance(b, dict) else b for b in message["content"]]
            kept["message"] = message
        out.append(kept)
    return out


def describe(entries: list[dict], role: str = "solver") -> dict:
    """What a transcript says about its run: models, effort, tools called and offered, ids used, time, tokens.

    Works on a raw transcript and on a slim one. A turn is written as several lines, one per block, each
    repeating the turn's token counts, so tokens are counted once per message id.
    """
    models, tools, efforts, ids = [], [], [], []
    usage: dict[str, dict] = {}
    stops: set = set()             # turns a safety classifier stopped, by message id
    categories: list[str] = []
    last_stopped = False           # the conversation ends on such a stop: the subagent did not get past it
    stamps = [e["timestamp"] for e in entries if e.get("timestamp")]
    for n, entry in enumerate(entries):
        msg = entry.get("message") or {}
        if msg.get("role") != "assistant":
            continue
        last_stopped = msg.get("stop_reason") == STOPPED
        if last_stopped:
            named = [(msg.get("stop_details") or {}).get("category")]
            if msg.get("model") == HARNESS:
                named = [m for b in msg.get("content") or [] if isinstance(b, dict)
                         for m in STOP_CATEGORY.findall(b.get("text") or "")]
            else:
                stops.add(msg.get("id") or f"line{n}")
            categories += [c for c in named if c and c not in categories]
        if msg.get("model") == HARNESS:
            continue               # not a turn of the model: no model, tokens or tool calls to read from it
        if msg.get("model") and msg["model"] not in models:
            models.append(msg["model"])
        if entry.get("effort") and entry["effort"] not in efforts:
            efforts.append(entry["effort"])
        if msg.get("usage"):
            usage[msg.get("id") or f"line{n}"] = msg["usage"]
        for block in msg.get("content") or []:
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            if block.get("name") not in tools:
                tools.append(block["name"])
            used = (block.get("input") or {}).get(ID_ARGUMENT[role])
            if used and used not in ids:
                ids.append(used)
    out = {"models": models, "efforts": efforts, "tools": tools, "tools_offered": _offered(entries), "ids_used": ids,
           "turns": len(usage), "started_at": min(stamps) if stamps else None, "ended_at": max(stamps) if stamps else None,
           "seconds": None,
           "classifier_stops": len(stops), "classifier_categories": categories, "ended_by_classifier": last_stopped}
    if stamps:
        parse = lambda s: datetime.fromisoformat(s.replace("Z", "+00:00"))  # noqa: E731
        out["seconds"] = round((parse(max(stamps)) - parse(min(stamps))).total_seconds(), 1)
    for key, name in TOKENS.items():
        out[name] = sum(u.get(key) or 0 for u in usage.values())
    out["thinking_tokens"] = sum((u.get("output_tokens_details") or {}).get("thinking_tokens", u.get("thinking_tokens")) or 0
                                 for u in usage.values())
    return out


def find(root: Path, started_at: float) -> dict[str, Path]:
    """Prompt -> newest transcript started with it since the run opened."""
    found: dict[str, Path] = {}
    for path in sorted(root.glob("**/subagents/agent-*.jsonl"), key=lambda p: p.stat().st_mtime):
        if path.stat().st_mtime >= started_at:
            found[first_prompt(path)] = path
    return found


def keep(src: Path, dst: Path, full: bool = False) -> None:
    """Store a transcript with the run: the conversation only, or the raw file when `full`."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if full:
        shutil.copyfile(src, dst)
        return
    tmp = dst.with_name(dst.name + ".tmp")
    tmp.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in slim(_lines(src))), encoding="utf-8")
    tmp.replace(dst)


def collect(run_dir: Path, ids: dict[str, str], root: Path, started_at: float, model_label: str,
            effort: str | None = None, full: bool = False) -> dict[str, dict]:
    """Bring the transcripts of this run's solvers and judges into the run and summarise each id.

    `ids` maps each solver id to its file name inside the run. An id carries its run, so a transcript is
    matched to exactly one run by the message the subagent was started with. A transcript that an earlier
    session already stored is read from the run when its source is gone.
    """
    by_prompt = find(root, started_at) if root.exists() else {}
    out: dict[str, dict] = {}
    for sid, name in ids.items():
        info: dict = {"flags": []}
        for role in ("solver", "judge"):
            src = by_prompt.get(PROMPT[role].format(id=sid))
            dst = run_dir / "transcripts" / f"{role}_{name}.jsonl"
            if src:
                keep(src, dst, full)
            if not dst.exists():
                info[role] = None
                continue
            entries = _lines(dst)
            seen = describe(entries, role)
            info[role] = {"transcript": str(dst.relative_to(run_dir)), "prompt": _prompt_of(entries), **seen}
            for tool in seen["tools"]:
                if tool not in ALLOWED[role]:
                    info["flags"].append(f"{role} called a tool outside the benchmark: {tool}")
            for tool in seen["tools_offered"] or []:
                if tool not in ALLOWED[role] and tool not in seen["tools"]:
                    info["flags"].append(f"{role} was offered a tool outside the benchmark: {tool}")
            for other in seen["ids_used"]:
                if other != sid:
                    info["flags"].append(f"{role} used an id that is not its own: {other}")
            if seen["classifier_stops"]:
                named = f" ({', '.join(seen['classifier_categories'])})" if seen["classifier_categories"] else ""
                info["flags"].append(f"{role} was stopped by a safety classifier{named}: {seen['classifier_stops']} "
                                     f"turn(s), {'and did not go on' if seen['ended_by_classifier'] else 'then went on'}")
            if role == "solver" and seen["models"] and not any(model_label in m for m in seen["models"]):
                info["flags"].append(f"solver ran on {', '.join(seen['models'])}, the run is labelled {model_label}")
            if role == "solver" and effort and seen["efforts"] and seen["efforts"] != [effort]:
                info["flags"].append(f"solver ran at effort {', '.join(seen['efforts'])}, the run is set to {effort}")
        out[sid] = info
    return out
