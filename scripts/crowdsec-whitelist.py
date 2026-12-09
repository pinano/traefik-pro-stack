#!/usr/bin/env python3
"""
Console manager for CrowdSec IP/CIDR whitelist (CROWDSEC_WHITELIST_IPS).
Persists changes in-place to .env, updates config/crowdsec/parsers/ip-whitelist.yaml,
regenerates Traefik dynamic config, reloads CrowdSec (SIGHUP), and clears any
active CrowdSec/Redis bans for newly whitelisted entries.
"""

import ipaddress
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

DEFAULT_IPS = ["127.0.0.1"]
DEFAULT_CIDRS = ["172.16.0.0/12", "10.0.0.0/8", "192.168.0.0/16"]
BUILTIN_SET = set(DEFAULT_IPS + DEFAULT_CIDRS)


def validate_entry(raw: str) -> tuple[str, bool]:
    """
    Validate and normalize an IP address or CIDR network.
    Returns (canonical_str, was_normalized). Raises ValueError on invalid or unsafe input.
    """
    cleaned = raw.strip().strip('"').strip("'")
    if not cleaned:
        raise ValueError("Empty IP or CIDR.")

    if "/" in cleaned:
        net = ipaddress.ip_network(cleaned, strict=False)
        if net.prefixlen == 0:
            raise ValueError(
                f"Prefix '/0' ({cleaned}) is not allowed because it would whitelist the entire internet."
            )
        canonical = str(net)
        return canonical, (canonical != cleaned)

    ip = ipaddress.ip_address(cleaned)
    canonical = str(ip)
    return canonical, (canonical != cleaned)


def read_env_vars(env_path: Path) -> dict[str, str]:
    """Read KEY=VALUE pairs from .env without executing shell syntax."""
    if not env_path.exists():
        raise FileNotFoundError(
            f"{env_path} not found. Run 'make init' or 'make start' first."
        )
    env_vars: dict[str, str] = {}
    for line in env_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[7:].strip()
        if "=" not in stripped:
            continue
        key, val = stripped.split("=", 1)
        key = key.strip()
        val = val.strip()
        if (val.startswith('"') and val.endswith('"')) or (
            val.startswith("'") and val.endswith("'")
        ):
            val = val[1:-1]
        env_vars[key] = val
    return env_vars


def parse_whitelist_entries(raw_value: str) -> list[str]:
    """Parse comma-separated whitelist entries, deduplicating while preserving order."""
    entries: list[str] = []
    seen: set[str] = set()
    for part in (raw_value or "").split(","):
        cleaned = part.strip().strip('"').strip("'")
        if cleaned and cleaned not in seen:
            entries.append(cleaned)
            seen.add(cleaned)
    return entries


def write_whitelist_to_env(env_path: Path, entries: list[str]) -> None:
    """Update CROWDSEC_WHITELIST_IPS in .env in-place (preserving inode)."""
    if not env_path.exists():
        raise FileNotFoundError(
            f"{env_path} not found. Run 'make init' or 'make start' first."
        )
    new_val = ",".join(entries)
    with open(env_path, "r+", encoding="utf-8") as f:
        content = f.read()
        pat = re.compile(r"^CROWDSEC_WHITELIST_IPS=.*$", re.M)
        if pat.search(content):
            content = pat.sub(
                lambda _: f"CROWDSEC_WHITELIST_IPS={new_val}", content, count=1
            )
        else:
            if content and not content.endswith("\n"):
                content += "\n"
            content += f"CROWDSEC_WHITELIST_IPS={new_val}\n"
        f.seek(0)
        f.write(content)
        f.truncate()
    try:
        os.chmod(env_path, 0o600)
    except OSError:
        pass


def render_whitelist_yaml(entries: list[str]) -> str:
    """Render config/crowdsec/parsers/ip-whitelist.yaml matching 05-local-certs-and-network.sh."""
    ips = list(DEFAULT_IPS)
    cidrs = list(DEFAULT_CIDRS)
    for entry in entries:
        if "/" in entry:
            if entry not in cidrs:
                cidrs.append(entry)
        else:
            if entry not in ips:
                ips.append(entry)

    lines = [
        "# ============================================================================",
        "# CrowdSec IP Whitelist - Auto-generated",
        "# ============================================================================",
        "# This file includes internal network ranges and custom IPs from .env",
        "# ============================================================================",
        "",
        "name: custom/ip-whitelist",
        'description: "Internal network ranges and user-defined trusted IPs"',
        "whitelist:",
        '  reason: "Internal network or configured via CROWDSEC_WHITELIST_IPS"',
    ]
    if ips:
        lines.append("  ip:")
        for ip in ips:
            lines.append(f'    - "{ip}"')
    if cidrs:
        lines.append("  cidr:")
        for cidr in cidrs:
            lines.append(f'    - "{cidr}"')
    lines.append("")
    return "\n".join(lines)


def write_whitelist_yaml(yaml_path: Path, entries: list[str]) -> bool:
    """Atomically write ip-whitelist.yaml if changed. Returns True if updated."""
    new_content = render_whitelist_yaml(entries)
    if yaml_path.exists():
        try:
            if yaml_path.read_text(encoding="utf-8") == new_content:
                return False
        except OSError:
            pass

    yaml_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        dir=str(yaml_path.parent), prefix=".ip-whitelist.yaml.", text=True
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(new_content)
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, yaml_path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise
    return True


def _find_container(project: str, service: str) -> str:
    try:
        res = subprocess.run(
            [
                "docker",
                "ps",
                "-q",
                "--filter",
                f"label=com.docker.compose.project={project}",
                "--filter",
                f"label=com.docker.compose.service={service}",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode == 0:
            lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
            return lines[0] if lines else ""
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def apply_changes(
    base_dir: Path,
    entries: list[str],
    added_entries: list[str] | None = None,
    no_apply: bool = False,
) -> None:
    """Persist whitelist to .env and YAML, then sync Traefik and reload CrowdSec."""
    env_path = base_dir / ".env"
    yaml_path = base_dir / "config" / "crowdsec" / "parsers" / "ip-whitelist.yaml"

    env_vars = read_env_vars(env_path)
    write_whitelist_to_env(env_path, entries)

    crowdsec_enabled = env_vars.get("CROWDSEC_ENABLE", "true").strip().lower() != "false"
    if crowdsec_enabled:
        write_whitelist_yaml(yaml_path, entries)

    if no_apply:
        print("   ✅ Saved to .env and ip-whitelist.yaml (--no-apply).")
        return

    # 1. Regenerate Traefik dynamic config (Traefik watches and hot-reloads it)
    gen_script = base_dir / "scripts" / "generate-config.py"
    if gen_script.exists():
        sub_env = os.environ.copy()
        sub_env.update(env_vars)
        sub_env["CROWDSEC_WHITELIST_IPS"] = ",".join(entries)
        proc = subprocess.run(
            [sys.executable, str(gen_script)],
            cwd=str(base_dir),
            env=sub_env,
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0:
            print("   ✅ Traefik dynamic config updated (hot-reload).")
        else:
            err_msg = (proc.stderr or proc.stdout).strip()
            print(f"   ⚠️  Warning: Could not regenerate Traefik config: {err_msg}")

    if not crowdsec_enabled:
        print("   ℹ️  CROWDSEC_ENABLE=false — saved to .env only.")
        return

    # 2. Reload CrowdSec and clear active bans / Redis cache for newly added entries
    project = env_vars.get("PROJECT_NAME") or "stack"
    cs_id = _find_container(project, "crowdsec")
    if not cs_id:
        print("   ℹ️  CrowdSec is not running — changes saved for next 'make start'.")
        return

    reload_res = subprocess.run(
        ["docker", "exec", cs_id, "kill", "-HUP", "1"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if reload_res.returncode == 0:
        print("   ✅ CrowdSec reloaded (SIGHUP) — whitelist active.")
    else:
        print(
            "   ⚠️  Could not SIGHUP CrowdSec; run 'make restart crowdsec' if needed."
        )

    if added_entries:
        redis_id = _find_container(project, "redis")
        redis_pw = env_vars.get("REDIS_PASSWORD", "")
        for entry in added_entries:
            flag = "--range" if "/" in entry else "--ip"
            subprocess.run(
                ["docker", "exec", cs_id, "cscli", "decisions", "delete", flag, entry],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if redis_id and "/" not in entry:
                cmd = ["docker", "exec"]
                if redis_pw:
                    cmd += ["-e", f"REDISCLI_AUTH={redis_pw}"]
                cmd += [
                    redis_id,
                    "valkey-cli",
                    "--no-auth-warning",
                    "-n",
                    "0",
                    "DEL",
                    entry,
                    f"{entry}_captcha",
                ]
                subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        print("   🧹 Cleared any active CrowdSec/Redis bans for newly whitelisted IP(s).")


def print_whitelist(entries: list[str]) -> None:
    """Display built-in internal ranges and custom whitelist entries."""
    print("")
    print("CrowdSec Whitelist")
    print("──────────────────")
    print(f"Built-in (always trusted): {', '.join(DEFAULT_IPS + DEFAULT_CIDRS)}")
    print("")
    if entries:
        print(f"Custom entries ({len(entries)}):")
        for idx, entry in enumerate(entries, 1):
            print(f"  [{idx}] {entry}")
    else:
        print("Custom entries: (none)")
    print("")


def _matches_for_removal(candidate: str, existing: str) -> bool:
    if candidate == existing:
        return True
    try:
        c_norm, _ = validate_entry(candidate)
        if c_norm == existing:
            return True
        if "/" not in c_norm and existing in (f"{c_norm}/32", f"{c_norm}/128"):
            return True
        if "/" in c_norm and (
            c_norm == f"{existing}/32" or c_norm == f"{existing}/128"
        ):
            return True
    except ValueError:
        pass
    return False


def cmd_add(base_dir: Path, raw_args: list[str], no_apply: bool = False) -> int:
    if not raw_args:
        print("❌ Specify at least one IP or CIDR to add.", file=sys.stderr)
        return 1

    env_vars = read_env_vars(base_dir / ".env")
    entries = parse_whitelist_entries(env_vars.get("CROWDSEC_WHITELIST_IPS", ""))

    validated: list[str] = []
    for raw in raw_args:
        try:
            canonical, normalized = validate_entry(raw)
        except ValueError as exc:
            print(f"❌ Invalid IP/CIDR '{raw}': {exc}", file=sys.stderr)
            return 1
        if normalized:
            print(f"   ℹ️  Normalized '{raw}' -> '{canonical}'.")
        validated.append(canonical)

    added: list[str] = []
    for item in validated:
        if item in BUILTIN_SET:
            print(f"   ℹ️  '{item}' is already covered by built-in ranges.")
            continue
        if item in entries:
            print(f"   ℹ️  '{item}' is already in CROWDSEC_WHITELIST_IPS.")
            continue
        entries.append(item)
        added.append(item)

    if not added:
        print("No changes made.")
        return 0

    apply_changes(base_dir, entries, added_entries=added, no_apply=no_apply)
    print(f"✅ Added to whitelist: {', '.join(added)}")
    return 0


def cmd_remove(base_dir: Path, raw_args: list[str], no_apply: bool = False) -> int:
    if not raw_args:
        print("❌ Specify at least one IP, CIDR, or # to remove.", file=sys.stderr)
        return 1

    env_vars = read_env_vars(base_dir / ".env")
    entries = parse_whitelist_entries(env_vars.get("CROWDSEC_WHITELIST_IPS", ""))

    removed: list[str] = []
    for raw in raw_args:
        token = raw.strip()
        if token.isdigit():
            idx = int(token)
            if 1 <= idx <= len(entries):
                target = entries[idx - 1]
                entries.pop(idx - 1)
                removed.append(target)
            else:
                print(f"   ⚠️  Index #{idx} out of range (1..{len(entries)}).")
            continue

        if token in BUILTIN_SET:
            print(f"   ⚠️  '{token}' is a built-in internal range and cannot be removed.")
            continue

        matched = [e for e in entries if _matches_for_removal(token, e)]
        if not matched:
            print(f"   ⚠️  '{token}' not found in custom whitelist.")
            continue
        for m in matched:
            entries.remove(m)
            removed.append(m)

    if not removed:
        print("No entries removed.")
        return 1

    apply_changes(base_dir, entries, added_entries=None, no_apply=no_apply)
    print(f"✅ Removed from whitelist: {', '.join(removed)}")
    return 0


def cmd_interactive(base_dir: Path, no_apply: bool = False) -> int:
    while True:
        env_vars = read_env_vars(base_dir / ".env")
        entries = parse_whitelist_entries(env_vars.get("CROWDSEC_WHITELIST_IPS", ""))
        print_whitelist(entries)
        print("Actions: [a] Add IP/CIDR   [r] Remove (# or IP/CIDR)   [q] Quit")
        try:
            choice = input("> ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print("")
            return 0

        if choice in ("q", "quit", "exit", ""):
            return 0
        if choice in ("a", "add"):
            try:
                raw_input_val = input("IP(s) or CIDR(s) to add (space or comma separated): ").strip()
            except (EOFError, KeyboardInterrupt):
                print("")
                return 0
            tokens = [t for t in raw_input_val.replace(",", " ").split() if t]
            if tokens:
                cmd_add(base_dir, tokens, no_apply=no_apply)
        elif choice in ("r", "rm", "remove", "del", "delete"):
            if not entries:
                print("   ℹ️  Custom whitelist is already empty.")
                continue
            try:
                raw_input_val = input("Entry # or IP/CIDR to remove (space or comma separated): ").strip()
            except (EOFError, KeyboardInterrupt):
                print("")
                return 0
            tokens = [t for t in raw_input_val.replace(",", " ").split() if t]
            if tokens:
                cmd_remove(base_dir, tokens, no_apply=no_apply)
        else:
            print("   ⚠️  Unknown option. Use a, r, or q.")


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    no_apply = False
    filtered_args: list[str] = []
    for arg in args:
        if arg == "--no-apply":
            no_apply = True
        else:
            filtered_args.append(arg)

    base_dir = Path.cwd()
    try:
        if not filtered_args:
            if sys.stdin.isatty():
                return cmd_interactive(base_dir, no_apply=no_apply)
            env_vars = read_env_vars(base_dir / ".env")
            entries = parse_whitelist_entries(env_vars.get("CROWDSEC_WHITELIST_IPS", ""))
            print_whitelist(entries)
            print("Tip: make crowdsec-whitelist add <ip|cidr> | remove <ip|cidr> | list")
            return 0

        subcmd = filtered_args[0].lower()
        rest = filtered_args[1:]

        if subcmd in ("list", "ls", "show"):
            env_vars = read_env_vars(base_dir / ".env")
            entries = parse_whitelist_entries(env_vars.get("CROWDSEC_WHITELIST_IPS", ""))
            print_whitelist(entries)
            print("Usage: make crowdsec-whitelist [list | add <ip|cidr>... | remove <ip|cidr|#>]")
            return 0
        if subcmd == "add":
            return cmd_add(base_dir, rest, no_apply=no_apply)
        if subcmd in ("remove", "rm", "del", "delete"):
            return cmd_remove(base_dir, rest, no_apply=no_apply)
        if subcmd in ("-h", "--help", "help"):
            print("Usage: make crowdsec-whitelist [list | add <ip|cidr>... | remove <ip|cidr|#>]")
            return 0

        print(
            f"❌ Unknown subcommand '{subcmd}'. Use: list, add <ip|cidr>, remove <ip|cidr|#>",
            file=sys.stderr,
        )
        return 1
    except FileNotFoundError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
