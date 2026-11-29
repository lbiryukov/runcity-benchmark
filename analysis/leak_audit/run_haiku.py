"""Run every snippet/page of the run through the guard's checking model (Haiku), with the guard's own prompt,
case format, quotation hints and batching. All items go to the model, including those the rule layer or the
Wikipedia exemption would have decided, so the model can be measured on its own."""
import json, sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from rcbench import guard
from rcbench.timemachine import is_open

D = Path(__file__).parent
tasks = json.loads((D / "tasks.json").read_text())
items = [json.loads(l) for l in open(D / "items.jsonl")]
checker = guard.HeadlessClaude(model=guard.DEFAULT_MODEL, effort=guard.EFFORT, timeout=400, retries=2)

FAILURES = []

def run_task(tid):
    t = tasks[tid]
    task = SimpleNamespace(event_title=t["game"], city="Казань", event_date="2026-09-20", cp=tid.split("cp")[-1],
                           description=t["checkpoint_text"], question=t["on_site_question"])
    mine = [i for i in items if i["task"] == tid]
    batches, b, size = [], [], 0
    for i in mine:
        if b and size + len(i["text"]) > guard.BATCH_CHARS:
            batches.append(b); b, size = [], 0
        b.append(i); size += len(i["text"])
    if b: batches.append(b)
    out = []
    for b in batches:
        # the guard builds the item text from title/snippet/markdown; ours is that text already
        def raw(i):
            body = i["text"][len(i["title"]) + 1:] if i["title"] and i["text"].startswith(i["title"] + "\n") else i["text"]
            return {"url": i["url"], "title": i["title"], "date": i["date"],
                    ("markdown" if i["kind"] == "page" else "snippet"): body}
        batch = [(raw(i), guard.quoted(f"{task.description} {task.question}", i["text"])) for i in b]
        assert all(guard._text(it) == i["text"] for (it, _), i in zip(batch, b))
        for attempt in range(4):
            try:
                verdicts, cost = guard._ask(checker, task, batch); break
            except guard.InfraError as e:
                FAILURES.append({"task": tid, "batch": len(b), "error": str(e)}); print(tid, "retry", e, flush=True)
        else:
            raise RuntimeError(f"{tid}: no complete answer in 4 attempts")
        for n, (i, (_, q)) in enumerate(zip(b, batch), 1):
            out.append({"id": i["id"], "task": tid, "leak": bool(verdicts[n].get("leak")),
                        "reason": verdicts[n].get("reason"), "quotes_task": q,
                        "rule": guard.mentions_game(i["text"]), "open_host": is_open(i["url"] or "", guard.OPEN_HOSTS)})
        print(tid, "batch", len(b), cost, flush=True)
    return out

with ThreadPoolExecutor(5) as ex:
    res = [r for rs in ex.map(run_task, tasks) for r in rs]
with open(D / "haiku.jsonl", "w") as w:
    for r in res: w.write(json.dumps(r, ensure_ascii=False) + "\n")
(D / "haiku_failures.json").write_text(json.dumps(FAILURES, ensure_ascii=False, indent=1))
print(len(res), "failures:", FAILURES)
