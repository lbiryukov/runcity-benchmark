---
name: benchmark-report
description: Keep the benchmark's HTML report (.claude/skills/benchmark-report/report.html) up to date. Use when asked to show, update, rebuild or add a run to the report of the Running City benchmark.
---

# The benchmark's HTML report

The current report is `report.html` next to this file. Which runs it covers is `runs.txt`, one run
directory per line (`#` starts a comment). The page is built by `rcbench html-report` from those
runs' `run.json`, `results.jsonl` and transcripts; nothing in it is edited by hand.

What the page shows: a filter by game (the default) or, on a switch, by run; the share of riddles whose
place the judge ruled `correct` by model and arm, with a note under the chart when the models shown did not
all run the same games (the bars are then comparable only within one game); a heatmap of how many riddles
fall where: the weakest model that solved a riddle (a row per model, then «никто») against the share of teams
credited with it (tenths), with a switch that leaves the models of one family and an arm switch (no `live`).
On every chart and in the table the models stand by the share of riddles they solved without the web
(`closed`) among the rows shown, lowest first (`ranked` in the page's script); all models are drawn in the
same colours, a family has none of its own. The ladders `MODEL_RANK` and `GPT_TIERS` in `html_report.py` only
name the models and break ties: a model of a new family needs its names added there. A cell opens the list of its riddles, and a riddle there leads
to its row of the table; and a table of riddles with one mark per model and arm; a mark opens the card
with the answer, the clues, the searches and pages read, and the judge's verdict. A dot on a mark is
a canary signal (the solver's text holds the on-site answer), and the last block of the page counts the
signals in the selected runs, `live` included, with a button to each card. The canary does not enter the
share solved.

- **By game**: every game in `runs.txt` starts selected, and for each model, arm and riddle the page
  takes the answer of the newest run (by `created_at`), so older runs of the same model are replaced,
  not added up.
- **By run**: each run is named by game, model and arms; the newest run of each model in each game
  starts selected, and the selected runs' answers add up (several marks in a cell).

## The page of one game

`report-spb.html`, next to `report.html`, is the same page about the St Petersburg game alone (slug `2026`),
built from the same `runs.txt` with `--game 2026`. It has no filter (the newest run of each model, arm and
riddle is taken) and no `live` arm; `closed` and `dated` are named «без интернета» and «с интернетом». Every
riddle carries a category: the easiest of Sphinx Light, Middle and Pro whose route has it (`LEVELS` in
`html_report.py`, by the route slugs of `data/tasks/2026.jsonl`), or «Другие категории» when it is on none of
them. The first chart is every riddle: one column per model, with the same switch as the charts by category (with the
picture riddles: the share without the web alone; without them: the share with the web as a mark too). The second block is a chart per
category (Light, Middle, Pro, «Другие категории», two in a row) with a switch: including the riddles that have a
picture, or without them. The share with the web (a mark across the column at its height, `--net-on`, with its
row of numbers under the axis) is shown only without the picture riddles, which were run without the web alone.
Under that block's title stands one sentence: what a riddle's category is. A share counted over fewer riddles than
its group has (an answer lost to an infrastructure fault is left out) is starred and named under the chart. A model
that ran in one arm only has the column without the mark, or the mark alone, and a dash for the other. A model is
named in two lines («Astra» over «GPT-6.2»). The table and the cards show the riddles' pictures, from the copies in
`data/images/` scaled down to 720 px (`THUMB_SIDE`), so the page stays small enough to send; a click enlarges one. The heatmap has a category switch
next to the family switch; the table has a category column, gives a model columns only for the arms it ran
in, and closes its columns up when there are many. The builder reads the routes from the task file itself and prints
how many riddles each category and route got: check the counts, do not open the task file.

### The models among the teams

The page of one game has a block that puts the models among the teams of the categories whose checkpoints are all
riddles (Сфинкс-Лайт, -Мидл, -Про, Броневик-Про, Лев-Экстра for St Petersburg). Their results come from the
organisers' results pages: `rcbench teams 2026` downloads them (into `data/raw/`, like the routes) and writes
`data/teams/2026.json`: for every team its start number, place, number of people and the checkpoints it was not
credited with, main and bonus apart. No names and no answers are kept. The page takes the teams in the standings (an
out-of-competition team is left out) and, for each category, the riddles of the page on its route: a team's share is
the part of them it was credited with, a model's share is counted on the same riddles. A chart per category shows the
teams as a swarm of dots over the axis and the models as marks under it, a row per arm (models with the same share share
a mark), with a triangle for all the models together (a riddle any of them solved). Under it: how many teams, and
people, did better than the best model and than all the models together, and the same summed over the categories above
the charts. A switch leaves the picture riddles in (no web arm then) or out (the default, with the web arm).
Rerun `rcbench teams` only when the organisers change the results; the builder prints how many teams each category got.

### The place a model would have taken

Next to it, the page puts Fable, Astra and both together (a riddle any of the two solved) in the standings of
Sphinx Light, Middle and Pro without the web, with the same switch for the picture riddles. Places go as the
organisers count them, by the main checkpoints taken (a bonus is a checkpoint that some team has under «Невзятые
бонусы» and does not count); only the main riddles of the page count, for the teams too. Teams with the same count
are ordered by time on the day, which a model has not, so its place is a range across them. The block opens short: Fable + Astra
alone, a row per category, its places stretched over the same width; «Подробнее» opens a chart per category with the
three of them, and the switch for the picture riddles stays on top in both views.

## Rules

- **The report holds the organisers' keys** (the «Отгадка» in every card) and the riddles; so does
  `report-spb.html`, and every rule here is about both. It is
  committed (not ignored) because the repository is private, like `data/tasks/`; it must never be published
  outside it (no Artifact, Drive, mail or gist). Do not read `report.html` into your context: it
  is built from data, and checking it needs the counts the command prints and a render, not its text.
  Do not run this skill while a benchmark run is in progress in the session; the orchestrating session
  runs it once its runs are finished (`sub-finish` done, no solver or judge still working), as the
  `run-benchmark` skill requires after every run.
- **Only finished runs go in**: `status` `completed` in `run.json`, and judged. A run still in progress
  belongs in the report only when the user asks for it, and then say so. A run that `sub-finish`
  closed with a few ids left unjudged goes in after its run; note the open ids in `runs.txt`.
- **Older runs may stay in `runs.txt`.** The game filter takes the newest run of each model, arm and
  riddle, so an older run only shows up in the run filter. Drop a run from `runs.txt` when it should not
  be offered at all (a broken or superseded setup).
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
   When a run of the St Petersburg game changed, or the page itself did, rebuild its page too:
   ```bash
   rcbench html-report $(grep -v '^\s*#' .claude/skills/benchmark-report/runs.txt) --game 2026 --out .claude/skills/benchmark-report/report-spb.html
   ```
   and its version for publishing, `report-spb-public.html` (`--public`): the same charts and table, but each
   riddle is a link to its route page on runcity.org (`…/routes/<route>/#cpNNN`, the route of its category),
   with a note crediting the game's authors and organisers. It holds no riddle text, picture, on-site question
   or key, and nothing the solvers or the judge wrote (an answer names the place): only outcomes, counts and
   costs (`html_report.public`). Before it goes anywhere, check programmatically that no fragment of those
   texts is in the file, printing only counts; only the user publishes it.
   ```bash
   rcbench html-report $(grep -v '^\s*#' .claude/skills/benchmark-report/runs.txt) --game 2026 --public --out .claude/skills/benchmark-report/report-spb-public.html
   ```
4. Render it once with Playwright (light and dark, and a card opened) and check there are no page errors
   and nothing overlaps. Look at the screenshots without expanding «Отгадка».
5. Commit `runs.txt`, `report.html`, `report-spb.html` and `report-spb-public.html` if rebuilt, and the runs brought in, on a branch with a draft pull request,
   and send the user the file.

## Changing the page

The page is `TEMPLATE` in `src/rcbench/html_report.py`, the data behind it `collect()` in the same
file; tests are in `tests/test_html_report.py`. The share of riddles solved uses the same denominator
as `grade.summarize`: infrastructure failures and answers without a verdict are left out, a missing
answer and a solver that used a forbidden tool count as failures. Text on the page is in Russian.
After a change, rebuild both pages from `runs.txt` and commit them with the change.
