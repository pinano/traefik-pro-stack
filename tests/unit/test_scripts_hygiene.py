import re
import shutil
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_all_shell_scripts_pass_syntax_check():
    bash_scripts = sorted(
        list((REPO_ROOT / "scripts").glob("*.sh"))
        + list((REPO_ROOT / "scripts" / "init.d").glob("*.sh"))
    )
    assert bash_scripts, "Expected shell scripts under scripts/"

    for script in bash_scripts:
        res = subprocess.run(["/bin/bash", "-n", str(script)], capture_output=True, text=True)
        assert res.returncode == 0, f"bash -n failed for {script}: {res.stderr}"

    watchdog_scripts = sorted((REPO_ROOT / "config" / "watchdog").glob("*.sh"))
    assert watchdog_scripts, "Expected watchdog shell scripts under config/watchdog/"
    for script in watchdog_scripts:
        res = subprocess.run(["sh", "-n", str(script)], capture_output=True, text=True)
        assert res.returncode == 0, f"sh -n failed for {script}: {res.stderr}"


def test_no_bash4_or_bsd_incompatible_shell_constructs():
    shell_files = sorted(
        list((REPO_ROOT / "scripts").glob("*.sh"))
        + list((REPO_ROOT / "scripts" / "init.d").glob("*.sh"))
        + list((REPO_ROOT / "config" / "watchdog").glob("*.sh"))
    )

    bad_patterns = [
        ("Bash 4+ case expansion (${var^^}/${var,,})", re.compile(r"\$\{[A-Za-z0-9_]+(?:\^\^|,,)\}")),
        ("Bash 4+ associative/mapfile/readarray", re.compile(r"\b(?:declare\s+-A|mapfile|readarray)\b")),
        ("GNU-only grep -P / -oP", re.compile(r"\bgrep\s+-[a-zA-Z]*P\b")),
        ("Non-portable sed -i", re.compile(r"\bsed\s+-[a-zA-Z]*i\b")),
        ("mktemp with trailing suffix after XXXXXX", re.compile(r"\bmktemp\b[^\n]*XXXXXX\.[A-Za-z0-9]+")),
    ]

    violations = []
    for path in shell_files:
        for lineno, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            # Ignore advisory fix hints printed to operators via echo
            if stripped.startswith(("echo ", "echo\t")):
                continue
            for label, pat in bad_patterns:
                if pat.search(stripped):
                    violations.append(f"{path.relative_to(REPO_ROOT)}:{lineno}: {label} -> {stripped}")

    assert not violations, "Portability issues found:\n" + "\n".join(violations)


def test_all_dashboard_js_syntax_and_toast_calls():
    js_files = sorted((REPO_ROOT / "config" / "dashboard" / "static").glob("*.js"))
    assert js_files

    node_bin = shutil.which("node")
    if node_bin:
        for js_file in js_files:
            res = subprocess.run([node_bin, "--check", str(js_file)], capture_output=True, text=True)
            assert res.returncode == 0, f"node --check failed for {js_file}: {res.stderr}"

    # Match 3+ argument showToast(msg, type, arg3, ...) calls and confirm arg3 is boolean
    show_toast_pat = re.compile(r"showToast\(\s*[^,]+,\s*[^,]+,\s*([^,\)]+)")
    bad_calls = []
    for js_file in js_files:
        for lineno, line in enumerate(js_file.read_text(encoding="utf-8").splitlines(), 1):
            if "function showToast(" in line:
                continue
            m = show_toast_pat.search(line)
            if m:
                arg3 = m.group(1).strip()
                if arg3 not in ("true", "false"):
                    bad_calls.append(f"{js_file.relative_to(REPO_ROOT)}:{lineno}: 3rd arg '{arg3}' is not boolean")

    assert not bad_calls, "Invalid showToast calls:\n" + "\n".join(bad_calls)


def test_audit_script_runs_cleanly_on_minimal_env(tmp_path):
    (tmp_path / ".env").write_text(
        "DOMAIN=example.localhost\nTRAEFIK_ACME_ENV_TYPE=local\nDASHBOARD_ADMIN_PASSWORD=strong-test-pw\n",
        encoding="utf-8",
    )
    (tmp_path / "config" / "traefik").mkdir(parents=True)
    shutil.copy2(
        REPO_ROOT / "config" / "traefik" / "traefik.yaml.template",
        tmp_path / "config" / "traefik" / "traefik.yaml.template",
    )

    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(tmp_path)}
    res = subprocess.run(
        ["/bin/bash", str(REPO_ROOT / "scripts" / "audit.sh")],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
    )
    combined = res.stdout + "\n" + res.stderr
    assert "bad substitution" not in combined
    assert "unbound variable" not in combined
    assert "AUDIT SUMMARY" in combined
