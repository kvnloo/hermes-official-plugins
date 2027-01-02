"""A killed Claude Code cannot delete its own session files, so the plugin does (#1322)."""
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import test_directsdk_fast_return as fast_return

import directsdk
import directsdk_setup

REQUEST, wait_for, native_case = fast_return.REQUEST, fast_return.wait_for, fast_return.native_case

# What Claude Code keeps in its config dir while it runs. A stand-in that is killed cannot remove it either.
REGISTER = r'''
import json, os, sys, time
from pathlib import Path
cfg = json.loads(os.environ['FIXTURE'])
home = os.environ['USERPROFILE' if os.name == 'nt' else 'HOME']
sessions = Path(os.environ.get('CLAUDE_CONFIG_DIR') or Path(home) / '.claude') / 'sessions'
if not cfg.get('skip_register'):
    sessions.mkdir(parents=True, exist_ok=True)
    proc_start = (Path('/proc/self/stat').read_text().rsplit(')', 1)[-1].split()[19]
                  if sys.platform == 'linux' else 'started')
    pid_domain = sys.platform
    if sys.platform == 'linux':
        for _cand in ('/etc/machine-id', '/var/lib/dbus/machine-id'):
            if Path(_cand).exists():
                pid_domain = f"linux:{Path(_cand).read_text().strip()}:{os.readlink('/proc/self/ns/pid')}"
                break
    record = {'pid': os.getpid(), 'sessionId': sys.argv[sys.argv.index('--session-id') + 1],
              'cwd': os.getcwd(), 'procStart': proc_start, 'pidDomain': pid_domain,
              'entrypoint': os.environ['CLAUDE_CODE_ENTRYPOINT'],
              'startedAt': time.time_ns() // 1_000_000}
    for _k, _v in cfg.get('record', {}).items():
        if _v == '__OMIT__':
            record.pop(_k, None)
        else:
            record[_k] = _v
    key_record = {'procStart': proc_start, 'pidDomain': pid_domain}
    for _k, _v in cfg.get('key_record', {}).items():
        if _v == '__OMIT__':
            key_record.pop(_k, None)
        else:
            key_record[_k] = _v
    json_path = sessions / f'{os.getpid()}.json'
    key_path = sessions / f'{os.getpid()}.aa.key'
    other_key = sessions / f'{os.getpid()}.bb.key'
    if cfg.get('symlink_files'):
        outside = Path(cfg['symlink_files'])
        outside.mkdir(parents=True, exist_ok=True)
        (outside / 'real.json').write_text(json.dumps(record))
        (outside / 'real.key').write_text(json.dumps(key_record))
        json_path.symlink_to(outside / 'real.json')
        key_path.symlink_to(outside / 'real.key')
    else:
        if cfg.get('fifo') == 'json':
            os.mkfifo(json_path)
        elif not cfg.get('skip_json'):
            json_path.write_text(json.dumps(record))
        if cfg.get('fifo') == 'key':
            os.mkfifo(key_path)
        else:
            key_path.write_text(json.dumps(key_record))
    other_key.write_text(json.dumps({'procStart': 'another process', 'pidDomain': pid_domain}))
(Path(cfg['root']) / 'registered').write_text(str(sessions.resolve() if sessions.exists() else sessions))
'''


@pytest.fixture(autouse=True)
def registering_native(monkeypatch):
    monkeypatch.setattr(fast_return, 'NATIVE', REGISTER + fast_return.NATIVE)
    # A Windows venv's python.exe only launches the real one: the stand-in's pid would not be the spawned pid.
    monkeypatch.setattr(sys, 'executable', getattr(sys, '_base_executable', sys.executable))


def files(state):
    return sorted(p.name for p in (state.root / 'custom config' / 'sessions').glob(f'{state.real.pid}.*'))


def own_files_gone(state):
    return files(state) == [f'{state.real.pid}.bb.key']  # the other process's key is the only one left


def use_custom_config_dir(state):
    state.client.env['CLAUDE_CONFIG_DIR'] = str(state.root / 'custom config')


def cancel(state):
    stream = state.client.create(**REQUEST, stream=True)
    next(c for c in stream if getattr(c.choices[0].delta, 'content', None))
    stream.close()


def time_out(state):
    with pytest.raises(TimeoutError):
        state.client.create(**REQUEST)


def answer_then_hang(state):
    state.client.create(**REQUEST)  # the drain kills the native that will not exit


def pause_before_remove(monkeypatch):
    """Intercept remove_session_record so a test can mutate disk/state after wait() and before unlinking."""
    entered, resume = threading.Event(), threading.Event()
    real_remove = directsdk.remove_session_record

    def paused(process):
        entered.set()
        resume.wait(10)
        return real_remove(process)

    monkeypatch.setattr(directsdk, 'remove_session_record', paused)
    return entered, resume


@pytest.mark.parametrize('kill, config', [
    (cancel, {'before_result': True}),
    (time_out, {'before_result': True, 'no_stop': True}),
    (answer_then_hang, {'sleep': True}),
], ids=['cancel', 'timeout', 'drain-grace'])
def test_killed_native_leaves_no_session_files(native_case, monkeypatch, kill, config):
    monkeypatch.setattr(directsdk, 'DRAIN_GRACE_S', .3)
    with native_case(**config) as state:
        use_custom_config_dir(state)
        kill(state)
        wait_for(lambda: own_files_gone(state), timeout=5)


def test_exit_kill_removes_session_files_before_returning(native_case, monkeypatch):
    """`hermes -q` exits right after the answer: the daemon reader thread may never run again."""
    monkeypatch.setattr(directsdk, 'DRAIN_GRACE_S', 30)
    remove, exit_thread = directsdk.remove_session_record, threading.current_thread()
    monkeypatch.setattr(directsdk, 'remove_session_record',
                        lambda process: remove(process) if threading.current_thread() is exit_thread else None)
    with native_case(sleep=True) as state:
        use_custom_config_dir(state)
        state.client.create(**REQUEST)
        assert state.real.poll() is None and len(files(state)) == 3
        directsdk._kill_draining()
        assert own_files_gone(state)


def test_a_kill_between_the_two_deletes_leaves_no_key(native_case, monkeypatch):
    """Exiting on its own, Claude Code deletes the record first; Hermes' exit can kill it before the key goes."""
    monkeypatch.setattr(directsdk, 'DRAIN_GRACE_S', 30)
    with native_case(sleep=True) as state:
        use_custom_config_dir(state)
        state.client.create(**REQUEST)
        (state.root / 'custom config' / 'sessions' / f'{state.real.pid}.json').unlink()
        directsdk._kill_draining()
        assert own_files_gone(state)


def test_a_key_is_not_removed_when_the_childs_record_was_never_seen(native_case):
    with native_case(before_result=True, skip_json=True) as state:
        use_custom_config_dir(state)
        cancel(state)
        assert state.real.returncode is not None
        assert files(state) == [f'{state.real.pid}.aa.key', f'{state.real.pid}.bb.key']


def test_a_running_native_keeps_its_session_files(native_case, tmp_path):
    """A neighbour with the same conversation and config dir is still running while ours is killed."""
    with native_case(before_result=True) as state:
        use_custom_config_dir(state)
        cancel(state)
        wait_for(lambda: own_files_gone(state), timeout=5)
        sessions = state.root / 'custom config' / 'sessions'
        session_id = state.real.args[state.real.args.index('--session-id') + 1]
        script = tmp_path / 'neighbour.py'
        script.write_text(REGISTER + 'time.sleep(30)\n')
        neighbour = subprocess.Popen([sys.executable, str(script), '--session-id', session_id], env={
            **state.client.env, 'CLAUDE_CODE_ENTRYPOINT': 'hermes-agent', 'FIXTURE': json.dumps({'root': str(tmp_path)})})
        try:
            wait_for((tmp_path / 'registered').exists)
            before = sorted(p.name for p in sessions.glob(f'{neighbour.pid}.*'))
            cancel(state)
            wait_for(lambda: own_files_gone(state), timeout=5)
            directsdk.remove_session_record(neighbour)
            assert neighbour.poll() is None
            assert len(before) == 3 and sorted(p.name for p in sessions.glob(f'{neighbour.pid}.*')) == before
        finally:
            neighbour.kill()
            neighbour.wait()


@pytest.mark.parametrize('record', [
    {'sessionId': '00000000-0000-0000-0000-000000000000'},
    {'entrypoint': 'cli'},
    {'startedAt': 0},
    {'startedAt': 9999999999999},
    {'pid': 0},
    {'cwd': '/nonexistent/other/workdir'},
    {'pidDomain': 'other-host:pid:[1]'},
    pytest.param({'procStart': '0'}, marks=pytest.mark.skipif(sys.platform != 'linux', reason='Linux /proc/pid/stat check')),
], ids=[
    'another-session', 'another-caller', 'older-than-the-spawn', 'future-start-time',
    'different-pid', 'different-cwd', 'different-pid-domain', 'different-linux-proc-start',
])
def test_a_record_that_is_not_this_childs_stays(native_case, record):
    with native_case(before_result=True, record=record) as state:
        use_custom_config_dir(state)
        cancel(state)
        assert state.real.returncode is not None
        assert len(files(state)) == 3


def test_two_removals_at_once_both_return_with_the_files_gone(native_case, monkeypatch):
    """The exit hook must not return early because the reader thread is removing the same files."""
    monkeypatch.setattr(directsdk, 'DRAIN_GRACE_S', 30)
    real_remove = directsdk.remove_session_record
    monkeypatch.setattr(directsdk, 'remove_session_record', lambda _p: None)
    left = []
    for _ in range(10):
        with native_case(sleep=True) as state:
            use_custom_config_dir(state)
            state.client.create(**REQUEST)
            directsdk._kill_draining()
            assert state.real.poll() is not None and len(files(state)) == 3
            start = threading.Barrier(2)

            def call_remove(proc=state.process, s=state, barrier=start):
                barrier.wait()
                real_remove(proc)
                if not own_files_gone(s):
                    left.append(files(s))

            threads = [threading.Thread(target=call_remove) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            assert own_files_gone(state)
    assert not left


def test_replacement_same_conversation_with_cached_start_is_kept(native_case, monkeypatch):
    """PID reuse by a later same-conversation child must keep BOTH replacement .json and .key."""
    entered, resume = pause_before_remove(monkeypatch)
    with native_case(before_result=True) as state:
        use_custom_config_dir(state)
        worker = threading.Thread(target=cancel, args=(state,))
        worker.start()
        try:
            assert entered.wait(10)
            sessions = state.root / 'custom config' / 'sessions'
            pid = state.real.pid
            json_path = sessions / f'{pid}.json'
            key_path = sessions / f'{pid}.aa.key'
            old = json.loads(json_path.read_text())
            rep_json = json.dumps({**old, 'procStart': 'replacement-start', 'startedAt': old['startedAt'] + 500})
            rep_key = json.dumps({'procStart': 'replacement-start', 'peerToken': 'live-token'})
            tmp_json = sessions / 'rep.json.tmp'
            tmp_key = sessions / 'rep.key.tmp'
            tmp_json.write_text(rep_json)
            tmp_key.write_text(rep_key)
            tmp_json.replace(json_path)
            tmp_key.replace(key_path)
        finally:
            resume.set()
            worker.join(10)
        assert not worker.is_alive()
        assert json_path.exists() and json_path.read_text() == rep_json
        assert key_path.exists() and key_path.read_text() == rep_key


@pytest.mark.skipif(os.name != 'posix', reason='POSIX PID liveness check')
def test_replacement_with_live_pid_reuse_is_kept(native_case, monkeypatch):
    """If the PID is already live again after wait(), refuse cleanup even before files change."""
    entered, resume = pause_before_remove(monkeypatch)
    real_kill = os.kill
    with native_case(before_result=True) as state:
        use_custom_config_dir(state)
        worker = threading.Thread(target=cancel, args=(state,))
        worker.start()
        try:
            assert entered.wait(10)
            pid = state.real.pid
            monkeypatch.setattr(os, 'kill', lambda p, sig: None if (p, sig) == (pid, 0) else real_kill(p, sig))
        finally:
            resume.set()
            worker.join(10)
        assert not worker.is_alive()
        assert len(files(state)) == 3


def test_replacement_same_conversation_without_cached_start_is_kept(native_case, monkeypatch):
    """Never learn procStart for the first time after wait() from a replacement record."""
    entered, resume = pause_before_remove(monkeypatch)
    with native_case(before_result=True, skip_register=True) as state:
        use_custom_config_dir(state)
        worker = threading.Thread(target=cancel, args=(state,))
        worker.start()
        try:
            assert entered.wait(10)
            sessions = state.root / 'custom config' / 'sessions'
            sessions.mkdir(parents=True, exist_ok=True)
            pid = state.real.pid
            session_id = state.real.args[state.real.args.index('--session-id') + 1]
            rep_json = json.dumps({
                'pid': pid, 'sessionId': session_id, 'entrypoint': 'hermes-agent',
                'cwd': str(Path(state.client._workdir()).resolve()),
                'startedAt': time.time_ns() // 1_000_000, 'procStart': 'replacement-start',
            })
            rep_key = json.dumps({'procStart': 'replacement-start', 'peerToken': 'live-token'})
            (sessions / f'{pid}.json').write_text(rep_json)
            (sessions / f'{pid}.aa.key').write_text(rep_key)
        finally:
            resume.set()
            worker.join(10)
        assert not worker.is_alive()
        assert (sessions / f'{pid}.json').read_text() == rep_json
        assert (sessions / f'{pid}.aa.key').read_text() == rep_key


@pytest.mark.parametrize('missing', [None, '', '__OMIT__'], ids=['none', 'empty', 'omitted'])
def test_missing_proc_start_never_matches_or_deletes(native_case, missing):
    """None == None or empty procStart must never match or allow deletion of .json or .key."""
    with native_case(before_result=True, record={'procStart': missing}, key_record={'procStart': missing}) as state:
        use_custom_config_dir(state)
        cancel(state)
        assert state.real.returncode is not None
        assert len(files(state)) == 3


def test_clean_exit_code_zero_never_deletes_session_files(native_case):
    """A child that exited cleanly (exit code 0) must not trigger forced-kill session cleanup."""
    with native_case(sleep=False) as state:
        use_custom_config_dir(state)
        state.client.create(**REQUEST)
        (state.root / 'release').touch()
        wait_for(lambda: state.real.poll() == 0, timeout=5)
        time.sleep(0.2)
        assert len(files(state)) == 3


def test_record_appearing_during_cleanup_is_kept(native_case, monkeypatch):
    """In the key-only case, a new .json or .key appearing during/after cleanup must not be unlinked."""
    monkeypatch.setattr(directsdk, 'DRAIN_GRACE_S', 30)
    entered, resume = pause_before_remove(monkeypatch)
    with native_case(sleep=True) as state:
        use_custom_config_dir(state)
        state.client.create(**REQUEST)
        sessions = state.root / 'custom config' / 'sessions'
        pid = state.real.pid
        json_path = sessions / f'{pid}.json'
        old_json = json_path.read_text()
        old_key = (sessions / f'{pid}.aa.key').read_text()
        json_path.unlink()  # Simulate Claude Code deleting .json before Hermes kills it.
        killer = threading.Thread(target=directsdk._kill_draining)
        killer.start()
        try:
            assert entered.wait(10)
            # Brand-new .json and .cc.key appear right before unlink runs.
            json_path.write_text(old_json)
            new_key = sessions / f'{pid}.cc.key'
            new_key.write_text(old_key)
        finally:
            resume.set()
            killer.join(10)
        assert not killer.is_alive()
        assert not (sessions / f'{pid}.aa.key').exists()
        assert json_path.exists() and json_path.read_text() == old_json
        assert new_key.exists() and new_key.read_text() == old_key


@pytest.mark.parametrize('mutation', ['json-rewritten', 'json-mtime', 'key-rewritten', 'key-mtime'])
def test_modified_file_identity_between_capture_and_unlink_is_kept(native_case, monkeypatch, mutation):
    """Both .json and .key snapshots are verified independently before unlinking."""
    entered, resume = pause_before_remove(monkeypatch)
    with native_case(before_result=True) as state:
        use_custom_config_dir(state)
        worker = threading.Thread(target=cancel, args=(state,))
        worker.start()
        try:
            assert entered.wait(10)
            sessions = state.root / 'custom config' / 'sessions'
            pid = state.real.pid
            json_path = sessions / f'{pid}.json'
            key_path = sessions / f'{pid}.aa.key'
            target = json_path if mutation.startswith('json-') else key_path
            if mutation.endswith('-mtime'):
                st = target.stat()
                os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
            else:
                data = json.loads(target.read_text())
                data['mutated'] = True
                target.write_text(json.dumps(data))
        finally:
            resume.set()
            worker.join(10)
        assert not worker.is_alive()
        if mutation.startswith('json-'):
            assert json_path.exists()
            assert not key_path.exists()
        else:
            assert key_path.exists()
            assert not json_path.exists()


@pytest.mark.parametrize('link_level', ['sessions', 'config'])
def test_symlinked_sessions_dir_leaves_target_files_untouched(native_case, tmp_path, link_level):
    target_cfg = tmp_path / 'real_target_cfg'
    target_sessions = target_cfg / 'sessions'
    target_sessions.mkdir(parents=True)
    with native_case(before_result=True) as state:
        cfg = state.root / 'custom config'
        if link_level == 'config':
            cfg.symlink_to(target_cfg, target_is_directory=True)
        else:
            cfg.mkdir(parents=True)
            (cfg / 'sessions').symlink_to(target_sessions, target_is_directory=True)
        use_custom_config_dir(state)
        cancel(state)
        assert state.real.returncode is not None
        pid = state.real.pid
        assert (target_sessions / f'{pid}.json').exists()
        assert (target_sessions / f'{pid}.aa.key').exists()
        assert (target_sessions / f'{pid}.bb.key').exists()


def test_symlinked_session_files_are_not_read_or_unlinked(native_case, tmp_path):
    outside = tmp_path / 'outside_targets'
    with native_case(before_result=True, symlink_files=str(outside)) as state:
        use_custom_config_dir(state)
        cancel(state)
        assert state.real.returncode is not None
        sessions = state.root / 'custom config' / 'sessions'
        pid = state.real.pid
        assert (sessions / f'{pid}.json').is_symlink()
        assert (sessions / f'{pid}.aa.key').is_symlink()
        assert (outside / 'real.json').exists()
        assert (outside / 'real.key').exists()


@pytest.mark.skipif(os.name != 'posix', reason='POSIX FIFO special file')
@pytest.mark.parametrize('which', ['json', 'key'])
def test_fifo_session_file_does_not_block_or_delete(native_case, which):
    with native_case(before_result=True, fifo=which) as state:
        use_custom_config_dir(state)
        errors = []

        def run():
            try:
                cancel(state)
            except (TimeoutError, RuntimeError, OSError) as exc:
                errors.append(exc)

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        worker.join(timeout=6)
        assert not worker.is_alive(), f'FIFO at {which} blocked stdout capture or exit cleanup'
        assert not errors, f'FIFO at {which} caused error: {errors}'
        sessions = state.root / 'custom config' / 'sessions'
        pid = state.real.pid
        fifo_path = sessions / (f'{pid}.json' if which == 'json' else f'{pid}.aa.key')
        assert fifo_path.exists()
        if which == 'key':
            assert not (sessions / f'{pid}.json').exists()


@pytest.mark.parametrize('which', ['json', 'key'])
def test_oversized_session_file_is_not_deleted(native_case, which):
    pad = 'x' * 70000
    extra = {'record': {'pad': pad}} if which == 'json' else {'key_record': {'pad': pad}}
    with native_case(before_result=True, **extra) as state:
        use_custom_config_dir(state)
        cancel(state)
        assert state.real.returncode is not None
        sessions = state.root / 'custom config' / 'sessions'
        pid = state.real.pid
        target = sessions / (f'{pid}.json' if which == 'json' else f'{pid}.aa.key')
        assert target.exists()


def test_relative_claude_config_dir_resolves_against_child_cwd(native_case, tmp_path, monkeypatch):
    hermes_cwd = tmp_path / 'hermes-cwd'
    hermes_cwd.mkdir()
    monkeypatch.chdir(hermes_cwd)
    with native_case(before_result=True) as state:
        child_cwd = Path(state.client._workdir())
        assert child_cwd.resolve() != hermes_cwd.resolve()
        assert directsdk_setup._config_dir({'CLAUDE_CONFIG_DIR': 'rel-claude-cfg'}, cwd=child_cwd) == child_cwd / 'rel-claude-cfg'
        state.client.env['CLAUDE_CONFIG_DIR'] = 'rel-claude-cfg'
        try:
            cancel(state)
            sessions = child_cwd / 'rel-claude-cfg' / 'sessions'
            wait_for(lambda: sorted(p.name for p in sessions.glob(f'{state.real.pid}.*')) == [f'{state.real.pid}.bb.key'], timeout=5)
        finally:
            shutil.rmtree(child_cwd / 'rel-claude-cfg', ignore_errors=True)


def test_relative_claude_config_dir_rejects_symlinked_intermediate(native_case, tmp_path, monkeypatch):
    hermes_cwd = tmp_path / 'hermes-cwd'
    hermes_cwd.mkdir()
    monkeypatch.chdir(hermes_cwd)
    target = tmp_path / 'outside-rel-target'
    (target / 'cfg' / 'sessions').mkdir(parents=True)
    with native_case(before_result=True) as state:
        child_cwd = Path(state.client._workdir())
        link = child_cwd / 'rel-link-sub'
        if link.exists() or link.is_symlink():
            link.unlink()
        link.symlink_to(target, target_is_directory=True)
        state.client.env['CLAUDE_CONFIG_DIR'] = 'rel-link-sub/cfg'
        try:
            cancel(state)
            assert state.real.returncode is not None
            pid = state.real.pid
            assert (target / 'cfg' / 'sessions' / f'{pid}.json').exists()
            assert (target / 'cfg' / 'sessions' / f'{pid}.aa.key').exists()
        finally:
            if link.is_symlink():
                link.unlink()


@pytest.mark.skipif(not hasattr(os, 'getuid'), reason='POSIX uid ownership check')
def test_foreign_owned_session_file_is_skipped(native_case, monkeypatch):
    fake_uid = os.getuid() + 1
    monkeypatch.setattr(os, 'getuid', lambda: fake_uid)
    with native_case(before_result=True) as state:
        use_custom_config_dir(state)
        cancel(state)
        assert state.real.returncode is not None
        assert len(files(state)) == 3
