"""Interplay tests between the dashboard's restart lock and
restart-internal.sh — hot reload and soft restart must never overlap.

Lock topology (single file, two holders):
  - Dashboard operations (domains POST, whitelist POST, apply-config-stream)
    hold an flock via _acquire_restart_lock().
  - restart-internal.sh takes flock -n on the SAME file for its whole run and
    exits 75 if busy.
  - restart_stream deliberately does NOT take the Python lock: it would
    self-block the script, which self-locks instead.
"""

import fcntl
import os
import shutil
import subprocess

import pytest

from blueprints import api as api_mod
from conftest import TEST_CSRF_TOKEN

RESTART_SCRIPT = os.path.abspath(
    os.path.join(os.path.dirname(__file__), '..', '..', '..', 'scripts', 'restart-internal.sh')
)


@pytest.fixture(autouse=True)
def isolated_lock(tmp_path, monkeypatch):
    lock_file = tmp_path / 'stack-restart.lock'
    monkeypatch.setattr(api_mod, '_LOCK_FILE_CANDIDATES', [str(lock_file)])
    return lock_file


class TestScriptVsDashboardLock:

    @pytest.mark.skipif(shutil.which('flock') is None,
                        reason='flock(1) not available (macOS)')
    def test_script_exits_75_while_dashboard_lock_held(self, isolated_lock):
        """A soft restart launched while the dashboard holds the lock must
        skip itself with the documented exit code, not overlap."""
        lock_fd = api_mod._acquire_restart_lock(timeout_sec=0)
        assert lock_fd is not None

        env = os.environ.copy()
        env['STACK_RESTART_LOCK_DIR'] = str(isolated_lock.parent)
        proc = subprocess.run(
            ['bash', RESTART_SCRIPT],
            cwd=isolated_lock.parent,  # no .env here: nothing else to load
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

        assert proc.returncode == 75
        assert 'already running' in proc.stdout

    def test_python_lock_busy_while_script_holds_flock(self, isolated_lock):
        """The reverse: while restart-internal.sh holds its flock, dashboard
        operations must see the lock as busy."""
        fd = os.open(str(isolated_lock), os.O_RDWR | os.O_CREAT)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)  # what the script does on fd 200
            assert api_mod._acquire_restart_lock(timeout_sec=0) is None
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)


class TestApplyConfigStream:

    def _post(self, client):
        return client.post('/dm-api/apply-config-stream',
                           headers={'X-CSRFToken': TEST_CSRF_TOKEN})

    def test_success_stream_and_lock_release(self, dashboard_client, tmp_path, monkeypatch):
        fake_script = tmp_path / 'fake-generate.py'
        fake_script.write_text("print('generated ok')\n")
        monkeypatch.setattr(api_mod, 'GENERATE_CONFIG_SCRIPT', str(fake_script))

        resp = self._post(dashboard_client)
        assert resp.status_code == 200

        body = resp.get_data(as_text=True)  # consume the whole stream
        assert 'generated ok' in body
        assert '[Process finished with code 0]' in body

        # Lock must be released once the stream is done.
        lock_fd = api_mod._acquire_restart_lock(timeout_sec=0)
        assert lock_fd is not None
        fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
        lock_fd.close()

    def test_busy_lock_streams_error(self, dashboard_client, isolated_lock):
        fd = os.open(str(isolated_lock), os.O_RDWR | os.O_CREAT)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            resp = self._post(dashboard_client)
            assert resp.status_code == 200  # error travels inside the stream

            body = resp.get_data(as_text=True)
            assert 'already in progress' in body
            assert 'code 1' in body
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def test_client_disconnect_terminates_child_and_releases_lock(
            self, dashboard_client, tmp_path, monkeypatch):
        pid_file = tmp_path / 'child.pid'
        fake_script = tmp_path / 'fake-generate.py'
        fake_script.write_text(
            "import os, time\n"
            f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
            "print('started', flush=True)\n"
            "time.sleep(60)\n"
        )
        monkeypatch.setattr(api_mod, 'GENERATE_CONFIG_SCRIPT', str(fake_script))

        resp = self._post(dashboard_client)
        assert resp.status_code == 200

        # Read only up to the first output line, then abort like a browser
        # closing the tab mid-reload.
        seen = ''
        stream = iter(resp.response)
        for _ in range(20):
            raw = next(stream)
            seen += raw.decode('utf-8', 'replace') if isinstance(raw, bytes) else raw
            if 'started' in seen:
                break
        assert 'started' in seen

        resp.close()  # triggers GeneratorExit -> terminate child -> release lock

        child_pid = int(pid_file.read_text())
        with pytest.raises(ProcessLookupError):
            os.kill(child_pid, 0)  # child was terminated and reaped

        lock_fd = api_mod._acquire_restart_lock(timeout_sec=0)
        assert lock_fd is not None  # lock free immediately after the abort
        fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
        lock_fd.close()
