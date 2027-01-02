"""Own and kill a spawned Claude Code child and everything it started, as one process group."""
import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
from contextlib import contextmanager, suppress
from pathlib import Path


def no_window_kwargs():
    """Stop a console window from flashing when Hermes runs a headless CLI subprocess on Windows."""
    if os.name == 'nt':
        return {'creationflags': getattr(subprocess, 'CREATE_NO_WINDOW', 0)}
    return {}


def own_process_group():
    """Put the child in its own process group so killing it cannot miss a launcher's children or touch Hermes."""
    if os.name == 'nt':
        return no_window_kwargs()
    return {'start_new_session': True}


def unreaped(process, block=False, *, require_live=False):
    """Whether our leader is still unreaped (exited or not), observed without reaping it.

    While our unreaped leader holds the PID, its group id cannot be recycled, so signalling the
    group is safe even after a launcher exited and left children behind. Already reaped (by us or
    a host-wide ``waitpid(-1)`` reaper such as core's Kanban dispatcher): the PID is no longer
    proof of ownership, so the caller does nothing. ``os.waitid`` is missing on macOS before
    Python 3.13; there the old ``poll()`` guard stays. With ``require_live=True``, an exited
    (zombie) leader returns False.
    """
    if not hasattr(os, 'waitid'):
        return process.poll() is None
    try:
        exited = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT | (0 if block else os.WNOHANG))
    except ChildProcessError:
        return False
    return not require_live or exited is None


def kill_process_tree(process):
    """Kill native and every descendant: the npm shim is cmd.exe -> node on Windows, and a plain
    Popen.kill() would orphan the node child that holds the real request open."""
    if os.name == 'nt':
        if process.poll() is not None:
            return
        _capture_before_kill(process)
        if process.poll() is not None:
            return
        try:
            subprocess.run(['taskkill', '/F', '/T', '/PID', str(process.pid)], timeout=10,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, **no_window_kwargs())
        except (OSError, subprocess.SubprocessError):
            # It hung, could not start or was refused: end at least native itself, which holds the request.
            try:
                process.kill()
            except OSError:
                pass  # Already on its way out.
        return
    if not unreaped(process):
        return
    reg = getattr(process, 'session_record', None)
    if isinstance(reg, SessionRegistration) and unreaped(process, require_live=True):
        try:
            _stop_and_capture_before_kill(process)
        finally:
            if unreaped(process):
                try:
                    os.killpg(process.pid, signal.SIGKILL)  # windows-footgun: ok — the nt branch above never reaches this line
                except (ProcessLookupError, PermissionError):
                    pass
        return
    if not unreaped(process):
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)  # windows-footgun: ok — the nt branch above never reaches this line
    except (ProcessLookupError, PermissionError):
        # ESRCH: already gone. EPERM: macOS answers killpg with EPERM once the group leader is a zombie.
        pass


_MAX_SESSION_FILE_BYTES = 65536
_UNREADABLE = (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError)
_USE_DIR_FD = (
    os.name == 'posix'
    and os.open in os.supports_dir_fd
    and os.unlink in os.supports_dir_fd
    and os.lstat in os.supports_dir_fd
)


def _valid_proc_start(value):
    return isinstance(value, str) and bool(value.strip())


def _linux_proc_start(pid):
    # Claude Code's procStart on Linux is /proc/<pid>/stat field 22 (start time in clock ticks).
    # Process comm is wrapped in parentheses and may itself contain ')'.
    fields = Path(f'/proc/{pid}/stat').read_bytes().rsplit(b')', 1)[-1].split()
    return fields[19].decode('ascii')


def _expected_pid_domain():
    if sys.platform == 'linux':
        for candidate in ('/etc/machine-id', '/var/lib/dbus/machine-id'):
            try:
                machine = Path(candidate).read_text(encoding='ascii').strip()
                if machine:
                    return f"linux:{machine}:{os.readlink('/proc/self/ns/pid')}"
            except OSError:
                continue
        return None
    return sys.platform


def _matches_pid_domain(value):
    if not isinstance(value, str) or not value.strip():
        return False
    expected = _expected_pid_domain()
    if expected is None:
        return False
    if sys.platform == 'win32':
        return value == 'win32' or value.startswith('win32:')
    return value == expected


def _owned_by_current_user(info):
    return not hasattr(os, 'getuid') or info.st_uid == os.getuid()


def _check_dir_chain(config_dir, base_cwd, rel_parts):
    """Verify the config/sessions path chain has no symlinked components and ends in a real directory."""
    if rel_parts is not None:
        cur = base_cwd
        for part in rel_parts:
            if part == '.':
                continue
            cur = cur.parent if part == '..' else (cur / part)
            info = cur.lstat()
            if not stat.S_ISDIR(info.st_mode):
                return None
        resolved_config = cur
    else:
        info = config_dir.lstat()
        if not stat.S_ISDIR(info.st_mode):
            return None
        resolved_config = config_dir
    sessions = resolved_config / 'sessions'
    sinfo = sessions.lstat()
    if not stat.S_ISDIR(sinfo.st_mode) or not _owned_by_current_user(sinfo):
        return None
    return sessions, sinfo


@contextmanager
def _open_sessions_dir(config_dir, base_cwd, rel_parts):
    checked = _check_dir_chain(config_dir, base_cwd, rel_parts)
    if checked is None:
        yield None
        return
    sessions, sinfo = checked
    if not _USE_DIR_FD:
        yield None, sessions, (sinfo.st_dev, sinfo.st_ino)
        return
    flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0)
    dir_fd = os.open(sessions, flags)
    try:
        finfo = os.fstat(dir_fd)
        if not stat.S_ISDIR(finfo.st_mode) or not os.path.samestat(sinfo, finfo) or not _owned_by_current_user(finfo):
            yield None
            return
        yield dir_fd, sessions, (finfo.st_dev, finfo.st_ino)
    finally:
        os.close(dir_fd)


def _snapshot_file(dir_fd, sessions_dir, name):
    """Safely snapshot a regular, bounded, current-user-owned file without following symlinks or blocking."""
    info = os.lstat(name, dir_fd=dir_fd) if dir_fd is not None else (sessions_dir / name).lstat()
    if (not stat.S_ISREG(info.st_mode) or not info.st_ino
            or info.st_size < 0 or info.st_size > _MAX_SESSION_FILE_BYTES
            or not _owned_by_current_user(info)):
        return None
    flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    fd = os.open(name, flags, dir_fd=dir_fd) if dir_fd is not None else os.open(sessions_dir / name, flags)
    with os.fdopen(fd, 'rb') as stream:
        finfo = os.fstat(stream.fileno())
        if (not stat.S_ISREG(finfo.st_mode) or not os.path.samestat(info, finfo)
                or finfo.st_size != info.st_size or finfo.st_size > _MAX_SESSION_FILE_BYTES
                or finfo.st_mtime_ns != info.st_mtime_ns or not _owned_by_current_user(finfo)):
            return None
        data = stream.read(finfo.st_size + 1)
    if len(data) != finfo.st_size:
        return None
    after = os.lstat(name, dir_fd=dir_fd) if dir_fd is not None else (sessions_dir / name).lstat()
    if (not stat.S_ISREG(after.st_mode) or not _owned_by_current_user(after)
            or (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
            != (finfo.st_dev, finfo.st_ino, finfo.st_size, finfo.st_mtime_ns)):
        return None
    return finfo.st_dev, finfo.st_ino, finfo.st_size, finfo.st_mtime_ns, data


def _pid_is_absent(pid):
    if os.name != 'posix':
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


class SessionRegistration:
    """Identity and pre-termination file snapshots for one spawned Claude Code child's session files."""

    def __init__(self, config_dir, cwd, session_id, spawned_ms):
        self.cwd = Path(cwd).absolute()
        self.cwd_resolved = self.cwd.resolve()
        raw = Path(config_dir)
        if raw.is_absolute():
            try:
                rel = raw.relative_to(self.cwd)
            except ValueError:
                self.config_dir = raw
                self._rel_parts = None
            else:
                self.config_dir = self.cwd_resolved / rel
                self._rel_parts = rel.parts
        else:
            self.config_dir = self.cwd_resolved / raw
            self._rel_parts = raw.parts
        self.session_id = session_id
        self.spawned_ms = spawned_ms
        self.lock = threading.Lock()
        self.proc_start = None
        self.pid_domain = None
        self.dir_identity = None
        self.json_snapshot = None
        self.key_snapshots = {}
        self.captured_once = False

    def _validate_json(self, pid, data):
        row = json.loads(data.decode('utf-8'))
        if not isinstance(row, dict):
            return None
        now_ms = time.time_ns() // 1_000_000
        if not (type(row.get('pid')) is int and row['pid'] == pid
                and row.get('entrypoint') == 'hermes-agent'
                and isinstance(row.get('sessionId'), str) and row['sessionId'] == self.session_id
                and type(row.get('startedAt')) is int and self.spawned_ms <= row['startedAt'] <= now_ms):
            return None
        row_cwd = row.get('cwd')
        if not (isinstance(row_cwd, str) and row_cwd
                and os.path.normcase(os.path.normpath(row_cwd)) == os.path.normcase(str(self.cwd_resolved))):
            return None
        proc_start = row.get('procStart')
        if not _valid_proc_start(proc_start):
            return None
        if self.proc_start is not None and proc_start != self.proc_start:
            return None
        if sys.platform == 'linux' and proc_start != _linux_proc_start(pid):
            return None
        pid_domain = row.get('pidDomain') if 'pidDomain' in row else None
        if 'pidDomain' in row:
            if not _matches_pid_domain(pid_domain):
                return None
            if self.pid_domain is not None and pid_domain != self.pid_domain:
                return None
        return proc_start, pid_domain

    def _validate_key(self, data, proc_start, pid_domain):
        row = json.loads(data.decode('utf-8'))
        if not isinstance(row, dict):
            return False
        key_start = row.get('procStart')
        if not (_valid_proc_start(key_start) and key_start == proc_start):
            return False
        if 'pidDomain' in row:
            if not _matches_pid_domain(row['pidDomain']):
                return False
            if pid_domain is not None and row['pidDomain'] != pid_domain:
                return False
        return True

    def capture(self, process, *, refresh=False):
        """Capture or refresh file snapshots ONLY while ``process`` still lives and owns its PID."""
        if not unreaped(process, require_live=True):
            return
        if not refresh and self.captured_once:
            return
        with self.lock:
            if not refresh and self.captured_once:
                return
            if not unreaped(process, require_live=True):
                return
            try:
                with _open_sessions_dir(self.config_dir, self.cwd_resolved, self._rel_parts) as opened:
                    if opened is None:
                        if refresh:
                            self.json_snapshot = None
                            self.key_snapshots.clear()
                        return
                    dir_fd, sessions_dir, dir_id = opened
                    if self.dir_identity is not None and dir_id != self.dir_identity:
                        self.json_snapshot = None
                        self.key_snapshots.clear()
                        return
                    pid = process.pid
                    json_name = f'{pid}.json'
                    json_snap = None
                    with suppress(*_UNREADABLE):
                        json_snap = _snapshot_file(dir_fd, sessions_dir, json_name)
                    if json_snap is not None:
                        validated = None
                        with suppress(*_UNREADABLE):
                            validated = self._validate_json(pid, json_snap[-1])
                        if validated is not None:
                            self.proc_start, self.pid_domain = validated
                            self.dir_identity = dir_id
                            self.json_snapshot = json_snap
                        else:
                            self.json_snapshot = None
                    else:
                        self.json_snapshot = None
                    if _valid_proc_start(self.proc_start):
                        prefix = f'{pid}.'
                        names = os.listdir(dir_fd) if dir_fd is not None else os.listdir(sessions_dir)
                        matched_keys = {}
                        for name in names:
                            if name.startswith(prefix) and name.endswith('.key') and len(name) > len(prefix) + 4:
                                with suppress(*_UNREADABLE):
                                    snap = _snapshot_file(dir_fd, sessions_dir, name)
                                    if snap is not None and self._validate_key(snap[-1], self.proc_start, self.pid_domain):
                                        matched_keys[name] = snap
                        self.key_snapshots = matched_keys
                        self.dir_identity = dir_id
                        self.captured_once = True
            except _UNREADABLE:
                if refresh:
                    self.json_snapshot = None
                    self.key_snapshots.clear()

    def remove(self, process):
        """Remove previously captured session files once ``process`` has been forcibly killed and reaped."""
        code = process.poll()
        if code is None or (code == 0 if os.name == 'nt' else code != -signal.SIGKILL):
            return
        with self.lock:
            json_snap = self.json_snapshot
            key_snaps = dict(self.key_snapshots)
            dir_id = self.dir_identity
            if dir_id is None or (json_snap is None and not key_snaps):
                return
            try:
                if not _pid_is_absent(process.pid):
                    return
                with _open_sessions_dir(self.config_dir, self.cwd_resolved, self._rel_parts) as opened:
                    if opened is None:
                        return
                    dir_fd, sessions_dir, cur_dir_id = opened
                    if cur_dir_id != dir_id:
                        return

                    def unlink_verified(name, expected):
                        if not _pid_is_absent(process.pid):
                            return
                        if _snapshot_file(dir_fd, sessions_dir, name) != expected:
                            return
                        if dir_fd is not None:
                            os.unlink(name, dir_fd=dir_fd)
                        else:
                            (sessions_dir / name).unlink()

                    for key_name, expected in key_snaps.items():
                        with suppress(*_UNREADABLE):
                            unlink_verified(key_name, expected)
                    if json_snap is not None:
                        with suppress(*_UNREADABLE):
                            unlink_verified(f'{process.pid}.json', json_snap)
            except _UNREADABLE:
                pass
            finally:
                self.json_snapshot = None
                self.key_snapshots.clear()


def _capture_before_kill(process):
    reg = getattr(process, 'session_record', None)
    if isinstance(reg, SessionRegistration):
        reg.capture(process, refresh=True)


def _stop_and_capture_before_kill(process):
    """Freeze the child group with SIGSTOP before taking the final pre-SIGKILL snapshot.

    A stopped child still owns its PID (neither waitpid nor another process can take it), yet cannot
    flush a late status update or bump mtime between snapshot and SIGKILL. Caller always sends SIGKILL
    in a finally block immediately afterward.
    """
    if hasattr(signal, 'SIGSTOP'):
        try:
            os.killpg(process.pid, signal.SIGSTOP)
        except (ProcessLookupError, PermissionError):
            pass
        if hasattr(os, 'waitid') and hasattr(os, 'WSTOPPED'):
            deadline = time.monotonic() + 0.05
            while time.monotonic() < deadline:
                try:
                    info = os.waitid(os.P_PID, process.pid, os.WSTOPPED | os.WEXITED | os.WNOWAIT | os.WNOHANG)
                except ChildProcessError:
                    return
                if info is not None:
                    break
                time.sleep(0.001)
    _capture_before_kill(process)


def note_session_start(process):
    """Capture the child's session record and matching key snapshots while it is alive and owns its PID.

    Claude Code deletes the ``.json`` record before the ``.key`` file on exit, so recording ``procStart``
    and snapshotting while alive lets a later kill between the two deletes still clean up the orphaned key.
    """
    reg = getattr(process, 'session_record', None)
    if isinstance(reg, SessionRegistration):
        reg.capture(process, refresh=False)


def remove_session_record(process):
    """Remove the session files a killed Claude Code leaves behind. Call only once ``process`` has exited.

    Only exact file snapshots captured while ``process`` still owned its PID are ever unlinked, and only
    when the child exited via forced kill (never on a clean exit, a live/reused PID, or a replacement file).
    """
    reg = getattr(process, 'session_record', None)
    if isinstance(reg, SessionRegistration):
        reg.remove(process)
