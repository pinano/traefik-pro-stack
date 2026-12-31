"""Boot-chain resilience invariants (06-boot.sh, stop.sh).

These are pattern invariants: they pin the structural fixes that keep a failed
boot from falling through as a green one.
"""
import os
import re

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
BOOT_SCRIPT = os.path.join(REPO_ROOT, "scripts", "init.d", "06-boot.sh")
STOP_SCRIPT = os.path.join(REPO_ROOT, "scripts", "stop.sh")


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def test_boot_up_d_fails_loud_on_stuck_created_containers():
    """A failed 'up -d' retries once, then aborts listing 'Created' containers.

    Incident: a transient 443 port-bind failure left traefik in 'Created'
    state while the boot reported success.
    """
    content = _read(BOOT_SCRIPT)
    assert "if ! $COMPOSE_CMD $COMPOSE_FILES up -d --remove-orphans; then" in content, \
        "'up -d' must run inside a retry-once guard, not bare"
    assert "--filter status=created" in content, \
        "the failure path must list containers stuck in 'Created' state"
    assert "Stack deployment failed twice" in content, \
        "the double-failure path must abort with exit 1"


def test_boot_registers_webui_machine_before_hup():
    """The web-ui LAPI machine is registered BEFORE kill -HUP 1/self-heal.

    Self-heal may docker-restart the container: a 'docker exec' against a
    restarting container fails silently, which used to leave the machine
    deleted but never re-added (web-ui stuck on HTTP 401).
    """
    content = _read(BOOT_SCRIPT)
    # Anchor on the web-ui registration block: the crowdsec container's own
    # 'machines add' earlier in the file is a different, fail-open step.
    webui_block = content[content.index("PHASE 5: Register Web UI Machine"):]
    add_line = [line for line in webui_block.splitlines() if "cscli machines add" in line][0]
    assert "if ! docker exec" in add_line, "the web-ui machine add must be guarded"
    assert "|| true" not in add_line, "the web-ui machine add must not swallow failures"
    hup_line = [line for line in webui_block.splitlines()
                if "kill -HUP 1" in line and "docker exec" in line][0]
    assert webui_block.index(add_line) < webui_block.index(hup_line), \
        "machine registration must precede kill -HUP 1"


def test_boot_hub_refresh_survives_missing_timeout():
    """macOS has no GNU 'timeout': fall back to gtimeout, else run unbounded."""
    content = _read(BOOT_SCRIPT)
    assert 'HUB_TIMEOUT_CMD=""' in content, "the timeout command variable must default to empty"
    assert "command -v gtimeout" in content, "gtimeout (brew coreutils) must be detected"
    assert "$($HUB_TIMEOUT_CMD docker exec" in content, \
        "the hub refresh must run through the (possibly empty) timeout wrapper"
    assert "timeout 90 docker exec" not in content.replace("HUB_TIMEOUT_CMD=\"timeout 90\"", ""), \
        "the hub refresh must not hardcode GNU timeout"


def test_stop_aborts_when_lockfile_unopenable():
    """An unopenable lockfile must abort (exit 1), matching start.sh: running
    without the stack mutex invites concurrent stack operations."""
    content = _read(STOP_SCRIPT)
    # fs.protected_regular=2 (Debian 13): the lock is created best-effort and
    # flocked read-only (see start.sh); only an unreadable/uncreatable file aborts.
    assert 'touch "${LOCK_BASE}/stack-restart.lock" 2>/dev/null || true' in content
    assert 'exec 200<"${LOCK_BASE}/stack-restart.lock"' in content
    assert "Cannot open lock file" in content
