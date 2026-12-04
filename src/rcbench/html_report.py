"""One self-contained HTML page over one or more runs: a run filter, solved share by model and arm, a heatmap of
the weakest model a riddle needed against the teams' success, and every riddle with each model's verdicts and their cards.

With `game` the page is about that one game: no filter, no `live` arm, the arms named in words, and, where the game
has graded categories (`LEVELS`), every riddle carries the easiest category it is on: the bars are grouped by it,
the heatmap is filtered by it and the table shows it.

The page holds what the judge saw, the organisers' key included, so it is as private as `runs/` itself.
"""
from __future__ import annotations

import base64
import io
import json
import re
from pathlib import Path

from . import images

from .grade import DECLINED, NOT_SCORED, clues_of, latest
from .tasks import load_tasks

# Model families, each ordered weakest first. That order is what "the weakest model that solved a riddle" means,
# and it exists only inside a family: nothing says in advance how a model of one vendor ranks against another's.
MODEL_RANK = {"haiku": 1, "sonnet": 2, "opus": 3, "fable": 4}        # Claude
GPT_TIERS = ("luna", "terra", "sol", "astra")                        # OpenAI's tiers, cheapest first
GPT = re.compile(r"gpt-(\d+(?:\.\d+)*)(?:-([a-z]+))?")
FAMILY_ORDER = ("Claude", "GPT")
ARM_ORDER = ["closed", "snapshot", "dated", "live"]
# A game's categories that grade its riddles, easiest first: (route slug on runcity.org, name on the page).
# A riddle is given the easiest of them it is on, so the groups do not overlap.
LEVELS = {"2026": [("sphynx-light", "Sphinx Light"), ("sphynx-middle", "Sphinx Middle"), ("sphynx-pro", "Sphinx Pro")]}
# Names of the riddle categories whose teams' results the page of one game compares with the models.
ROUTE_NAMES = {"sphynx-light": "Сфинкс-Лайт", "sphynx-middle": "Сфинкс-Мидл", "sphynx-pro": "Сфинкс-Про",
               "bronevik-pro": "Броневик-Про", "lion-extra": "Лев-Экстра"}
# A riddle's pictures go into the page of one game scaled down, so the page stays small enough to send by mail.
THUMB_SIDE = 720
THUMB_QUALITY = 72


def model_key(label: str) -> str:
    """'claude-sonnet-5-5', 'Sonnet', 'sonnet' → 'sonnet'; anything else is kept as given, lower-cased."""
    low = (label or "").lower()
    return next((m for m in MODEL_RANK if m in low), low)


def model_info(key: str) -> dict:
    """Family, names and place in the family of a model key: 'gpt-6.2-sol' is GPT-6.2 Sol of the GPT family,
    after every Luna and Terra and after an earlier Sol."""
    if key in MODEL_RANK:
        return {"family": "Claude", "label": key.title(), "short": key.title(), "name": key.title(), "series": "Claude",
                "rank": [MODEL_RANK[key]]}
    gpt = GPT.fullmatch(key)
    if gpt:
        version, tier = gpt.group(1), gpt.group(2) or ""
        name = f"{version} {tier.title()}".strip()
        return {"family": "GPT", "label": f"GPT-{name}", "short": name,
                # a narrow column is labelled in two lines: the tier, and under it the series it belongs to
                "name": tier.title() or f"GPT-{version}", "series": f"GPT-{version}" if tier else "",
                "rank": [GPT_TIERS.index(tier) if tier in GPT_TIERS else len(GPT_TIERS), *map(int, version.split("."))]}
    return {"family": "Другие", "label": key, "short": key, "name": key, "series": "", "rank": []}


def _model_order(key: str) -> tuple:
    info = model_info(key)
    family = FAMILY_ORDER.index(info["family"]) if info["family"] in FAMILY_ORDER else len(FAMILY_ORDER)
    return family, info["rank"], key


def _blocks(path: Path):
    """(role, block) for every content block of a saved subagent transcript."""
    if not path.is_file():
        return
    for line in path.open(encoding="utf-8"):
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        item = (entry.get("event") or {}).get("item") if isinstance(entry.get("event"), dict) else None
        if isinstance(item, dict) and item.get("type") == "agent_message" and entry["event"].get("type") == "item.completed":
            yield "assistant", {"type": "text", "text": item.get("text") or ""}      # a Codex solver's transcript
        message = entry.get("message") or {}
        content = message.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict):
                    yield message.get("role") or entry.get("type"), block


def _result_text(block: dict) -> str:
    content = block.get("content")
    if isinstance(content, list):
        return "".join(c.get("text", "") for c in content if isinstance(c, dict))
    return content if isinstance(content, str) else ""


def _agent_notes(path: Path) -> tuple[list[str], dict]:
    """What a subagent wrote in the open (text blocks and its hand-back) and the first tool result it got.

    Thinking is not kept in readable form in these transcripts, so it cannot be shown."""
    notes, first = [], None
    for role, block in _blocks(path):
        if role == "assistant" and block.get("type") == "text" and block.get("text", "").strip():
            notes.append(block["text"].strip())
        elif role == "assistant" and block.get("type") == "tool_use" and block.get("name") == "SubagentHandback":
            message = (block.get("input") or {}).get("message")
            if message:
                notes.append(message.strip())
        elif first is None and block.get("type") == "tool_result":
            first = _result_value(block)
    return notes, first or {}


def _result_value(block: dict) -> dict:
    """The JSON a tool returned. A result with a picture has more blocks than the JSON: the picture, and a
    note the harness adds about where it kept a copy; the JSON is then the first text block that parses."""
    content = block.get("content")
    parts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"] \
        if isinstance(content, list) else []
    for text in (_result_text(block), *parts):
        try:
            value = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(value, dict):
            return value
    return {}


def _web_calls(transcript: list[dict]) -> list[dict]:
    """The solver's web calls from the run's call log: queries searched and pages read, in order."""
    calls = []
    for call in transcript or []:
        tool, given = call.get("tool"), call.get("input") or {}
        if tool == "web_search":
            calls.append({"kind": "search", "items": list(given.get("queries") or [])})
        elif tool == "read_pages":
            calls.append({"kind": "read", "items": list(given.get("urls") or [])})
    return calls


def _outcome(row: dict) -> str:
    """correct / partial / wrong as scored by `grade.summarize`; infra, declined and ungraded stay out of the share."""
    if row.get("status") == DECLINED:
        return "declined"
    if row.get("status") in NOT_SCORED:
        return "infra"
    if row.get("status") == "invalid" or not row.get("answer"):
        return "wrong"
    return (row.get("verdict") or {}).get("place") or "ungraded"


def _cp_order(task_id: str):
    game, _, cp = task_id.partition("/")
    number = re.sub(r"\D", "", cp)
    return game, int(number) if number else 0, cp


def _thumbnail(path: Path) -> str:
    """A stored picture as a small JPEG data address for the page."""
    from PIL import Image

    with Image.open(path) as img:
        img = img.convert("RGB")
        img.thumbnail((THUMB_SIDE, THUMB_SIDE), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=THUMB_QUALITY, optimize=True)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _single(game: str, tasks: dict, tasks_file: Path, home: Path = Path(".")) -> dict:
    """Give every riddle of the game its routes, its level and its pictures, from the game's task file and the
    copies in `data/images/`; the page's header."""
    if not tasks_file.is_file():
        raise FileNotFoundError(f"{tasks_file}: the page of one game takes the riddles' categories from its task file")
    known = {t.id: t for t in load_tasks(tasks_file)}
    names = LEVELS.get(game, [])
    for task in tasks.values():
        task["routes"] = list(known[task["id"]].routes) if task["id"] in known else []
        task["level"] = next((name for slug, name in names if slug in task["routes"]), None)
        stored = images.of_task(home, known[task["id"]]) if task["id"] in known else None
        if stored:
            task["pictures"] = [_thumbnail(home / p["file"]) for p in stored]
    first = next(iter(known.values()), None)
    teams = _teams(game, tasks, home)
    title = first.event_title if first else game
    if first and first.city and first.city.lower() not in title.lower():
        title = f"{title}, {first.city}"
    out = {"game": game, "title": title, "levels": [name for _, name in names],
           "date": first.event_date if first else None}
    if teams:
        out["teams"] = teams
    return out


def _teams(game: str, tasks: dict, home: Path) -> list[dict]:
    """The teams in the standings of the game's riddle categories (`rcbench teams`), each with the riddles of the
    page it was not credited with: [{route, name, tasks: [riddle ids on the route], teams: [...]}], or []."""
    path = home / "data" / "teams" / f"{game}.json"
    if not path.is_file():
        return []
    order = list(ROUTE_NAMES)
    out = []
    for route, teams in sorted(json.loads(path.read_text(encoding="utf-8")).items(),
                               key=lambda kv: (order.index(kv[0]) if kv[0] in order else 99, kv[0])):
        on = [t["id"] for t in tasks.values() if route in t.get("routes", [])]
        ranked = [t for t in teams if t.get("place") is not None]
        if not on or not ranked:
            continue
        bonus = sorted({f"{game}/cp{cp}" for t in teams for cp in t.get("missed_bonus", [])}, key=_cp_order)
        out.append({"route": route, "name": ROUTE_NAMES.get(route, route), "tasks": sorted(on, key=_cp_order), "bonus": bonus,
                    "teams": [{"team": t["team"], "place": t["place"], "members": t.get("members"),
                               "missed": [f"{game}/cp{cp}" for cp in t.get("missed", []) + t.get("missed_bonus", [])]}
                              for t in ranked]})
    return out


def collect(run_dirs: list[Path], game: str | None = None, tasks_dir: Path = Path("data/tasks"),
            home: Path = Path(".")) -> dict:
    runs, results, tasks = [], [], {}
    for run_dir in run_dirs:
        manifest_path, results_path = run_dir / "run.json", run_dir / "results.jsonl"
        if not results_path.is_file():
            continue
        manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.is_file() else {}
        rows = latest([json.loads(line) for line in results_path.open(encoding="utf-8") if line.strip()])
        if game:
            rows = [r for r in rows if r["task_id"].partition("/")[0] == game and r["mode"] != "live"]
            if not rows:
                continue
        run_id = manifest.get("run_id") or run_dir.name
        model = model_key(manifest.get("model") or (rows[0]["model"] if rows else ""))
        games = sorted({r["task_id"].partition("/")[0] for r in rows})
        runs.append({"id": run_id, "model": model, "effort": manifest.get("effort"), "games": games,
                     "arms": [a for a in manifest.get("arms") or sorted({r["mode"] for r in rows})
                              if not (game and a == "live")],
                     "created": manifest.get("created_at"), "status": manifest.get("status"), "n": len(rows)})
        for row in rows:
            trace = row.get("trace") or {}
            solver_notes, _ = _agent_notes(run_dir / ((trace.get("solver") or {}).get("transcript") or "-"))
            judge_notes, case = _agent_notes(run_dir / ((trace.get("judge") or {}).get("transcript") or "-"))
            given = next((c.get("output") for c in row.get("transcript") or []
                          if c.get("tool") == "get_task" and isinstance(c.get("output"), dict)), {}) or {}
            task = tasks.setdefault(row["task_id"], {"id": row["task_id"]})
            for field, value in (("game", given.get("game") or case.get("game")),
                                 ("text", given.get("checkpoint_text") or case.get("checkpoint_text")),
                                 ("question", given.get("on_site_question") or case.get("on_site_question")),
                                 ("key", case.get("key")), ("human", row.get("human_rate")),
                                 ("taken", row.get("human_taken")), ("teams", row.get("human_teams"))):
                if value is not None and task.get(field) is None:
                    task[field] = value
            answer, verdict = row.get("answer") or {}, row.get("verdict") or {}
            results.append({
                "run": run_id, "model": model, "arm": row["mode"], "task": row["task_id"],
                "game": row["task_id"].partition("/")[0],
                "status": row.get("status"), "outcome": _outcome(row),
                "place": answer.get("place"), "reasoning": clues_of(answer) or None,
                "onsite": answer.get("onsite_answer") or None,
                "v_reasoning": verdict.get("reasoning"), "knows": verdict.get("knows_answer"),
                "comment": verdict.get("comment"), "error": row.get("error"),
                "exhausted": (row.get("exhausted") or {}).get("stops"),
                "web": _web_calls(row.get("transcript")), "solver_notes": solver_notes, "judge_notes": judge_notes,
                "seconds": row.get("seconds"), "output_tokens": row.get("output_tokens"),
                "effort": row.get("effort") or manifest.get("effort"),
                "canary": row.get("canary"), "flags": row.get("flags") or [],
                "withheld": (row.get("guard") or {}).get("withheld"),
            })
    arms = sorted({r["arm"] for r in results}, key=lambda a: (ARM_ORDER.index(a) if a in ARM_ORDER else 99, a))
    models = sorted({r["model"] for r in results}, key=_model_order)       # by family, weakest first in each
    games = sorted({r["game"] for r in results})
    titles = {g: next((t["game"] for t in tasks.values() if t["id"].partition("/")[0] == g and t.get("game")), g)
              for g in games}
    # Oldest first: the page takes the last run as the newest one.
    runs.sort(key=lambda r: (r.get("created") or "", r["id"]))
    data = {"runs": runs, "results": results, "arms": arms, "models": models,
            "games": [{"id": g, "title": titles[g]} for g in games],
            "model_info": {m: model_info(m) for m in models},
            "tasks": [tasks[t] for t in sorted(tasks, key=_cp_order)]}
    if game:
        data["single"] = _single(game, tasks, tasks_dir / f"{game}.jsonl", home)
    return data


SITE = "https://www.runcity.org/ru/events"


def public(data: dict) -> dict:
    """The page of one game for publishing: no riddle's text, picture, on-site question or key, and nothing the
    solvers or the judge wrote (an answer names the place); each riddle links to its route page on runcity.org,
    where the authors published it. Outcomes, counts and costs stay."""
    single = data.get("single")
    if not single:
        raise ValueError("a public page is made of one game only (--game)")
    game, slugs = single["game"], [slug for slug, _ in LEVELS.get(single["game"], [])]
    tasks = []
    for t in data["tasks"]:
        route = next((r for r in slugs if r in t.get("routes", [])), (t.get("routes") or [None])[0])
        cp = t["id"].partition("/")[2]
        tasks.append({k: t[k] for k in ("id", "game", "human", "taken", "teams", "routes", "level") if k in t} |
                     {"url": f"{SITE}/{game}/routes/{route}/#{cp}" if route else f"{SITE}/{game}/routes/",
                      "pics": len(t.get("pictures") or [])})
    results = []
    for r in data["results"]:
        keep = {k: r[k] for k in ("run", "model", "arm", "task", "game", "status", "outcome", "v_reasoning", "knows",
                                  "exhausted", "seconds", "output_tokens", "effort", "withheld")}
        keep |= {"searches": sum(len(c["items"]) for c in r["web"] if c["kind"] == "search"),
                 "reads": sum(len(c["items"]) for c in r["web"] if c["kind"] == "read"),
                 "canary": bool(r.get("canary")), "flags": len(r.get("flags") or []), "failed": bool(r.get("error"))}
        results.append(keep)
    return {**data, "tasks": tasks, "results": results,
            "single": {**single, "public": {"site": f"{SITE}/{game}/", "results": f"{SITE}/{game}/result/"}}}


def render(data: dict) -> str:
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    return TEMPLATE.replace("/*DATA*/", payload)


def build(run_dirs: list[Path], out: Path, game: str | None = None, tasks_dir: Path = Path("data/tasks"),
          home: Path = Path("."), publish: bool = False) -> dict:
    data = collect(run_dirs, game, tasks_dir, home)
    if publish:
        data = public(data)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(data), encoding="utf-8")
    return data


TEMPLATE = r"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Бенчмарк Бегущего города</title>
<style>
:root {
  color-scheme: light;
  --page: #f9f9f9; --surface: #ffffff; --ink: #191919; --ink-2: #666666; --grid: #e7e7e7; --axis: #c2c2c2;
  --ring: rgba(11,11,11,0.10); --wash: rgba(11,11,11,0.04); --accent: #257de0;
  --arm-closed: #257de0; --arm-snapshot: #f47230; --arm-dated: #00b894; --arm-live: #f2a600;
  --good: #0aac23; --warn: #fbb315; --bad: #dc3c3d; --none: #c2c2c2; --good-ink: #006c10; --canary: #7c4ddb;
  --seq-lo: #cce3fd; --seq-hi: #1757ac; --on-lo: #191919; --on-hi: #ffffff;
  --net-off: #1757ac; --net-on: #f47230;
}
@media (prefers-color-scheme: dark) {
  :root:where(:not([data-theme="light"])) {
    color-scheme: dark;
    --page: #0b0b0b; --surface: #191919; --ink: #efefef; --ink-2: #9c9c9c; --grid: #303030; --axis: #474747;
    --ring: rgba(255,255,255,0.10); --wash: rgba(255,255,255,0.05); --accent: #338ced;
    --arm-closed: #338ced; --arm-snapshot: #e76624; --arm-dated: #00a888; --arm-live: #d28e05;
    --none: #474747; --good-ink: #53c556; --canary: #a98bf5;
    --seq-lo: #0f4a96; --seq-hi: #9dc8f7; --on-lo: #efefef; --on-hi: #0b0b0b;
    --net-off: #2a6fc4; --net-on: #e76624;
  }
}
:root[data-theme="dark"] {
  color-scheme: dark;
  --page: #0b0b0b; --surface: #191919; --ink: #efefef; --ink-2: #9c9c9c; --grid: #303030; --axis: #474747;
  --ring: rgba(255,255,255,0.10); --wash: rgba(255,255,255,0.05); --accent: #338ced;
  --arm-closed: #338ced; --arm-snapshot: #e76624; --arm-dated: #00a888; --arm-live: #d28e05;
  --none: #474747; --good-ink: #53c556; --canary: #a98bf5;
  --seq-lo: #0f4a96; --seq-hi: #9dc8f7; --on-lo: #efefef; --on-hi: #0b0b0b;
  --net-off: #2a6fc4; --net-on: #e76624;
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--page); color: var(--ink);
       font: 14px/1.45 system-ui, -apple-system, "Segoe UI", sans-serif; }
main { max-width: 1240px; margin: 0 auto; padding: 24px 16px 64px; }
h1 { font-size: 22px; margin: 0 0 4px; }
h2 { font-size: 16px; margin: 0 0 4px; }
.sub { color: var(--ink-2); margin: 0 0 12px; font-size: 13px; }
.card { background: var(--surface); border: 1px solid var(--ring); border-radius: 12px; padding: 16px; margin-top: 16px; }
.filters { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.chip { display: inline-flex; gap: 6px; align-items: center; border: 1px solid var(--ring); border-radius: 999px;
        padding: 4px 10px; cursor: pointer; user-select: none; background: var(--surface); font-size: 13px; }
.chip input { margin: 0; accent-color: var(--accent); }
.chip small { color: var(--ink-2); }
.btn { border: 1px solid var(--ring); background: var(--surface); color: var(--ink); border-radius: 8px;
       padding: 4px 10px; cursor: pointer; font: inherit; font-size: 13px; }
.btn:hover, .chip:hover { background: var(--wash); }
[hidden] { display: none !important; }
.note { margin: 10px 0 0; }
.seg { display: inline-flex; border: 1px solid var(--ring); border-radius: 8px; overflow: hidden; }
.seg button { border: 0; background: transparent; color: var(--ink); padding: 4px 12px; cursor: pointer; font: inherit; font-size: 13px; }
.seg button[aria-pressed="true"] { background: var(--accent); color: #fff; }
.row { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; flex-wrap: wrap; }
.legend { display: flex; gap: 14px; flex-wrap: wrap; font-size: 13px; color: var(--ink-2); margin: 6px 0; }
.legend i { display: inline-block; width: 10px; height: 10px; border-radius: 3px; margin-right: 5px; vertical-align: -1px; }
.legend i.mark { width: 18px; height: 4px; border-radius: 2px; vertical-align: 3px; }
svg { display: block; width: 100%; max-width: 860px; min-width: 560px; height: auto; overflow: visible; }
svg text { fill: var(--ink-2); font-size: 12px; font-variant-numeric: tabular-nums; }
svg .val { fill: var(--ink); font-size: 12px; }
.tip { position: fixed; pointer-events: none; z-index: 20; background: var(--surface); color: var(--ink);
       border: 1px solid var(--ring); border-radius: 8px; padding: 8px 10px; font-size: 12px; max-width: 320px;
       box-shadow: 0 4px 16px rgba(0,0,0,.15); display: none; }
.tip b { font-weight: 600; }
.empty { color: var(--ink-2); padding: 24px 0; text-align: center; }
.cell { cursor: pointer; outline: none; }
.cell text { font-weight: 600; pointer-events: none; }
.cell:hover rect, .cell:focus-visible rect, .cell[aria-expanded="true"] rect { stroke: var(--ink); stroke-width: 2; }
.pop { position: absolute; z-index: 15; display: none; flex-direction: column; width: min(420px, calc(100vw - 16px));
       max-height: 380px; background: var(--surface); color: var(--ink); border: 1px solid var(--ring);
       border-radius: 12px; box-shadow: 0 8px 28px rgba(0,0,0,.18); }
.pop.open { display: flex; }
.pop-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; padding: 10px 12px 8px;
            border-bottom: 1px solid var(--grid); font-size: 13px; }
.pop-list { overflow-y: auto; padding: 4px; }
.pop-item { display: block; width: 100%; text-align: left; border: 0; background: transparent; color: inherit;
            font: inherit; font-size: 13px; padding: 8px; border-radius: 8px; cursor: pointer; }
.pop-item:hover, .pop-item:focus-visible { background: var(--wash); outline: none; }
.pop-item .line { display: flex; justify-content: space-between; gap: 12px; }
.pop-item .go { color: var(--accent); white-space: nowrap; }
.pop-item .txt { display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; margin: 2px 0; }
.pop-item .muted { font-size: 12px; }
.tablewrap { overflow-x: auto; }
/* the header of the table of riddles, repeated at the top of the window once the real one has scrolled away */
.headfix { position: fixed; top: 0; z-index: 5; overflow: hidden; display: none; background: var(--surface);
  box-shadow: 0 2px 6px rgba(0, 0, 0, .12); }
.headfix table { table-layout: fixed; }
.headfix th { position: static; }
table { border-collapse: collapse; width: 100%; font-size: 13px; }
th, td { border-bottom: 1px solid var(--grid); padding: 6px 8px; vertical-align: top; text-align: left; }
th { color: var(--ink-2); font-weight: 500; white-space: nowrap; position: sticky; top: 0; background: var(--surface); }
th.sortable { cursor: pointer; }
th.model { text-align: center; border-left: 1px solid var(--grid); }
th.arm, td.marks { text-align: center; }
td.marks.first, th.arm.first { border-left: 1px solid var(--grid); }
td.num { font-variant-numeric: tabular-nums; white-space: nowrap; }
td.text { min-width: 280px; max-width: 520px; }
td.text .q { color: var(--ink-2); font-size: 12px; margin-top: 4px; }
.pics { display: flex; gap: 6px; flex-wrap: wrap; margin-top: 6px; }
.pics img { max-height: 120px; max-width: 220px; border-radius: 6px; border: 1px solid var(--grid); cursor: zoom-in; background: #fff; }
.dlg-body .pics img { max-height: 360px; max-width: 100%; }
.route { margin-top: 18px; }
.route h3 { font-size: 15px; margin: 0 0 4px; }
ul.beat { margin: 4px 0 0; padding-left: 20px; font-size: 13.5px; }
p.total { font-size: 14px; margin: 8px 0 0; }
img.full { display: block; max-width: 100%; margin: 0 auto; border-radius: 6px; background: #fff; }
td.cp { white-space: nowrap; color: var(--ink-2); }
td.lvl { white-space: nowrap; }
table.words th.arm { white-space: normal; min-width: 76px; line-height: 1.25; }
/* many models: the columns of marks stand closer, so that the table still fits the page */
table.dense th.arm { min-width: 54px; font-size: 11px; padding: 6px 2px; }
table.dense th.model { white-space: normal; line-height: 1.25; padding: 6px 3px; }
table.dense td.marks { padding: 6px 2px; }
table.dense td.text { min-width: 200px; }
.switches { display: flex; gap: 8px; flex-wrap: wrap; justify-content: flex-end; }
[hidden] { display: none !important; }
tr.hl td { background: var(--wash); }
.clamp { display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden; cursor: pointer; }
.clamp.open { -webkit-line-clamp: unset; }
.mark { display: inline-flex; align-items: center; justify-content: center; width: 24px; height: 24px; border-radius: 6px;
        border: 0; cursor: pointer; font-size: 14px; font-weight: 700; margin: 1px; color: #fff; padding: 0; }
.mark.correct { background: var(--good); }
.mark.partial { background: var(--warn); color: #0b0b0b; }
.mark.wrong { background: transparent; color: var(--bad); box-shadow: inset 0 0 0 1.5px var(--bad); }
.mark.infra, .mark.declined, .mark.ungraded { background: transparent; color: var(--ink-2); box-shadow: inset 0 0 0 1.5px var(--none); }
.mark:focus-visible { outline: 2px solid var(--accent); outline-offset: 1px; }
.mark.canary { position: relative; }
.mark.canary::after, .dot-canary { content: ""; width: 9px; height: 9px; border-radius: 50%; background: var(--canary);
                                   border: 1.5px solid var(--surface); }
.mark.canary::after { position: absolute; top: -4px; right: -4px; }
.dot-canary { display: inline-block; vertical-align: -1px; }
.canary-list { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; }
.dash { color: var(--none); }
.bar { display: inline-block; height: 6px; border-radius: 3px; background: var(--accent); vertical-align: middle; margin-right: 6px; }
dialog { border: 1px solid var(--ring); border-radius: 14px; padding: 0; width: min(860px, calc(100vw - 32px));
         max-height: calc(100vh - 48px); background: var(--surface); color: var(--ink); }
dialog::backdrop { background: rgba(0,0,0,.45); }
.dlg-head .btn { align-self: flex-start; }
.dlg-head { position: sticky; top: 0; background: var(--surface); padding: 14px 18px 10px; border-bottom: 1px solid var(--grid);
            display: flex; justify-content: space-between; gap: 12px; z-index: 1; }
.dlg-body { padding: 4px 18px 20px; }
.dlg-body h3 { font-size: 13px; text-transform: uppercase; letter-spacing: .04em; color: var(--ink-2); margin: 18px 0 6px; }
.pre { white-space: pre-wrap; overflow-wrap: anywhere; }
.badges { display: flex; gap: 6px; flex-wrap: wrap; margin-top: 6px; }
.badge { border-radius: 999px; padding: 2px 9px; font-size: 12px; border: 1px solid var(--ring); }
.badge.correct { background: var(--good); color: #fff; border-color: transparent; }
.badge.partial { background: var(--warn); color: #0b0b0b; border-color: transparent; }
.badge.wrong { color: var(--bad); border-color: var(--bad); }
.answer { font-size: 15px; font-weight: 600; }
ol.web { margin: 0; padding-left: 22px; }
ol.web li { margin: 2px 0; overflow-wrap: anywhere; }
ol.web li.read { color: var(--ink-2); }
.note { border-left: 3px solid var(--grid); padding: 2px 0 2px 10px; margin: 6px 0; }
details summary { cursor: pointer; color: var(--accent); }
.muted { color: var(--ink-2); }
.credits p { margin: 0 0 8px; } .credits p:last-child { margin-bottom: 0; }
a.riddle { white-space: nowrap; }
.stats { display: flex; gap: 16px; flex-wrap: wrap; color: var(--ink-2); font-size: 12px; }
</style>
</head>
<body>
<main>
  <h1 id="title">Бенчмарк загадок Бегущего города</h1>
  <p class="sub" id="summary"></p>
  <section class="card credits" id="credits" hidden></section>

  <section class="card" id="filter-card">
    <div class="row">
      <div><h2 id="filter-title">Игры</h2><p class="sub" id="filter-sub"></p></div>
      <div><span class="seg" id="filter-mode" role="group" aria-label="Фильтр">
          <button data-mode="games">По играм</button><button data-mode="runs">По прогонам</button></span>
        <button class="btn" id="all">Все</button> <button class="btn" id="none">Ни одного</button></div>
    </div>
    <div class="filters" id="runs"></div>
  </section>

  <section class="card">
    <div class="row"><h2 id="bars-title">Решено загадок, %</h2><div class="seg" id="all-pics" role="group" aria-label="Загадки с картинками" hidden>
      <button data-pics="with">Включая загадки с картинками</button><button data-pics="without">Без загадок с картинками</button></div></div>
    <p class="sub" id="bars-sub">Доля загадок, где судья признал место верным (correct), по модели и режиму. Сбои инфраструктуры и
      ответы без вердикта в знаменатель не входят. В фильтре по играм у каждой модели, ветки и загадки берётся
      решение из последнего прогона; в фильтре по прогонам решения выбранных прогонов складываются. Модели стоят по
      возрастанию доли загадок, решённых без интернета.</p>
    <div class="legend" id="bars-legend"></div>
    <div class="tablewrap" id="bars"></div>
    <p class="sub note" id="bars-note" hidden></p>
  </section>

  <section class="card" id="levels-card" hidden>
    <div class="row"><h2>Решено загадок по категориям, %</h2><div class="seg" id="pics" role="group" aria-label="Загадки с картинками">
      <button data-pics="with">Включая загадки с картинками</button><button data-pics="without">Без загадок с картинками</button></div></div>
    <p class="sub" id="levels-sub"></p>
    <div class="legend" id="levels-legend"></div>
    <div class="tablewrap" id="levels"></div>
    <p class="sub note" id="levels-note" hidden></p>
  </section>

  <section class="card" id="people-card" hidden>
    <div class="row"><h2>Модели среди команд</h2><div class="seg" id="people-pics" role="group" aria-label="Загадки с картинками">
      <button data-pics="with">Включая загадки с картинками</button><button data-pics="without">Без загадок с картинками</button></div></div>
    <p class="sub">Категории, где все КП — загадки. Точка — команда из зачёта, по доле загадок маршрута, которые ей засчитали
      (основные КП и бонусы); модели — на тех же загадках. «Все модели вместе» — загадка засчитана, если её решила хотя бы
      одна модель. Команда могла не взять КП, потому что не успела, а не потому, что не разгадала.</p>
    <div class="legend" id="people-legend"></div>
    <div id="people-total"></div>
    <div id="people"></div>
  </section>

  <section class="card" id="place-card" hidden>
    <div class="row"><h2>Какое место заняли бы модели</h2><div class="switches"><div class="seg" id="place-pics" role="group" aria-label="Загадки с картинками">
      <button data-pics="with">Включая загадки с картинками</button><button data-pics="without">Без загадок с картинками</button></div>
      <button class="btn" id="place-more" aria-expanded="false">Подробнее</button></div></div>
    <p class="sub">Модель — как команда в зачёте категории, без интернета. Места считаются, как у организаторов, по числу взятых
      основных КП; бонусы на число КП не влияют. Считаются только основные загадки бенчмарка, команды перераспределены по ним
      же. При равном числе КП организаторы сравнивают время, а его у модели нет, поэтому место — диапазон: от первого до
      последнего среди команд с тем же числом КП. «Fable + Astra» — загадка взята, если её решила хотя бы одна из двух.</p>
    <div id="place"></div>
  </section>

  <section class="card">
    <div class="row">
      <div><h2>Какая модель понадобилась</h2>
        <p class="sub">В клетке — число загадок. По горизонтали — доля команд, взявших КП на игре; по вертикали — самая
          слабая модель, решившая загадку в выбранном режиме. Модели стоят по возрастанию доли загадок, решённых без
          интернета; переключатель оставляет модели одного семейства. Нажмите на клетку, чтобы увидеть её загадки.</p></div>
      <div class="switches"><div class="seg" id="heat-fam" role="group" aria-label="Семейство моделей" hidden></div>
        <div class="seg" id="heat-level" role="group" aria-label="Категория" hidden></div>
        <div class="seg" id="heat-arm" role="group" aria-label="Режим"></div></div>
    </div>
    <div class="tablewrap" id="heat"></div>
  </section>

  <section class="card">
    <h2>Загадки</h2>
    <p class="sub">✓ — место верно, ≈ — рядом, ✗ — неверно, ? — нет вердикта или сбой. Нажмите на значок, чтобы открыть
      карточку решения. Несколько значков в ячейке — несколько прогонов. <span class="dot-canary"></span> в углу
      значка — сигнал канарейки (см. внизу страницы).</p>
    <div class="tablewrap" id="tasks-wrap"><table id="tasks"></table></div>
    <div class="headfix" id="tasks-head" aria-hidden="true"></div>
  </section>

  <section class="card">
    <h2>Сигналы канарейки</h2>
    <p class="sub">Канарейка срабатывает, когда в тексте решателя встречается ответ на вопрос, который задают на месте:
      его можно прочитать только там, поэтому совпадение — повод проверить, не вспомнила ли модель разбор игры и не
      попался ли он ей в поиске. На долю решённых загадок сигнал не влияет.</p>
    <div id="canary"></div>
  </section>
</main>

<div class="tip" id="tip"></div>
<div class="pop" id="pop" role="dialog" aria-label="Загадки в клетке"></div>
<dialog id="dlg"><div class="dlg-head"><div id="dlg-title"></div><button class="btn" id="dlg-close">Закрыть</button></div>
  <div class="dlg-body" id="dlg-body"></div></dialog>

<script id="data" type="application/json">/*DATA*/</script>
<script>
(() => {
const D = JSON.parse(document.getElementById("data").textContent);
const TASKS = Object.fromEntries(D.tasks.map(t => [t.id, t]));
const INFO = D.model_info || {};
const mlabel = m => (INFO[m] && INFO[m].label) || m;
const mshort = m => (INFO[m] && INFO[m].short) || m;
const mname = m => (INFO[m] && INFO[m].name) || m;            // the two lines of a narrow column's label
const mseries = m => (INFO[m] && INFO[m].series) || "";
const family = m => (INFO[m] && INFO[m].family) || "Другие";
// The models of the rows shown, from the one that solved the fewest riddles without the web to the one that
// solved the most; a model with no answers without the web stands last. Every chart and the table use it.
function ranked(R) {
  const share = m => {
    const sub = R.filter(r => r.model === m && r.arm === "closed" && scored(r));
    return sub.length ? sub.filter(r => r.outcome === "correct").length / sub.length : null;
  };
  return D.models.filter(m => R.some(r => r.model === m)).map((m, i) => ({m, i, v: share(m)}))
    .sort((a, b) => (a.v == null) - (b.v == null) || (a.v ?? 0) - (b.v ?? 0) || a.i - b.i).map(x => x.m);
}
const SYMBOL = {correct: "✓", partial: "≈", wrong: "✗", infra: "?", declined: "⊘", ungraded: "?"};
const OUTCOME = {correct: "место верно", partial: "рядом", wrong: "неверно", infra: "сбой инфраструктуры",
                 declined: "остановлено классификатором", ungraded: "нет вердикта"};
const REASONING = {matches: "ход решения совпал", partial: "ход решения частично", different: "ход решения другой",
                   none: "хода решения нет"};
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const pct = v => v == null ? "—" : Math.round(v * 100) + "%";
const armColor = a => `var(--arm-${a}, var(--ink-2))`;
// The page of one game: no filter, the arms named in words, riddles graded by the game's categories.
const S = D.single || null;
const PUB = !!(S && S.public);       // the page for publishing: links to the riddles instead of their texts and pictures
const ARM = S ? {closed: "без интернета", dated: "с интернетом"} : {};
const alabel = a => ARM[a] || a;
const OTHER = "Другие категории";
const lshort = name => name == null ? "Другие" : name.replace(/^Sphinx\s+/, "");
const lname = name => name == null ? OTHER : name;
// Levels as the page lists them: the game's, easiest first, then the riddles that are on none of them.
const LEVELS = S ? [...S.levels, ...(S.levels.length && D.tasks.some(t => t.level == null) ? [null] : [])] : [];
const riddles = n => { const a = n % 10, b = n % 100;
  return n + " " + (a === 1 && b !== 11 ? "загадка" : a >= 2 && a <= 4 && (b < 12 || b > 14) ? "загадки" : "загадок"); };

// Two filters: by game (default), where each model, arm and riddle takes its answer from the newest run
// of the selected games, and by run, where the selected runs' answers add up. The choice is remembered
// per browser, and a page opened from disk may share its storage with other copies of the report: an
// item this browser has not seen yet starts with its default, and an empty choice falls back to the
// default, so a new report never opens blank.
const GAME = Object.fromEntries(D.games.map(g => [g.id, g.title]));
const RUN_ORDER = Object.fromEntries(D.runs.map((r, i) => [r.id, i]));   // runs come oldest first
const gameIds = D.games.map(g => g.id), runIds = D.runs.map(r => r.id);
const newestRuns = () => {   // the newest run of every game and model
  const last = {};
  D.runs.forEach(r => r.games.forEach(g => { last[g + "|" + r.model] = r.id; }));
  return new Set(Object.values(last));
};
const restore = (saved, all, defaults) => {
  const ok = saved && Array.isArray(saved.selected) && Array.isArray(saved.known);
  const s = new Set(ok ? all.filter(id => saved.selected.includes(id) || (!saved.known.includes(id) && defaults.has(id)))
                       : [...defaults]);
  if (!s.size) defaults.forEach(id => s.add(id));
  return s;
};
let saved = null;    // the page of one game has no filter and leaves the saved choice of the full report alone
if (!S) try { saved = JSON.parse(localStorage.getItem("rcbench-filter-v3") || "null"); } catch (e) {}
let mode = saved && saved.mode === "runs" ? "runs" : "games";
const selGames = restore(saved && saved.games, gameIds, new Set(gameIds));
const selRuns = restore(saved && saved.runs, runIds, newestRuns());
const runTitle = r => `${r.games.map(g => GAME[g] || g).join(", ")} · ${mlabel(r.model)} · ${r.arms.join(", ")}`;
const nonLive = () => D.arms.filter(a => a !== "live");
let heatArm = S && nonLive().includes("closed") ? "closed" : nonLive().includes("dated") ? "dated" : nonLive()[0];   // a game's page opens without the web
let heatFam = null;     // the family whose ladder the chart shows
let heatLevel;          // undefined: every riddle; otherwise a level (null: the riddles on none of the game's levels)
let sortBy = "id";
if (PUB) {
  const c = document.getElementById("credits"), when = S.date ? new Date(S.date + "T12:00:00").toLocaleDateString("ru-RU", {day: "numeric", month: "long", year: "numeric"}) : "";
  c.hidden = false;
  c.innerHTML = `<p>Все загадки — из игры <a href="${esc(S.public.site)}" target="_blank" rel="noopener">«${esc(S.title)}»</a>${when ? ", " + esc(when) : ""} ` +
    `(<a href="https://www.runcity.org/" target="_blank" rel="noopener">runcity.org</a>). Их придумали авторы маршрутов «Бегущего города». ` +
    `Спасибо оргам за чудесную игру и за то, что после неё задания открыты для всех.</p>` +
    `<p class="muted">Это любительский бенчмарк, не связанный с организаторами игры. Модели решали загадки после игры; ` +
    `игра прошла после даты, до которой их обучали, а сайт runcity.org в режиме с интернетом был им закрыт.</p>`;
}
if (S) {
  document.title = S.title + " · бенчмарк загадок";
  document.getElementById("title").textContent = S.title + ": бенчмарк загадок";
  document.getElementById("filter-card").hidden = true;
  document.getElementById("tasks").classList.add("words");       // the arms' names are two words here and may wrap
}

const rows = () => {
  if (mode === "runs") return D.results.filter(r => selRuns.has(r.run));
  const best = {};
  D.results.filter(r => selGames.has(r.game)).forEach(r => {
    const k = r.model + "|" + r.arm + "|" + r.task, b = best[k];
    if (!b || RUN_ORDER[r.run] > RUN_ORDER[b.run]) best[k] = r;
  });
  return Object.values(best);
};
const scored = r => r.outcome === "correct" || r.outcome === "partial" || r.outcome === "wrong";

// ---------- filter ----------
function drawRuns() {
  const box = document.getElementById("runs");
  document.querySelectorAll("#filter-mode button").forEach(b => b.setAttribute("aria-pressed", b.dataset.mode === mode));
  document.getElementById("filter-title").textContent = mode === "games" ? "Игры" : "Прогоны";
  document.getElementById("filter-sub").textContent = mode === "games"
    ? "Отметьте игры; по каждой модели, ветке и загадке берётся последний прогон"
    : "Отметьте прогоны; по умолчанию — последний прогон каждой модели в каждой игре";
  const sel = mode === "games" ? selGames : selRuns;
  box.innerHTML = (mode === "games"
    ? D.games.map(g => {
        const runs = D.runs.filter(r => r.games.includes(g.id));
        return `<label class="chip"><input type="checkbox" value="${esc(g.id)}" ${sel.has(g.id) ? "checked" : ""}>
          <span>${esc(g.title)}</span>
          <small>${esc([...new Set(runs.map(r => mlabel(r.model)))].join(", "))} · прогонов: ${runs.length}</small></label>`;
      })
    : D.runs.slice().reverse().map(r => `<label class="chip"><input type="checkbox" value="${esc(r.id)}" ${sel.has(r.id) ? "checked" : ""}>
        <span>${esc(runTitle(r))}</span>
        <small>${esc(r.id)}${r.effort ? " · " + esc(r.effort) : ""} · ${r.n} строк</small></label>`)
  ).join("") || '<span class="muted">Нет данных</span>';
  box.querySelectorAll("input").forEach(i => i.addEventListener("change", () => {
    i.checked ? sel.add(i.value) : sel.delete(i.value); refresh();
  }));
}
document.querySelectorAll("#filter-mode button").forEach(b => b.onclick = () => { mode = b.dataset.mode; drawRuns(); refresh(); });
document.getElementById("all").onclick = () => {
  (mode === "games" ? gameIds : runIds).forEach(id => (mode === "games" ? selGames : selRuns).add(id)); drawRuns(); refresh();
};
document.getElementById("none").onclick = () => { (mode === "games" ? selGames : selRuns).clear(); drawRuns(); refresh(); };

// ---------- tooltip ----------
const tip = document.getElementById("tip");
function showTip(ev, html) {
  tip.innerHTML = html; tip.style.display = "block";
  const w = tip.offsetWidth, h = tip.offsetHeight;
  let x = ev.clientX + 14, y = ev.clientY + 14;
  if (x + w > innerWidth - 8) x = ev.clientX - w - 14;
  if (y + h > innerHeight - 8) y = ev.clientY - h - 14;
  tip.style.left = Math.max(8, x) + "px"; tip.style.top = Math.max(8, y) + "px";
}
const hideTip = () => { tip.style.display = "none"; };
function bindTips(root) {
  root.querySelectorAll("[data-tip]").forEach(el => {
    el.addEventListener("mousemove", ev => showTip(ev, el.dataset.tip));
    el.addEventListener("mouseleave", hideTip);
  });
}

// ---------- chart 1: bars ----------
// One game: first one chart of every riddle without the web, then a chart per level, with or without the riddles
// that have a picture. A column per model is the share without the web; the share with the web is a mark across
// the column at its height, shown only without the picture riddles (they were run without the web alone).
// The numbers stand in rows under the axis, so nothing is written on the columns.
const hasPics = t => !!(t && ((t.pictures && t.pictures.length) || t.pics));
const linkHtml = t => t.url ? `<a class="riddle" href="${esc(t.url)}" target="_blank" rel="noopener">загадка ${esc(t.id.split("/").pop().replace("cp", "КП "))} на сайте игры ↗</a>` +
  (hasPics(t) ? ` <span class="muted">· с картинкой</span>` : "") : "";
const picTasks = D.tasks.filter(hasPics).length;
let withPics = true;
let allWithPics = true;     // the chart of every riddle
function levelChart(id, R, models, groups, arms) {
  const el = document.getElementById(id), note = document.getElementById(id + "-note");
  groups.forEach(lv => { lv.n = D.tasks.filter(lv.has).length; });
  note.hidden = true;
  if (!models.length) { el.innerHTML = '<div class="empty">Нет данных</div>'; return; }
  const share = (m, lv, arm) => {
    const sub = R.filter(r => r.model === m && r.arm === arm && lv.has(TASKS[r.task] || {}) && scored(r));
    if (!sub.length) return null;
    const ok = sub.filter(r => r.outcome === "correct").length;
    return {ok, n: sub.length, v: ok / sub.length, part: sub.filter(r => r.outcome === "partial").length};
  };
  const shown = ["dated", "closed"].filter(a => arms.includes(a));      // the rows of numbers, top to bottom
  const one = groups.length === 1, many = models.length > 4;
  const above = shown.length === 1 && shown[0] === "closed";     // bars alone: the number stands over its bar, no row under the axis
  // every group is named above its chart, on a band across its width: the name is what tells the charts apart
  const L = 140, T = 54, plotH = one ? 220 : 180, slot = one ? 64 : many ? 44 : 50, pad = many ? 22 : 30, barW = one ? 36 : many ? 26 : 30;
  const numY = i => 58 + 19 * i, bottomY = above ? 40 : numY(shown.length - 1) + 12;
  // The groups go on as many rows as the width needs, each row a chart of its own with the same axis.
  const groupW = models.length * slot + pad;
  const fit = Math.max(1, Math.min(groups.length, Math.floor(((el.clientWidth || 1100) - L) / groupW)));
  const perRow = Math.ceil(groups.length / Math.ceil(groups.length / fit));     // rows of equal length: 2 + 2, not 3 + 1
  const rowH = T + plotH + bottomY + 24, W = L + groupW * perRow, H = rowH * Math.ceil(groups.length / perRow);
  const rowOf = i => Math.floor(i / perRow), baseOf = k => k * rowH + T + plotH;
  const y = (v, k) => k * rowH + T + plotH * (1 - v);
  const part = (x, v0, v1, fill, round, k) => {
    const bottom = y(v0, k) - (v0 > 0 ? 2 : 0), top = y(v1, k), h = bottom - top, r = round ? Math.min(4, h, barW / 2) : 0;
    return h >= 1 ? `<path d="M${x},${bottom} V${top + r} Q${x},${top} ${x + r},${top} H${x + barW - r} Q${x + barW},${top} ${x + barW},${top + r} V${bottom} Z" fill="${fill}"/>` : "";
  };
  const line = (arm, st) => `${esc(alabel(arm))}: ${st ? `${st.ok} из ${st.n} (${pct(st.v)}), рядом: ${st.part}` : "нет данных"}`;
  const short = [];              // shares counted over fewer riddles than the group has
  const num = (st, m, lv, arm) => {
    if (!st) return "—";
    if (st.n < lv.n) short.push(`${mlabel(m)} · ${lv.name} · ${alabel(arm)} — ${st.n} из ${lv.n}`);
    return Math.round(st.v * 100) + (st.n < lv.n ? "*" : "");
  };
  let s = `<svg viewBox="0 0 ${W} ${H}" style="max-width:${W}px;min-width:${Math.min(W, 900)}px" role="img" aria-label="Доля решённых загадок по моделям">`;
  for (let k = 0; k * perRow < groups.length; k++) {
    const base = baseOf(k), right = L + groupW * Math.min(perRow, groups.length - k * perRow);
    for (const g of [0, .25, .5, .75, 1]) {
      s += `<line x1="${L}" x2="${right}" y1="${y(g, k)}" y2="${y(g, k)}" stroke="var(${g ? "--grid" : "--axis"})"/>`;
      s += `<text x="${L - 10}" y="${y(g, k) + 4}" text-anchor="end">${g * 100}%</text>`;
    }
    if (above) continue;
    s += `<rect x="0" y="${base + 40}" width="${right}" height="${19 * shown.length + 6}" rx="6" fill="var(--wash)"/>`;
    shown.forEach((arm, i) => { s += `<text x="10" y="${base + numY(i)}">${esc(alabel(arm))}, %</text>`; });
  }
  groups.forEach((lv, i) => {
    const k = rowOf(i), base = baseOf(k), gx = L + (i % perRow) * groupW + pad / 2;
    models.forEach((m, j) => {
      const st = Object.fromEntries(shown.map(a => [a, share(m, lv, a)])), off = st.closed, on = st.dated;
      const cx = gx + j * slot + slot / 2, x = cx - barW / 2;
      const tipHtml = `<b>${esc(mlabel(m))} · ${esc(lv.name)}</b>` + shown.map(a => `<br>${line(a, st[a])}`).join("");
      s += `<g data-tip="${esc(tipHtml)}"><rect x="${cx - slot / 2}" y="${T}" width="${slot}" height="${H - T}" fill="transparent"/>`;
      if (off) s += part(x, 0, off.v, "var(--net-off)", true, k);
      if (on) s += `<rect x="${x - 4}" y="${y(on.v, k) - 2.5}" width="${barW + 8}" height="5" rx="2.5" fill="var(--net-on)" stroke="var(--surface)" stroke-width="1.5"/>`;
      // a model is named in two lines, "Astra" over "GPT-6.2": the full name does not fit a column
      s += `<text x="${cx}" y="${base + 17}" text-anchor="middle" style="fill:var(--ink)">${esc(mname(m))}</text>` +
           (mseries(m) ? `<text x="${cx}" y="${base + 31}" text-anchor="middle" style="font-size:9.5px">${esc(mseries(m))}</text>` : "") +
           (above ? `<text class="val" x="${cx}" y="${y(off ? off.v : 0, k) - 6}" text-anchor="middle">${num(off, m, lv, "closed")}</text>`
                  : shown.map((a, r) => `<text class="val" x="${cx}" y="${base + numY(r)}" text-anchor="middle">${num(st[a], m, lv, a)}</text>`).join("")) + `</g>`;
    });
    const top = k * rowH, cx = gx + (groupW - pad) / 2;
    if (i % perRow) s += `<line x1="${gx - pad / 2}" x2="${gx - pad / 2}" y1="${top + 4}" y2="${base + bottomY}" stroke="var(--grid)"/>`;
    s += `<rect x="${gx - pad / 2 + 6}" y="${top + 4}" width="${groupW - 12}" height="34" rx="8" fill="var(--wash)"/>` +
         `<text x="${cx}" y="${top + 27}" text-anchor="middle" style="fill:var(--ink);font-size:17px;font-weight:700">${esc(lv.name)}` +
         `<tspan style="fill:var(--ink-2);font-size:13px;font-weight:400"> · ${riddles(lv.n)}</tspan></text>`;
  });
  el.innerHTML = s + "</svg>"; bindTips(el);
  if (short.length) {
    note.hidden = false;
    note.textContent = "* Доля посчитана не по всем загадкам группы: решения, оборванные сбоем инфраструктуры или лимитом подписки, " +
      "в знаменатель не входят. " + short.join("; ") + ".";
  }
}
function drawLevelBars() {
  const R = rows(), models = ranked(R);
  // every riddle: with the picture riddles only the share without the web (they were run without it alone);
  // without them the share with the web is a mark across the column, as in the charts by category
  const allPics = document.getElementById("all-pics");
  allPics.hidden = !picTasks;
  allPics.querySelectorAll("button").forEach(b => b.setAttribute("aria-pressed", (b.dataset.pics === "with") === allWithPics));
  const allArms = allWithPics ? ["closed"] : ["closed", "dated"];
  const allKeep = t => allWithPics || !hasPics(t);
  document.getElementById("bars-title").textContent = allWithPics ? `Решено загадок ${alabel("closed")}, %` : "Решено загадок, %";
  document.getElementById("bars-sub").hidden = true;
  const allWebbed = allArms.includes("dated") && R.some(r => r.arm === "dated" && scored(r));
  const legend = document.getElementById("bars-legend");
  legend.hidden = !allWebbed;
  legend.innerHTML = `<span><i style="background:var(--net-off)"></i>${esc(alabel("closed"))} — столбик</span>` +
    `<span><i class="mark" style="background:var(--net-on)"></i>${esc(alabel("dated"))} — отметка на уровне доли</span>`;
  levelChart("bars", R.filter(r => allKeep(TASKS[r.task])), models,
             [{name: allWithPics ? "Все загадки" : "Все загадки без картинок", has: allKeep}], allArms);
  document.getElementById("levels-card").hidden = !LEVELS.length;
  if (!LEVELS.length) return;
  const pics = document.getElementById("pics");
  pics.hidden = !picTasks;
  pics.querySelectorAll("button").forEach(b => b.setAttribute("aria-pressed", (b.dataset.pics === "with") === withPics));
  const keep = t => withPics || !hasPics(t);
  document.getElementById("levels-sub").textContent = S.levels.length ? `Категория загадки — самая лёгкая из ${S.levels.join(", ")}, ` +
    "в маршруте которой она есть, поэтому группы не пересекаются." : "";
  const arms = withPics ? ["closed"] : ["closed", "dated"];
  const groups = LEVELS.map(k => ({name: lname(k), has: t => t.level === k && keep(t)}));
  levelChart("levels", R.filter(r => keep(TASKS[r.task])), models, groups, arms);
  const webbed = arms.includes("dated") && R.some(r => r.arm === "dated" && scored(r));
  document.getElementById("levels-legend").innerHTML =
    `<span><i style="background:var(--net-off)"></i>${esc(alabel("closed"))} — столбик</span>` +
    (webbed ? `<span><i class="mark" style="background:var(--net-on)"></i>${esc(alabel("dated"))} — отметка на уровне доли</span>` : "");
}
document.querySelectorAll("#all-pics button").forEach(b => b.onclick = () => { allWithPics = b.dataset.pics === "with"; drawLevelBars(); });
document.querySelectorAll("#pics button").forEach(b => b.onclick = () => { withPics = b.dataset.pics === "with"; drawLevelBars(); });
let barsWidth = 0;                         // the rows of the chart depend on the width: draw again when it changes
addEventListener("resize", () => {
  const w = document.getElementById("bars").clientWidth;
  if (S && w !== barsWidth) { barsWidth = w; drawLevelBars(); }
});

function drawBars() {
  if (S) return drawLevelBars();
  const R = rows();
  const models = ranked(R);
  const arms = D.arms.filter(a => R.some(r => r.arm === a));
  document.getElementById("bars-legend").innerHTML = arms.map(a => `<span><i style="background:${armColor(a)}"></i>${esc(a)}</span>`).join("");
  const el = document.getElementById("bars");
  if (!models.length) { el.innerHTML = '<div class="empty">Нет данных для выбранных прогонов</div>'; return; }
  const fams = [...new Set(models.map(family))];
  const W = 760, B = fams.length > 1 ? 48 : 32, T = 22, H = 226 + T + B, L = 44, plotH = H - B - T;
  const groupW = (W - L) / models.length, barW = Math.min(44, (groupW - 24) / arms.length - 2);
  const y = v => T + plotH * (1 - v);
  let s = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Доля решённых загадок по моделям и режимам">`;
  for (const g of [0, .25, .5, .75, 1]) {
    s += `<line x1="${L}" x2="${W}" y1="${y(g)}" y2="${y(g)}" stroke="var(${g ? "--grid" : "--axis"})"/>`;
    s += `<text x="${L - 8}" y="${y(g) + 4}" text-anchor="end">${g * 100}%</text>`;
  }
  models.forEach((m, i) => {
    const gx = L + i * groupW, span = arms.length * (barW + 2) - 2, x0 = gx + (groupW - span) / 2;
    arms.forEach((a, j) => {
      const sub = R.filter(r => r.model === m && r.arm === a && scored(r));
      if (!sub.length) return;
      const ok = sub.filter(r => r.outcome === "correct").length, part = sub.filter(r => r.outcome === "partial").length;
      const v = ok / sub.length, x = x0 + j * (barW + 2), h = Math.max(v * plotH, 0), top = y(v);
      const r = Math.min(4, h, barW / 2);
      const path = h > 0 ? `M${x},${y(0)} V${top + r} Q${x},${top} ${x + r},${top} H${x + barW - r} Q${x + barW},${top} ${x + barW},${top + r} V${y(0)} Z` : "";
      const tipHtml = `<b>${esc(mlabel(m))} · ${esc(a)}</b><br>место верно: ${ok} из ${sub.length} (${pct(v)})<br>рядом: ${part}`;
      s += `<g data-tip="${esc(tipHtml)}"><rect x="${x}" y="${T}" width="${barW}" height="${plotH}" fill="transparent"/>`;
      if (path) s += `<path d="${path}" fill="${armColor(a)}"/>`;
      s += `<text class="val" x="${x + barW / 2}" y="${top - 6}" text-anchor="middle">${pct(v)}</text></g>`;
    });
    // with models of several families the name takes two lines ("Astra" over "GPT-6.2")
    const name = fams.length > 1 ? mname(m) : mlabel(m), cx = gx + groupW / 2;
    s += `<text x="${cx}" y="${T + plotH + 22}" text-anchor="middle" style="fill:var(--ink);font-size:13px">${esc(name)}</text>`;
    if (fams.length > 1 && mseries(m)) s += `<text x="${cx}" y="${T + plotH + 38}" text-anchor="middle" style="font-size:11px">${esc(mseries(m))}</text>`;
  });
  el.innerHTML = s + "</svg>"; bindTips(el);
  // Bars are comparable when the models solved the same riddles. Say so when a model has no run of a game shown.
  const games = D.games.map(g => g.id).filter(g => R.some(r => r.game === g));
  const lacking = models.map(m => [m, games.filter(g => !R.some(r => r.model === m && r.game === g))]).filter(([, miss]) => miss.length);
  const note = document.getElementById("bars-note");
  note.hidden = !lacking.length;
  if (lacking.length) {
    const byGames = new Map();
    lacking.forEach(([m, miss]) => { const k = miss.map(g => GAME[g] || g).join(", "); byGames.set(k, [...(byGames.get(k) || []), mlabel(m)]); });
    note.innerHTML = "<b>Модели решали разные наборы загадок</b>, поэтому столбцы сравнимы только внутри одной игры: оставьте её одну в фильтре. " +
      "Нет прогонов: " + [...byGames].map(([k, ms]) => `${esc(ms.join(", "))} — ${esc(k)}`).join("; ") + ".";
  }
}

// ---------- chart 2: weakest model that solved a riddle, against the teams' share ----------
const BINS = 10;                                        // tenths of the teams' share; 100% goes to the last one
const binName = b => `${b * 100 / BINS}–${(b + 1) * 100 / BINS}%`;
const needName = m => m == null ? "Никто не решил" : "Хватило " + mlabel(m);
let heatCells = [];
function weakest(taskId, arm, R, only, order) {      // `order`: the models, weakest first; `only`: a family, or null
  const sub = R.filter(r => r.task === taskId && r.arm === arm && (!only || family(r.model) === only));
  if (!sub.some(scored)) return null;
  const solved = order.filter(m => sub.some(r => r.model === m && r.outcome === "correct"));
  return {model: solved.length ? solved[0] : null, by: solved.map(mlabel),
          tried: order.filter(m => sub.some(r => r.model === m && scored(r))).map(mlabel)};
}
function drawHeatArms() {
  const box = document.getElementById("heat-arm"), arms = nonLive();
  if (!arms.includes(heatArm)) heatArm = arms[0];
  box.innerHTML = arms.map(a => `<button aria-pressed="${a === heatArm}" data-arm="${esc(a)}">${esc(alabel(a))}</button>`).join("");
  box.querySelectorAll("button").forEach(b => b.onclick = () => { heatArm = b.dataset.arm; drawHeatArms(); drawHeat(); });
  // the families that have a scored answer in this arm; the switch is shown only when there is a choice
  const R = rows(), fbox = document.getElementById("heat-fam");
  const fams = [...new Set(D.models.filter(m => R.some(r => r.model === m && r.arm === heatArm && scored(r))).map(family))];
  if (!fams.includes(heatFam)) heatFam = null;                    // null: the models of every family, one ladder
  fbox.hidden = fams.length < 2;
  fbox.innerHTML = [null, ...fams].map(f => `<button aria-pressed="${f === heatFam}" data-fam="${esc(f || "")}">${esc(f || "Все модели")}</button>`).join("");
  fbox.querySelectorAll("button").forEach(b => b.onclick = () => { heatFam = b.dataset.fam || null; drawHeatArms(); drawHeat(); });
  const lv = document.getElementById("heat-level");
  if (!LEVELS.length) return;
  lv.hidden = false;       // the first button is every riddle, the rest are LEVELS by index
  lv.innerHTML = [undefined, ...LEVELS].map((k, i) =>
    `<button aria-pressed="${k === heatLevel}" data-i="${i}" title="${esc(k === undefined ? "Все загадки" : lname(k))}">${esc(k === undefined ? "Все" : lshort(k))}</button>`).join("");
  lv.querySelectorAll("button").forEach(b => b.onclick = () => { heatLevel = [undefined, ...LEVELS][+b.dataset.i]; drawHeatArms(); drawHeat(); });
}
function drawHeat() {
  closePop();
  const R = rows(), el = document.getElementById("heat"), order = ranked(R);
  const pts = D.tasks.filter(t => heatLevel === undefined || t.level === heatLevel)
    .map(t => ({t, w: weakest(t.id, heatArm, R, heatFam, order)})).filter(p => p.w && p.t.human != null);
  if (!pts.length) { el.innerHTML = '<div class="empty">Нет загадок с вердиктом в этом режиме</div>'; return; }
  // rows from the easiest riddles to the hardest: the models that ran in this arm, weakest first, then "nobody"
  const levels = [...order.filter(m => (!heatFam || family(m) === heatFam) && R.some(r => r.model === m && r.arm === heatArm && scored(r))), null];
  const W = 760, L = 128, R0 = 84, T = 22, B = 40, rowH = 36, plotW = W - L - R0, cw = plotW / BINS;
  const bottom = T + rowH * levels.length, H = bottom + B;
  heatCells = [];
  levels.forEach(m => { for (let b = 0; b < BINS; b++) heatCells.push({model: m, bin: b, list: []}); });
  pts.forEach(p => heatCells[levels.indexOf(p.w.model) * BINS + Math.min(BINS - 1, Math.floor(p.t.human * BINS + 1e-9))].list.push(p));
  const most = Math.max(...heatCells.map(c => c.list.length));
  let s = `<svg viewBox="0 0 ${W} ${H}" role="group" aria-label="Число загадок по самой слабой решившей модели и доле команд">`;
  s += `<text x="${L + plotW + 12}" y="${T - 8}">загадок</text>`;
  levels.forEach((m, i) => {
    const mid = T + i * rowH + rowH / 2, n = pts.filter(p => p.w.model === m).length;
    s += `<text class="val" x="${L - 10}" y="${mid + 4}" text-anchor="end">${esc(m == null ? "никто" : mlabel(m))}</text>`;
    s += `<text x="${L + plotW + 12}" y="${mid + 4}"><tspan class="val">${n}</tspan> · ${pct(n / pts.length)}</text>`;
  });
  heatCells.forEach((c, i) => {
    const x = L + c.bin * cw + 1, y = T + Math.floor(i / BINS) * rowH + 1, w = cw - 2, h = rowH - 2, n = c.list.length;
    if (!n) { s += `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="4" fill="var(--wash)"/>`; return; }
    c.list.sort((p, q) => p.t.human - q.t.human);
    const k = most > 1 ? (n - 1) / (most - 1) : 1, name = `${needName(c.model)} · команд ${binName(c.bin)}`;
    const tipHtml = `<b>${esc(name)}</b><br>${riddles(n)}<br><span class="muted">нажмите, чтобы открыть список</span>`;
    s += `<g class="cell" role="button" tabindex="0" aria-expanded="false" aria-label="${esc(name)}: ${riddles(n)}" data-cell="${i}" data-tip="${esc(tipHtml)}">` +
         `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="4" fill="color-mix(in oklab, var(--seq-hi) ${Math.round(k * 100)}%, var(--seq-lo))"/>` +
         `<text x="${x + w / 2}" y="${y + h / 2 + 4}" text-anchor="middle" style="fill:var(${k > .5 ? "--on-hi" : "--on-lo"})">${n}</text></g>`;
  });
  for (let b = 0; b <= BINS; b++)
    s += `<text x="${L + b * cw}" y="${bottom + 18}" text-anchor="middle">${b * 100 / BINS}%</text>`;
  s += `<text x="${L + plotW / 2}" y="${H - 4}" text-anchor="middle">доля команд, взявших КП</text>`;
  el.innerHTML = s + "</svg>"; bindTips(el);
  el.querySelectorAll(".cell").forEach(g => {
    g.addEventListener("click", () => g === popCell ? closePop() : openPop(g));
    g.addEventListener("keydown", ev => { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); openPop(g); } });
  });
}

// ---------- the list a cell of the chart opens; a riddle in it leads to its row of the table ----------
const pop = document.getElementById("pop");
let popCell = null;
function closePop(refocus) {
  if (!popCell) return;
  popCell.setAttribute("aria-expanded", "false");
  if (refocus && popCell.isConnected) popCell.focus();
  popCell = null; pop.classList.remove("open");
}
function openPop(g) {
  closePop(); hideTip();
  const c = heatCells[+g.dataset.cell];
  pop.innerHTML = `<div class="pop-head"><div><b>${esc(needName(c.model))} · команд ${binName(c.bin)}</b>` +
    `<div class="muted">${riddles(c.list.length)} · ${S ? "" : "режим "}${esc(alabel(heatArm))} · ${heatFam ? "модели " + esc(heatFam) : "все модели"}${heatLevel === undefined ? "" : " · " + esc(lname(heatLevel))}. Нажмите на загадку, чтобы перейти к ней в таблице.</div></div>` +
    `<button class="btn" id="pop-close" aria-label="Закрыть">✕</button></div><div class="pop-list">` +
    c.list.map(({t, w}) => `<button class="pop-item" data-task="${esc(t.id)}"><span class="line"><span><b>${esc(t.id)}</b> · команд ${pct(t.human)}` +
      `${t.teams ? ` (${t.taken}/${t.teams})` : ""}${LEVELS.length ? " · " + esc(lshort(t.level)) : ""}</span><span class="go">к таблице ↓</span></span>` +
      (PUB ? "" : `<span class="txt">${esc(t.text || "—")}</span>`) +
      `<span class="muted">решили: ${esc(w.by.join(", ") || "никто")} · пробовали: ${esc(w.tried.join(", "))}</span></button>`).join("") + "</div>";
  popCell = g; g.setAttribute("aria-expanded", "true"); pop.classList.add("open");
  const r = g.getBoundingClientRect(), w = pop.offsetWidth, h = pop.offsetHeight;
  const below = r.bottom + 6 + h <= innerHeight - 8 || r.top - 6 - h < 8;       // above only when it fits there and not below
  pop.style.left = scrollX + Math.max(8, Math.min(r.left + r.width / 2 - w / 2, document.documentElement.clientWidth - w - 8)) + "px";
  pop.style.top = scrollY + (below ? r.bottom + 6 : r.top - 6 - h) + "px";
  document.getElementById("pop-close").onclick = () => closePop(true);
  pop.querySelectorAll(".pop-item").forEach(b => b.onclick = () => { closePop(); gotoTask(b.dataset.task); });
  pop.querySelector(".pop-item").focus({preventScroll: true});
}
document.addEventListener("pointerdown", ev => { if (popCell && !pop.contains(ev.target) && !ev.target.closest(".cell")) closePop(); });
document.addEventListener("keydown", ev => { if (ev.key === "Escape" && popCell) closePop(true); });
addEventListener("resize", () => closePop());
function gotoTask(id) {
  const tr = document.querySelector(`tr[data-task="${CSS.escape(id)}"]`);
  if (!tr) return;
  document.querySelectorAll("tr.hl").forEach(x => x.classList.remove("hl"));
  tr.classList.add("hl"); tr.scrollIntoView({behavior: "smooth", block: "center"});
}

// ---------- chart: the models among the teams ----------
let peopleWithPics = true;
const teamsWord = n => { const a = n % 10, b = n % 100;
  return n + " " + (a === 1 && b !== 11 ? "команда" : a >= 2 && a <= 4 && (b < 12 || b > 14) ? "команды" : "команд"); };
const peopleWord = n => { const a = n % 10, b = n % 100;
  return n + " " + (a >= 2 && a <= 4 && (b < 12 || b > 14) ? "человека" : "человек"); };
function drawPeople() {
  const card = document.getElementById("people-card");
  if (!S || !S.teams || !S.teams.length) { card.hidden = true; return; }
  card.hidden = false;
  const pics = document.getElementById("people-pics");
  pics.hidden = !picTasks;
  pics.querySelectorAll("button").forEach(b => b.setAttribute("aria-pressed", (b.dataset.pics === "with") === peopleWithPics));
  const R = rows(), models = ranked(R);
  const arms = peopleWithPics ? ["closed"] : ["closed", "dated"];
  const keep = id => peopleWithPics || !hasPics(TASKS[id]);
  const totals = {teams: 0, people: 0};
  const beat = {};             // per arm: teams and people better than the best model, and than all the models together
  arms.forEach(a => { beat[a] = {best: [0, 0], all: [0, 0]}; });
  let html = "";
  for (const route of S.teams) {
    const set = route.tasks.filter(keep), n = set.length, inSet = new Set(set);
    if (!n) continue;
    const teams = route.teams.map(t => ({...t, v: (n - t.missed.filter(id => inSet.has(id)).length) / n}));
    const marks = [];         // {arm, label, v, kind}
    for (const a of arms) {
      const sub = R.filter(r => r.arm === a && inSet.has(r.task));
      const ms = models.map(m => {
        const mine = sub.filter(r => r.model === m && scored(r));
        return mine.length ? {m, v: mine.filter(r => r.outcome === "correct").length / mine.length, ok: mine.filter(r => r.outcome === "correct").length, n: mine.length} : null;
      }).filter(Boolean);
      if (!ms.length) continue;
      const solved = new Set(sub.filter(r => r.outcome === "correct").map(r => r.task));
      // models with the same share share one mark: "Sonnet, Opus, Fable"
      const same = {};
      ms.forEach(x => (same[x.ok + "/" + x.n] = same[x.ok + "/" + x.n] || []).push(x));
      Object.values(same).forEach(g => marks.push({arm: a, label: g.map(x => mname(x.m)).join(", "),
        full: g.map(x => mlabel(x.m)).join(", "), v: g[0].v, tip: `${g[0].ok} из ${g[0].n}`}));
      const best = ms.reduce((p, x) => x.v > p.v ? x : p);
      const all = {v: solved.size / n};
      marks.push({arm: a, label: "все вместе", full: "Все модели вместе", v: all.v, tip: `${solved.size} из ${n}`, all: true});
      const better = lim => teams.filter(t => t.v > lim + 1e-9);
      const bb = better(best.v), ba = better(all.v);
      beat[a].best[0] += bb.length; beat[a].best[1] += bb.reduce((s, t) => s + (t.members || 0), 0);
      beat[a].all[0] += ba.length; beat[a].all[1] += ba.reduce((s, t) => s + (t.members || 0), 0);
      route["_" + a] = {best, all, bb, ba};
    }
    const people = teams.reduce((s, t) => s + (t.members || 0), 0);
    totals.teams += teams.length; totals.people += people;
    // the chart: teams as a swarm above the axis, the models' marks under it, a row per arm
    const W = 1000, L = 20, Rr = 20, plotW = W - L - Rr, x = v => L + plotW * v, r = 4.5, step = 2 * r + 1;
    const stacks = {};
    teams.forEach(t => { const k = Math.round(t.v * n); (stacks[k] = stacks[k] || []).push(t); });
    // a tall stack is laid out in several columns, as many as fit between two neighbouring shares
    const maxCols = Math.max(1, Math.floor((plotW / n - 4) / step));
    const colsOf = k => Math.min(maxCols, Math.ceil(k / 12));
    const tall = Math.max(...Object.values(stacks).map(a => Math.ceil(a.length / colsOf(a.length))));
    const swarmH = tall * step + 8, axisY = 14 + swarmH;
    // labels of the marks go on lanes so they do not run into each other
    const laneOf = {}, lanes = {};
    marks.sort((a, b) => a.v - b.v).forEach(mk => {
      const w = mk.label.length * 6.6 + 14, x0 = x(mk.v) - w / 2;
      const used = lanes[mk.arm] = lanes[mk.arm] || [];
      let lane = 0;
      while ((used[lane] || []).some(([a, b]) => x0 < b && x0 + w > a)) lane++;
      (used[lane] = used[lane] || []).push([x0, x0 + w]);
      laneOf[marks.indexOf(mk)] = lane;
      mk.lane = lane;
    });
    const laneH = 30, armTop = {}; let yy = axisY + 40;
    arms.forEach(a => { armTop[a] = yy; yy += Math.max(1, (lanes[a] || []).length) * laneH + 24; });
    const H = yy + 4;
    let s = `<svg viewBox="0 0 ${W} ${H}" style="width:100%;max-width:${W}px;min-width:640px" role="img" aria-label="Команды и модели: ${esc(route.name)}">`;
    for (const g of [0, .25, .5, .75, 1]) {
      s += `<line x1="${x(g)}" x2="${x(g)}" y1="8" y2="${H - 4}" stroke="var(--grid)"/>` +
           `<text x="${x(g)}" y="${axisY + 16}" text-anchor="middle">${g * 100}%</text>`;
    }
    s += `<line x1="${L}" x2="${W - Rr}" y1="${axisY}" y2="${axisY}" stroke="var(--axis)"/>`;
    Object.entries(stacks).forEach(([k, list]) => {
      const cols = colsOf(list.length);
      list.sort((a, b) => a.place - b.place).forEach((t, j) => {
        const i = Math.floor(j / cols), dx = (j % cols - (cols - 1) / 2) * step;
        const tip = `<b>Команда ${esc(t.team)}</b> · место ${t.place}<br>засчитано ${Math.round(t.v * n)} из ${n} (${pct(t.v)})` +
                    (t.members ? `<br>${peopleWord(t.members)}` : "");
        s += `<circle cx="${x(+k / n) + dx}" cy="${axisY - r - 2 - i * step}" r="${r}" fill="var(--ink-2)" fill-opacity=".55" data-tip="${esc(tip)}"/>`;
      });
    });
    arms.forEach(a => {
      const top = armTop[a];
      s += `<rect x="${L}" y="${top - 4}" width="${plotW}" height="${Math.max(1, (lanes[a] || []).length) * laneH + 4}" rx="6" fill="var(--wash)"/>`;
      s += `<text x="${L + 2}" y="${top - 9}" style="font-size:11px">${esc(alabel(a))}</text>`;
    });
    marks.forEach(mk => {
      const cy = armTop[mk.arm] + mk.lane * laneH + 9, cx = x(mk.v), col = mk.arm === "closed" ? "var(--net-off)" : "var(--net-on)";
      const tip = `<b>${esc(mk.full)} · ${esc(alabel(mk.arm))}</b><br>${mk.tip} (${pct(mk.v)})`;
      s += `<g data-tip="${esc(tip)}"><line x1="${cx}" x2="${cx}" y1="${axisY}" y2="${cy}" stroke="${col}" stroke-opacity=".35"/>` +
           (mk.all ? `<path d="M${cx},${cy - 6} L${cx + 6},${cy + 5} L${cx - 6},${cy + 5} Z" fill="${col}" stroke="var(--surface)"/>`
                   : `<circle cx="${cx}" cy="${cy}" r="5.5" fill="${col}" stroke="var(--surface)" stroke-width="1.5"/>`) +
           `<text x="${cx}" y="${cy + 19}" text-anchor="middle" style="fill:var(--ink);font-size:11px${mk.all ? ";font-weight:600" : ""}">${esc(mk.label)}</text></g>`;
    });
    s += "</svg>";
    const lines = arms.filter(a => route["_" + a]).map(a => {
      const q = route["_" + a];
      return `<li>${esc(alabel(a))}: лучше лучшей модели (${esc(mlabel(q.best.m))}, ${pct(q.best.v)}) — <b>${teamsWord(q.bb.length)}</b>` +
             ` (${peopleWord(q.bb.reduce((s, t) => s + (t.members || 0), 0))}); лучше всех моделей вместе (${pct(q.all.v)}) — ` +
             `<b>${teamsWord(q.ba.length)}</b> (${peopleWord(q.ba.reduce((s, t) => s + (t.members || 0), 0))})</li>`;
    }).join("");
    html += `<div class="route"><h3>${esc(route.name)} <span class="muted">· ${riddles(n)} · ${teamsWord(teams.length)}, ${peopleWord(people)}</span></h3>` +
            `<div class="tablewrap">${s}</div><ul class="beat">${lines}</ul></div>`;
  }
  const el = document.getElementById("people");
  el.innerHTML = html; bindTips(el);
  document.getElementById("people-total").innerHTML = `<p class="total">Всего в зачёте этих категорий — ${teamsWord(totals.teams)}, ${peopleWord(totals.people)}. ` +
    arms.map(a => `${esc(alabel(a)).replace(/^./, c => c.toUpperCase())}: лучше лучшей модели своей категории — <b>${teamsWord(beat[a].best[0])}</b> (${peopleWord(beat[a].best[1])}), ` +
      `лучше всех моделей вместе — <b>${teamsWord(beat[a].all[0])}</b> (${peopleWord(beat[a].all[1])}).`).join(" ") + `</p>`;
  document.getElementById("people-legend").innerHTML =
    `<span><i style="background:var(--ink-2);opacity:.55;border-radius:50%"></i>команда</span>` +
    arms.map(a => `<span><i style="background:${a === "closed" ? "var(--net-off)" : "var(--net-on)"};border-radius:50%"></i>модель ${esc(alabel(a))}</span>`).join("") +
    `<span>▲ все модели вместе</span>`;
}
document.querySelectorAll("#people-pics button").forEach(b => b.onclick = () => { peopleWithPics = b.dataset.pics === "with"; drawPeople(); });

// ---------- chart: the place a model would have taken ----------
const PLAYERS = [{name: "Fable", models: ["fable"]}, {name: "Astra", models: ["gpt-6.2-astra"]},
                 {name: "Fable + Astra", models: ["fable", "gpt-6.2-astra"]}];
let placeWithPics = true;
let placeFull = false;      // the short view: Fable + Astra alone, a row per category
function drawPlace() {
  const card = document.getElementById("place-card");
  const routes = S && S.teams ? S.teams.filter(r => /^sphynx-/.test(r.route)) : [];
  const players = PLAYERS.filter(p => p.models.every(m => D.models.includes(m)));
  if (!routes.length || !players.length) { card.hidden = true; return; }
  card.hidden = false;
  const pics = document.getElementById("place-pics");
  pics.hidden = !picTasks;
  pics.querySelectorAll("button").forEach(b => b.setAttribute("aria-pressed", (b.dataset.pics === "with") === placeWithPics));
  const R = rows().filter(r => r.arm === "closed" && r.outcome === "correct");
  const solved = new Set(R.map(r => r.model + "|" + r.task));
  const more = document.getElementById("place-more");
  more.textContent = placeFull ? "Свернуть" : "Подробнее"; more.setAttribute("aria-expanded", placeFull);
  let html = "";
  const short = [];
  for (const route of routes) {
    const bonus = new Set(route.bonus || []);
    const main = route.tasks.filter(id => !bonus.has(id) && (placeWithPics || !hasPics(TASKS[id])));
    const inMain = new Set(main), n = main.length;
    if (!n) continue;
    const counts = route.teams.map(t => n - t.missed.filter(id => inMain.has(id)).length).sort((a, b) => b - a);
    const N = counts.length;
    const res = players.map(p => {
      const got = main.filter(id => p.models.some(m => solved.has(m + "|" + id))).length;
      return {p, got, from: 1 + counts.filter(c => c > got).length, to: 1 + counts.filter(c => c >= got).length};
    });
    if (!placeFull) { short.push({route, n, N, counts, r: res[res.length - 1]}); continue; }
    // places 1..N+1 left to right; teams with the same number of KPs are a band, a model is a bar over its places
    const W = 1000, L = 150, Rr = 20, plotW = W - L - Rr, cell = plotW / (N + 1);
    const xs = pl => L + (pl - 1) * cell;
    const rowH = 34, top = 44, H = top + players.length * rowH + 30;
    let s = `<svg viewBox="0 0 ${W} ${H}" style="width:100%;max-width:${W}px;min-width:640px" role="img" aria-label="Места моделей: ${esc(route.name)}">`;
    let i = 0, band = 0;
    while (i < N) {
      let j = i; while (j < N && counts[j] === counts[i]) j++;
      const x0 = xs(i + 1), w = (j - i) * cell;
      s += `<g data-tip="${esc(`<b>Места ${i + 1}${j - i > 1 ? "–" + j : ""}</b><br>${teamsWord(j - i)} с ${counts[i]} из ${n} основных КП`)}">` +
           `<rect x="${x0}" y="${top - 14}" width="${w}" height="${players.length * rowH + 14}" fill="${band % 2 ? "transparent" : "var(--wash)"}"/></g>`;
      if (w > 40) s += `<text x="${x0 + w / 2}" y="${top - 20}" text-anchor="middle" style="font-size:11px">${counts[i]} КП</text>`;
      i = j; band++;
    }
    // N teams and the model: N + 1 places
    for (const pl of [...new Set([1, ...Array.from({length: Math.floor(N / 5)}, (_, k) => (k + 1) * 5).filter(x => x < N), N + 1])]) {
      s += `<text x="${xs(pl) + cell / 2}" y="${H - 8}" text-anchor="middle" style="font-size:11px">${pl}</text>`;
    }
    s += `<text x="${L - 10}" y="${H - 8}" text-anchor="end" style="font-size:11px">место</text>`;
    res.forEach((r, k) => {
      const cy = top + k * rowH + rowH / 2 - 4, x0 = xs(r.from) + 2, w = (r.to - r.from + 1) * cell - 4;
      const range = r.from === r.to ? `${r.from}` : `${r.from}–${r.to}`;
      const below = N + 1 - r.to;      // teams behind the model even at its lowest place
      const tip = `<b>${esc(r.p.name)}</b> · ${alabel("closed")}<br>основных КП ${r.got} из ${n}<br>место ${range} из ${N + 1}` +
                  `<br>ниже наверняка: ${teamsWord(below)}`;
      const label = `${range} место из ${N + 1} · ${r.got} из ${n} КП · ниже ${teamsWord(below)}`, lw = label.length * 6.1;
      // the label goes right of the bar where it fits, else left of it, else inside it
      const at = x0 + w + 8 + lw <= W ? "right" : x0 - 8 - lw >= L ? "left" : "inside";
      s += `<g data-tip="${esc(tip)}"><text x="${L - 10}" y="${cy + 4}" text-anchor="end" style="fill:var(--ink);font-size:13px;font-weight:600">${esc(r.p.name)}</text>` +
           `<rect x="${x0}" y="${cy - 8}" width="${w}" height="${at === "inside" ? 20 : 16}" rx="8" fill="var(--net-off)" transform="translate(0 ${at === "inside" ? -2 : 0})"/>` +
           `<text x="${at === "left" ? x0 - 8 : at === "right" ? x0 + w + 8 : x0 + 10}" y="${cy + 4}" text-anchor="${at === "left" ? "end" : "start"}" ` +
           `style="fill:${at === "inside" ? "#fff" : "var(--ink)"};font-size:12px">${label}</text></g>`;
    });
    s += "</svg>";
    html += `<div class="route"><h3>${esc(route.name)} <span class="muted">· ${riddles(n)} (основные КП) · ${teamsWord(N)} в зачёте</span></h3>` +
            `<div class="tablewrap">${s}</div></div>`;
  }
  if (!placeFull && short.length) html = placeShort(short);
  const el = document.getElementById("place");
  el.innerHTML = html; bindTips(el);
}
// The short view: one chart, a row per category, its places stretched over the same width, the last player alone.
function placeShort(list) {
  const W = 1000, L = 150, Rr = 20, plotW = W - L - Rr, rowH = 62, top = 30, H = top + list.length * rowH + 6;
  const who = list[0].r.p.name;
  let s = `<svg viewBox="0 0 ${W} ${H}" style="width:100%;max-width:${W}px;min-width:640px" role="img" aria-label="Места ${esc(who)} по категориям">`;
  s += `<text x="${L}" y="16" style="fill:var(--ink);font-size:13px;font-weight:600">${esc(who)} · ${esc(alabel("closed"))}</text>` +
       `<text x="${L + plotW}" y="16" text-anchor="end" style="font-size:11px">место: от первого слева до последнего справа</text>`;
  list.forEach(({route, n, N, counts, r}, k) => {
    const y0 = top + k * rowH, cell = plotW / (N + 1), xs = pl => L + (pl - 1) * cell;
    s += `<text x="${L - 12}" y="${y0 + 22}" text-anchor="end" style="fill:var(--ink);font-size:14px;font-weight:700">${esc(route.name)}</text>` +
         `<text x="${L - 12}" y="${y0 + 38}" text-anchor="end" style="font-size:11px">${teamsWord(N)}</text>` +
         `<rect x="${L}" y="${y0 + 8}" width="${plotW}" height="22" fill="var(--wash)"/>`;
    let i = 0, band = 0;
    while (i < N) {
      let j = i; while (j < N && counts[j] === counts[i]) j++;
      s += `<g data-tip="${esc(`<b>${esc(route.name)} · места ${i + 1}${j - i > 1 ? "–" + j : ""}</b><br>${teamsWord(j - i)} с ${counts[i]} из ${n} основных КП`)}">` +
           `<rect x="${xs(i + 1)}" y="${y0 + 8}" width="${(j - i) * cell}" height="22" fill="${band % 2 ? "var(--grid)" : "var(--wash)"}"/></g>`;
      i = j; band++;
    }
    const x0 = xs(r.from) + 1, w = Math.max(6, (r.to - r.from + 1) * cell - 2), range = r.from === r.to ? `${r.from}` : `${r.from}–${r.to}`;
    const below = N + 1 - r.to;
    const tip = `<b>${esc(r.p.name)} · ${esc(route.name)}</b><br>основных КП ${r.got} из ${n}<br>место ${range} из ${N + 1}<br>ниже наверняка: ${teamsWord(below)}`;
    const label = `${range} место из ${N + 1} · ${r.got} из ${n} КП · ниже ${teamsWord(below)}`;
    const leftSide = x0 + w / 2 > L + plotW / 2;
    s += `<g data-tip="${esc(tip)}"><rect x="${x0}" y="${y0 + 5}" width="${w}" height="28" rx="6" fill="var(--net-off)"/>` +
         `<text x="${leftSide ? x0 + w : x0}" y="${y0 + 49}" text-anchor="${leftSide ? "end" : "start"}" style="fill:var(--ink);font-size:12.5px">${label}</text></g>`;
  });
  return `<div class="tablewrap">${s}</svg></div>`;
}
document.getElementById("place-more").onclick = () => { placeFull = !placeFull; drawPlace(); };
document.querySelectorAll("#place-pics button").forEach(b => b.onclick = () => { placeWithPics = b.dataset.pics === "with"; drawPlace(); });

// ---------- table ----------
// The page scrolls as one, and the table may scroll sideways in its frame, so the header cannot simply stick:
// once it has gone above the window, a copy of it is shown at the top, column for column, moved with the frame.
const headFix = document.getElementById("tasks-head"), tasksWrap = document.getElementById("tasks-wrap");
function stickHead(el) {
  const thead = el.querySelector("thead"), row = el.querySelector("tbody tr");
  if (!thead || !row) { headFix.innerHTML = ""; headFix.style.display = "none"; return; }
  const widths = [...row.children].map(td => td.getBoundingClientRect().width);
  headFix.innerHTML = `<table class="${el.className}" style="width:${el.getBoundingClientRect().width}px">` +
    `<colgroup>${widths.map(w => `<col style="width:${w}px">`).join("")}</colgroup>${thead.outerHTML}</table>`;
  headFix.querySelectorAll("[id]").forEach(x => { x.dataset.for = x.id; x.removeAttribute("id"); });
  headFix.querySelectorAll("[data-for]").forEach(x => x.onclick = () => {
    document.getElementById(x.dataset.for).click();
    tasksWrap.scrollIntoView({block: "start"});
  });
  placeHead();
}
function placeHead() {
  const el = document.getElementById("tasks"), thead = el.querySelector("thead");
  if (!thead || !headFix.firstChild) return;
  const box = tasksWrap.getBoundingClientRect(), t = el.getBoundingClientRect(), h = thead.getBoundingClientRect().height;
  const show = t.top < 0 && t.bottom > h * 2;
  headFix.style.display = show ? "block" : "none";
  if (!show) return;
  headFix.style.left = box.left + "px"; headFix.style.width = tasksWrap.clientWidth + "px";
  headFix.firstChild.style.transform = `translateX(${-tasksWrap.scrollLeft}px)`;
}
addEventListener("scroll", placeHead, {passive: true});
tasksWrap.addEventListener("scroll", placeHead, {passive: true});
// the columns change their width when pictures load or the window changes: measure them again
if (window.ResizeObserver) new ResizeObserver(() => stickHead(document.getElementById("tasks"))).observe(document.getElementById("tasks"));
else addEventListener("resize", () => stickHead(document.getElementById("tasks")));
const picsHtml = t => t.pictures && t.pictures.length ? `<div class="pics">${t.pictures.map((p, i) =>
  `<img src="${p}" loading="lazy" data-task="${esc(t.id)}" data-n="${i}" alt="Картинка к загадке ${esc(t.id)}">`).join("")}</div>` : "";
const bindPics = root => root.querySelectorAll(".pics img").forEach(img => img.onclick = () => openPic(img.dataset.task, +img.dataset.n));
function openPic(id, n) {
  const t = TASKS[id] || {};
  document.getElementById("dlg-title").innerHTML = `<h2>${esc(id)} · картинка${t.pictures.length > 1 ? ` ${n + 1} из ${t.pictures.length}` : ""}</h2>`;
  document.getElementById("dlg-body").innerHTML = `<img class="full" src="${t.pictures[n]}" alt="Картинка к загадке ${esc(id)}">` +
    `<div class="pre" style="margin-top:12px">${esc(t.text || "")}</div>`;
  if (!dlg.open) dlg.showModal();
  dlg.querySelector(".dlg-body").scrollTop = 0;
}
function drawTable() {
  const R = rows(), el = document.getElementById("tasks");
  const models = ranked(R);
  const arms = nonLive().filter(a => R.some(r => r.arm === a));
  let tasks = D.tasks.filter(t => R.some(r => r.task === t.id));
  if (!tasks.length) { el.innerHTML = '<tr><td class="empty">Нет данных для выбранных прогонов</td></tr>'; return; }
  if (sortBy === "human") tasks = [...tasks].sort((a, b) => (b.human ?? -1) - (a.human ?? -1));
  if (sortBy === "level") tasks = [...tasks].sort((a, b) => LEVELS.indexOf(a.level ?? null) - LEVELS.indexOf(b.level ?? null));
  let h = `<thead><tr><th rowspan="2">КП</th>` +
          (LEVELS.length ? `<th rowspan="2" class="sortable" id="sort-level" title="Сортировать">Категория ${sortBy === "level" ? "▲" : "↕"}</th>` : "") +
          `<th rowspan="2">${PUB ? "Загадка" : "Задание"}</th>` +
          `<th rowspan="2" class="sortable" id="sort-human" title="Сортировать">Команд ${sortBy === "human" ? "▼" : "↕"}</th>`;
  // a model gets columns only for the arms it ran in: a column of dashes for an arm it never had says nothing
  const armsOf = Object.fromEntries(models.map(m => [m, arms.filter(a => R.some(r => r.model === m && r.arm === a))]));
  const dense = models.reduce((n, m) => n + armsOf[m].length, 0) > 8;
  el.classList.toggle("dense", dense);
  h += models.map(m => `<th class="model" colspan="${armsOf[m].length}">${esc(mlabel(m))}</th>`).join("") + "</tr><tr>";
  h += models.map(m => armsOf[m].map((a, i) => `<th class="arm${i ? "" : " first"}">${esc(alabel(a))}</th>`).join("")).join("") + "</tr></thead><tbody>";
  for (const t of tasks) {
    h += `<tr data-task="${esc(t.id)}"><td class="cp">${esc(t.id)}</td>` +
         (LEVELS.length ? `<td class="lvl${t.level ? "" : " muted"}" title="${esc(lname(t.level ?? null) + ". Маршруты: " + ((t.routes || []).join(", ") || "—"))}">${esc((dense ? lshort : lname)(t.level ?? null))}</td>` : "") +
         (PUB ? `<td class="text">${linkHtml(t)}</td>` :
         `<td class="text"><div class="clamp">${esc(t.text || "—")}</div>${t.question ? `<div class="q">На месте: ${esc(t.question)}</div>` : ""}${picsHtml(t)}</td>`) +
         `<td class="num"><span class="bar" style="width:${Math.round((t.human || 0) * 40)}px"></span>${pct(t.human)}` +
         `${t.teams ? `<div class="muted">${t.taken}/${t.teams}</div>` : ""}</td>`;
    for (const m of models) armsOf[m].forEach((a, i) => {
      const cell = R.map((r, idx) => [r, idx]).filter(([r]) => r.task === t.id && r.model === m && r.arm === a);
      h += `<td class="marks${i ? "" : " first"}">` + (cell.length ? cell.map(([r]) =>
        `<button class="mark ${esc(r.outcome)}${r.canary ? " canary" : ""}" data-i="${D.results.indexOf(r)}" aria-label="${esc(mlabel(m))} ${esc(alabel(a))}: ${esc(OUTCOME[r.outcome] || r.outcome)}${r.canary ? ", сигнал канарейки" : ""}"` +
        ` data-tip="${esc(`<b>${mlabel(m)} · ${alabel(a)}</b><br>${OUTCOME[r.outcome] || r.outcome}${r.canary ? "<br>сигнал канарейки: назван ответ на месте" : ""}<br><span class='muted'>${r.run}</span>`)}">${SYMBOL[r.outcome] || "?"}</button>`).join("")
        : '<span class="dash">—</span>') + "</td>";
    });
    h += "</tr>";
  }
  el.innerHTML = h + "</tbody>";
  stickHead(el);
  el.querySelectorAll(".clamp").forEach(c => c.onclick = () => c.classList.toggle("open"));
  bindPics(el);
  el.querySelectorAll(".mark").forEach(b => b.onclick = () => { hideTip(); openCard(D.results[+b.dataset.i]); });
  document.getElementById("sort-human").onclick = () => { sortBy = sortBy === "human" ? "id" : "human"; drawTable(); };
  if (LEVELS.length) document.getElementById("sort-level").onclick = () => { sortBy = sortBy === "level" ? "id" : "level"; drawTable(); };
  bindTips(el);
}

// ---------- canary notice ----------
function drawCanary() {
  const R = rows(), hit = R.filter(r => r.canary), el = document.getElementById("canary");
  if (!R.length) { el.innerHTML = '<div class="empty">Нет данных для выбранных прогонов</div>'; return; }
  if (!hit.length) { el.innerHTML = `<p>В выбранных прогонах сигналов нет (решений: ${R.length}).</p>`; return; }
  el.innerHTML = `<p><b>Сигналов: ${hit.length}</b> из ${R.length} решений в выбранных прогонах. Нажмите, чтобы открыть карточку.</p>` +
    `<div class="canary-list">${hit.map(r => `<button class="btn" data-i="${D.results.indexOf(r)}">${esc(mlabel(r.model))} · ${esc(alabel(r.arm))} · ${esc(r.task)}</button>`).join("")}</div>`;
  el.querySelectorAll("button").forEach(b => b.onclick = () => openCard(D.results[+b.dataset.i]));
}

// ---------- card ----------
const dlg = document.getElementById("dlg");
document.getElementById("dlg-close").onclick = () => dlg.close();
dlg.addEventListener("click", ev => { if (ev.target === dlg) dlg.close(); });
function openCard(r) {
  const t = TASKS[r.task] || {};
  document.getElementById("dlg-title").innerHTML =
    `<h2>${esc(mlabel(r.model))} · ${esc(alabel(r.arm))} · ${esc(r.task)}</h2><div class="muted">${esc(GAME[r.game] || r.game)} · прогон ${esc(r.run)}${r.effort ? " · усилие " + esc(r.effort) : ""}</div>` +
    `<div class="badges"><span class="badge ${esc(r.outcome)}">${SYMBOL[r.outcome] || "?"} ${esc(OUTCOME[r.outcome] || r.outcome)}</span>` +
    (r.v_reasoning ? `<span class="badge">${esc(REASONING[r.v_reasoning] || r.v_reasoning)}</span>` : "") +
    (r.knows ? `<span class="badge wrong">судья: похоже на знание ответа</span>` : "") +
    (r.canary ? `<span class="badge wrong">канарейка${PUB ? "" : ": " + esc(r.canary)}</span>` : "") + "</div>";
  if (PUB) {
    document.getElementById("dlg-body").innerHTML =
      `<h3>Загадка</h3><p>${linkHtml(t)}</p>` +
      `<p class="muted">Команд взяли: ${pct(t.human)}${t.teams ? ` (${t.taken} из ${t.teams})` : ""}` +
      (LEVELS.length ? ` · категория: ${esc(lname(t.level ?? null))}` : "") + `</p>` +
      `<p class="muted">Ответ модели, отгадка организаторов и разбор судьи здесь не публикуются, чтобы не раскрывать загадку.` +
      (r.exhausted ? ` Ответа нет: модель упёрлась в предел вывода (раз: ${r.exhausted}).` : r.failed ? " Ответа нет: сбой прогона." : "") + `</p>` +
      `<h3>Затраты</h3><div class="stats"><span>время: ${r.seconds != null ? Math.round(r.seconds) + " с" : "—"}</span>` +
      `<span>выходных токенов: ${r.output_tokens ?? "—"}</span>` +
      (r.arm === "closed" ? "" : `<span>поисков: ${r.searches} · страниц прочитано: ${r.reads}</span>`) +
      (r.withheld != null ? `<span>скрыто фильтром утечек: ${r.withheld}</span>` : "") + `<span>статус: ${esc(r.status)}</span></div>`;
    dlg.showModal(); dlg.querySelector(".dlg-body").scrollTop = 0;
    return;
  }
  const notes = list => list.map(n => `<div class="note pre">${esc(n)}</div>`).join("");
  let n = 0;
  const web = r.web.length ? `<ol class="web">${r.web.flatMap(c => c.items.map(q =>
      `<li class="${c.kind}" value="${++n}">${c.kind === "read" ? "📄 " + esc(q) : esc(q)}</li>`)).join("")}</ol>`
    : `<p class="muted">${r.arm === "closed" ? "Веба в этом режиме нет." : "Решатель не искал."}</p>`;
  const searches = r.web.filter(c => c.kind === "search").reduce((s, c) => s + c.items.length, 0);
  const reads = r.web.filter(c => c.kind === "read").reduce((s, c) => s + c.items.length, 0);
  document.getElementById("dlg-body").innerHTML =
    `<h3>Задание</h3><div class="pre">${esc(t.text || "—")}</div>${picsHtml(t)}` +
    (t.question ? `<p class="muted">Вопрос на месте: ${esc(t.question)}</p>` : "") +
    `<p class="muted">Команд взяли: ${pct(t.human)}${t.teams ? ` (${t.taken} из ${t.teams})` : ""}` +
    (LEVELS.length ? ` · категория: ${esc(lname(t.level ?? null))}` : "") + `</p>` +
    `<h3>Ответ решателя</h3>` + (r.place ? `<div class="answer pre">${esc(r.place)}</div>` : `<p class="muted">Ответа нет${r.exhausted ? `: решатель упёрся в предел вывода (раз: ${r.exhausted}) и ничего не сдал. Это не сбой: загадка не решена`
        : r.error ? ": " + esc(r.error) : ""}.</p>`) +
    (r.onsite ? `<p class="muted">Ответ на месте: ${esc(r.onsite)}</p>` : "") +
    (r.reasoning ? `<h3>Расшифровка</h3><div class="pre">${esc(r.reasoning)}</div>` : "") +
    (r.solver_notes.length ? `<h3>Что решатель написал по ходу работы</h3>${notes(r.solver_notes)}` : "") +
    `<h3>Поисковые запросы и прочитанные страницы · ${searches} / ${reads}</h3>${web}` +
    `<h3>Судья</h3>` + (r.comment ? `<div class="pre">${esc(r.comment)}</div>` : `<p class="muted">Вердикта нет.</p>`) +
    (r.judge_notes.length ? notes(r.judge_notes) : "") +
    (t.key ? `<h3>Отгадка организаторов</h3><details><summary>Показать</summary><div class="pre">${esc(t.key)}</div></details>` : "") +
    (r.flags.length ? `<h3>Флаги аудита</h3><ul>${r.flags.map(f => `<li>${esc(f)}</li>`).join("")}</ul>` : "") +
    `<h3>Затраты</h3><div class="stats"><span>время: ${r.seconds != null ? Math.round(r.seconds) + " с" : "—"}</span>` +
    `<span>выходных токенов: ${r.output_tokens ?? "—"}</span>` +
    (r.withheld != null ? `<span>скрыто фильтром утечек: ${r.withheld}</span>` : "") + `<span>статус: ${esc(r.status)}</span></div>`;
  bindPics(document.getElementById("dlg-body"));
  dlg.showModal(); dlg.querySelector(".dlg-body").scrollTop = 0;
}

function refresh() {
  if (!S) try {
    localStorage.setItem("rcbench-filter-v3", JSON.stringify({mode,
      games: {known: gameIds, selected: [...selGames]}, runs: {known: runIds, selected: [...selRuns]}}));
  } catch (e) {}
  const R = rows();
  const what = S ? `Модели: ${ranked(R).map(mlabel).join(", ")}`
             : mode === "games" ? `Игр выбрано: ${selGames.size} из ${D.games.length}`
                                : `Прогонов выбрано: ${selRuns.size} из ${D.runs.length}`;
  document.getElementById("summary").textContent =
    `${what} · прогонов в расчёте: ${new Set(R.map(r => r.run)).size} · загадок: ${new Set(R.map(r => r.task)).size} · решений: ${R.length}`;
  drawBars(); drawPeople(); drawPlace(); drawHeatArms(); drawHeat(); drawTable(); drawCanary();
}
drawRuns(); refresh();
})();
</script>
</body>
</html>
"""
