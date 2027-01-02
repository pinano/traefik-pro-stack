#!/usr/bin/env python3
"""
Unified manager for CrowdSec IP/CIDR whitelist.
Uses config/crowdsec/whitelist.csv as the single writable source of truth,
merges read-only CROWDSEC_WHITELIST_IPS from .env and built-in internal ranges,
renders config/crowdsec/s02-enrich/ip-whitelist.yaml, regenerates Traefik dynamic
config, reloads CrowdSec (SIGHUP), and clears active CrowdSec/Redis bans for
newly whitelisted entries.
"""

from __future__ import annotations

import csv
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
BUILTIN_NETWORKS = [ipaddress.ip_network(x, strict=False) for x in DEFAULT_IPS + DEFAULT_CIDRS]
WHITELIST_CSV_REL = Path("config/crowdsec/whitelist.csv")


def is_covered_by_builtin(canonical_ip: str) -> bool:
    """Return True if an IP or CIDR is identical to or strictly inside a built-in internal range."""
    try:
        net = ipaddress.ip_network(canonical_ip, strict=False)
    except ValueError:
        return False
    return any(net.version == b.version and net.subnet_of(b) for b in BUILTIN_NETWORKS)
MIN_IPV4_PREFIX = 16
MIN_IPV6_PREFIX = 48
MAX_COMMENT_LEN = 120


def validate_entry(raw: str, enforce_min_prefix: bool = False) -> tuple[str, bool]:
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
        if enforce_min_prefix:
            if net.version == 4 and net.prefixlen < MIN_IPV4_PREFIX:
                raise ValueError(
                    f"IPv4 CIDR prefix must be /{MIN_IPV4_PREFIX} or narrower (got /{net.prefixlen})."
                )
            if net.version == 6 and net.prefixlen < MIN_IPV6_PREFIX:
                raise ValueError(
                    f"IPv6 CIDR prefix must be /{MIN_IPV6_PREFIX} or narrower (got /{net.prefixlen})."
                )
        canonical = str(net)
        return canonical, (canonical != cleaned)

    ip = ipaddress.ip_address(cleaned)
    canonical = str(ip)
    return canonical, (canonical != cleaned)


def sanitize_comment(text: str) -> str:
    """Collapse control/whitespace characters and bound comment length."""
    cleaned = re.sub(r"[\r\n\t]+", " ", text or "")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > MAX_COMMENT_LEN:
        cleaned = cleaned[:MAX_COMMENT_LEN].rstrip()
    return cleaned


def _match_host_ownership(path: Path, base_dir: Path | None) -> None:
    """When running as root inside a container, match ownership to config/traefik."""
    if base_dir is None:
        return
    try:
        if os.geteuid() != 0:
            return
        ref_dir = base_dir / "config" / "traefik"
        if not ref_dir.exists():
            return
        st = ref_dir.stat()
        os.chown(path, st.st_uid, st.st_gid)
    except OSError:
        pass


def read_env_vars(env_path: Path, allow_missing: bool = False) -> dict[str, str]:
    """Read KEY=VALUE pairs from .env without executing shell syntax."""
    if not env_path.exists():
        if allow_missing:
            return {}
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


def get_env_entries(env_vars: dict[str, str]) -> list[str]:
    """Extract and normalize CROWDSEC_WHITELIST_IPS entries from .env."""
    raw = env_vars.get("CROWDSEC_WHITELIST_IPS", "")
    entries: list[str] = []
    seen: set[str] = set()
    for item in parse_whitelist_entries(raw):
        try:
            canonical, _ = validate_entry(item)
        except ValueError as exc:
            # Never pass raw entries through: an invalid value would end up
            # unvalidated in the generated YAML, and "0.0.0.0/0" would
            # whitelist the entire internet. Skip and warn instead.
            print(f"WARNING: ignoring invalid CROWDSEC_WHITELIST_IPS entry {item!r}: {exc}", file=sys.stderr)
            continue
        if canonical not in seen:
            entries.append(canonical)
            seen.add(canonical)
    return entries


def read_whitelist_csv(csv_path: Path) -> list[dict]:
    """
    Read config/crowdsec/whitelist.csv into a list of dicts:
    [{"ip": canonical, "comment": str, "enabled": bool}, ...].
    """
    if not csv_path.exists() or csv_path.is_dir():
        return []

    rows: list[dict] = []
    with open(csv_path, mode="r", encoding="utf-8") as f:
        reader = csv.reader(f)
        for row in reader:
            if not row:
                continue
            first = row[0].strip()
            if not first:
                continue
            comment = sanitize_comment(row[1]) if len(row) > 1 else ""
            enabled = True
            candidate = first

            if first.startswith("#"):
                clean = first.lstrip("#").strip()
                if not clean or "ip_or_cidr" in clean.lower():
                    continue
                try:
                    canonical, _ = validate_entry(clean)
                except ValueError:
                    continue
                enabled = False
                candidate = canonical
            else:
                try:
                    canonical, _ = validate_entry(first)
                except ValueError as exc:
                    print(
                        f"   ⚠️  Ignoring invalid whitelist CSV entry '{first}': {exc}",
                        file=sys.stderr,
                    )
                    continue
                candidate = canonical

            rows.append({"ip": candidate, "comment": comment, "enabled": enabled})
    return rows


def write_whitelist_csv(
    csv_path: Path, rows: list[dict], base_dir: Path | None = None
) -> None:
    """Atomically write whitelist.csv with 0644 permissions and host ownership."""
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    header = "# ip_or_cidr, comment"
    fd, tmp_path = tempfile.mkstemp(
        dir=str(csv_path.parent), prefix=".whitelist.csv.", text=True
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(header + "\n\n")
            writer = csv.writer(f)
            for row in rows:
                canonical, _ = validate_entry(row["ip"])
                ip_val = canonical if row.get("enabled", True) else f"# {canonical}"
                writer.writerow([ip_val, sanitize_comment(row.get("comment", ""))])
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, 0o644)
        _match_host_ownership(Path(tmp_path), base_dir)
        os.replace(tmp_path, csv_path)
        _match_host_ownership(csv_path, base_dir)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise


def get_effective_entries(csv_rows: list[dict], env_entries: list[str]) -> list[str]:
    """Merge enabled CSV rows with read-only .env entries, preserving order."""
    entries: list[str] = []
    seen: set[str] = set()
    for row in csv_rows:
        if not row.get("enabled", True):
            continue
        ip = row["ip"]
        if ip not in seen:
            entries.append(ip)
            seen.add(ip)
    for ip in env_entries:
        if ip not in seen:
            entries.append(ip)
            seen.add(ip)
    return entries


def render_whitelist_yaml(entries: list[str]) -> str:
    """Render config/crowdsec/s02-enrich/ip-whitelist.yaml."""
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
        "# Internal network ranges, config/crowdsec/whitelist.csv, and CROWDSEC_WHITELIST_IPS",
        "# ============================================================================",
        "",
        "name: custom/ip-whitelist",
        'description: "Internal network ranges and user-defined trusted IPs"',
        "whitelist:",
        '  reason: "Internal network, whitelist.csv, or CROWDSEC_WHITELIST_IPS"',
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


def write_whitelist_yaml(
    yaml_path: Path, entries: list[str], base_dir: Path | None = None
) -> bool:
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
        _match_host_ownership(Path(tmp_path), base_dir)
        os.replace(tmp_path, yaml_path)
        _match_host_ownership(yaml_path, base_dir)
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


def _reload_crowdsec(cs_id: str) -> bool:
    try:
        reload_res = subprocess.run(
            ["docker", "exec", cs_id, "kill", "-HUP", "1"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return reload_res.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _heal_appsec_after_hup(base_dir: Path, cs_id: str) -> None:
    """SIGHUP can kill the AppSec listener permanently (upstream #4545) while
    the LAPI healthcheck stays green — probe and self-heal after EVERY HUP,
    exactly like restart-internal.sh does on its own reload paths."""
    heal_script = base_dir / "scripts" / "appsec-self-heal.sh"
    try:
        subprocess.run(
            ["bash", str(heal_script), cs_id],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def sync_and_apply(
    base_dir: Path,
    apply_live: bool = True,
    added_entries: list[str] | None = None,
    reload_only_if_changed: bool = False,
) -> int:
    """
    Sync config/crowdsec/s02-enrich/ip-whitelist.yaml from whitelist.csv + .env,
    and optionally regenerate Traefik config, reload CrowdSec, and clear bans.
    """
    env_path = base_dir / ".env"
    csv_path = base_dir / WHITELIST_CSV_REL
    yaml_path = base_dir / "config" / "crowdsec" / "s02-enrich" / "ip-whitelist.yaml"

    env_vars = dict(os.environ)
    env_vars.update(read_env_vars(env_path, allow_missing=True))

    csv_rows = read_whitelist_csv(csv_path)
    env_entries = get_env_entries(env_vars)
    effective = get_effective_entries(csv_rows, env_entries)

    crowdsec_enabled = (
        env_vars.get("CROWDSEC_ENABLED", "true").strip().strip('"').strip("'").lower()
        != "false"
    )
    yaml_changed = False
    if crowdsec_enabled:
        yaml_changed = write_whitelist_yaml(yaml_path, effective, base_dir=base_dir)
        total_entries = len(DEFAULT_IPS) + len(DEFAULT_CIDRS) + len(effective)
        if effective:
            print(
                f"   ✅ CrowdSec whitelist: {total_entries} entries ({len(effective)} custom)."
            )
        else:
            print(f"   ✅ CrowdSec whitelist: {total_entries} entries.")
    else:
        print("   ℹ️ CrowdSec is disabled, skipping whitelist generation.")
        if yaml_path.exists():
            try:
                yaml_path.unlink()
                print("   🗑️ Removed old whitelist file.")
            except OSError:
                pass
        if not apply_live:
            return 0

    project = (
        env_vars.get("PROJECT_NAME", "stack").strip().strip('"').strip("'") or "stack"
    )

    if not apply_live:
        if reload_only_if_changed and yaml_changed and crowdsec_enabled:
            cs_id = _find_container(project, "crowdsec")
            if cs_id:
                if _reload_crowdsec(cs_id):
                    print("   ✔ CrowdSec reloaded (SIGHUP) to apply updated whitelist.")
                    _heal_appsec_after_hup(base_dir, cs_id)
                else:
                    print(
                        "   ⚠️  Could not send SIGHUP to CrowdSec. Run 'make restart crowdsec' if needed."
                    )
        return 0

    # 1. Regenerate Traefik dynamic config (Traefik watches and hot-reloads it)
    gen_script = base_dir / "scripts" / "generate-config.py"
    if gen_script.exists():
        try:
            proc = subprocess.run(
                [sys.executable, str(gen_script)],
                cwd=str(base_dir),
                env=env_vars,
                capture_output=True,
                text=True,
                timeout=180,
            )
        except subprocess.TimeoutExpired:
            print(
                "   ⚠️  generate-config.py timed out after 180s — Traefik config NOT regenerated.",
                file=sys.stderr,
            )
            return 1
        routers_out = (
            base_dir / "config" / "traefik" / "dynamic-config" / "routers-generated.yaml"
        )
        if routers_out.exists():
            try:
                os.chmod(routers_out, 0o644)
            except OSError:
                pass
            _match_host_ownership(routers_out, base_dir)
        if proc.returncode == 0:
            print("   ✅ Traefik dynamic config updated (hot-reload).")
        else:
            err_msg = (proc.stderr or proc.stdout).strip()
            print(f"❌ Could not regenerate Traefik config: {err_msg}", file=sys.stderr)
            return proc.returncode or 1

    if not crowdsec_enabled:
        print("   ℹ️  CROWDSEC_ENABLED=false — Traefik updated; CrowdSec skipped.")
        return 0

    # 2. Reload CrowdSec and clear active bans / Redis cache for newly added entries
    cs_id = _find_container(project, "crowdsec")
    if not cs_id:
        print("   ℹ️  CrowdSec is not running — changes saved for next 'make start'.")
        return 0

    if _reload_crowdsec(cs_id):
        print("   ✅ CrowdSec reloaded (SIGHUP) — whitelist active.")
        _heal_appsec_after_hup(base_dir, cs_id)
    else:
        print(
            "   ⚠️  Could not SIGHUP CrowdSec; run 'make restart crowdsec' if needed."
        )

    if added_entries:
        redis_id = _find_container(project, "redis")
        redis_pw = env_vars.get("REDIS_PASSWORD", "")
        valkey_keys: list[str] = []
        had_unban_failure = False

        for entry in added_entries:
            flag = "--range" if "/" in entry else "--ip"
            try:
                res = subprocess.run(
                    ["docker", "exec", cs_id, "cscli", "decisions", "delete", flag, entry],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                if res.returncode != 0:
                    had_unban_failure = True
                    err_detail = (res.stderr or res.stdout).strip()
                    print(
                        f"   ⚠️  Warning: Could not clear CrowdSec decisions for '{entry}': {err_detail or f'exit {res.returncode}'}"
                    )
            except (OSError, subprocess.SubprocessError) as exc:
                had_unban_failure = True
                print(
                    f"   ⚠️  Warning: Timed out or failed clearing CrowdSec decisions for '{entry}': {exc}"
                )

            if "/" not in entry:
                valkey_keys.extend([entry, f"{entry}_captcha"])

        if redis_id and valkey_keys:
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
                *valkey_keys,
            ]
            try:
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
                if res.returncode != 0:
                    had_unban_failure = True
                    err_detail = (res.stderr or res.stdout).strip()
                    print(
                        f"   ⚠️  Warning: Could not clear Valkey ban cache: {err_detail or f'exit {res.returncode}'}"
                    )
            except (OSError, subprocess.SubprocessError) as exc:
                had_unban_failure = True
                print(f"   ⚠️  Warning: Timed out or failed clearing Valkey ban cache: {exc}")

        if not had_unban_failure:
            print("   🧹 Cleared any active CrowdSec/Redis bans for newly whitelisted IP(s).")

    return 0


def print_whitelist(csv_rows: list[dict], env_entries: list[str]) -> None:
    """Display built-in internal ranges, .env entries (read-only), and CSV entries."""
    print("")
    print("CrowdSec Whitelist")
    print("──────────────────")
    print(f"Built-in (always trusted): {', '.join(DEFAULT_IPS + DEFAULT_CIDRS)}")
    if env_entries:
        print(f"From .env CROWDSEC_WHITELIST_IPS (read-only): {', '.join(env_entries)}")
    print("")
    if csv_rows:
        print(f"Managed entries in {WHITELIST_CSV_REL} ({len(csv_rows)}):")
        for idx, row in enumerate(csv_rows, 1):
            comment_str = f"  # {row['comment']}" if row.get("comment") else ""
            disabled_str = " (disabled)" if not row.get("enabled", True) else ""
            print(f"  [{idx}] {row['ip']}{disabled_str}{comment_str}")
    else:
        print(f"Managed entries in {WHITELIST_CSV_REL}: (none)")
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


def cmd_add(
    base_dir: Path,
    raw_args: list[str],
    comment: str = "",
    no_apply: bool = False,
) -> int:
    if not raw_args:
        print("❌ Specify at least one IP or CIDR to add.", file=sys.stderr)
        return 1

    env_vars = read_env_vars(base_dir / ".env", allow_missing=True)
    env_entries = get_env_entries(env_vars)
    csv_path = base_dir / WHITELIST_CSV_REL
    csv_rows = read_whitelist_csv(csv_path)

    validated: list[str] = []
    for raw in raw_args:
        try:
            # CLI path enforces the same guardrails as the dashboard UI:
            # no /0 and no overly broad prefixes via `make crowdsec-whitelist`.
            canonical, normalized = validate_entry(raw, enforce_min_prefix=True)
        except ValueError as exc:
            print(f"❌ Invalid IP/CIDR '{raw}': {exc}", file=sys.stderr)
            return 1
        if normalized:
            print(f"   ℹ️  Normalized '{raw}' -> '{canonical}'.")
        validated.append(canonical)

    clean_comment = sanitize_comment(comment)
    added: list[str] = []
    changed = False

    for item in validated:
        if item in BUILTIN_SET or is_covered_by_builtin(item):
            print(f"   ℹ️  '{item}' is already covered by built-in ranges.")
            continue
        if item in env_entries:
            print(f"   ℹ️  '{item}' is already configured in .env (CROWDSEC_WHITELIST_IPS).")
            continue

        existing_row = next((r for r in csv_rows if r["ip"] == item), None)
        if existing_row is not None:
            if existing_row.get("enabled", True):
                if clean_comment and existing_row.get("comment") != clean_comment:
                    existing_row["comment"] = clean_comment
                    changed = True
                print(f"   ℹ️  '{item}' is already in {WHITELIST_CSV_REL}.")
                continue
            existing_row["enabled"] = True
            if clean_comment:
                existing_row["comment"] = clean_comment
            added.append(item)
            changed = True
        else:
            csv_rows.append({"ip": item, "comment": clean_comment, "enabled": True})
            added.append(item)
            changed = True

    if not changed:
        print("No changes made.")
        return 0

    write_whitelist_csv(csv_path, csv_rows, base_dir=base_dir)
    rc = sync_and_apply(
        base_dir,
        apply_live=not no_apply,
        added_entries=added,
    )
    if no_apply:
        print(f"   ✅ Saved to {WHITELIST_CSV_REL} and ip-whitelist.yaml (--no-apply).")
    if added:
        print(f"✅ Added to whitelist: {', '.join(added)}")
    else:
        print(f"✅ Updated comment in {WHITELIST_CSV_REL}.")
    return rc


def cmd_remove(base_dir: Path, raw_args: list[str], no_apply: bool = False) -> int:
    if not raw_args:
        print("❌ Specify at least one IP, CIDR, or # to remove.", file=sys.stderr)
        return 1

    env_vars = read_env_vars(base_dir / ".env", allow_missing=True)
    env_entries = get_env_entries(env_vars)
    csv_path = base_dir / WHITELIST_CSV_REL
    csv_rows = read_whitelist_csv(csv_path)

    removed: list[str] = []
    for raw in raw_args:
        token = raw.strip()
        if token.isdigit():
            idx = int(token)
            if 1 <= idx <= len(csv_rows):
                target = csv_rows.pop(idx - 1)
                removed.append(target["ip"])
            else:
                print(f"   ⚠️  Index #{idx} out of range (1..{len(csv_rows)}).")
            continue

        matched = [r for r in csv_rows if _matches_for_removal(token, r["ip"])]
        if not matched:
            if token in BUILTIN_SET or is_covered_by_builtin(token):
                print(f"   ⚠️  '{token}' is covered by a built-in internal range and cannot be removed.")
            elif any(_matches_for_removal(token, e) for e in env_entries):
                print(
                    f"   ⚠️  '{token}' is defined in .env (CROWDSEC_WHITELIST_IPS); edit .env directly to remove it."
                )
            else:
                print(f"   ⚠️  '{token}' not found in {WHITELIST_CSV_REL}.")
            continue
        for m in matched:
            csv_rows.remove(m)
            removed.append(m["ip"])

    if not removed:
        print("No entries removed.")
        return 1

    write_whitelist_csv(csv_path, csv_rows, base_dir=base_dir)
    rc = sync_and_apply(base_dir, apply_live=not no_apply, added_entries=None)
    if no_apply:
        print(f"   ✅ Saved to {WHITELIST_CSV_REL} and ip-whitelist.yaml (--no-apply).")
    print(f"✅ Removed from whitelist: {', '.join(removed)}")
    return rc


def cmd_interactive(base_dir: Path, no_apply: bool = False) -> int:
    csv_path = base_dir / WHITELIST_CSV_REL
    while True:
        env_vars = read_env_vars(base_dir / ".env", allow_missing=True)
        env_entries = get_env_entries(env_vars)
        csv_rows = read_whitelist_csv(csv_path)
        print_whitelist(csv_rows, env_entries)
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
                raw_input_val = input(
                    "IP(s) or CIDR(s) to add (space or comma separated): "
                ).strip()
            except (EOFError, KeyboardInterrupt):
                print("")
                return 0
            tokens = [t for t in raw_input_val.replace(",", " ").split() if t]
            if tokens:
                cmd_add(base_dir, tokens, no_apply=no_apply)
        elif choice in ("r", "rm", "remove", "del", "delete"):
            if not csv_rows:
                print(f"   ℹ️  {WHITELIST_CSV_REL} is already empty.")
                continue
            try:
                raw_input_val = input(
                    "Entry # or IP/CIDR to remove (space or comma separated): "
                ).strip()
            except (EOFError, KeyboardInterrupt):
                print("")
                return 0
            tokens = [t for t in raw_input_val.replace(",", " ").split() if t]
            if tokens:
                cmd_remove(base_dir, tokens, no_apply=no_apply)
        else:
            print("   ⚠️  Unknown option. Use a, r, or q.")


def _parse_add_args(rest: list[str]) -> tuple[list[str], str]:
    items: list[str] = []
    comment = ""
    i = 0
    while i < len(rest):
        arg = rest[i]
        if arg == "--comment":
            if i + 1 >= len(rest):
                raise ValueError("--comment requires a value.")
            comment = rest[i + 1]
            i += 2
        elif arg.startswith("--comment="):
            comment = arg.split("=", 1)[1]
            i += 1
        else:
            items.append(arg)
            i += 1
    return items, comment


def _parse_sync_args(rest: list[str]) -> tuple[bool, bool, list[str]]:
    apply_live = False
    reload_only_if_changed = False
    added: list[str] = []
    i = 0
    while i < len(rest):
        arg = rest[i]
        if arg == "--apply":
            apply_live = True
            i += 1
        elif arg == "--reload-if-changed":
            reload_only_if_changed = True
            i += 1
        elif arg == "--added":
            if i + 1 < len(rest):
                added.extend(parse_whitelist_entries(rest[i + 1]))
                i += 2
            else:
                i += 1
        elif arg.startswith("--added="):
            added.extend(parse_whitelist_entries(arg.split("=", 1)[1]))
            i += 1
        else:
            i += 1
    return apply_live, reload_only_if_changed, added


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
            env_vars = read_env_vars(base_dir / ".env", allow_missing=True)
            print_whitelist(
                read_whitelist_csv(base_dir / WHITELIST_CSV_REL),
                get_env_entries(env_vars),
            )
            print(
                'Tip: make crowdsec-whitelist add <ip|cidr> [COMMENT="label"] | remove <ip|cidr|#> | list'
            )
            return 0

        subcmd = filtered_args[0].lower()
        rest = filtered_args[1:]

        if subcmd in ("list", "ls", "show"):
            env_vars = read_env_vars(base_dir / ".env", allow_missing=True)
            print_whitelist(
                read_whitelist_csv(base_dir / WHITELIST_CSV_REL),
                get_env_entries(env_vars),
            )
            print(
                'Usage: make crowdsec-whitelist [list | add <ip|cidr>... [COMMENT="label"] | remove <ip|cidr|#>]'
            )
            return 0
        if subcmd == "sync":
            apply_live, reload_if_changed, added = _parse_sync_args(rest)
            return sync_and_apply(
                base_dir,
                apply_live=(apply_live and not no_apply),
                added_entries=added or None,
                reload_only_if_changed=reload_if_changed,
            )
        if subcmd == "add":
            try:
                items, comment = _parse_add_args(rest)
            except ValueError as exc:
                print(f"❌ {exc}", file=sys.stderr)
                return 1
            return cmd_add(base_dir, items, comment=comment, no_apply=no_apply)
        if subcmd in ("remove", "rm", "del", "delete"):
            return cmd_remove(base_dir, rest, no_apply=no_apply)
        if subcmd in ("-h", "--help", "help"):
            print(
                'Usage: make crowdsec-whitelist [list | add <ip|cidr>... [COMMENT="label"] | remove <ip|cidr|#> | sync [--apply]]'
            )
            return 0

        print(
            f"❌ Unknown subcommand '{subcmd}'. Use: list, add <ip|cidr>, remove <ip|cidr|#>, sync",
            file=sys.stderr,
        )
        return 1
    except FileNotFoundError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
