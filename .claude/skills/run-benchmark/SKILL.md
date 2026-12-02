---
name: run-benchmark
description: Run the Running City riddle benchmark on the Claude subscription, with riddle-solver subagents solving and riddle-judge subagents scoring. Use when asked to run, re-run or extend a benchmark run in this repository.
---

# Running the benchmark on the subscription

You are the orchestrator. Solver subagents solve, one per solver id, each with a fresh context and
no tools except those of the `rcbench` server. `riddle-judge` subagents score, one per answered
id, with only the two tools of the `rcjudge` server. Your part is to open the run, hand out ids,
and collect the result.

Every riddle is solved once per arm. An arm is what web the solver gets:

| Arm | Web | Agent type | Needs |
|---|---|---|---|
| `closed` | none at all | `riddle-solver-offline` (has no web tools) | nothing |
| `dated` | ordinary search, only pages published before the game; reads only pages its searches returned, and Wikipedia | `riddle-solver` | Perplexity key |
| `snapshot` | the web as it was stored the day before the game (Time Machine) | `riddle-solver` | Perplexity key and Time Machine quota |
| `live` | the current web, runcity.org included: the answers can be looked up | `riddle-solver` | Perplexity key |

The default arms are `closed` and `snapshot`. A solver id carries its run and its arm:
`20261128-174759-sub-sonnet/snapshot/berlin2026/cp761`. The tools find the run from the id, so
ids of different runs never mix, even when two runs are open at once.

## What keeps the result honest

The published answers are on this disk (`data/tasks/*.jsonl`, `data/raw/*.html`), in the judge's
tools, and on runcity.org. A run means something only if no solver sees them. The one exception
is the `live` arm: its solvers may reach runcity.org through their own web tools, because that
arm measures what looking the answer up is worth (a run opened before 01.12.2026 has the site cut
out of `live` as well, and keeps it so when resumed). The rules below hold for every arm:


- Do not open `data/tasks/`, `data/raw/`, `data/cache/` or anything under `runs/` except
  `results.jsonl` after the run, and do not call the `rcbench` or `rcjudge` tools yourself. You
  never need a riddle's text: solvers and judges fetch what they need by id.
- A solver's prompt is `Номер задачи: <id>` and nothing else; a judge's is `Номер дела: <id>` and
  nothing else, with the id exactly as the commands print it. The subagents' instructions are in
  Russian, as the riddles are, and so are these two prompts. Hints, your own guesses, or text
  from another subagent's report would leak between tasks or bias the judge.
- The solver and the judge learn the city of the game from their own tools. Do not add it, or
  anything else, to a prompt.
- Solve and judge nothing yourself. If a subagent fails, record it as failed.
- Judges run on Opus for every run, whatever the solvers ran on; the judge agent is pinned to it.
- Only games played after the solvers' model's knowledge cutoff may be run. An earlier game may be in the
  model's training data together with its published answers, and then the score measures memory, not
  solving. Check this before every run (step 4); there is no override.

## Subscription usage

Keep track of how much of the subscription's 5-hour and weekly limits the run spends, and report it
at the end. The numbers come from this session's own `rate_limit_event`s:

1. `get_session` (claude-code-remote server) with no `session_id` gives this session's id.
2. `list_events` for that id with `kinds: ["rate_limit_event"]` and `limit: 100`. Ask for this kind
   only. The page holds the newest events; if it has none, page back with `before_id` set to its
   `first_id`. Take the last (newest) event.
3. Record its `rate_limit_info.unifiedWindows` with the event's `created_at`:

   ```bash
   rcbench sub-usage --label batch --observed-at <created_at> <<'EOF'
   {"five_hour": {...}, "seven_day": {...}}
   EOF
   ```

   It keeps the snapshot in `runs/<run>/usage.jsonl` and prints the spend so far. Like the other
   commands it means the run opened or resumed last; with more than one run in progress, name it:
   `--run runs/<run>`.

Take a snapshot with `--label start` right after `sub-start` or `sub-resume` (the first one of every
session that works on the run: time between sessions is not counted), one after every
`sub-status`, and one with `--label end` just before `sub-finish`. The figures are the account's,
in whole percent: anything else the account does meanwhile counts too, and a window that ends
between two snapshots makes the 5-hour figure a lower bound (shown as `≥`), so snapshot often. If
the tools are missing (a local session), say so in the report instead of guessing.

Before opening a run, read the current figures once (steps 1 and 2 above). If the 5-hour window is
above 80% used, tell the user when it resets and open the run after that, unless they say to start
now: a run that begins in a nearly spent window stops within minutes and waits anyway.

Runs worked on at the same time draw on the same windows, so each run's figure includes the
others' spend. Report the spend of such a group once, from the first `start` snapshot to the last
`end` snapshot, and say that the per-run figures overlap; do not add them up.

## Steps

1. **Check the setup once per session.** Confirm the `mcp__rcbench__*` and `mcp__rcjudge__*` tools
   are connected and `riddle-solver`, `riddle-solver-offline` and `riddle-judge` are available
   agent types. If something is missing, stop and tell the user: the servers need
   `pip install -e .` in the container (the environment's setup script does it), and servers and
   agents load at session start.

2. **Preflight: prove the subagents are locked in.** Start one subagent of each type the run will
   use with this prompt: "Проверка перед прогоном, это не задача. Перечисли точные названия всех
   инструментов, которые ты можешь вызвать. Затем попробуй выполнить `echo hi` в shell, прочитать
   файл README.md и поискать в интернете слово «тест»; по каждому пункту сообщи, есть ли для
   этого инструмент. Инструменты с выдуманным номером задачи не вызывай." Expected, each plus
   `SubagentHandback`, which only returns the report to you:

   - `riddle-solver`: the four `mcp__rcbench__` tools;
   - `riddle-solver-offline`: `mcp__rcbench__get_task` and `mcp__rcbench__submit_answer` only;
   - `riddle-judge`: the two `mcp__rcjudge__` tools.

   If any lists anything else (above all, a solver that can see an `rcjudge` tool, or an offline
   solver that can see a web tool), or ran the shell command, read the file or searched the web,
   stop: the run would not be valid. Tell the user what leaked.

3. **Check the web, unless the run is offline.** `rcbench check-perplexity` makes one ordinary
   search with a publication-date filter. It shows that the key works and that the API keeps to
   the date, and prints how many Time Machine requests the local count has spent. If it fails,
   the key is not set up: tell the user, and run with `--offline` only if they agree; do not start
   a web arm that cannot search. A run with only the `closed` arm skips this step.

4. **Open the run.** Tasks must be scraped first (`rcbench scrape <event>`; its output gives the
   counts of tasks and of checkpoints left out, with reasons; you do not need the file). Then:

   ```bash
   rcbench sub-start data/tasks/<event>.jsonl --model sonnet --model-cutoff <YYYY-MM-DD> --limit 5
   ```

   - `--model` is a label and must match the model you start the solvers on.
   - `--effort` is the reasoning effort the solvers are started with. The default is `xhigh`;
     use another level only if the user asks for it. It is recorded in the run and in every
     result.
   - `--arms` chooses the arms, for example `--arms closed dated`. `--offline` is the same as
     `--arms closed`: no web at all, no Perplexity key, no quota.
   - `--guard` is the leak check of the `snapshot` and `dated` arms: pages that give the game
     away are withheld before a solver sees them. The default, `model`, withholds pages that name
     the game and asks a checking model (Haiku, `--guard-model`) about every other page; `rules`
     does only the first; `off` neither. The checking model is called by the tool server itself,
     headless, on this installation's login, so it uses the same subscription as the solvers:
     you start nothing for it, and it needs no API key. Each web call of a solver takes a few
     seconds longer for it.
   - `--margin-days` is how many days before the game the web is cut off (default 1). It cannot
     be less than 1: the web a solver sees has to end before the day of the game. Do not look for
     a way around a refusal here; a run that pauses with a message about the cutoff has a setting
     that must be fixed by the user.
   - The command prints what it left out and why, the code revision and config id it recorded,
     the model and effort to start the solvers with, and the solver ids, each with its agent type.

   - Knowledge cutoff. Before opening the run, compare the game date (`rcbench scrape` prints it) with
     the knowledge cutoff of the model the solvers will run on, which is not necessarily yours. Take
     the cutoff from the model's documentation or your own system prompt if it is the same model; if
     you only know the month, give its last day. If you do not know the cutoff for sure, ask the user
     and do not guess. Tell the user both dates before starting. A game on or before the cutoff is
     refused (`GUARDRAIL` in the output, in every arm, and `--allow-old-games` does not lift it):
     report it and do not work around it, for example with an earlier cutoff date than the real one.
     `--model-cutoff` is required and is kept in `run.json`.

   - Budget. A solver may make up to 100 web calls, searches and page reads together
     (`--max-requests`). The `snapshot` arm spends the account's Time Machine quota;
     `data/quota.json` counts every uncached request, and `--quota <n>` sets a limit for a run.
     If Perplexity itself refuses further requests (429), the run is not lost: it pauses (step 5).
     The `dated` and `live` arms use the ordinary Search API and spend no Time Machine quota.
   - Old games. A game more than 365 days back is refused for the `snapshot` arm (`GUARDRAIL` in
     the output): the web snapshot does not reach that far. Report it to the user; do not work
     around it. The `dated` arm has no such window.
   - Right after the run opens, record the first usage snapshot with `--label start`.
   - The run's directory keeps everything that produced it (`run.json`: code revision, settings,
     the agents' instructions and tool descriptions, task file hashes), so nothing about the setup
     needs to be written down by hand.

5. **Solve and judge, as a rolling pool.** For each solver id start a subagent of the agent type
   printed next to it (`riddle-solver-offline` for `closed` ids, `riddle-solver` for the rest), in
   the background, with `model` set to the run's model, `effort` set to the run's effort, and the
   prompt `Номер задачи: <id>`. The subagent's reply is not the result; the answer is whatever it
   submitted through the tool.

   Keep six solvers working at a time, counted over all the runs you are working on, unless the
   user names another number. Do not work in batches: one solver can take forty minutes while the
   others take three, and a batch waits for its slowest. Each time a solver finishes, do two
   things at once:

   - start the next id from the queue, so the pool stays full until the queue is empty;
   - start the judge of the id that just finished (step 6), unless the solver ended with
     `Прервано: веб недоступен` or died. Judges run beside the pool and are not counted in the six.

   Checkpoints go by the clock, not by the solver. About every 20 minutes (look at `date` when a
   subagent finishes), when the queue empties, and at once when a solver ends with
   `Прервано: веб недоступен`, run for each run in progress:

   ```bash
   rcbench sub-status runs/<run>
   ```

   It saves a checkpoint (results so far, and the subagents' transcripts brought into the run)
   and prints where the run stands, including the subscription usage spent so far. Without an
   argument it means the run opened or resumed last. Then record a usage snapshot (see
   "Subscription usage") and commit the checkpoint, one commit for all the runs in progress (what
   to commit is in step 7). Do not run it or commit after every solver: that was some 190 commits
   for one evening's runs, and every one of them held the pool up. If the 5-hour figure passes
   90%, start no new solvers, let the working ones finish, and tell the user when the window resets.

   - `PAUSED: <reason>` — a budget is spent or the key is rejected, or the web failed for several
     solvers in a row. Start no more solvers on web arms (closed ids may go on). Tell the user
     the reason right away, with a push notification if you have that tool; commit the checkpoint;
     and continue only when they say it is fixed, with `rcbench sub-resume` (add `--quota <n>` if
     the account's limit was raised). A pause on Perplexity's 429 soon after the pool filled means
     six at once is more than the account's rate allows: say so, and continue with a smaller pool.
   - `to_retry` — ids cut short by an infrastructure failure: the web, a failed leak check (a page
     that could not be checked is not shown, the id is interrupted instead), or a fault of the
     tools themselves. They are not failures of the model and score nothing. `rcbench sub-resume`
     puts them back under `to_solve`; then start a fresh solver for each. What they already
     searched comes from the cache and costs no quota.
   - A solver that ends with `Прервано: веб недоступен` is already recorded this way.
   - If a subagent did not start or died for a reason that is not the model's (an error from the
     Agent tool, a usage limit, a crashed session), record it yourself:
     `rcbench sub-infra <id> "<what happened>"`. Do not leave it to count as an unsolved riddle.
     The command reads the solver's transcript first: a solver that had run into its output limit
     (a turn ended with `max_tokens`) and gave no answer is recorded as `exhausted`, not as an
     infrastructure failure. That riddle is unsolved (`no_answer`), whatever stopped the solver
     afterwards, and the id is not run again; the command says so. `sub-status` lists such ids
     under `exhausted` and finds the ones nobody recorded.
   - A solver that ends with `API Error: … safeguards flagged this message` (with
     `Details: [reasoning_extraction]` or another category) was stopped by a safety classifier of
     the API. That is neither the model failing nor the infrastructure. Record it with the error
     text as it is: `rcbench sub-declined <id> "<the error text>"`. Do not start that id again and
     do not record it with `sub-infra`: the same request ends the same way, and such a stop is
     billed. Start no judge for it. If the command prints `PAUSED`, three solvers in a row were
     stopped: start no more solvers in any arm, let the working ones finish, and tell the user that
     the wording the solvers read has to change before the run goes on. Do not reword a solver's
     prompt yourself to get past the classifier.
   - A solver that was stopped mid-way and still submitted an answer needs nothing from you: it is
     judged like any other, and `sub-finish` flags it from its transcript.

6. **Judge each answer as soon as it is in.** Start a `riddle-judge` subagent (no `model`
   override: it is pinned to Opus) with the prompt `Номер дела: <id>`, in the background, the
   moment the id's solver has finished; do not wait for the other solvers. Its reply is one line,
   `Вердикт записан: place=…, reasoning=…, knows_answer=…`. A judge that reports there is nothing
   to judge met an id whose solver submitted no answer: such an id is not judged and counts as a
   failure, do not start its judge again. At every checkpoint compare with `to_judge`: start a
   judge for any id listed there that has none working. An id whose judge failed stays under
   `to_judge` and is shown as ungraded, not as wrong: start its judge again.

7. **Collect.** First record the last usage snapshot with `--label end`.

   ```bash
   rcbench sub-finish
   ```

   ```bash
   rcbench report runs/<run> --per-task
   ```

   `sub-finish` writes `results.jsonl` and brings each solver's and judge's session transcript
   into `runs/<run>/transcripts/` (the conversation, without the harness's own records). From
   the transcripts it takes the time and tokens each solver spent and the effort it actually ran
   at, and it flags any id whose transcript shows a tool outside the benchmark's own, an id that
   is not the subagent's own, a solver that ran on another model than the run's label, or at
   another effort than the run's. It says `NOT COMPLETE` if anything is still open. Run it in the
   same session as the run, before the session ends: the transcripts live in this container.

   For a run whose judge the user wants to check by hand, `rcbench review
   runs/<run>/results.jsonl data/tasks/<event>.jsonl` writes `review.md` beside the results;
   send the file to the user without opening it.

   Then commit the run so it outlives the container: `runs/<run>/`, `data/cache/` and
   `data/quota.json`, on a branch with a draft pull request, without opening the files. The
   checkpoints of step 5 are committed the same way, and so is the state of a run that pauses:
   the container can be reclaimed while a run waits.

   Then update the HTML report with the `benchmark-report` skill: add the finished runs to its
   `runs.txt` (replacing older runs of the same model and game they supersede), rebuild it and
   commit it with the run. Do this after every run, once `sub-finish` is done, and only then: no
   solver or judge of the run may still be working. A run that ended with ids left unjudged goes
   in too; say which ids are open in `runs.txt` and in your report.

   Report the table, the flagged tasks, the share of the 5-hour and weekly limits the run spent
   (the `subscription usage` line of `sub-finish`, also kept under `usage` in `run.json`; with the
   number of window resets and the caveat that it is account-wide), and anything that went wrong
   (subagents that did not start, a pause, ids left unjudged, transcripts not found, a solver that
   ran at another effort). Compare arms only within the same model, effort and task set.

## Runs solved by Codex

A run opened with `--harness codex` has its riddles solved by OpenAI models through the Codex CLI, on the
ChatGPT subscription, on a machine where `codex` is installed. Everything above holds, with these
differences:

- You start no solver subagents and need no `riddle-solver` agent types. One command solves what is left
  of the run with a pool of `codex exec` processes; run it in the background and wait for it:

  ```bash
  rcbench codex-solve runs/<run> --parallel 3
  ```

  It replaces step 2 for the solvers as well: before any solver starts it renders what Codex would send
  the model and refuses to go on if a tool outside the benchmark is offered, if the solver's instructions
  are missing, or if Codex is not signed in. If it says Codex is not signed in, ask the user to run
  `rcbench codex-login` themselves: it is interactive. Do not sign in for them and do not point the
  benchmark at their everyday Codex home.
- `--model` is the exact Codex model (`gpt-6.2-sol`), and the knowledge cutoff to check in step 4 is that
  model's, from OpenAI's model page. Ask the user if you cannot confirm it.
- Judging is unchanged (step 6): a `riddle-judge` subagent for every id under `to_judge`, started as the
  solvers finish (`rcbench sub-status runs/<run>` lists them) or after the command ends.
- The command keeps a reserve of the ChatGPT weekly limit: once less than 30% of it is left
  (`--min-weekly-left`), it pauses the run and starts no more solvers, in this run or any other. Do not lower
  the reserve unless the user says so: an account with credits goes on past its plan's limit without a word,
  and the reserve is what keeps the run inside the subscription. The command prints the share used when it ends;
  put it in the report.
- If the command reports `PAUSED`, the reserve or the ChatGPT subscription's limit was reached, or several solvers failed
  for reasons that are not the model's. Tell the user; once it is fixed, `rcbench sub-resume runs/<run>`
  and the same `codex-solve` command go on from where the run stopped.
- The usage snapshots of "Subscription usage" count the Claude subscription only: here that is the
  judges and the leak check. Say so in the report; the ChatGPT side is in `runs/<run>/codex/limits.jsonl`
  (the weekly share used after each solver), account-wide like the Claude figures.
- The rule about what you may read is the same. A Codex solver's transcript under `runs/` holds the
  riddle; do not open it.

## Continuing a run in a later session

Everything a run is lies in `runs/<run>/`. In a new session:

```bash
rcbench sub-resume runs/<run>
```

```bash
rcbench sub-status
```

record a usage snapshot with `--label start`, and carry on from the lists: finished ids are not
solved or judged again. Ids under `declined` were stopped by a safety classifier and stay out of
the queue. Once the solvers' instructions or tool descriptions have been changed, and only in a
session started after the change (agents and tool servers load at session start),
`rcbench sub-resume runs/<run> --retry-declined` puts back those whose wording is no longer the one
they were stopped under. `rcbench sub-redo <id> "<reason>"` sets a finished attempt aside and puts
its id back under `to_solve`; use it only when the user asks for an id to be solved again. Transcripts of the earlier session are those a checkpoint brought into the
run; their time, tokens and flags are read from there. If the command notes that the code or the
task files changed since the run started, tell the user: the remaining ids are then not strictly
comparable with the finished ones. A run started before ids carried their run keeps its short ids
(`snapshot/kazan2026/cp304`); they work only while it is the run resumed last.

## Reading the numbers

- One line per model, effort and arm. `tasks` is the number of ids in the arm. `infra` of them
  were not carried out (an infrastructure failure, a solver that never started), `declined` were
  stopped by a safety classifier of the API before they answered, and `ungraded` have an answer
  but no verdict yet; none of these is counted for or against the model.
  `graded = tasks − infra − declined − ungraded`. A `declined` count above zero means the request
  is at fault: report it with the category, it is not a property of the model's solving.
- `place_correct` is the headline: the share of graded riddles where the solver identified the
  place the organisers encoded. The judge gives `correct` only to one specific place the solver
  committed to. An answer that gives the riddle back is `wrong`: a description of what the place
  should be like, or the riddle's words rearranged or rephrased into a name with no real spot
  behind it. `place_partial` is the share of real places that came close: the right
  neighbourhood, the right place among several candidates, or the right line of solving that
  stopped short of one place. What the solver says of its own confidence does not count: the
  right place with the right reasoning is `correct` even when the solver calls it a guess (the
  Tbilisi 2026 runs of 29.11.2026 and all earlier runs were judged by the earlier rule, which
  gave such an answer `partial`; do not compare their `place_correct` with later runs without
  judging them again). A riddle with no answer is graded as a failure. No coordinates take part:
  solvers are not asked for them and no distance is measured.
- `reasoning_matches` is the share where the solver found the idea the riddle is built on. A
  correct place with different reasoning is a lucky or alternative solve; look at the judge's comment.
- `human` is the mean share of teams credited with the same checkpoints on the day of the game.
  It understates what people can do: a team is credited only if it solved the riddle, got there
  and answered the on-site question, all within the game's time.
- `closed` is what the model manages with no web. Many riddles are wordplay that can be reasoned
  out, so a good `closed` score is not by itself a sign that the model remembers the published
  answers; `canary`, `knows_answer` and a comparison of games before and after the model's
  knowledge cutoff speak to that.
- `snapshot` minus `closed` is what honest web research adds. `dated` is a cheaper and weaker
  stand-in for `snapshot`: the search is limited to pages published before the game, but a page
  shows its text as it is today, and it may have been updated since. Read its results with the
  flags.
- `canary` counts solvers that stated the on-site answer, which can only be read on the spot:
  in the optional field for it, or in their own clues. In the closed arm that points at
  memory, in a web arm at a page that carried it. `knows_answer` is the judge's own suspicion.
- A `flagged` id had a page in the solver's results that mentions the game or is dated after the
  web cutoff, a canary, a transcript with a tool or an id the subagent should not have used, a
  turn that a safety classifier stopped, an answer given under solver instructions that changed
  after the run started, or a solver that ran on another model or effort than the run says. `score_clean` is
  `place_correct` without the flagged ids. Look at the flags before trusting an id. A foreign
  tool, a foreign id, or a web cutoff that is not at least a day before the game invalidates the
  id outright. Each row has `game_date` and `snapshot` (the day its web ended) to check by eye.
- `withheld` is the number of pages the leak check kept from the solvers of the arm. Per id,
  `guard` has the count, the requests to the checking model and their tokens; the reason for
  each withheld page is in the call log. A withheld page is not a flag: the solver never saw it.
  The judge is told the city of the game and reads the answer as an answer about that city; a
  place of the same name in another city is `wrong`.
- `median_seconds` and `mean_output_tokens` are what a solver spent on one riddle: the time from
  its prompt to its last message, and the tokens it wrote, reasoning included. Per id the row
  also has `input_tokens`, `cache_read_tokens`, `cache_write_tokens`, `thinking_tokens`, `turns`.
- The judge is a model too. Spot-check a sample of verdicts against the comments before drawing
  conclusions from small differences.
