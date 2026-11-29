"""One self-contained HTML page over one or more runs: a run filter, solved share by model and arm, the hardest
model a riddle needed against the teams' success, and every riddle with each model's verdicts and their cards.

The page holds what the judge saw, the organisers' key included, so it is as private as `runs/` itself.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from .grade import NOT_SCORED, latest

# Rank of a model in the "weakest model that solved it" chart; unknown models come after these.
MODEL_RANK = {"haiku": 1, "sonnet": 2, "opus": 3, "fable": 4}
ARM_ORDER = ["closed", "snapshot", "dated", "live"]


def model_key(label: str) -> str:
    """'claude-sonnet-5-5', 'Sonnet', 'sonnet' → 'sonnet'; anything else is kept as given, lower-cased."""
    low = (label or "").lower()
    return next((m for m in MODEL_RANK if m in low), low)


def _blocks(path: Path):
    """(role, block) for every content block of a saved subagent transcript."""
    if not path.is_file():
        return
    for line in path.open(encoding="utf-8"):
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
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
    """correct / partial / wrong as scored by `grade.summarize`; infra and ungraded stay out of the share."""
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
                "place": answer.get("place"), "reasoning": answer.get("reasoning"),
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
    models = sorted({r["model"] for r in results}, key=lambda m: (MODEL_RANK.get(m, 99), m))
    games = sorted({r["game"] for r in results})
    titles = {g: next((t["game"] for t in tasks.values() if t["id"].partition("/")[0] == g and t.get("game")), g)
              for g in games}
    # Oldest first: the page takes the last run as the newest one.
    runs.sort(key=lambda r: (r.get("created") or "", r["id"]))
    return {"runs": runs, "results": results, "arms": arms, "models": models,
            "games": [{"id": g, "title": titles[g]} for g in games],
            "model_rank": MODEL_RANK,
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
  --good: #0aac23; --warn: #fbb315; --bad: #dc3c3d; --none: #c2c2c2; --good-ink: #006c10;
}
@media (prefers-color-scheme: dark) {
  :root:where(:not([data-theme="light"])) {
    color-scheme: dark;
    --page: #0b0b0b; --surface: #191919; --ink: #efefef; --ink-2: #9c9c9c; --grid: #303030; --axis: #474747;
    --ring: rgba(255,255,255,0.10); --wash: rgba(255,255,255,0.05); --accent: #338ced;
    --arm-closed: #338ced; --arm-snapshot: #e76624; --arm-dated: #00a888; --arm-live: #d28e05;
    --none: #474747; --good-ink: #53c556;
  }
}
:root[data-theme="dark"] {
  color-scheme: dark;
  --page: #0b0b0b; --surface: #191919; --ink: #efefef; --ink-2: #9c9c9c; --grid: #303030; --axis: #474747;
  --ring: rgba(255,255,255,0.10); --wash: rgba(255,255,255,0.05); --accent: #338ced;
  --arm-closed: #338ced; --arm-snapshot: #e76624; --arm-dated: #00a888; --arm-live: #d28e05;
  --none: #474747; --good-ink: #53c556;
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
.mark.infra, .mark.ungraded { background: transparent; color: var(--ink-2); box-shadow: inset 0 0 0 1.5px var(--none); }
.mark:focus-visible { outline: 2px solid var(--accent); outline-offset: 1px; }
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
  </section>

  <section class="card">
    <div class="row">
      <div><h2>Какая модель понадобилась</h2>
        <p class="sub">Каждая точка — загадка. По горизонтали — доля команд, взявших КП на игре; по вертикали — самая
          слабая модель, решившая её в выбранном режиме.</p></div>
      <div class="seg" id="scatter-arm" role="group" aria-label="Режим"></div>
    </div>
    <div class="tablewrap" id="scatter"></div>
  </section>

  <section class="card">
    <h2>Загадки</h2>
    <p class="sub">✓ — место верно, ≈ — рядом, ✗ — неверно, ? — нет вердикта или сбой. Нажмите на значок, чтобы открыть
      карточку решения. Несколько значков в ячейке — несколько прогонов.</p>
    <div class="tablewrap"><table id="tasks"></table></div>
  </section>
</main>

<div class="tip" id="tip"></div>
<dialog id="dlg"><div class="dlg-head"><div id="dlg-title"></div><button class="btn" id="dlg-close">Закрыть</button></div>
  <div class="dlg-body" id="dlg-body"></div></dialog>

<script id="data" type="application/json">/*DATA*/</script>
<script>
(() => {
const D = JSON.parse(document.getElementById("data").textContent);
const TASKS = Object.fromEntries(D.tasks.map(t => [t.id, t]));
const LABEL = {haiku: "Haiku", sonnet: "Sonnet", opus: "Opus", fable: "Fable"};
const mlabel = m => LABEL[m] || m;
const RANKED = Object.entries(D.model_rank).sort((a, b) => a[1] - b[1]);
const SYMBOL = {correct: "✓", partial: "≈", wrong: "✗", infra: "?", ungraded: "?"};
const OUTCOME = {correct: "место верно", partial: "рядом", wrong: "неверно", infra: "сбой инфраструктуры",
                 ungraded: "нет вердикта"};
const REASONING = {matches: "ход решения совпал", partial: "ход решения частично", different: "ход решения другой",
                   none: "хода решения нет"};
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));
const pct = v => v == null ? "—" : Math.round(v * 100) + "%";
const armColor = a => `var(--arm-${a}, var(--ink-2))`;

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
let scatterArm = nonLive().includes("dated") ? "dated" : nonLive()[0];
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
  const W = 760, H = 280, L = 44, B = 32, T = 22, plotH = H - B - T;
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
    s += `<text x="${gx + groupW / 2}" y="${H - 10}" text-anchor="middle" style="fill:var(--ink);font-size:13px">${esc(mlabel(m))}</text>`;
  });
  el.innerHTML = s + "</svg>"; bindTips(el);
}

// ---------- chart 2: weakest model that solved a riddle ----------
function weakest(taskId, arm, R) {
  const sub = R.filter(r => r.task === taskId && r.arm === arm);
  if (!sub.some(scored)) return null;
  const solved = sub.filter(r => r.outcome === "correct").map(r => D.model_rank[r.model] || 99);
  return {level: solved.length ? Math.min(...solved) : 0,
          by: [...new Set(sub.filter(r => r.outcome === "correct").map(r => mlabel(r.model)))],
          tried: [...new Set(sub.filter(scored).map(r => mlabel(r.model)))]};
}
function drawScatterArms() {
  const box = document.getElementById("scatter-arm"), arms = nonLive();
  if (!arms.includes(scatterArm)) scatterArm = arms[0];
  box.innerHTML = arms.map(a => `<button aria-pressed="${a === scatterArm}" data-arm="${esc(a)}">${esc(a)}</button>`).join("");
  box.querySelectorAll("button").forEach(b => b.onclick = () => { scatterArm = b.dataset.arm; drawScatterArms(); drawScatter(); });
}
function drawScatter() {
  const R = rows(), el = document.getElementById("scatter");
  const pts = D.tasks.map(t => ({t, w: weakest(t.id, scatterArm, R)})).filter(p => p.w && p.t.human != null);
  if (!pts.length) { el.innerHTML = '<div class="empty">Нет загадок с вердиктом в этом режиме</div>'; return; }
  const W = 760, H = 300, L = 92, B = 40, T = 14, R0 = 16, plotW = W - L - R0, plotH = H - B - T;
  const levels = [0, ...RANKED.map(x => x[1])];
  const x = v => L + plotW * v, y = lv => T + plotH * (1 - lv / (levels.length - 1));
  let s = `<svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Самая слабая решившая модель против доли команд">`;
  levels.forEach(lv => {
    const name = lv === 0 ? "никто" : `${lv} ${mlabel(RANKED[lv - 1][0])}`;
    s += `<line x1="${L}" x2="${W - R0}" y1="${y(lv)}" y2="${y(lv)}" stroke="var(--grid)"/>`;
    s += `<text x="${L - 10}" y="${y(lv) + 4}" text-anchor="end">${esc(name)}</text>`;
  });
  for (const g of [0, .25, .5, .75, 1]) {
    s += `<line x1="${x(g)}" x2="${x(g)}" y1="${T}" y2="${T + plotH}" stroke="var(--grid)" stroke-dasharray="2 3"/>`;
    s += `<text x="${x(g)}" y="${T + plotH + 18}" text-anchor="middle">${g * 100}%</text>`;
  }
  s += `<text x="${L + plotW / 2}" y="${H - 4}" text-anchor="middle">доля команд, взявших КП</text>`;
  // spread dots that would sit on top of each other
  const placed = [];
  pts.sort((a, b) => a.t.human - b.t.human).forEach(p => {
    const cx = x(p.t.human), base = y(p.w.level);
    let k = 0, cy = base;
    while (placed.some(q => Math.abs(q.cx - cx) < 12 && Math.abs(q.cy - cy) < 12) && k < 8) {
      k++; cy = base + (k % 2 ? -1 : 1) * Math.ceil(k / 2) * 9;
    }
    placed.push({cx, cy});
    const t = p.t, text = (t.text || "").slice(0, 160);
    const tipHtml = `<b>${esc(t.id)}</b> · команд ${pct(t.human)}${t.teams ? ` (${t.taken}/${t.teams})` : ""}<br>` +
      `${esc(text)}${(t.text || "").length > 160 ? "…" : ""}<br><span class="muted">решили: ${esc(p.w.by.join(", ") || "никто")}` +
      ` · пробовали: ${esc(p.w.tried.join(", "))}</span>`;
    const fill = p.w.level === 0 ? "var(--surface)" : "var(--accent)";
    s += `<g data-tip="${esc(tipHtml)}" data-task="${esc(t.id)}" style="cursor:pointer"><circle cx="${cx}" cy="${cy}" r="12" fill="transparent"/>` +
         `<circle cx="${cx}" cy="${cy}" r="5.5" fill="${fill}" stroke="${p.w.level === 0 ? "var(--ink-2)" : "var(--surface)"}" stroke-width="2"/></g>`;
  });
  el.innerHTML = s + "</svg>"; bindTips(el);
  el.querySelectorAll("[data-task]").forEach(g => g.onclick = () => {
    const tr = document.querySelector(`tr[data-task="${CSS.escape(g.dataset.task)}"]`);
    if (!tr) return;
    document.querySelectorAll("tr.hl").forEach(x => x.classList.remove("hl"));
    tr.classList.add("hl"); tr.scrollIntoView({behavior: "smooth", block: "center"});
  });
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
        `<button class="mark ${esc(r.outcome)}" data-i="${D.results.indexOf(r)}" aria-label="${esc(mlabel(m))} ${esc(a)}: ${esc(OUTCOME[r.outcome] || r.outcome)}"` +
        ` data-tip="${esc(`<b>${mlabel(m)} · ${a}</b><br>${OUTCOME[r.outcome] || r.outcome}<br><span class='muted'>${r.run}</span>`)}">${SYMBOL[r.outcome] || "?"}</button>`).join("")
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
    (r.reasoning ? `<h3>Ход решения</h3><div class="pre">${esc(r.reasoning)}</div>` : "") +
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
  drawBars(); drawScatterArms(); drawScatter(); drawTable();
}
drawRuns(); refresh();
})();
</script>
</body>
</html>
"""
