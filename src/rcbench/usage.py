"""How much of the Claude subscription's usage limits a run spent.

The orchestrating session reads the account's usage from its own `rate_limit_event`s
(`list_events` of the claude-code-remote server): each carries, for the five-hour and the
seven-day window, `utilization` (0..1) and `resetsAt` (unix time of the window's end). The
orchestrator records a snapshot at the start of the session's work on a run, after every batch
and at the end (`rcbench sub-usage`); this module keeps them in `runs/<run>/usage.jsonl` and works
out what was spent between them.

- Utilization is the account's, not the run's: anything else the account does meanwhile (another
  session, a chat) counts too. Snapshots therefore come in segments, one per session that works on
  the run; a segment starts with a `start` snapshot, and the time between segments (a pause, an
  idle night) is not counted.
- When a window ends between two snapshots (`resetsAt` changed), what was spent in the old window
  after the earlier snapshot is not seen; the new window's utilization is counted and the figure
  is marked as a lower bound. Frequent snapshots keep that gap small.
- Utilization comes in whole percent, so a short run can show 0.
"""
from __future__ import annotations

import json
from pathlib import Path

from . import manifest as M

WINDOWS = ("five_hour", "seven_day")
FILE = "usage.jsonl"


def windows(payload) -> dict:
    """The two windows from whatever the orchestrator pasted: a whole event, `rate_limit_info`, or `unifiedWindows`."""
    if isinstance(payload, str):
        payload = json.loads(payload)
    found = _find(payload)
    if found is None:
        raise ValueError("no five_hour / seven_day utilization in the input; paste a rate_limit_event's "
                         "rate_limit_info.unifiedWindows")
    out = {}
    for name in WINDOWS:
        w = found.get(name)
        if not isinstance(w, dict) or not isinstance(w.get("utilization"), (int, float)):
            raise ValueError(f"window {name} has no utilization")
        out[name] = {"utilization": float(w["utilization"]), "resets_at": w.get("resetsAt", w.get("resets_at"))}
    return out


def _find(obj):
    if isinstance(obj, dict):
        if all(isinstance(obj.get(n), dict) for n in WINDOWS):
            return obj
        for v in obj.values():
            hit = _find(v)
            if hit is not None:
                return hit
    elif isinstance(obj, list):
        for v in reversed(obj):   # a list of events: the newest is last
            hit = _find(v)
            if hit is not None:
                return hit
    return None


def record(run_dir: Path, payload, label: str = "batch", observed_at: str | None = None) -> dict:
    snap = {"at": M.now(), "observed_at": observed_at, "label": label, **windows(payload)}
    with (run_dir / FILE).open("a", encoding="utf-8") as f:
        f.write(json.dumps(snap) + "\n")
    return snap


def load(run_dir: Path) -> list[dict]:
    path = run_dir / FILE
    if not path.exists():
        return []
    return [json.loads(line) for line in path.open(encoding="utf-8") if line.strip()]


def spent(snaps: list[dict]) -> dict:
    """Per window: percentage points of that window's limit spent, and whether that is only a lower bound."""
    out = {name: {"spent_pct": 0.0, "resets": 0, "lower_bound": False} for name in WINDOWS}
    segments = 0
    for prev, cur in zip([None] + snaps[:-1], snaps):
        if prev is None or cur["label"] == "start":
            segments += 1
            continue
        for name in WINDOWS:
            a, b, s = prev[name], cur[name], out[name]
            if a["resets_at"] == b["resets_at"]:
                s["spent_pct"] += max(0.0, b["utilization"] - a["utilization"]) * 100
            else:
                s["spent_pct"] += b["utilization"] * 100
                s["resets"] += 1
                s["lower_bound"] = True
    for s in out.values():
        s["spent_pct"] = round(s["spent_pct"], 1)
    out["snapshots"], out["segments"] = len(snaps), segments
    if snaps:
        out["now"] = {name: round(snaps[-1][name]["utilization"] * 100, 1) for name in WINDOWS}
    return out


def describe(run_dir: Path) -> str | None:
    snaps = load(run_dir)
    if not snaps:
        return None
    s = spent(snaps)
    if s["snapshots"] - s["segments"] < 1:
        return f"subscription usage: 1 snapshot so far (5-hour {s['now']['five_hour']}%, weekly {s['now']['seven_day']}%)"
    part = lambda n, label: (f"{label} {'≥' if s[n]['lower_bound'] else ''}{s[n]['spent_pct']}% of the limit"  # noqa: E731
                             + (f" ({s[n]['resets']} window reset(s) in between)" if s[n]["resets"] else ""))
    return (f"subscription usage spent on the run: {part('five_hour', '5-hour')}, {part('seven_day', 'weekly')}; "
            f"now at 5-hour {s['now']['five_hour']}%, weekly {s['now']['seven_day']}% "
            f"({s['snapshots']} snapshots in {s['segments']} session(s); account-wide, so other use meanwhile counts too)")
