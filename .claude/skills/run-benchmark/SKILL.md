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

3. **Check the web arm.** `rcbench check-perplexity` makes one ordinary search. If it fails, the
   key is not set up: tell the user, and run with `--arms closed` only if they agree; do not start
   a `snapshot` arm that cannot search.

4. **Open the run.** Tasks must be scraped first (`rcbench scrape <event>`; its output line gives
   the counts, you do not need the file). Then:

   ```bash
   rcbench sub-start data/tasks/<event>.jsonl --model sonnet --limit 5
   ```

   `--model` is a label and must match the model you start the solvers on. The command prints the
   solver ids. Perplexity's Time Machine quota is 50 searches and 50 page reads in total for the
   account, not per run; `data/quota.json` holds the count spent so far. Size the run to what is
   left with `--limit`, `--max-searches` and `--max-reads` (calls one solver may make; defaults 6
   and 4), and tell the user how much of the quota the run can take before you start it.

5. **Solve.** For each solver id start a `riddle-solver` subagent with the `model` set to the
   run's model and the prompt `Task id: <id>`. A few in parallel is fine. The subagent's reply is
   not the result; the answer is whatever it submitted through the tool.

6. **Judge.** `rcbench sub-status` lists the ids still to solve and to judge. For each id under
   `to_judge` start a `riddle-judge` subagent (no `model` override: it is pinned to Opus) with the
   prompt `Case id: <id>`.
   Ids with no answer are not judged; they count as failures.

7. **Collect.**

   ```bash
   rcbench sub-finish
   ```

   ```bash
   rcbench report runs/<run>/results.jsonl
   ```

   `sub-finish` also copies each solver's and judge's session transcript into
   `runs/<run>/transcripts/` and flags any id whose transcript shows a tool outside the
   benchmark's own, or a solver that ran on another model than the run's label. Run it in the same
   session as the run, before the session ends: the transcripts live in this container.

   For a run whose judge the user wants to check by hand, `rcbench review
   runs/<run>/results.jsonl data/tasks/<event>.jsonl` writes `review.md` beside the results;
   send the file to the user without opening it.

   Then commit the run so it outlives the container: `runs/<run>/`, `data/cache/` and
   `data/quota.json`, on a branch with a draft pull request, without opening the files.

   Report the table, the flagged tasks, and anything that went wrong (subagents that did not
   start, quota hit, ids left unjudged, transcripts not found). Compare arms only within the same
   model and task set.

## Reading the numbers

- `place_correct` is the headline: the share of riddles where the answer would bring a participant
  to the checkpoint. `place_partial` is the share that gets close. Both are over all riddles of
  the arm, so an unanswered riddle counts against the model.
- `reasoning_matches` is the share where the solver found the idea the riddle is built on. A
  correct place with different reasoning is a lucky or alternative solve; look at the judge's comment.
- `closed` is what the model manages with no web. Many riddles are wordplay that can be reasoned
  out, so a good `closed` score is not by itself a sign that the model remembers the published
  answers; `knows_answer` and a comparison of games before and after the model's knowledge cutoff
  speak to that.
- `snapshot` minus `closed` is what honest web research adds.
- A `flagged` id had a page in the solver's results that mentions the game or is dated after it,
  or a transcript with a tool the subagent should not have had; `knows_answer` is the judge's own
  suspicion. Look at both before trusting an id. A foreign-tool flag invalidates the id outright.
- `median_m` is side information from the solvers that gave coordinates; it is not the score.
- The judge is a model too. Spot-check a sample of verdicts against the comments before drawing
  conclusions from small differences.
