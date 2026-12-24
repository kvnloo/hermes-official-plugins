"""The bundled ``parallel-search`` skill: SKILL.md meets the skill standards and its stdlib runner scores on
clean copies, keeps teams apart and hands on only the kept files. No agent and no ``hermes`` is run here."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

import advanced_delegation_plugin

_ROOT = Path(__file__).resolve().parents[1]
SKILL_DIR = _ROOT / "skills" / "parallel-search"
SKILL_MD = SKILL_DIR / "SKILL.md"
SCRIPT = SKILL_DIR / "scripts" / "search_run.py"


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8").replace("\r\n", "\n")


def _cli(*args, ok=True):
    done = subprocess.run([sys.executable, str(SCRIPT), *map(str, args)], capture_output=True, text=True,
                          encoding="utf-8", timeout=60, stdin=subprocess.DEVNULL)
    if ok:
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout)
    assert done.returncode == 2 and "Traceback" not in done.stderr, done.stderr
    return done.stderr


@pytest.fixture
def project(tmp_path):
    base = tmp_path / "my project"
    (base / ".git").mkdir(parents=True)
    (base / ".git" / "HEAD").write_text("ref", encoding="utf-8")
    (base / "answer.txt").write_text("10", encoding="utf-8")
    (base / "score.py").write_text("print('scoring')\nprint(float(open('answer.txt').read()))\n", encoding="utf-8")
    return base


@pytest.fixture
def start(project, tmp_path):
    def _start(*extra, direction="--min", teams=2, size=2, legs=2):
        run = tmp_path / "run"
        out = _cli("init", run, "--base", project, "--keep", "answer.txt", "--goal", "Lower the number in answer.txt",
                   direction, "--teams", teams, "--size", size, "--max-legs", legs, *extra,
                   "--", sys.executable, "score.py")
        return run, out
    return _start


def _write(run, team, leg, agent, text, name="answer.txt"):
    path = run / f"team-{team}" / f"leg-{leg}" / f"agent-{agent}" / name
    path.write_text(text, encoding="utf-8")


# --- the skill files ------------------------------------------------------------------------------

def test_skill_md_meets_the_skill_standards():
    import hermes_yaml as yaml
    head, body = _text(SKILL_MD)[4:].split("\n---\n", 1)
    fm = yaml.safe_load(head)
    assert fm["name"] == "parallel-search" and fm["license"] == "MIT" and fm["author"] and fm["version"]
    assert len(fm["description"]) <= 60 and fm["description"].endswith(".")
    assert fm["description"] == advanced_delegation_plugin.SKILLS["parallel-search"]
    headings = re.findall(r"^## (.+)$", body, re.M)
    assert headings == ["When to Use", "Prerequisites", "How to Run", "Quick Reference", "Procedure", "Pitfalls",
                        "Verification"]
    procedure = body.split("## Procedure", 1)[1].split("\n## ", 1)[0]
    assert " ".join(procedure.split()).count("Done when") == len(re.findall(r"^\d+\. ", procedure, re.M))
    for rel in re.findall(r"`((?:scripts|references)/[\w./-]+)`", body):
        assert (SKILL_DIR / rel).is_file(), rel
    calls = re.findall(r"python (\S+search_run\.py\S*)", body)
    assert calls and set(calls) == {'"${HERMES_SKILL_DIR}/scripts/search_run.py"'}


def test_script_is_portable_stdlib():
    src = _text(SCRIPT)
    for line in src.splitlines():
        if re.search(r"\.(?:read_text|write_text|open)\(", line):
            assert "encoding=" in line, line
    imports = {m.split(".")[0] for m in re.findall(r"^(?:from|import) ([\w.]+)", src, re.M)}
    stdlib = getattr(sys, "stdlib_module_names", None)
    if stdlib:
        assert imports - {"__future__"} <= set(stdlib)


# --- a run ----------------------------------------------------------------------------------------

def test_only_the_kept_files_reach_the_next_leg_and_teams_stay_apart(start):
    run, out = start()
    assert out["baseline"] == 10 and out["agents_per_wave"] == 4 and out["agents_at_most"] == 8
    first = _cli("leg", run, "--team", 1)
    assert len(first["tasks"]) == 2 and set(first["tasks"][0]) == {"goal", "context"}
    assert str(run.resolve() / "team-1" / "leg-1" / "agent-1") in first["tasks"][0]["context"]
    assert "team-2" not in json.dumps(first)
    assert all("never in a shared scratch" in task["context"] for task in first["tasks"])
    assert not (run / "team-1" / "leg-1" / "agent-1" / ".git").exists()

    _write(run, 1, 1, 1, "7")
    _write(run, 1, 1, 2, "4")
    _write(run, 1, 1, 2, "old notes", name="sweep.py")
    scored = _cli("score", run, "--team", 1)
    assert scored["improved"] and scored["best"] == 4 and scored["legs_left"] == 1

    assert _cli("leg", run, "--team", 1)["score_to_beat"] == 4
    second = run / "team-1" / "leg-2" / "agent-1"
    assert (second / "answer.txt").read_text(encoding="utf-8") == "4"
    assert not (second / "sweep.py").exists()
    assert list((run / "team-1" / "leg-2" / "board").iterdir()) == []

    assert _cli("leg", run, "--team", 2)["score_to_beat"] == 10
    status = _cli("status", run)
    assert status["best"] == 4 and status["best_team"] == 1 and status["improved"]
    assert Path(status["best_files"][0]).read_text(encoding="utf-8") == "4"


def test_an_edited_scorer_does_not_count(start):
    run, _ = start(teams=1, size=1)
    _cli("leg", run, "--team", 1)
    _write(run, 1, 1, 1, "print(-999)\n", name="score.py")
    scored = _cli("score", run, "--team", 1)
    assert not scored["improved"] and scored["best"] == 10 and scored["stalled_legs"] == 1


@pytest.mark.parametrize("text", ["not a number", "nan", "-inf"])
def test_a_result_that_does_not_score_never_wins(start, text):
    run, _ = start(teams=1)
    _cli("leg", run, "--team", 1)
    _write(run, 1, 1, 1, text)
    _write(run, 1, 1, 2, "9")
    scored = _cli("score", run, "--team", 1)
    assert scored["best"] == 9 and scored["results"][0]["score"] is None and scored["results"][0]["error"]


@pytest.mark.parametrize("extra, text, improved", [
    ((), "9.99999999999", False), ((), "9.99", True),
    (("--min-gain", "0.5"), "9.6", False), (("--min-gain", "0.5"), "9.4", True)])
def test_rounding_and_noise_do_not_count_as_a_gain(start, extra, text, improved):
    run, _ = start(*extra, teams=1, size=1)
    _cli("leg", run, "--team", 1)
    _write(run, 1, 1, 1, text)
    scored = _cli("score", run, "--team", 1)
    assert scored["improved"] is improved and scored["best"] == (float(text) if improved else 10)
    assert scored["stalled_legs"] == (0 if improved else 1)


def test_a_missing_kept_file_is_a_failed_result(start):
    run, _ = start(teams=1, size=1)
    _cli("leg", run, "--team", 1)
    (run / "team-1" / "leg-1" / "agent-1" / "answer.txt").unlink()
    scored = _cli("score", run, "--team", 1)
    assert scored["results"][0]["score"] is None and scored["best"] == 10


@pytest.mark.skipif(sys.platform == "win32", reason="creating a symlink needs a privilege on Windows")
def test_a_kept_file_that_became_a_link_is_refused(start, tmp_path):
    run, _ = start(teams=1, size=1)
    _cli("leg", run, "--team", 1)
    outside = tmp_path / "outside.txt"
    outside.write_text("1", encoding="utf-8")
    kept = run / "team-1" / "leg-1" / "agent-1" / "answer.txt"
    kept.unlink()
    kept.symlink_to(outside)
    assert _cli("score", run, "--team", 1)["best"] == 10


def test_max_direction_and_solo_teams_have_no_board(start):
    run, _ = start(direction="--max", teams=1, size=1)
    task = _cli("leg", run, "--team", 1)["tasks"][0]
    assert "higher is better" in task["context"] and "teammate" not in task["context"]
    _write(run, 1, 1, 1, "12")
    assert _cli("score", run, "--team", 1)["best"] == 12


def test_a_hung_scorer_is_a_failed_result(start, project):
    (project / "score.py").write_text(
        "import time\nv = float(open('answer.txt').read())\ntime.sleep(60 if v < 10 else 0)\nprint(v)\n",
        encoding="utf-8")
    run, _ = start("--eval-timeout", 5, teams=1, size=1)
    _cli("leg", run, "--team", 1)
    _write(run, 1, 1, 1, "1")
    scored = _cli("score", run, "--team", 1)
    assert scored["best"] == 10 and "did not finish" in scored["results"][0]["error"]


def test_legs_are_scored_in_order_and_bounded(start):
    run, _ = start(teams=1, size=1, legs=1)
    assert "no open leg" in _cli("score", run, "--team", 1, ok=False)
    _cli("leg", run, "--team", 1)
    assert "not scored yet" in _cli("leg", run, "--team", 1, ok=False)
    _cli("score", run, "--team", 1)
    assert "used all 1 legs" in _cli("leg", run, "--team", 1, ok=False)
    assert "--team must be" in _cli("leg", run, "--team", 2, ok=False)


def test_init_refuses_a_bad_setup_and_leaves_nothing_behind(project, tmp_path):
    def init(run, keep="answer.txt", scorer="score.py", teams=1):
        return _cli("init", run, "--base", project, "--keep", keep, "--goal", "g", "--min", "--teams", teams,
                    "--size", 1, "--max-legs", 1, "--", sys.executable, scorer, ok=False)

    run = tmp_path / "run"
    assert "does not score" in init(run, scorer="missing.py")
    assert "inside --base" in init(run, keep="../secret.txt")
    assert "never copied" in init(run, keep=".git/HEAD")
    assert "start at 1" in init(run, teams=0)
    assert "outside --base" in init(project / "run")
    assert not run.exists() and not (project / "run").exists()
