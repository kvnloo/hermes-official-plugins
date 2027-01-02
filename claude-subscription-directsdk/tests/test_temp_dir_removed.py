"""The temp directory removed under a running Hermes: Python keeps the path it picked, so nothing brings it back.

Hermes points TMPDIR at ``<home>/cache/scratch``; a cleanup that removes it, also while a call waits for a slot, must
not fail every later request with FileNotFoundError. Recovery never brings back a deleted home.
"""
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path

import pytest

import concurrency
import directsdk
import directsdk_setup
import test_request_cleanup
from test_request_cleanup import ASK

make = test_request_cleanup.make  # the fixture
TOOLS = [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object", "properties": {}}}}]
# The stand-in CLI reads every per-request file it was handed before it answers.
READS_ITS_FILES = r'''
open(arg("--system-prompt-file")).read()
json.load(open(arg("--settings")))
for server in json.loads(arg("--mcp-config"))["mcpServers"].values():
    for path in server["args"]:
        open(path).read()
answer()
'''
REQUEST_FOLDERS = "claude-directsdk-????????"


def _private(path):
    return os.name == "nt" or stat.S_IMODE(os.stat(path).st_mode) == 0o700


@pytest.fixture
def scratch(tmp_path, monkeypatch):
    """``<home>/cache/scratch`` as the temp directory Python has already picked."""
    path = tmp_path / "home" / "cache" / "scratch"
    path.mkdir(parents=True)
    monkeypatch.setattr(tempfile, "tempdir", str(path))
    return path


@pytest.mark.parametrize("gone", ["scratch", "cache"])
def test_request_survives_a_removed_temp_dir(make, scratch, gone):
    client = make(READS_ITS_FILES)
    shutil.rmtree(scratch if gone == "scratch" else scratch.parent)
    assert client.create(**ASK, tools=TOOLS).choices[0].message.content == "ok"
    assert _private(scratch)


@pytest.mark.parametrize("during", ["slot wait", "extra usage check"])
def test_a_cleanup_while_a_call_waits_finds_no_request_folder(make, scratch, monkeypatch, during):
    acquire, check, folders = concurrency.acquire, directsdk.check_extra_usage, []

    def clean_up():
        folders.extend(scratch.glob(REQUEST_FOLDERS))
        shutil.rmtree(scratch)

    def slot_wait(*args):
        clean_up()
        return (yield from acquire(*args))

    if during == "slot wait":
        monkeypatch.setattr(concurrency, "acquire", slot_wait)
    else:
        monkeypatch.setattr(directsdk, "check_extra_usage", lambda *args: (clean_up(), check(*args))[1])
    assert make(READS_ITS_FILES).create(**ASK, tools=TOOLS).choices[0].message.content == "ok"
    assert not folders
    assert not list(scratch.glob(REQUEST_FOLDERS))


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="POSIX permission bits")
def test_a_request_folder_that_stays_open_to_others_is_not_written_into(make, scratch, monkeypatch):
    mkdtemp, opened = tempfile.mkdtemp, []

    def group_and_world_readable(*args, **kwargs):
        path = mkdtemp(*args, **kwargs)
        os.chmod(path, 0o755)
        opened.append(Path(path))
        return path

    def modes_cannot_change(*args):
        raise PermissionError("this filesystem keeps its own modes")

    monkeypatch.setattr(tempfile, "mkdtemp", group_and_world_readable)
    monkeypatch.setattr(os, "fchmod", modes_cannot_change)
    written = []
    real_write = Path.write_text
    monkeypatch.setattr(Path, "write_text", lambda self, *a, **k: (written.append(self), real_write(self, *a, **k))[1])
    with pytest.raises(PermissionError, match="not ours alone"):
        make("answer()\n").create(**ASK, tools=TOOLS)
    assert opened and not [path for path in written if path.parent in opened]
    assert not list(scratch.glob(REQUEST_FOLDERS))


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="POSIX permission bits")
def test_a_filesystem_that_hands_back_a_group_open_folder_still_answers(make, scratch, monkeypatch):
    mkdtemp = tempfile.mkdtemp

    def group_open(*args, **kwargs):
        path = mkdtemp(*args, **kwargs)
        os.chmod(path, 0o770)
        return path

    monkeypatch.setattr(tempfile, "mkdtemp", group_open)
    assert make("answer()\n").create(**ASK).choices[0].message.content == "ok"


def test_both_fallback_cwds_survive_a_removed_temp_dir(scratch, monkeypatch):
    monkeypatch.setattr(directsdk, "_process_cwd", None)
    shutil.rmtree(scratch)
    process = directsdk.process_workdir()
    assert Path(process).parent == scratch and _private(process) and _private(scratch)
    shutil.rmtree(scratch)
    shared = directsdk.shared_workdir()
    if hasattr(os, "getuid"):
        assert Path(shared).parent == scratch and _private(shared)
    else:
        assert shared is None


@pytest.mark.parametrize("gone", ["scratch", "cache"])
def test_a_cached_fallback_cwd_comes_back_private(scratch, monkeypatch, gone):
    monkeypatch.setattr(directsdk, "_process_cwd", None)
    first = directsdk.process_workdir()
    shutil.rmtree(scratch if gone == "scratch" else scratch.parent)
    assert directsdk.process_workdir() == first
    assert _private(first) and _private(scratch)


def test_a_cli_probe_survives_a_removed_temp_dir(scratch):
    shutil.rmtree(scratch)
    out = directsdk_setup._probe([sys.executable, "-c", "print('ok')"], input="", env=dict(os.environ), timeout=30,
                                 prefix="claude-directsdk-usage-")
    assert out.strip() == "ok"


def test_a_removed_home_is_not_brought_back(tmp_path, monkeypatch):
    home = tmp_path / "profiles" / "gone"
    monkeypatch.setattr(tempfile, "tempdir", str(home / "cache" / "scratch"))
    monkeypatch.setattr(directsdk, "_process_cwd", None)
    with pytest.raises(FileNotFoundError):
        directsdk.process_workdir()
    assert not home.exists()


def test_a_cached_fallback_cwd_does_not_bring_back_a_removed_home(scratch, monkeypatch):
    """The warm cache: this process already has a fallback cwd when the profile is deleted."""
    monkeypatch.setattr(directsdk, "_process_cwd", None)
    directsdk.process_workdir()
    home = scratch.parent.parent
    shutil.rmtree(home)
    with pytest.raises(FileNotFoundError):
        directsdk.process_workdir()
    assert not home.exists()
