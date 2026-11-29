# runcity-benchmark

Benchmark of how well an agent solves Running City (runcity.org) riddles without finding the
published answers. `README.md` has the design; `src/rcbench/` the code; tests run with `pytest`.

- To run the benchmark on the Claude subscription, use the `run-benchmark` skill. It has rules
  about what the orchestrating session may read; follow them from the first step.
- After every run, update the HTML report (`benchmark-report` skill) with the finished runs and commit
  it together with the run.
- This repository is private and must stay so while it holds `data/tasks/` (Runcity's riddles with
  the published answers), `data/cache/` (copies of pages the solvers were shown) and `runs/` (results
  and transcripts). These are committed: they are the benchmark's database. `data/quota.json` counts
  the Perplexity Time Machine requests ever spent and has to survive between sessions.
- `data/tasks/` and `data/raw/` hold the published answers: do not open them unless the task is
  about the scraper itself.
- Only games played after the solvers' model's knowledge cutoff may be run (`--model-cutoff` is required);
  check the game date against it before every run and do not work around the refusal.
- A run is continued from its directory: `rcbench sub-resume runs/<run>`, then `rcbench sub-status`.
- A solver or case id names its run (`<run>/<arm>/<event>/<checkpoint>`), and the tools act in that run's
  directory. Keep it that way: nothing a tool does may depend on which run was opened last.
- What the solver, the judge and the leak-checking model read is in Russian, as the riddles are: agent
  files, the rubric, `guard.PROMPT`, tool descriptions and tool messages. Keep new text for them in Russian.
- Solvers are not asked for coordinates and no distance is measured; the score is the judge's verdict on the
  named place. The judge's rubric is in `src/rcbench/judge.py` and, word for word, in
  `.claude/agents/riddle-judge.md`; change both together.
- Work on a branch and open a draft pull request; `main` is the stable line.
