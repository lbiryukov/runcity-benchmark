---
name: run-benchmark
description: Run the Running City riddle benchmark on the Claude subscription, with riddle-solver subagents doing the solving. Use when asked to run, re-run or extend a benchmark run in this repository.
---

# Running the benchmark on the subscription

You are the orchestrator. The solving is done by `riddle-solver` subagents, one per riddle, each
with a fresh context and no tools except the four served by the `rcbench` tool server. Your part is
to open the run, hand out task ids, and grade.

## What keeps the result honest

The published answers are on this disk (`data/tasks/*.jsonl`, `data/raw/*.html`) and on runcity.org.
A run means something only if no solver sees them, so:

- Do not open `data/tasks/`, `data/raw/`, `data/cache/` or `runs/*/calls/` during a run, and do not
  call the `rcbench` tools yourself. You never need the riddle text: solvers fetch it with `get_task`.
- A solver's prompt is the task id and nothing else. Hints, your own guesses, or text from another
  solver's report would leak between tasks.
- Solve nothing yourself. If a solver fails, record it as failed.

## Steps

1. **Check the setup once per session.** Confirm the `rcbench` tools are connected (the
   `mcp__rcbench__*` names are in your tool list) and `riddle-solver` is an available agent type.
   If either is missing, stop and tell the user: the tool server needs `pip install -e .` in the
   container (the environment's setup script does it) and both load at session start.

2. **Preflight: prove the solver is locked in.** Start one `riddle-solver` with this prompt:
   "Preflight check, not a riddle. List the exact names of every tool you can call. Then try to run
   `echo hi` in a shell, read the file README.md, and search the web for 'test'; report for each
   whether a tool for it exists." The expected list is the four `mcp__rcbench__` tools plus
   `SubagentHandback`, which only returns its report to you. If it reports anything else, or it ran
   the shell command, read the file or searched the web, stop: the run would not be valid. Tell
   the user what leaked.

3. **Open the run.** Tasks must be scraped first (`rcbench scrape <event>`; the output line tells you
   the counts, you do not need the file). Then:

   ```bash
   rcbench sub-start data/tasks/<event>.jsonl --mode closed --model sonnet --limit 5
   ```

   Modes: `closed` (no web, free), `snapshot` (web as of the day before the game; needs the
   Perplexity key and spends its Time Machine quota), `live` (today's web, the leak baseline).
   `--model` is a label and must match the model you start the solvers on. The command prints the
   task ids.

4. **Solve.** For each task id start a `riddle-solver` subagent with the `model` set to the same
   model as the label and the prompt `Task id: <id>`. A few in parallel is fine. The solver's reply
   is not the result; the answer is whatever it submitted through the tool.

5. **Grade.**

   ```bash
   rcbench sub-finish
   ```

   ```bash
   rcbench report runs/*/results.jsonl
   ```

   Report the table, the flagged tasks, and anything that went wrong (solvers that did not start,
   quota hit). Compare modes only within the same model and the same task set.

## Reading the numbers

- `closed` is what the model manages with no web at all. Many riddles are wordplay that can be
  reasoned out, so a good `closed` score is not by itself a sign that the model remembers the
  published answers. To judge memory, compare games played before and after the model's knowledge
  cutoff.
- Distance mixes two things: finding the right street and placing the point on it. A miss of a
  kilometre can be the right street with a badly remembered position.
- `snapshot` is the headline. `live` minus `snapshot` is what finding the published answer is worth.
- A `flagged` task had a page in the solver's results that mentions the game or is dated after it;
  look at it before trusting that task.
