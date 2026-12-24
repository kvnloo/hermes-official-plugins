#!/usr/bin/env python3
"""Parallel-search runner: clean workspaces, parent-side scoring and best-only handoff for subagent teams.

Stdlib only; Python 3.8+ on Linux, macOS and Windows. It never starts an agent: it prints the tasks, you
pass them to ``delegate_task``.

  search_run.py init RUN --base DIR --keep FILE [--keep FILE] --goal TEXT (--min|--max) \\
        --teams 2 --size 4 --max-legs 3 [--eval-timeout 600] -- <scorer command>
  search_run.py leg RUN --team 1      fresh workspaces for the team's next leg, plus delegate_task tasks
  search_run.py score RUN --team 1    score that leg on clean copies and keep the team's best
  search_run.py status RUN            every team's best, and the best overall

The scorer runs in a copy of the base with the kept files on top, must exit 0, and prints the score as the
last line of its output. RUN holds run.json, base/, and team-N/{best,leg-K}/. Run one command at a time.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional, Tuple

# Never copied from the base: history and caches would hand a fresh agent the old approach.
SKIP = (".git", ".hermes", ".worktrees", "__pycache__", ".pytest_cache", "node_modules", ".venv")


def die(message: str) -> None:
    print(f"error: {message}", file=sys.stderr)
    raise SystemExit(2)


def load(run: Path) -> Dict[str, Any]:
    try:
        return json.loads((run / "run.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        die(f"no run at {run}; start one with `search_run.py init`")
    except ValueError as exc:
        die(f"{run / 'run.json'} is not valid JSON: {exc}")


def save(run: Path, state: Dict[str, Any]) -> None:
    tmp = run / "run.json.new"
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, run / "run.json")


def kept_name(raw: str) -> str:
    """A kept file as a relative forward-slash path that stays inside the workspace."""
    path = PurePosixPath(raw.replace("\\", "/"))
    if path.is_absolute() or ":" in raw or not path.parts or ".." in path.parts:
        die(f"--keep {raw!r} must be a file path inside --base")
    if set(path.parts) & set(SKIP):
        die(f"--keep {raw!r} is in a folder that is never copied ({', '.join(SKIP)})")
    return str(path)


def copy_kept(source: Path, target: Path, keep: List[str]) -> None:
    """Copy only the kept files. Links are refused: they could point outside the workspace."""
    root = source.resolve()
    for name in keep:
        src = source / name
        if src.is_symlink() or not src.is_file() or root not in src.resolve().parents:
            raise ValueError(f"{name} is missing, or is not a regular file in the workspace")
        dst = target / name
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)


def workspace(run: Path, target: Path, kept_from: Path, keep: List[str]) -> None:
    shutil.copytree(run / "base", target, symlinks=True)
    copy_kept(kept_from, target, keep)


def evaluate(run: Path, state: Dict[str, Any], kept_from: Path) -> Tuple[Optional[float], str]:
    """(score, "") or (None, why). Only the kept files count, so an edited scorer changes nothing."""
    with tempfile.TemporaryDirectory(prefix="search-score-") as tmp:
        clean = Path(tmp) / "work"
        try:
            workspace(run, clean, kept_from, state["keep"])
            done = subprocess.run(state["eval"], cwd=clean, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=state["eval_timeout"])
        except (OSError, ValueError) as exc:
            return None, str(exc)
        except subprocess.TimeoutExpired:
            return None, f"the scorer did not finish within {state['eval_timeout']}s"
    if done.returncode != 0:
        return None, f"the scorer exited {done.returncode}: {(done.stderr or done.stdout).strip()[-300:]}"
    lines = done.stdout.strip().splitlines()
    try:
        score = float(lines[-1])
    except (IndexError, ValueError):
        return None, "the scorer's last output line is not a number"
    return (score, "") if math.isfinite(score) else (None, "the score is not finite")


def better(state: Dict[str, Any], new: float, old: float) -> bool:
    """True for a gain above --min-gain, and always above rounding: 1e-14 must not buy another leg."""
    gain = old - new if state["direction"] == "min" else new - old
    return gain > max(state["min_gain"], 1e-9 * abs(old))


def get_team(state: Dict[str, Any], number: int) -> Dict[str, Any]:
    if not 1 <= number <= len(state["teams"]):
        die(f"--team must be 1 to {len(state['teams'])}")
    return state["teams"][number - 1]


def brief(state: Dict[str, Any], work: Path, board: Path, agent: int, score: float) -> str:
    aim = "lower" if state["direction"] == "min" else "higher"
    lines = [
        f"Work only in {work}. Change only: {', '.join(state['keep'])}. Nothing else you write is kept.",
        "Put your scripts, environments, logs and temporary files in that folder too, never in a shared scratch or "
        "temp folder: other agents use those, and their files are not yours to read or run.",
        f"Score to beat: {score:g} ({aim} is better). Score your work by running this command, given as a JSON "
        f"argument list, in that folder: {json.dumps(state['eval'], ensure_ascii=False)}",
        "Start from the problem, not from tuning what is there: consider a different approach first.",
        "When you finish, leave your best scoring version in those files. Do not commit.",
        "Reply with your best score and the approach in two sentences.",
    ]
    if state["size"] > 1:
        lines.insert(3, f"You are agent {agent} of {state['size']} on one team, with no manager. Post each scored "
                        f"result to {board / f'agent-{agent}.md'} as one line: `win` or `fail`, the score, what you "
                        "tried. Write only your own file; read the other files there before each new idea. Do not "
                        "resubmit a teammate's version unchanged.")
    return "\n".join(lines)


def cmd_init(a) -> None:
    run, base = Path(a.run).resolve(), Path(a.base).resolve()
    if not base.is_dir():
        die(f"--base {base} is not a folder")
    if run.exists():
        die(f"{run} already exists; use a new folder for each run")
    if run == base or base in run.parents:
        die("the run folder must be outside --base")
    if not a.eval:
        die("give the scorer command after `--`")
    if min(a.teams, a.size, a.max_legs, a.eval_timeout) < 1:
        die("--teams, --size, --max-legs and --eval-timeout start at 1")
    if not (math.isfinite(a.min_gain) and a.min_gain >= 0):
        die("--min-gain must be 0 or more")
    state = {"goal": a.goal, "keep": [kept_name(k) for k in a.keep], "eval": a.eval, "eval_timeout": a.eval_timeout,
             "direction": a.direction, "size": a.size, "max_legs": a.max_legs, "min_gain": a.min_gain,
             "teams": []}
    run.mkdir(parents=True)
    try:
        shutil.copytree(base, run / "base", symlinks=True, ignore=shutil.ignore_patterns(*SKIP))
        baseline, why = evaluate(run, state, run / "base")
        if baseline is None:
            die(f"the starting version does not score: {why}")
        for number in range(1, a.teams + 1):
            copy_kept(run / "base", run / f"team-{number}" / "best", state["keep"])
            state["teams"].append({"best": baseline, "legs": 0, "open": False, "stalled": 0, "history": []})
    except BaseException:
        shutil.rmtree(run, ignore_errors=True)
        raise
    state["baseline"] = baseline
    save(run, state)
    print(json.dumps({"run": str(run), "baseline": baseline, "agents_per_wave": a.teams * a.size,
                      "agents_at_most": a.teams * a.size * a.max_legs}, indent=2))


def cmd_leg(a) -> None:
    run = Path(a.run).resolve()
    state = load(run)
    team = get_team(state, a.team)
    if team["open"]:
        die(f"team {a.team} leg {team['legs']} is not scored yet; run `score` first")
    if team["legs"] >= state["max_legs"]:
        die(f"team {a.team} has used all {state['max_legs']} legs")
    leg = team["legs"] + 1
    folder = run / f"team-{a.team}" / f"leg-{leg}"
    shutil.rmtree(folder, ignore_errors=True)  # left by a `leg` that was interrupted before it was recorded
    board = folder / "board"
    board.mkdir(parents=True)
    tasks = []
    for agent in range(1, state["size"] + 1):
        work = folder / f"agent-{agent}"
        workspace(run, work, run / f"team-{a.team}" / "best", state["keep"])
        tasks.append({"goal": state["goal"], "context": brief(state, work, board, agent, team["best"])})
    team.update(legs=leg, open=True)
    save(run, state)
    print(json.dumps({"team": a.team, "leg": leg, "score_to_beat": team["best"], "tasks": tasks}, indent=2,
                     ensure_ascii=False))


def cmd_score(a) -> None:
    run = Path(a.run).resolve()
    state = load(run)
    team = get_team(state, a.team)
    if not team["open"]:
        die(f"team {a.team} has no open leg; run `leg` first")
    folder = run / f"team-{a.team}" / f"leg-{team['legs']}"
    start, top, winner, results = team["best"], None, None, []
    for agent in range(1, state["size"] + 1):
        work = folder / f"agent-{agent}"
        score, why = evaluate(run, state, work)
        results.append({"agent": agent, "score": score, **({"error": why} if why else {})})
        if score is not None and (top is None or (score < top if state["direction"] == "min" else score > top)):
            top, winner = score, work
    if top is None or not better(state, top, start):
        winner = None
    if winner is not None:
        team["best"] = top
        copy_kept(winner, run / f"team-{a.team}" / "best", state["keep"])
    team["stalled"] = 0 if winner is not None else team["stalled"] + 1
    team["open"] = False
    team["history"].append({"leg": team["legs"], "from": start, "best": team["best"], "results": results})
    save(run, state)
    print(json.dumps({"team": a.team, "leg": team["legs"], "improved": winner is not None, "best": team["best"],
                      "stalled_legs": team["stalled"], "legs_left": state["max_legs"] - team["legs"],
                      "results": results}, indent=2, ensure_ascii=False))


def cmd_status(a) -> None:
    run = Path(a.run).resolve()
    state = load(run)
    scores = [t["best"] for t in state["teams"]]
    top = scores.index(min(scores) if state["direction"] == "min" else max(scores)) + 1
    print(json.dumps({
        "baseline": state["baseline"], "direction": state["direction"], "best": scores[top - 1], "best_team": top,
        "improved": better(state, scores[top - 1], state["baseline"]),
        "best_files": [str(run / f"team-{top}" / "best" / k) for k in state["keep"]],
        "teams": [{"team": i, **{k: t[k] for k in ("best", "legs", "open", "stalled")}}
                  for i, t in enumerate(state["teams"], 1)]}, indent=2, ensure_ascii=False))


def main(argv: Optional[List[str]] = None) -> None:
    argv = list(sys.argv[1:] if argv is None else argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    scorer: List[str] = []
    if "--" in argv:
        cut = argv.index("--")
        argv, scorer = argv[:cut], argv[cut + 1:]
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    init = sub.add_parser("init", help="score the starting version and set up the teams")
    init.add_argument("run", help="new folder for this run, outside --base")
    init.add_argument("--base", required=True, help="the project folder to copy")
    init.add_argument("--keep", action="append", required=True, help="a file the agents may change (repeatable)")
    init.add_argument("--goal", required=True, help="what to improve, as each subagent will read it")
    way = init.add_mutually_exclusive_group(required=True)
    way.add_argument("--min", dest="direction", action="store_const", const="min", help="lower scores are better")
    way.add_argument("--max", dest="direction", action="store_const", const="max", help="higher scores are better")
    init.add_argument("--teams", type=int, required=True)
    init.add_argument("--size", type=int, required=True, help="agents per team")
    init.add_argument("--max-legs", type=int, required=True, help="most legs one team may run")
    init.add_argument("--min-gain", type=float, default=0.0, help="smallest score change that counts as better")
    init.add_argument("--eval-timeout", type=int, default=600, help="seconds for one scorer run")
    for name, text in (("leg", "set up a team's next leg and print its tasks"), ("score", "score a team's open leg")):
        sp = sub.add_parser(name, help=text)
        sp.add_argument("run")
        sp.add_argument("--team", type=int, required=True)
    sub.add_parser("status", help="each team's best and the best overall").add_argument("run")
    a = p.parse_args(argv)
    if scorer and a.cmd != "init":
        p.error("only init takes a scorer command after `--`")
    a.eval = scorer
    {"init": cmd_init, "leg": cmd_leg, "score": cmd_score, "status": cmd_status}[a.cmd](a)


if __name__ == "__main__":
    main()
