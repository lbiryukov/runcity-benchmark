"""One self-contained HTML page over one or more runs: a run filter, solved share by model and arm, a heatmap of
the weakest model a riddle needed against the teams' success, and every riddle with each model's verdicts and their cards.

The page holds what the judge saw, the organisers' key included, so it is as private as `runs/` itself.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from .grade import DECLINED, NOT_SCORED, clues_of, latest

# Model families, each ordered weakest first. That order is what "the weakest model that solved a riddle" means,
# and it exists only inside a family: nothing says in advance how a model of one vendor ranks against another's.
MODEL_RANK = {"haiku": 1, "sonnet": 2, "opus": 3, "fable": 4}        # Claude
GPT_TIERS = ("luna", "terra", "sol", "astra")                        # OpenAI's tiers, cheapest first
GPT = re.compile(r"gpt-(\d+(?:\.\d+)*)(?:-([a-z]+))?")
FAMILY_ORDER = ("Claude", "GPT")
ARM_ORDER = ["closed", "snapshot", "dated", "live"]


def model_key(label: str) -> str:
    """'claude-sonnet-5-5', 'Sonnet', 'sonnet' → 'sonnet'; anything else is kept as given, lower-cased."""
    low = (label or "").lower()
    return next((m for m in MODEL_RANK if m in low), low)


def model_info(key: str) -> dict:
    """Family, names and place in the family of a model key: 'gpt-6.2-sol' is GPT-6.2 Sol of the GPT family,
    after every Luna and Terra and after an earlier Sol."""
    if key in MODEL_RANK:
        return {"family": "Claude", "label": key.title(), "short": key.title(), "rank": [MODEL_RANK[key]]}
    gpt = GPT.fullmatch(key)
    if gpt:
        version, tier = gpt.group(1), gpt.group(2) or ""
        name = f"{version} {tier.title()}".strip()
        return {"family": "GPT", "label": f"GPT-{name}", "short": name,
                "rank": [GPT_TIERS.index(tier) if tier in GPT_TIERS else len(GPT_TIERS), *map(int, version.split("."))]}
    return {"family": "Другие", "label": key, "short": key, "rank": []}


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
            try:
                first = json.loads(_result_text(block))
            except (json.JSONDecodeError, TypeError):
                first = {}
    return notes, first or {}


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


def collect(run_dirs: list[Path]) -> dict:
    runs, results, tasks = [], [], {}
    for run_dir in run_dirs:
        manifest_path, results_path = run_dir / "run.json", run_dir / "results.jsonl"
        if not results_path.is_file():
            continue
        manifest = json.loads(manifest_path.read_text(encoding="utf-8")) if manifest_path.is_file() else {}
        rows = latest([json.loads(line) for line in results_path.open(encoding="utf-8") if line.strip()])
        run_id = manifest.get("run_id") or run_dir.name
        model = model_key(manifest.get("model") or (rows[0]["model"] if rows else ""))
        games = sorted({r["task_id"].partition("/")[0] for r in rows})
        runs.append({"id": run_id, "model": model, "effort": manifest.get("effort"), "games": games,
                     "arms": manifest.get("arms") or sorted({r["mode"] for r in rows}),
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
    return {"runs": runs, "results": results, "arms": arms, "models": models,
            "games": [{"id": g, "title": titles[g]} for g in games],
            "model_info": {m: model_info(m) for m in models},
            "tasks": [tasks[t] for t in sorted(tasks, key=_cp_order)]}


def render(data: dict) -> str:
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    return TEMPLATE.replace("/*DATA*/", payload)


def build(run_dirs: list[Path], out: Path) -> dict:
    data = collect(run_dirs)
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
}
@media (prefers-color-scheme: dark) {
  :root:where(:not([data-theme="light"])) {
    color-scheme: dark;
    --page: #0b0b0b; --surface: #191919; --ink: #efefef; --ink-2: #9c9c9c; --grid: #303030; --axis: #474747;
    --ring: rgba(255,255,255,0.10); --wash: rgba(255,255,255,0.05); --accent: #338ced;
    --arm-closed: #338ced; --arm-snapshot: #e76624; --arm-dated: #00a888; --arm-live: #d28e05;
    --none: #474747; --good-ink: #53c556; --canary: #a98bf5;
    --seq-lo: #0f4a96; --seq-hi: #9dc8f7; --on-lo: #efefef; --on-hi: #0b0b0b;
  }
}
:root[data-theme="dark"] {
  color-scheme: dark;
  --page: #0b0b0b; --surface: #191919; --ink: #efefef; --ink-2: #9c9c9c; --grid: #303030; --axis: #474747;
  --ring: rgba(255,255,255,0.10); --wash: rgba(255,255,255,0.05); --accent: #338ced;
  --arm-closed: #338ced; --arm-snapshot: #e76624; --arm-dated: #00a888; --arm-live: #d28e05;
  --none: #474747; --good-ink: #53c556; --canary: #a98bf5;
  --seq-lo: #0f4a96; --seq-hi: #9dc8f7; --on-lo: #efefef; --on-hi: #0b0b0b;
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
.segs { display: flex; gap: 8px; flex-wrap: wrap; justify-content: flex-end; }
.note { margin: 10px 0 0; }
.seg { display: inline-flex; border: 1px solid var(--ring); border-radius: 8px; overflow: hidden; }
.seg button { border: 0; background: transparent; color: var(--ink); padding: 4px 12px; cursor: pointer; font: inherit; font-size: 13px; }
.seg button[aria-pressed="true"] { background: var(--accent); color: #fff; }
.row { display: flex; justify-content: space-between; align-items: flex-start; gap: 12px; flex-wrap: wrap; }
.legend { display: flex; gap: 14px; flex-wrap: wrap; font-size: 13px; color: var(--ink-2); margin: 6px 0; }
.legend i { display: inline-block; width: 10px; height: 10px; border-radius: 3px; margin-right: 5px; vertical-align: -1px; }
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
td.cp { white-space: nowrap; color: var(--ink-2); }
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
.stats { display: flex; gap: 16px; flex-wrap: wrap; color: var(--ink-2); font-size: 12px; }
</style>
</head>
<body>
<main>
  <h1>Бенчмарк загадок Бегущего города</h1>
  <p class="sub" id="summary"></p>

  <section class="card">
    <div class="row">
      <div><h2 id="filter-title">Игры</h2><p class="sub" id="filter-sub"></p></div>
      <div><span class="seg" id="filter-mode" role="group" aria-label="Фильтр">
          <button data-mode="games">По играм</button><button data-mode="runs">По прогонам</button></span>
        <button class="btn" id="all">Все</button> <button class="btn" id="none">Ни одного</button></div>
    </div>
    <div class="filters" id="runs"></div>
  </section>

  <section class="card">
    <h2>Решено загадок, %</h2>
    <p class="sub">Доля загадок, где судья признал место верным (correct), по модели и режиму. Сбои инфраструктуры и
      ответы без вердикта в знаменатель не входят. В фильтре по играм у каждой модели, ветки и загадки берётся
      решение из последнего прогона; в фильтре по прогонам решения выбранных прогонов складываются.</p>
    <div class="legend" id="bars-legend"></div>
    <div class="tablewrap" id="bars"></div>
    <p class="sub note" id="bars-note" hidden></p>
  </section>

  <section class="card">
    <div class="row">
      <div><h2>Какая модель понадобилась</h2>
        <p class="sub">В клетке — число загадок. По горизонтали — доля команд, взявших КП на игре; по вертикали — самая
          слабая модель выбранного семейства, решившая загадку в выбранном режиме: модели сравниваются по силе только
          внутри семейства. Нажмите на клетку, чтобы увидеть её загадки.</p></div>
      <div class="segs"><div class="seg" id="heat-fam" role="group" aria-label="Семейство моделей"></div>
        <div class="seg" id="heat-arm" role="group" aria-label="Режим"></div></div>
    </div>
    <div class="tablewrap" id="heat"></div>
  </section>

  <section class="card">
    <h2>Загадки</h2>
    <p class="sub">✓ — место верно, ≈ — рядом, ✗ — неверно, ? — нет вердикта или сбой. Нажмите на значок, чтобы открыть
      карточку решения. Несколько значков в ячейке — несколько прогонов. <span class="dot-canary"></span> в углу
      значка — сигнал канарейки (см. внизу страницы).</p>
    <div class="tablewrap"><table id="tasks"></table></div>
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
const family = m => (INFO[m] && INFO[m].family) || "Другие";
const SYMBOL = {correct: "✓", partial: "≈", wrong: "✗", infra: "?", declined: "⊘", ungraded: "?"};
const OUTCOME = {correct: "место верно", partial: "рядом", wrong: "неверно", infra: "сбой инфраструктуры",
                 declined: "остановлено классификатором", ungraded: "нет вердикта"};
const REASONING = {matches: "ход решения совпал", partial: "ход решения частично", different: "ход решения другой",
                   none: "хода решения нет"};
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const pct = v => v == null ? "—" : Math.round(v * 100) + "%";
const armColor = a => `var(--arm-${a}, var(--ink-2))`;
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
let saved = null;
try { saved = JSON.parse(localStorage.getItem("rcbench-filter-v3") || "null"); } catch (e) {}
let mode = saved && saved.mode === "runs" ? "runs" : "games";
const selGames = restore(saved && saved.games, gameIds, new Set(gameIds));
const selRuns = restore(saved && saved.runs, runIds, newestRuns());
const runTitle = r => `${r.games.map(g => GAME[g] || g).join(", ")} · ${mlabel(r.model)} · ${r.arms.join(", ")}`;
const nonLive = () => D.arms.filter(a => a !== "live");
let heatArm = nonLive().includes("dated") ? "dated" : nonLive()[0];
let heatFam = null;                                     // the family whose ladder the chart shows
let sortBy = "id";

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
function drawBars() {
  const R = rows();
  const models = D.models.filter(m => R.some(r => r.model === m));
  const arms = D.arms.filter(a => R.some(r => r.arm === a));
  document.getElementById("bars-legend").innerHTML = arms.map(a => `<span><i style="background:${armColor(a)}"></i>${esc(a)}</span>`).join("");
  const el = document.getElementById("bars");
  if (!models.length) { el.innerHTML = '<div class="empty">Нет данных для выбранных прогонов</div>'; return; }
  const fams = [...new Set(models.map(family))];
  const W = 760, B = fams.length > 1 ? 56 : 32, T = 22, H = 226 + T + B, L = 44, plotH = H - B - T;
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
    s += `<text x="${gx + groupW / 2}" y="${T + plotH + 22}" text-anchor="middle" style="fill:var(--ink);font-size:13px">${esc(fams.length > 1 ? mshort(m) : mlabel(m))}</text>`;
  });
  if (fams.length > 1) fams.forEach(f => {            // the models of a family stand together: one caption under them
    const first = models.findIndex(m => family(m) === f), n = models.filter(m => family(m) === f).length;
    const x1 = L + first * groupW + 10, x2 = L + (first + n) * groupW - 10, yy = T + plotH + 34;
    s += `<line x1="${x1}" x2="${x2}" y1="${yy}" y2="${yy}" stroke="var(--axis)"/>`;
    s += `<text x="${(x1 + x2) / 2}" y="${yy + 16}" text-anchor="middle" style="font-size:12px">${esc(f)}</text>`;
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
function weakest(taskId, arm, R, fam) {
  const sub = R.filter(r => r.task === taskId && r.arm === arm && family(r.model) === fam);
  if (!sub.some(scored)) return null;
  const solved = D.models.filter(m => sub.some(r => r.model === m && r.outcome === "correct"));   // D.models: weakest first in a family
  return {model: solved.length ? solved[0] : null, by: solved.map(mlabel),
          tried: D.models.filter(m => sub.some(r => r.model === m && scored(r))).map(mlabel)};
}
function drawHeatArms() {
  const box = document.getElementById("heat-arm"), arms = nonLive();
  if (!arms.includes(heatArm)) heatArm = arms[0];
  box.innerHTML = arms.map(a => `<button aria-pressed="${a === heatArm}" data-arm="${esc(a)}">${esc(a)}</button>`).join("");
  box.querySelectorAll("button").forEach(b => b.onclick = () => { heatArm = b.dataset.arm; drawHeatArms(); drawHeat(); });
  // the families that have a scored answer in this arm; the switch is shown only when there is a choice
  const R = rows(), fbox = document.getElementById("heat-fam");
  const fams = [...new Set(D.models.filter(m => R.some(r => r.model === m && r.arm === heatArm && scored(r))).map(family))];
  if (!fams.includes(heatFam)) heatFam = fams[0] || null;
  fbox.hidden = fams.length < 2;
  fbox.innerHTML = fams.map(f => `<button aria-pressed="${f === heatFam}" data-fam="${esc(f)}">${esc(f)}</button>`).join("");
  fbox.querySelectorAll("button").forEach(b => b.onclick = () => { heatFam = b.dataset.fam; drawHeatArms(); drawHeat(); });
}
function drawHeat() {
  closePop();
  const R = rows(), el = document.getElementById("heat");
  const pts = D.tasks.map(t => ({t, w: weakest(t.id, heatArm, R, heatFam)})).filter(p => p.w && p.t.human != null);
  if (!pts.length) { el.innerHTML = '<div class="empty">Нет загадок с вердиктом в этом режиме</div>'; return; }
  // rows from the easiest riddles to the hardest: the models that ran in this arm, weakest first, then "nobody"
  const levels = [...D.models.filter(m => family(m) === heatFam && R.some(r => r.model === m && r.arm === heatArm && scored(r))), null];
  const W = 760, L = 112, R0 = 84, T = 22, B = 40, rowH = 36, plotW = W - L - R0, cw = plotW / BINS;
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
    `<div class="muted">${riddles(c.list.length)} · режим ${esc(heatArm)}, модели ${esc(heatFam)}. Нажмите на загадку, чтобы перейти к ней в таблице.</div></div>` +
    `<button class="btn" id="pop-close" aria-label="Закрыть">✕</button></div><div class="pop-list">` +
    c.list.map(({t, w}) => `<button class="pop-item" data-task="${esc(t.id)}"><span class="line"><span><b>${esc(t.id)}</b> · команд ${pct(t.human)}` +
      `${t.teams ? ` (${t.taken}/${t.teams})` : ""}</span><span class="go">к таблице ↓</span></span>` +
      `<span class="txt">${esc(t.text || "—")}</span>` +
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

// ---------- table ----------
function drawTable() {
  const R = rows(), el = document.getElementById("tasks");
  const models = D.models.filter(m => R.some(r => r.model === m));
  const arms = nonLive().filter(a => R.some(r => r.arm === a));
  let tasks = D.tasks.filter(t => R.some(r => r.task === t.id));
  if (!tasks.length) { el.innerHTML = '<tr><td class="empty">Нет данных для выбранных прогонов</td></tr>'; return; }
  if (sortBy === "human") tasks = [...tasks].sort((a, b) => (b.human ?? -1) - (a.human ?? -1));
  let h = `<thead><tr><th rowspan="2">КП</th><th rowspan="2">Задание</th>` +
          `<th rowspan="2" class="sortable" id="sort-human" title="Сортировать">Команд ${sortBy === "human" ? "▼" : "↕"}</th>`;
  h += models.map(m => `<th class="model" colspan="${arms.length}">${esc(mlabel(m))}</th>`).join("") + "</tr><tr>";
  h += models.map(() => arms.map((a, i) => `<th class="arm${i ? "" : " first"}">${esc(a)}</th>`).join("")).join("") + "</tr></thead><tbody>";
  for (const t of tasks) {
    h += `<tr data-task="${esc(t.id)}"><td class="cp">${esc(t.id)}</td>` +
         `<td class="text"><div class="clamp">${esc(t.text || "—")}</div>${t.question ? `<div class="q">На месте: ${esc(t.question)}</div>` : ""}</td>` +
         `<td class="num"><span class="bar" style="width:${Math.round((t.human || 0) * 40)}px"></span>${pct(t.human)}` +
         `${t.teams ? `<div class="muted">${t.taken}/${t.teams}</div>` : ""}</td>`;
    for (const m of models) arms.forEach((a, i) => {
      const cell = R.map((r, idx) => [r, idx]).filter(([r]) => r.task === t.id && r.model === m && r.arm === a);
      h += `<td class="marks${i ? "" : " first"}">` + (cell.length ? cell.map(([r]) =>
        `<button class="mark ${esc(r.outcome)}${r.canary ? " canary" : ""}" data-i="${D.results.indexOf(r)}" aria-label="${esc(mlabel(m))} ${esc(a)}: ${esc(OUTCOME[r.outcome] || r.outcome)}${r.canary ? ", сигнал канарейки" : ""}"` +
        ` data-tip="${esc(`<b>${mlabel(m)} · ${a}</b><br>${OUTCOME[r.outcome] || r.outcome}${r.canary ? "<br>сигнал канарейки: назван ответ на месте" : ""}<br><span class='muted'>${r.run}</span>`)}">${SYMBOL[r.outcome] || "?"}</button>`).join("")
        : '<span class="dash">—</span>') + "</td>";
    });
    h += "</tr>";
  }
  el.innerHTML = h + "</tbody>";
  el.querySelectorAll(".clamp").forEach(c => c.onclick = () => c.classList.toggle("open"));
  el.querySelectorAll(".mark").forEach(b => b.onclick = () => { hideTip(); openCard(D.results[+b.dataset.i]); });
  document.getElementById("sort-human").onclick = () => { sortBy = sortBy === "human" ? "id" : "human"; drawTable(); };
  bindTips(el);
}

// ---------- canary notice ----------
function drawCanary() {
  const R = rows(), hit = R.filter(r => r.canary), el = document.getElementById("canary");
  if (!R.length) { el.innerHTML = '<div class="empty">Нет данных для выбранных прогонов</div>'; return; }
  if (!hit.length) { el.innerHTML = `<p>В выбранных прогонах сигналов нет (решений: ${R.length}).</p>`; return; }
  el.innerHTML = `<p><b>Сигналов: ${hit.length}</b> из ${R.length} решений в выбранных прогонах. Нажмите, чтобы открыть карточку.</p>` +
    `<div class="canary-list">${hit.map(r => `<button class="btn" data-i="${D.results.indexOf(r)}">${esc(mlabel(r.model))} · ${esc(r.arm)} · ${esc(r.task)}</button>`).join("")}</div>`;
  el.querySelectorAll("button").forEach(b => b.onclick = () => openCard(D.results[+b.dataset.i]));
}

// ---------- card ----------
const dlg = document.getElementById("dlg");
document.getElementById("dlg-close").onclick = () => dlg.close();
dlg.addEventListener("click", ev => { if (ev.target === dlg) dlg.close(); });
function openCard(r) {
  const t = TASKS[r.task] || {};
  document.getElementById("dlg-title").innerHTML =
    `<h2>${esc(mlabel(r.model))} · ${esc(r.arm)} · ${esc(r.task)}</h2><div class="muted">${esc(GAME[r.game] || r.game)} · прогон ${esc(r.run)}${r.effort ? " · усилие " + esc(r.effort) : ""}</div>` +
    `<div class="badges"><span class="badge ${esc(r.outcome)}">${SYMBOL[r.outcome] || "?"} ${esc(OUTCOME[r.outcome] || r.outcome)}</span>` +
    (r.v_reasoning ? `<span class="badge">${esc(REASONING[r.v_reasoning] || r.v_reasoning)}</span>` : "") +
    (r.knows ? `<span class="badge wrong">судья: похоже на знание ответа</span>` : "") +
    (r.canary ? `<span class="badge wrong">канарейка: ${esc(r.canary)}</span>` : "") + "</div>";
  const notes = list => list.map(n => `<div class="note pre">${esc(n)}</div>`).join("");
  let n = 0;
  const web = r.web.length ? `<ol class="web">${r.web.flatMap(c => c.items.map(q =>
      `<li class="${c.kind}" value="${++n}">${c.kind === "read" ? "📄 " + esc(q) : esc(q)}</li>`)).join("")}</ol>`
    : `<p class="muted">${r.arm === "closed" ? "Веба в этом режиме нет." : "Решатель не искал."}</p>`;
  const searches = r.web.filter(c => c.kind === "search").reduce((s, c) => s + c.items.length, 0);
  const reads = r.web.filter(c => c.kind === "read").reduce((s, c) => s + c.items.length, 0);
  document.getElementById("dlg-body").innerHTML =
    `<h3>Задание</h3><div class="pre">${esc(t.text || "—")}</div>` +
    (t.question ? `<p class="muted">Вопрос на месте: ${esc(t.question)}</p>` : "") +
    `<p class="muted">Команд взяли: ${pct(t.human)}${t.teams ? ` (${t.taken} из ${t.teams})` : ""}</p>` +
    `<h3>Ответ решателя</h3>` + (r.place ? `<div class="answer pre">${esc(r.place)}</div>` : `<p class="muted">Ответа нет${r.error ? ": " + esc(r.error) : ""}.</p>`) +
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
  dlg.showModal(); dlg.querySelector(".dlg-body").scrollTop = 0;
}

function refresh() {
  try {
    localStorage.setItem("rcbench-filter-v3", JSON.stringify({mode,
      games: {known: gameIds, selected: [...selGames]}, runs: {known: runIds, selected: [...selRuns]}}));
  } catch (e) {}
  const R = rows();
  const what = mode === "games" ? `Игр выбрано: ${selGames.size} из ${D.games.length}`
                                : `Прогонов выбрано: ${selRuns.size} из ${D.runs.length}`;
  document.getElementById("summary").textContent =
    `${what} · прогонов в расчёте: ${new Set(R.map(r => r.run)).size} · загадок: ${new Set(R.map(r => r.task)).size} · решений: ${R.length}`;
  drawBars(); drawHeatArms(); drawHeat(); drawTable(); drawCanary();
}
drawRuns(); refresh();
})();
</script>
</body>
</html>
"""
