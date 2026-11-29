---
name: benchmark-report
description: Keep the benchmark's HTML report (.claude/skills/benchmark-report/report.html) up to date. Use when asked to show, update, rebuild or add a run to the report of the Running City benchmark.
---

# The benchmark's HTML report

The current report is `report.html` next to this file. Which runs it covers is `runs.txt`, one run
directory per line (`#` starts a comment). The page is built by `rcbench html-report` from those
runs' `run.json`, `results.jsonl` and transcripts; nothing in it is edited by hand.

What the page shows: a run filter (multiple choice), the share of riddles whose place the judge ruled
`correct` by model and arm, a heatmap of how many riddles fall where: the weakest model that solved a
riddle (a row per model run, then «никто») against the share of teams credited with it (tenths), with an arm switch
(no `live`); a cell opens the list of its riddles, and a riddle there leads to its row of the table; and a table of riddles
with one mark per model, arm and run; a mark opens the card with the answer, the reasoning, the
searches and pages read, and the judge's verdict. A dot on a mark is a canary signal (the solver's
text holds the on-site answer), and the last block of the page counts the signals in the selected
runs, `live` included, with a button to each card. The canary does not enter the share solved.

## Rules

- **The report holds the organisers' keys** (the «Отгадка» in every card) and the riddles. It is
  committed because the repository is private, like `data/tasks/`; it must never be published
  outside it (no Artifact, Drive, mail or gist). Do not read `report.html` into your context: it
  is built from data, and checking it needs the counts the command prints and a render, not its text.
  Do not run this skill from a session orchestrating a benchmark run.
- **Only finished runs go in**: `status` `completed` in `run.json`, and judged. A run still in progress
  belongs in the report only when the user asks for it, and then say so.
- **One run per model and game by default.** The charts add up every selected run of a model, so two
  runs of the same model on the same riddles double its weight. When a newer run replaces an older
  one (new rubric, new arms, other effort), replace its line instead of adding one; keep the older
  run only when the user wants it in the filter.
- A run directory must be in this branch. Runs are committed on the branch of the session that ran
  them; bring a finished run in with
  `git fetch origin <branch> && git checkout origin/<branch> -- runs/<run>`
  (the same files arrive with that branch's merge, so nothing conflicts).

## Updating

1. Find the run: `git fetch origin`, then for candidate branches
   `git ls-tree --name-only origin/<branch> runs/` and `git show origin/<branch>:runs/<run>/run.json`
   (look at `status`, `model`, `arms`, `effort` and the game in `task_ids`).
2. Bring it into the branch (above) and edit `runs.txt`.
3. Rebuild:
   ```bash
   rcbench html-report $(grep -v '^\s*#' .claude/skills/benchmark-report/runs.txt) --out .claude/skills/benchmark-report/report.html
   ```
   (`PYTHONPATH=src python3 -m rcbench.cli html-report …` if the package is not installed.) It prints
   how many runs, riddles and answers went in; check them against `runs.txt` and the runs' size.
4. Render it once with Playwright (light and dark, and a card opened) and check there are no page errors
   and nothing overlaps. Look at the screenshots without expanding «Отгадка».
5. Commit `runs.txt`, `report.html` and the runs brought in, on a branch with a draft pull request,
   and send the user the file.

## Changing the page

The page is `TEMPLATE` in `src/rcbench/html_report.py`, the data behind it `collect()` in the same
file; tests are in `tests/test_html_report.py`. The share of riddles solved uses the same denominator
as `grade.summarize`: infrastructure failures and answers without a verdict are left out, a missing
answer and a solver that used a forbidden tool count as failures. Text on the page is in Russian.
After a change, rebuild the report from `runs.txt` and commit it with the change.
