# Terraform Infrastructure Gaps

Gaps identified in `terraform/environments/live/` before production deployment.
Work top-to-bottom — P0 items are data-loss or trade-disruption risks.

**Status legend:** `[ ]` todo · `[~]` in progress · `[x]` done

---

## P0 — Fix Before First Real Trade

### TF-01: Runtime Data Stored Inside Versioned Release Directory
**Status:** `[x]`

**Problem:**
`rans-live.service` uses `WorkingDirectory=/opt/rans2025-live/current` (a symlink to the
current versioned release dir). All relative paths in the env file — `LIVE_TRADE_DB_PATH`,
`LIVE_STATE_FILE`, `LIVE_ACTIVE_NODE_STATE_FILE` — resolve inside that release dir.

When `rans-sync.timer` deploys a new artifact, it creates a new release dir and re-points
the symlink. **The runtime directory inside the old release is abandoned.** All fill history,
open managed positions, and the live P&L database are silently lost on every deploy.

**Files to change:**
- `terraform/environments/live/terraform.tfvars`

**Fix:**
Use absolute paths pointing to the persistent runtime volume (`/var/lib/rans2025-live/`),
which is created during startup and never removed:

```hcl
app_env_content = <<-EOT
...
LIVE_TRADE_DB_PATH=/var/lib/rans2025-live/runtime/live/live_trades.db
LIVE_STATE_FILE=/var/lib/rans2025-live/runtime/live/state.json
LIVE_ACTIVE_NODE_STATE_FILE=/var/lib/rans2025-live/runtime/live/active_node.json
ALERT_FALLBACK_FILE=/var/lib/rans2025-live/runtime/alerts_fallback.log
EOT
```

Also ensure `config/TRADING_CONSTRAINTS.md` is copied to a persistent location and
`LIVE_CONSTRAINTS_FILE` points there, OR keep using the in-release copy (acceptable,
since the constraints file is part of the artifact and intentionally versioned with code).

**Acceptance criteria:**
- After `terraform apply`, `live_trades.db` at `/var/lib/rans2025-live/runtime/live/`
  still exists with previous session data.
- `systemctl status rans-live.service` shows working directory as the release dir
  but DB paths resolve to `/var/lib/rans2025-live/`.

---

### TF-02: VM Starts Too Late — Misses Market Open
**Status:** `[x]`

**Problem:**
`instance_start_schedule = "0 9 * * 1-5"` starts the VM at 9:00 AM ET, which is only
30 minutes before market open. The startup chain takes 8–12 minutes:

| Step | Time |
|---|---|
| VM boot | ~1 min |
| `rans-sync.service` — download + pip install | ~3–5 min |
| `ibgateway.service` — IBC login to IB Gateway | ~2–5 min |
| `rans-live.service` — G-19 readiness check + reconnect backoff | ~1–2 min |

On a slow day (IB Gateway authentication dialog, GCS latency) RANS may not be ready
until 9:25–9:28 AM, missing the open session entirely (highest-volume slot, 4.27 trades/day).

**Files to change:**
- `terraform/environments/live/terraform.tfvars`

**Fix:**
```hcl
instance_start_schedule = "0 8 * * 1-5"   # 8:00 AM ET — 90 min buffer before open
instance_stop_schedule  = "30 21 * * 1-5" # 5:30 PM ET — well after force exit at 3:55 PM
```

**Acceptance criteria:**
- IB Gateway API port (4002) listening by 9:00 AM ET on a normal trading day.
- `rans-live.service` logs "All critical readiness checks passed" before 9:25 AM ET.

---

### TF-03: Default Schedule Timezone Is Central, Not Eastern
**Status:** `[x]`

**Problem:**
`variables.tf` default for `instance_schedule_time_zone` is `"America/Chicago"` (CT),
not `"America/New_York"` (ET). Anyone who runs `terraform apply` without overriding
this variable schedules the VM to start at **10:00 AM ET** — 30 minutes after market
open. The bug is silent: the VM starts, RANS starts, but most of the best morning
signals have already passed.

**Files to change:**
- `terraform/environments/live/variables.tf`

**Fix:**
```hcl
variable "instance_schedule_time_zone" {
  description = "Time zone for VM start/stop schedule"
  type        = string
  default     = "America/New_York"   # was: "America/Chicago"
}
```

Also update the README scale-to-zero example to use 8:00 AM:
```hcl
instance_start_schedule     = "0 8 * * 1-5"   # was: "0 9 * * 1-5"
```

**Acceptance criteria:**
- `terraform plan` with no `terraform.tfvars` creates a schedule that starts at
  8:00 AM New York time, not Chicago time.

---

## P1 — High Priority (Before Scaling Capital)

### TF-04: `rans-sync.timer` Can Restart RANS Mid-Session
**Status:** `[x]`

**Problem:**
`rans-sync.timer` polls GCS every 5 minutes and calls `systemctl restart rans-live.service`
when it detects a new artifact. If a deployment runs at 2 PM while positions are open:

1. RANS has 3 open managed positions
2. Timer detects new artifact → installs → restarts `rans-live.service`
3. RANS exits abruptly — force exit does NOT run (it only fires inside `_tick()` at 3:55 PM)
4. If TF-01 is unfixed: new `state.json` is empty → `managed_keys` is empty → positions are
   never force-exited → left unmanaged overnight
5. If TF-01 is fixed: RANS restarts, loads old `state.json`, and continues managing —
   but there is a gap window during restart where no management occurs

**Files to change:**
- `terraform/environments/live/main.tf` (`rans-fetch-artifact.sh` section)

**Fix:**
Gate the `rans-live.service` restart on market hours:

```bash
# Add before the restart block in rans-fetch-artifact.sh
HOUR_ET=$(TZ=America/New_York date +%-H)
WDAY=$(TZ=America/New_York date +%u)   # 1=Mon .. 5=Fri
IN_SESSION=0
if [[ "$WDAY" -le 5 ]] && [[ "$HOUR_ET" -ge 9 ]] && [[ "$HOUR_ET" -lt 16 ]]; then
  IN_SESSION=1
fi

if [[ "$ARTIFACT_CHANGED" -eq 1 ]] || [[ "$ENV_CHANGED" -eq 1 ]]; then
  systemctl restart rans-dashboard.service || true
  if [[ "$IN_SESSION" -eq 1 ]]; then
    # Queue a post-market restart instead of disrupting live positions
    echo "$(date): Deployment deferred — market hours active" >> /var/lib/rans2025-live/runtime/pending_restart
    logger -t rans-sync "New artifact ready but market is open. RANS will restart after 4 PM ET."
  else
    rm -f /var/lib/rans2025-live/runtime/pending_restart
    systemctl restart rans-live.service || true
  fi
fi
```

**Acceptance criteria:**
- Deploying a new artifact at 2 PM does NOT restart `rans-live.service`.
- Deploying at 5 PM (after market) restarts immediately.

---

### TF-05: `rans-live.service` Missing Safety Settings
**Status:** `[x]`

**Problem:**
The Terraform-generated `rans-live.service` has `Restart=always` and no restart limit.
This means:
- `systemctl stop rans-live` immediately restarts RANS (cannot gracefully stop it)
- A boot loop (crash on startup every time) restarts indefinitely, hammering IBKR
- No Telegram alert when permanent failure is reached

Compare to `deploy/rans.service` which was written with G-11:

| Setting | Terraform generated | Should be |
|---|---|---|
| `Restart=` | `always` | `on-failure` |
| `RestartSec=` | `10` | `15` |
| `StartLimitIntervalSec=` | missing | `300` |
| `StartLimitBurst=` | missing | `5` |
| `OnFailure=` | missing | `rans-alert@%n.service` |
| `MemoryMax=` | missing | `2G` |

**Files to change:**
- `terraform/environments/live/main.tf` (`rans-live.service` heredoc section)

**Fix:**
```ini
[Service]
Type=simple
User=rans
Group=rans
WorkingDirectory=...
EnvironmentFile=/etc/rans2025-live.env
ExecStart=...
Restart=on-failure
RestartSec=15s
StartLimitIntervalSec=300
StartLimitBurst=5
OnFailure=rans-alert@%n.service
MemoryMax=2G
MemorySwapMax=0
StandardOutput=journal
StandardError=journal
SyslogIdentifier=rans2025-live
```

Also add the `rans-alert@.service` unit to the startup script (copy from `deploy/rans-alert@.service`).

**Acceptance criteria:**
- `systemctl stop rans-live` stops RANS and keeps it stopped.
- After 5 crashes in 5 minutes, systemd stops retrying and sends a Telegram alert.

---

### TF-06: SSH Open to Internet by Default
**Status:** `[x]`

**Problem:**
`variables.tf` default `allowed_ssh_cidr = "0.0.0.0/0"` opens port 22 to the entire
internet. With OS Login enabled this is not immediately exploitable, but it exposes the
VM to brute-force and scanner traffic.

**Files to change:**
- `terraform/environments/live/variables.tf`

**Fix:**
```hcl
variable "allowed_ssh_cidr" {
  description = "CIDR allowed to SSH into the VM. Use your home/office IP."
  type        = string
  default     = "0.0.0.0/0"   # Override in terraform.tfvars with your IP/32
}
```

Change the README first-time setup to explicitly call out setting this:
```
allowed_ssh_cidr = "YOUR.IP.ADDRESS/32"   # curl ifconfig.me to find your IP
```

An alternative to a firewall rule is to remove the rule entirely and use
`gcloud compute ssh` via the IAP tunnel (`--tunnel-through-iap`), which requires
no open port at all.

**Acceptance criteria:**
- SSH firewall rule restricts to a known CIDR in production.

---

## P2 — Before Scaling Position Size

### TF-07: Machine Type May Be Insufficient for IB Gateway + RANS + Dashboard
**Status:** `[ ]` *(deferred — revisit when scaling capital or if OOM events appear in logs)*

**Problem:**
`e2-medium` (2 vCPU, 4 GB RAM) is tight:

| Process | Typical RSS |
|---|---|
| IB Gateway (Java JVM) | 1.5–2.0 GB |
| `rans-live.service` (Python) | 300–500 MB |
| `rans-dashboard.service` (FastAPI) | 150–250 MB |
| OS + system | ~400 MB |
| **Total** | **2.4–3.2 GB** |

Under normal load this fits, but IB Gateway JVM GC spikes or large candle array
allocations in ib_insync can push past 4 GB, triggering OOM kills. The `MemoryMax=2G`
added in TF-05 would kill RANS before the OS OOM killer gets involved, which is safer,
but IB Gateway has no such limit and could consume the remaining headroom.

**Files to change:**
- `terraform/environments/live/variables.tf`

**Fix:**
```hcl
variable "machine_type" {
  description = "VM machine type — e2-standard-2 (8GB) recommended for IB Gateway + RANS"
  type        = string
  default     = "e2-standard-2"   # was: "e2-medium"
}
```

Cost delta: e2-medium ≈ $27/month full-time; e2-standard-2 ≈ $49/month full-time.
With the 8 AM–5:30 PM schedule (9.5h/day × 5 days × ~4.3 weeks) the VM runs ~200h/month:
e2-medium ≈ $5.50/month; e2-standard-2 ≈ $10/month. The $4.50/month difference is
worth eliminating OOM risk on a live trading system.

**Acceptance criteria:**
- VM runs IB Gateway + RANS + Dashboard for a full session without OOM events.
- `journalctl -u rans-live.service | grep -i oom` returns nothing.

---

### TF-08: Artifact Bundle Includes Unnecessary Files
**Status:** `[x]`

**Problem:**
`data.archive_file.app_bundle` zips the entire repo minus a small exclusion list.
The bundle includes `tests/`, `docs/`, `.coverage`, `config/universe_symbols*.txt`
(large files not needed at runtime), and Jupyter notebooks. This increases:
- GCS upload time on every `terraform apply`
- VM extraction and pip install time
- Attack surface (test files exposed on the VM)

**Files to change:**
- `terraform/environments/live/main.tf` (`data.archive_file.app_bundle` block)

**Fix:**
```hcl
data "archive_file" "app_bundle" {
  type        = "zip"
  source_dir  = "${path.module}/../../.."
  output_path = "${path.module}/build/rans2025-live.zip"
  excludes = [
    ".git",
    ".env",
    ".venv",
    ".pytest_cache",
    ".vscode",
    ".coverage",
    "runtime",
    "terraform",
    "__pycache__",
    "tests",
    "docs",
    "*.ipynb",
    "config/universe_symbols*.txt",   # keep only TRADING_CONSTRAINTS.md + blacklist
  ]
}
```

**Acceptance criteria:**
- Artifact zip is < 5 MB (down from ~15 MB with tests/docs).
- `python -m rans.main trade` still works after deploy (all runtime code present).

---

## Implementation Order

| # | Gap | Effort | Risk if skipped |
|---|---|---|---|
| 1 | TF-01: Absolute runtime paths | 15 min | DB/state lost on every deploy |
| 2 | TF-02: VM start time → 8 AM | 2 min | Misses morning session |
| 3 | TF-03: Default timezone | 2 min | Schedule fires 1h late |
| 4 | TF-05: Service safety settings | 30 min | Cannot stop RANS; no restart limit |
| 5 | TF-04: Market-hours restart gate | 1 hour | Mid-session restart kills positions |
| 6 | TF-06: SSH CIDR | 5 min | SSH exposed to internet |
| 7 | TF-07: Machine type | 5 min | OOM risk on peak days |
| 8 | TF-08: Artifact bundle size | 15 min | Slower deploys |

TF-01 through TF-03 can be applied immediately in `terraform.tfvars` with no
change to `main.tf` — zero Terraform resource recreation required.
TF-04 and TF-05 modify the startup script, which only runs on VM recreation
(or can be applied manually via `gcloud compute ssh`).
