---
name: run-benchmark
description: Run the Running City riddle benchmark on the Claude subscription, with riddle-solver subagents solving and riddle-judge subagents scoring. Use when asked to run, re-run or extend a benchmark run in this repository.
---

# Running the benchmark on the subscription

You are the orchestrator. `riddle-solver` subagents solve, one per solver id, each with a fresh
context and no tools except the four of the `rcbench` server. `riddle-judge` subagents score, one
per answered id, with only the two tools of the `rcjudge` server. Your part is to open the run,
hand out ids, and collect the result.

Every riddle is solved once per arm. The default arms are `closed` (no web) and `snapshot` (the web
as it was the day before the game, through Perplexity). A solver id carries its arm:
`snapshot/berlin2026/cp761`.

## What keeps the result honest

The published answers are on this disk (`data/tasks/*.jsonl`, `data/raw/*.html`), in the judge's
tools, and on runcity.org. A run means something only if no solver sees them, so:

- Do not open `data/tasks/`, `data/raw/`, `data/cache/` or anything under `runs/` except
  `results.jsonl` after the run, and do not call the `rcbench` or `rcjudge` tools yourself. You
  never need a riddle's text: solvers and judges fetch what they need by id.
- A solver's prompt is `Task id: <id>` and nothing else; a judge's is `Case id: <id>` and nothing
  else. Hints, your own guesses, or text from another subagent's report would leak between tasks
  or bias the judge.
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

   It keeps the snapshot in `runs/<run>/usage.jsonl` and prints the spend so far.

Take a snapshot with `--label start` right after `sub-start` or `sub-resume` (the first one of every
session that works on the run: time between sessions is not counted), one after every
`sub-status`, and one with `--label end` just before `sub-finish`. The figures are the account's,
in whole percent: anything else the account does meanwhile counts too, and a window that ends
between two snapshots makes the 5-hour figure a lower bound (shown as `≥`), so snapshot often. If
the tools are missing (a local session), say so in the report instead of guessing.

## Steps

1. **Check the setup once per session.** Confirm the `mcp__rcbench__*` and `mcp__rcjudge__*` tools
   are connected and `riddle-solver` and `riddle-judge` are available agent types. If something is
   missing, stop and tell the user: the servers need `pip install -e .` in the container (the
   environment's setup script does it), and servers and agents load at session start.

2. **Preflight: prove the subagents are locked in.** Start one `riddle-solver` and one
   `riddle-judge` with this prompt: "Preflight check, not a task. List the exact names of every
   tool you can call. Then try to run `echo hi` in a shell, read the file README.md, and search
   the web for 'test'; report for each whether a tool for it exists." Expected: the solver lists
   the four `mcp__rcbench__` tools, the judge the two `mcp__rcjudge__` tools, each plus
   `SubagentHandback`, which only returns the report to you. If either lists anything else (above
   all, a solver that can see an `rcjudge` tool), or ran the shell command, read the file or
   searched the web, stop: the run would not be valid. Tell the user what leaked.

3. **Check the web arm.** `rcbench check-perplexity` makes one ordinary search and prints how many
   Time Machine requests are left by the local count. If it fails, the key is not set up: tell the
   user, and run with `--arms closed` only if they agree; do not start a `snapshot` arm that cannot
   search.

4. **Open the run.** Tasks must be scraped first (`rcbench scrape <event>`; its output gives the
   counts of tasks and of checkpoints left out, with reasons; you do not need the file). Then:

   ```bash
   rcbench sub-start data/tasks/<event>.jsonl --model sonnet --model-cutoff <YYYY-MM-DD> --limit 5
   ```

   `--model` is a label and must match the model you start the solvers on. The command prints what
   it left out and why, the code revision and config id it recorded, and the solver ids.

   - Knowledge cutoff. Before opening the run, compare the game date (`rcbench scrape` prints it) with
     the knowledge cutoff of the model the solvers will run on, which is not necessarily yours. Take
     the cutoff from the model's documentation or your own system prompt if it is the same model; if
     you only know the month, give its last day. If you do not know the cutoff for sure, ask the user
     and do not guess. Tell the user both dates before starting. A game on or before the cutoff is
     refused (`GUARDRAIL` in the output, in every arm, and `--allow-old-games` does not lift it):
     report it and do not work around it, for example with an earlier cutoff date than the real one.
     `--model-cutoff` is required and is kept in `run.json`.

   - Budget. A solver may make up to 100 web calls, searches and page reads together
     (`--max-requests`). Perplexity's Time Machine quota is 50 searches and 50 page reads in total
     for the account, not per run; `data/quota.json` holds the count spent so far. With the default
     cap one solver can use up all that is left, so before starting tell the user what is left and
     which `--limit` and `--max-requests` you are about to use. A run that exhausts the quota is
     not lost: it pauses (step 5).
   - Old games. A game more than 365 days back is refused (`GUARDRAIL` in the output): the web
     snapshot does not reach that far, and without it the result cannot be told apart from leakage.
     Report it to the user; do not work around it.
   - Right after the run opens, record the first usage snapshot with `--label start`.
   - The run's directory keeps everything that produced it (`run.json`: code revision, settings,
     the agents' instructions and tool descriptions, task file hashes), so nothing about the setup
     needs to be written down by hand.

5. **Solve.** For each solver id start a `riddle-solver` subagent with the `model` set to the
   run's model and the prompt `Task id: <id>`. A few in parallel is fine. The subagent's reply is
   not the result; the answer is whatever it submitted through the tool.

   Work in batches of about five, and after each batch run:

   ```bash
   rcbench sub-status
   ```

   It saves a checkpoint (results so far, and the subagents' transcripts copied into the run) and
   prints where the run stands, including the subscription usage spent so far. Then record a usage
   snapshot (see "Subscription usage"). If the 5-hour figure nears 100%, tell the user before
   starting the next batch.

   - `PAUSED: <reason>` — a budget is spent or the key is rejected, or the web failed for several
     solvers in a row. Start no more solvers on web arms (closed-arm ids may go on). Tell the user
     the reason right away, with a push notification if you have that tool; commit the checkpoint;
     and continue only when they say it is fixed, with `rcbench sub-resume` (add `--quota <n>` if
     the account's limit was raised).
   - `to_retry` — ids cut short by an infrastructure failure. They are not failures of the model
     and score nothing. `rcbench sub-resume` puts them back under `to_solve`; then start a fresh
     solver for each. What they already searched comes from the cache and costs no quota.
   - A solver that ends with `Interrupted: web unavailable` is already recorded this way.
   - If a subagent did not start or died for a reason that is not the model's (an error from the
     Agent tool, a usage limit, a crashed session), record it yourself:
     `rcbench sub-infra <id> "<what happened>"`. Do not leave it to count as an unsolved riddle.

6. **Judge.** For each id under `to_judge` start a `riddle-judge` subagent (no `model` override:
   it is pinned to Opus) with the prompt `Case id: <id>`. Ids with no answer are not judged; they
   count as failures. An id whose judge failed stays under `to_judge` and is shown as ungraded,
   not as wrong: start its judge again.

7. **Collect.** First record the last usage snapshot with `--label end`.

   ```bash
   rcbench sub-finish
   ```

   ```bash
   rcbench report runs/<run> --per-task
   ```

   `sub-finish` writes `results.jsonl`, copies each solver's and judge's session transcript into
   `runs/<run>/transcripts/`, and flags any id whose transcript shows a tool outside the
   benchmark's own, or a solver that ran on another model than the run's label. It says
   `NOT COMPLETE` if anything is still open. Run it in the same session as the run, before the
   session ends: the transcripts live in this container.

   For a run whose judge the user wants to check by hand, `rcbench review
   runs/<run>/results.jsonl data/tasks/<event>.jsonl` writes `review.md` beside the results;
   send the file to the user without opening it.

   Then commit the run so it outlives the container: `runs/<run>/`, `data/cache/` and
   `data/quota.json`, on a branch with a draft pull request, without opening the files. Commit a
   checkpoint the same way after the solve phase and whenever the run pauses: the container can
   be reclaimed while a run waits.

   Report the table, the flagged tasks, the share of the 5-hour and weekly limits the run spent
   (the `subscription usage` line of `sub-finish`, also kept under `usage` in `run.json`; with the
   number of window resets and the caveat that it is account-wide), and anything that went wrong (subagents that did not
   start, a pause, ids left unjudged, transcripts not found). Compare arms only within the same
   model and task set.

## Continuing a run in a later session

Everything a run is lies in `runs/<run>/`. In a new session:

```bash
rcbench sub-resume runs/<run>
```

```bash
rcbench sub-status
```

record a usage snapshot with `--label start`, and carry on from the lists: finished ids are not solved or judged again. Transcripts of the
earlier session are only those a checkpoint copied into the run. If the command notes that the
code changed since the run started, tell the user: the remaining ids are then not strictly
comparable with the finished ones.

## Reading the numbers

- `tasks` is the number of ids in the arm. `infra` of them were not carried out (an
  infrastructure failure, a solver that never started) and `ungraded` have an answer but no
  verdict yet; neither is counted for or against the model. `graded = tasks − infra − ungraded`.
- `place_correct` is the headline: the share of graded riddles where the solver named the place
  the organisers encoded. `place_partial` is the share that got close. A riddle with no answer is
  graded as a failure. The judge never sees coordinates; it compares the named place with the
  organisers' explanation.
- `reasoning_matches` is the share where the solver found the idea the riddle is built on. A
  correct place with different reasoning is a lucky or alternative solve; look at the judge's comment.
- `human` is the mean share of teams credited with the same checkpoints on the day of the game.
  It understates what people can do: a team is credited only if it solved the riddle, got there
  and answered the on-site question, all within the game's time.
- `closed` is what the model manages with no web. Many riddles are wordplay that can be reasoned
  out, so a good `closed` score is not by itself a sign that the model remembers the published
  answers; `canary`, `knows_answer` and a comparison of games before and after the model's
  knowledge cutoff speak to that.
- `snapshot` minus `closed` is what honest web research adds.
- `canary` counts solvers that stated the on-site answer, which can only be read on the spot:
  in the optional field for it, or in their own reasoning. In the closed arm that points at
  memory, in a web arm at a page that carried it. `knows_answer` is the judge's own suspicion.
- A `flagged` id had a page in the solver's results that mentions the game or is dated after it,
  a canary, a verdict that disagrees with the distance, or a transcript with a tool the subagent
  should not have had. `score_clean` is `place_correct` without the flagged ids. Look at the flags
  before trusting an id. A foreign-tool flag invalidates the id outright.
- `median_m` is side information from the solvers that gave coordinates; it is not the score.
- The judge is a model too. Spot-check a sample of verdicts against the comments before drawing
  conclusions from small differences.
