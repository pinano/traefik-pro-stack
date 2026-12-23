# Ansible — Multi-Host Deployment

Deploy and update the traefik-pro-stack across hosts (bespin, oracle,
alderaan) with Ansible. The playbooks follow the house deployment rules:

- **Thin orchestration** — Ansible prepares the host and the managed config
  files; every boot goes through the stack's own battle-tested make targets
  (`init-auto`, `validate`, `start`). The stack stays the source of truth
  for its own lifecycle.
- **Idempotent** — re-running any playbook on an up-to-date host makes no
  changes. Safe to re-run after a failure.
- **Serial, fail-fast** — `serial: 1` + `any_errors_fatal: true`. Hosts are
  updated one at a time, in inventory order (least critical first:
  bespin → oracle → alderaan), and one failed host halts the rollout.
- **Secrets split** — secrets live in Ansible Vault; stack-generated
  secrets (REDIS_PASSWORD, CROWDSEC_LAPI_KEY, …) are never managed here:
  the stack generates and rotates them itself.

## Layout

```
ansible/
├── ansible.cfg              # local config (inventory, roles path)
├── requirements.yaml        # collection dependencies
├── site.yml                 # full lifecycle: host-prep + deploy + verify
├── update.yml               # release rollout: deploy + verify
├── inventory.example.yaml   # copy to inventory.yaml (gitignored)
├── group_vars/
│   ├── all.yml              # shared variables
│   └── all/vault.yml.example# → vault.yml (gitignored, encrypted)
├── host_vars/
│   ├── bespin.example.yaml  # per-host overrides (domains, image)
│   └── oracle.example.yaml
├── roles/
│   ├── host-prep/           # sysctls, Docker daemon.json, CrowdSec repo
│   ├── stack-deploy/        # checkout, init, domains.csv, start, bouncer
│   └── verify/              # containers, bouncers, AppSec, dashboard
└── files/
    └── captcha_keys.csv     # per-host provisioning (gitignored)
```

## Control-node setup

```bash
python3 -m venv .venv-ansible && source .venv-ansible/bin/activate
pip install ansible-core
ansible-galaxy collection install -r ansible/requirements.yaml
```

## Per-host setup (one time)

```bash
cd ansible

# 1. Inventory: hostnames, IPs, ansible_user
cp inventory.example.yaml inventory.yaml && $EDITOR inventory.yaml

# 2. Secrets (encrypts with a vault password you must keep safe)
cp group_vars/all/vault.yml.example group_vars/all/vault.yml
ansible-vault encrypt group_vars/all/vault.yml

# 3. Per-host domains and options
cp host_vars/bespin.example.yaml host_vars/bespin.yaml   # repeat per host
```

Keys expected in the vault:

| Key | Used for |
|---|---|
| `vault_ghcr_token` | Pulling compiled edge images from GHCR (read-only) |
| `vault_watchdog_telegram_bot_token` | Watchdog Telegram alerts |
| `vault_watchdog_telegram_chat_id` | Watchdog Telegram alerts |
| `vault_dashboard_admin_password` | Dashboard admin login |

## First deployment

```bash
cd ansible
ansible-playbook -D site.yml --ask-vault-pass
```

What happens on each host, in order:

1. **host-prep** — anti-DDoS sysctls (`/etc/sysctl.d/99-traefik-anti-ddos.conf`),
   Docker `daemon.json` (live-restore + log rotation), `LimitNOFILE=65536`
   drop-in, CrowdSec APT repository and the `crowdsec-firewall-bouncer-nftables`
   package. In unprivileged LXC the `vm.*` sysctl is skipped (not namespaced;
   set it on the Proxmox host) and sysctl failures are tolerated there.
2. **stack-deploy** — clone/checkout the pinned tag (`stack_release_tag`),
   GHCR login when using the compiled edge, `make init-auto DEFAULTS=…`
   when `.env` is missing, managed `config/domains.csv` from the host's
   `stack_domains` list, `make validate`, and `make start` with retries
   over the restart mutex (exit 75 → retry). Then the host firewall
   bouncer is enrolled in the LAPI (idempotent, see below) and
   `CROWDSEC_BOUNCER_ENABLE=true` is ensured in `.env` (restarting the
   stack only when it changed).
3. **verify** — all stack containers running and healthy, both bouncers
   (`traefik-bouncer`, `firewall-bouncer`) registered in the LAPI, AppSec
   answering 401 without a key on `localhost:7422`, dashboard running.

## Release rollout

```bash
# Pin the release everywhere (edit group_vars/all.yml or pass -e):
ansible-playbook update.yml -e stack_release_tag=v2026.12.22.1 --ask-vault-pass

# Single host:
ansible-playbook update.yml -l bespin --ask-vault-pass
```

`update.yml` skips host preparation. It refuses to run when the target
release bumps the PostgreSQL major version — apply such releases manually
with `make update`, which exports and migrates the CrowdSec database.

Canary (`make canary && make canary-test && make canary-down`) remains
mandatory for edge-binary changes (Traefik image, compiled image, plugin
version) — run it on one host before rolling the release everywhere.

## Firewall-bouncer enrollment

`stack-deploy` keeps the host-level bouncer working across three states:

| Host state | LAPI state | Action |
|---|---|---|
| No config file | — | New registration (`cscli bouncers add`), write config, enable service |
| Config file present | Not registered | Re-register with the existing key (same reconciliation the stack performs at boot, `06-boot.sh`) |
| Config file present | Registered | Nothing — just ensure the service is enabled and started |

## Rollback

Rollbacks are manual by design: on the affected host run
`make rollback` (interactive tag picker) or `git checkout <tag> && make start`.
Rollback tags are per-host decisions — never broadcast through Ansible.

## Troubleshooting

- **`make start` exits 75** — another start/restart holds the restart
  mutex (`/run/lock/stack-restart.lock`). The role retries automatically
  (`stack_start_retries` × `stack_start_delay` seconds).
- **CrowdSec repo 404 on Debian trixie** — the repo does not publish every
  suite; the role pins `bookworm` by default (`stack_crowdsec_apt_suite`).
- **AppSec probe "failed"** — the verification expects `wget` to receive
  401 on `localhost:7422` without an API key. Anything else means the
  AppSec component is down.
- **Docker restart needed after daemon.json changes** — opt in per run:
  `-e stack_allow_docker_restart=true` (restarts every container on that
  host — maintenance window only).
