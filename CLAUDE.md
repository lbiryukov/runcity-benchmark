# runcity-benchmark

Benchmark of how well an agent solves Running City (runcity.org) riddles without finding the
published answers. `README.md` has the design; `src/rcbench/` the code; tests run with `pytest`.

- To run the benchmark on the Claude subscription, use the `run-benchmark` skill. It has rules
  about what the orchestrating session may read; follow them from the first step.
- `data/` and `runs/` are local only (git-ignored). `data/tasks/` and `data/raw/` hold the published
  answers: do not open them unless the task is about the scraper itself.
- Work on a branch and open a draft pull request; `main` is the stable line.
