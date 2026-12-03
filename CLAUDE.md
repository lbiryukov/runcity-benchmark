# runcity-benchmark

Benchmark of how well an agent solves Running City (runcity.org) riddles without finding the
published answers. `README.md` has the design; `src/rcbench/` the code; tests run with `pytest`.

- To run the benchmark on the Claude subscription, use the `run-benchmark` skill. It has rules
  about what the orchestrating session may read; follow them from the first step.
- After every run, update the HTML report (`benchmark-report` skill) with the finished runs and commit
  it together with the run.
- This repository is private and must stay so while it holds `data/tasks/` (Runcity's riddles with
  the published answers), `data/images/` (the riddles' pictures), `data/cache/` (copies of pages the
  solvers were shown) and `runs/` (results and transcripts). These are committed: they are the benchmark's database. `data/quota.json` counts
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
- A riddle's picture reaches a solver or a judge as bytes beside the text of `get_task` / `get_case`, from
  the copy in `data/images/` (`rcbench images`) whose hash the run recorded; never as an address, which
  is on runcity.org. A result that carries a picture carries no structured content.
- Solvers are not asked for coordinates and no distance is measured; the score is the judge's verdict on the
  named place. The judge's rubric is in `src/rcbench/judge.py` and, word for word, in
  `.claude/agents/riddle-judge.md`; change both together.
- Nothing a solver reads may ask it to write out its reasoning, and no field it fills may be called
  `reasoning`, `thinking` or `trace`: the API's `reasoning_extraction` classifier stops such a request. The
  solver hands in `clues`, a short account of which words of the riddle point where. A solver stopped by a
  classifier is `declined` (`rcbench sub-declined`), not an infrastructure failure, and is not run again
  under the same wording.
- Models of OpenAI are run through the Codex CLI on the ChatGPT subscription: `sub-start --harness codex`, then
  `rcbench codex-solve` (`src/rcbench/codex.py`). Codex gets the solver's instructions from the two
  `riddle-solver*.md` files, which must keep saying the same below their headers, and works in a Codex home of
  its own (`~/.codex-rcbench`), never the user's `~/.codex`. A tool Codex offers the model that is not in
  `trace.CODEX_HARNESS` stops the run before it starts; do not add to that list without checking what the tool can reach.
- Under Codex a riddle's picture reaches the model only when the model's own script passes the block on
  (`image(...)` in the JavaScript cell). Which pictures a solver's model was sent is read from Codex's session
  log before it is removed (`codex.session_facts`), and an answer to a picture riddle given without its picture
  is flagged. The solver is not told about `image(...)`: its instructions stay the ones the Claude solvers read.
- Work on a branch and open a draft pull request; `main` is the stable line.
