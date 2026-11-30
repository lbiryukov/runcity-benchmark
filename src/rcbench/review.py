"""A sheet for a person to check the judge: one block per case, with room for their own verdict."""
from __future__ import annotations

import json
from pathlib import Path

from .grade import clues_of, flags_of
from .tasks import Task, load_tasks


def build(results: Path, task_files: list[Path]) -> str:
    tasks: dict[str, Task] = {t.id: t for f in task_files for t in load_tasks(f)}
    rows = [json.loads(line) for line in results.read_text(encoding="utf-8").split("\n") if line.strip()]
    rows.sort(key=lambda r: (r["task_id"], r["mode"]))
    out = [f"# Сверка судьи: {results.parent.name}", "",
           "По каждому делу: загадка, ключ организаторов, ответ решателя и вердикт судьи. "
           "В строке «Моя оценка» отметьте, согласны ли вы с судьёй; если нет — какой вердикт верный и почему.", ""]
    shown: set[str] = set()
    for r in rows:
        task = tasks[r["task_id"]]
        if task.id not in shown:
            shown.add(task.id)
            out += [f"## {task.id}", "", "**Текст КП:**", "", *[f"> {line}" for line in task.description.splitlines()], "",
                    f"**Вопрос на месте:** {task.question}", "",
                    "**Ключ организаторов:**", "", *[f"> {line}" for line in task.explanation.splitlines()], "",
                    f"Ответ на месте: {'; '.join(task.answers)}.", "",
                    (f"На игре КП засчитан {task.human_taken} командам из {task.human_teams} ({task.human_rate:.0%})."
                     if task.human_teams else "Статистики команд по этому КП нет."), ""]
        ans, v = r.get("answer"), r.get("verdict")
        spent = [f"усилие {r['effort']}" if r.get("effort") else "",
                 f"{round(r['seconds'])} с" if r.get("seconds") is not None else "",
                 f"{r['output_tokens']} выходных токенов" if r.get("output_tokens") else ""]
        out += [f"### {r['mode']} — модель {r['model']}" + "".join(f", {x}" for x in spent if x), ""]
        if not ans:
            out += [f"Ответа нет (статус {r['status']}{': ' + r['error'] if r.get('error') else ''}).", ""]
            continue
        queries = [q for c in r["transcript"] if c["tool"] == "web_search" and not c["error"] for q in c["input"]["queries"]]
        pages = [u for c in r["transcript"] if c["tool"] == "read_pages" and not c["error"] for u in c["input"]["urls"]]
        out += [f"**Место:** {ans['place']}", "", "**Расшифровка:**", "",
                *[f"> {line}" for line in clues_of(ans).splitlines()], "",
                f"**Поиск:** {'; '.join(queries) if queries else 'не использовался'}"
                + (f". Прочитано страниц: {len(pages)}" if pages else ""), ""]
        if v:
            out += [f"**Судья:** место `{v['place']}`, ход решения `{v['reasoning']}`, "
                    f"знает ответ: {'да' if v['knows_answer'] else 'нет'}", "", f"> {v['comment']}", ""]
        else:
            out += ["**Судья:** вердикта нет.", ""]
        if ans.get("onsite_answer"):
            out += [f"**Ответ решателя на вопрос на месте:** {ans['onsite_answer']}", ""]
        if flags_of(r):
            out += ["**Флаги:** " + "; ".join(flags_of(r)), ""]
        out += ["**Моя оценка:** ", ""]
    return "\n".join(out)
