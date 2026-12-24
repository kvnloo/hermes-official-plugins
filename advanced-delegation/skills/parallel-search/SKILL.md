---
name: parallel-search
description: Search a scored problem with small subagent teams.
version: 0.1.0
author: Kevin Rajan (kvnloo)
license: MIT
platforms: [linux, macos, windows]
metadata:
  hermes:
    tags: [delegation, subagents, optimization, best-of-n, search]
---

# Parallel Search Skill

Spend extra subagents on one hard problem that a command can score: run a few small, separate teams,
score their files yourself, and restart each team from its best files only. A stdlib helper script
makes the workspaces, runs the scorer and keeps the best version. The skill adds no tools; it uses
`delegate_task` in any delegation mode.

## When to Use

- One problem, a command that prints a number, and room to improve: kernel or query speed, a
  heuristic's score, compression ratio, a benchmark.
- One agent has already tried and is only tuning its first idea.

Don't use for: work that splits into different parts (use `advanced-delegation:model-routing`),
problems without a trustworthy scorer, ordinary bug fixes, long proofs, or anything where rebuilding
the workspace costs more than a leg. If one agent failed because its brief lacked the failing test or
other context, fix the brief: more copies repeat the same miss.

## Prerequisites

- A scorer command that exits 0 and prints the score as its last output line. It must be
  repeatable; for a noisy measurement, have it report a median.
- The project fits in a folder that can be copied once per subagent, and the improvement lives in
  files you can name.
- Python 3.8+ for `scripts/search_run.py` (stdlib only), and subagents that share this machine's
  files (the local terminal backend).
- One wave is teams x size subagents. Keep it within `delegation.max_concurrent_children`.

## How to Run

Run every command through the `terminal` tool. Hermes fills in `${HERMES_SKILL_DIR}` when it loads this
file; if `skills.template_vars` is off, use the `skill_dir` that `skill_view` reports.

```
python "${HERMES_SKILL_DIR}/scripts/search_run.py" init RUN --base DIR --keep FILE --goal "<what to improve>" --min --teams 2 --size 4 --max-legs 3 -- <scorer command>
python "${HERMES_SKILL_DIR}/scripts/search_run.py" leg RUN --team 1
python "${HERMES_SKILL_DIR}/scripts/search_run.py" score RUN --team 1
python "${HERMES_SKILL_DIR}/scripts/search_run.py" status RUN
```

## Quick Reference

- `init`: scores the starting version and stops if it does not score. RUN is a new folder outside DIR.
  Repeat `--keep` for each file agents may change; use `--max` when higher is better.
  For a noisy scorer, set `--min-gain` above its run-to-run spread; rounding-size gains never count.
- `leg`: makes a clean workspace per agent and prints a `tasks` list for `delegate_task`.
- `score`: runs the scorer on a clean copy holding only the kept files, and updates the team's best.
  Raise `--eval-timeout` (seconds, set at `init`) for a slow scorer, and `terminal`'s timeout with it.
- `status`: each team's best, the overall best and its files.

## Procedure

1. **Run one agent first**: a separate run with `--teams 1 --size 1 --max-legs 1`, scored the same way
   as steps 3 to 5. Done when you have a solo score and a reason to think a different approach could
   beat it; otherwise stop here.
2. **Agree the budget.** Tell the user the most subagents the run can start (teams x size x legs)
   before a large one. Done when the shape fits the concurrency limit and the user's budget.
3. **Start the run** with `init`, pointing `--base` at the original project, not at the solo agent's
   workspace. Done when it prints a baseline you believe.
4. **Launch a leg for every team.** Run `leg` per team and pass each printed task to `delegate_task`
   unchanged, all teams together. In Model routes mode, add the same `option` to every task. Never tell
   one team what another found. Done when every task has returned or been stopped.
5. **Score each team** with `score`; a subagent's own number is not a result. Done when every open
   leg is scored.
6. **Decide per team.** Start another leg for a team that improved; stop one after two legs
   without improvement. Done when every team is stopped or out of legs.
7. **Check the winner.** Read the changed files from `status` with `read_file`, look for scorer
   tricks, run the project's own tests, then copy them into the project. Done when the tests pass and
   you have reported the solo score, the final score and how many subagents ran.

## Pitfalls

- Keep teams separate to the end. Merging them turns several independent tries into one.
- Do not appoint a manager or relay ideas between agents. Teammates read each other's board files.
- Do not carry notes, scripts or old workspaces into the next leg. Only the kept files move on.
- A scorer that can be gamed will be. Files outside `--keep` are restored before scoring, but the
  kept code itself still runs inside the scorer.
- Workspaces are folders, not a sandbox: subagents and the scorer run with your normal permissions.
  Agents can still meet in a shared scratch folder, so the printed tasks tell them to keep temporary
  files in their own workspace. Do not shorten that part.
- `.git`, virtual environments and `node_modules` are not copied, so the scorer cannot rely on them.
- Why this shape, what the evidence does not cover, and the graph: `references/evidence.md`.

## Verification

- `status` shows no open leg, and `improved` is true only if a team beat the baseline.
- The winning files score the same when you run the scorer on them in the project.
