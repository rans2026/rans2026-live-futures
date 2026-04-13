# RANS2025-live Terraform

Minimal GCP infrastructure for running `RANS2025-live` on a single VM.

## Safety Gates

This environment intentionally refuses to target anything except:

- project: `rans2025-dev`
- region: `us-central1`

It also includes a `tf-safe` wrapper that checks your active `gcloud` project before running Terraform.

## What It Creates

- one `Compute Engine` VM
- one static external IP
- one SSH firewall rule
- one VM service account
- one artifact bucket
- startup bootstrap for:
  - Python
  - app directories
  - IB Gateway + IBC bootstrap
  - `ibgateway.service`
  - `rans-dashboard.service`
  - `rans-live.service`
  - `rans-sync.service`
  - `rans-sync.timer`

## Why VM Instead of Cloud Run

`RANS2025-live` is a long-running IBKR-connected process with local runtime state.

That fits a VM much better than a serverless request/response service.

## First-Time Setup

```bash
cd terraform/environments/live
cp terraform.tfvars.example terraform.tfvars
```

Then set the required values:

**`allowed_ssh_cidr`** — restrict SSH to your IP (default is open to the internet):

```bash
curl ifconfig.me   # find your current IP
```

```hcl
allowed_ssh_cidr = "YOUR.IP.ADDRESS/32"
```

Alternatively, remove the firewall rule entirely and use the IAP tunnel — no open port required:

```bash
gcloud compute ssh rans@rans2025-live --project=rans2025-dev --zone=us-central1-a --tunnel-through-iap
```

**`ssh_user`**, **`app_env_content`**, and Secret Manager secret names for IB credentials — see sections below.

## Usage

Always use:

```bash
./tf-safe init
./tf-safe plan
./tf-safe apply
```

`tf-safe` mirrors the working behavior from your sibling Terraform repo:
- checks active `gcloud` project/config
- refuses to run against `pantheon-sandbox`
- prefers `~/.config/gcloud/rans2025/terraform-sa-key.json` if it exists
- otherwise falls back to your active `gcloud` user credentials

If you already have the service account key used by the sibling repo, this environment will reuse it automatically.

## Deploying Code Changes

Terraform uploads a zip artifact of this repo to GCS. The VM polls that bucket and auto-deploys the latest artifact.

That means code delivery is:

```bash
./tf-safe apply
```

No SSH-based sync is required for normal code updates.

## Scale To Zero

Enable the instance schedule in `terraform.tfvars`:

```hcl
enable_instance_schedule    = true
instance_start_schedule     = "0 8 * * 1-5"
instance_stop_schedule      = "0 18 * * 1-5"
instance_schedule_time_zone = "America/New_York"
```

This stops the VM when you do not need it and starts it again on schedule.

That default schedule is weekdays only, 8:00 AM to 6:00 PM Eastern (90 min before open, 2 hours after close).

## Runtime Env

If you want Terraform to manage `/etc/rans2025-live.env`, populate `app_env_content` in `terraform.tfvars`.

Note: plain environment values still land in Terraform state. Prefer passing Secret Manager secret names for anything sensitive.

For IB Gateway + IBC automation, include these values in `app_env_content`:

- `IB_TRADING_MODE=paper` or `live`
- `TWS_USERID_SECRET`
- `TWS_PASSWORD_SECRET`
- `TELEGRAM_BOT_TOKEN_SECRET`
- `TELEGRAM_CHAT_ID_SECRET`
- `TELEGRAM_RUNTIME_ERROR_ALERTS_ENABLED=false`
- `LIVE_NODE_NAME=cloud`

The VM bootstrap installs IB Gateway, installs IBC, resolves `*_SECRET` environment references from Secret Manager at runtime, writes an ephemeral IBC config under `/run`, and starts `ibgateway.service` headlessly on the VM.

The same bootstrap also starts `rans-dashboard.service` bound to `127.0.0.1:8080` on the VM.

Recommended access pattern for the dashboard is SSH tunneling:

```bash
gcloud compute ssh rans@rans2025-live --project=rans2025-dev --zone=us-central1-a -- -L 8080:127.0.0.1:8080
```

Then open:

```text
http://127.0.0.1:8080
```

## First-Time Post-Apply Steps

After `terraform apply` completes, the VM runs its startup script (~2 min) and then `rans-sync` installs the artifact and starts services. IB Gateway takes an additional 3–5 minutes to authenticate.

**1. Wait for startup to finish:**

```bash
rans-startup
```

Look for `Finished running startup scripts` at the end.

**2. Wait ~5 min for IB Gateway to authenticate** — `rans-ssl-dismiss.sh` auto-clicks the "Reconnect using SSL" dialog via xdotool. No manual action needed.

To verify it worked:
```bash
rans-ssh --command "sudo journalctl -t rans-ssl-dismiss -n 5 --no-pager"
```

Expected: `SSL dialog dismissed` or `SSL dialog not found within 120s — not needed`.

**3. Once IB Gateway is up, reset and start rans-live** (it will have hit its restart burst limit waiting for IB Gateway):

```bash
rans-reset-live
```

**4. Verify all three services are running:**

```bash
rans-status
```

Expected: `ibgateway.service` active, `rans-dashboard.service` active, `rans-live.service` active.

---

## VNC Access (manual debug only)

VNC is only needed if `rans-ssl-dismiss.sh` fails or you need to inspect the IB Gateway UI.

**Requirements:** Install TigerVNC on your laptop (RealVNC and macOS Screen Sharing do not work):
```bash
brew install --cask tigervnc-viewer
```

**Start VNC and tunnel:**
```bash
rans-vnc-start       # starts x11vnc on the VM
rans-vnc-tunnel      # SSH tunnel: laptop:5902 → VM:5900 (new terminal)
```

Connect TigerVNC to `127.0.0.1:5902` — no password.

**Stop when done:**
```bash
rans-vnc-stop
```

---

## Login And Debug Steps

SSH into the VM:

```bash
gcloud compute ssh rans@rans2025-live --project=rans2025-dev --zone=us-central1-a
```

Note:
- with OS Login enabled, GCP may map you to your Google-derived Linux username instead of `rans`
- that is expected
- `rans` is the service user, not your SSH login user

If the VM was just recreated and services are missing, check startup first:

```bash
gcloud compute ssh rans@rans2025-live --project=rans2025-dev --zone=us-central1-a --command "sudo systemctl status google-startup-scripts.service --no-pager"
```

```bash
gcloud compute ssh rans@rans2025-live --project=rans2025-dev --zone=us-central1-a --command "sudo journalctl -u google-startup-scripts.service -n 200 --no-pager"
```

Check service status after startup completes:

```bash
gcloud compute ssh rans@rans2025-live --project=rans2025-dev --zone=us-central1-a --command "sudo systemctl status rans-dashboard.service --no-pager"
```

```bash
gcloud compute ssh rans@rans2025-live --project=rans2025-dev --zone=us-central1-a --command "sudo systemctl status ibgateway.service --no-pager"
```

```bash
gcloud compute ssh rans@rans2025-live --project=rans2025-dev --zone=us-central1-a --command "sudo systemctl status rans-live.service --no-pager"
```

Useful logs:

```bash
gcloud compute ssh rans@rans2025-live --project=rans2025-dev --zone=us-central1-a --command "sudo journalctl -u rans-dashboard.service -n 200 --no-pager"
```

```bash
gcloud compute ssh rans@rans2025-live --project=rans2025-dev --zone=us-central1-a --command "sudo journalctl -u ibgateway.service -n 200 --no-pager"
```

```bash
gcloud compute ssh rans@rans2025-live --project=rans2025-dev --zone=us-central1-a --command "sudo journalctl -u rans-live.service -n 200 --no-pager"
```

## Temporary GUI Access For IB Gateway

If IB Gateway is running but the API port on `127.0.0.1:4002` never opens, IBC may be blocked on a modal dialog such as `Use SSL encryption`.

The VM includes a localhost-only VNC bridge into the existing `Xvfb` display. Start it only when you need to inspect or click through the Gateway UI:

```bash
gcloud compute ssh rans@rans2025-live --project=rans2025-dev --zone=us-central1-a --command "sudo systemctl start ibgateway-vnc.service && sudo systemctl status ibgateway-vnc.service --no-pager"
```

Tunnel the VNC port to your laptop:

```bash
gcloud compute ssh rans@rans2025-live --project=rans2025-dev --zone=us-central1-a -- -N -L 5900:127.0.0.1:5900
```

Then connect with any VNC viewer to:

```text
127.0.0.1:5900
```

Notes:
- the VNC bridge listens only on `127.0.0.1` on the VM, so SSH tunneling is required
- there is no VNC password because the service is tunnel-only and intended for short-lived debugging
- stop it after you dismiss the dialog:

```bash
gcloud compute ssh rans@rans2025-live --project=rans2025-dev --zone=us-central1-a --command "sudo systemctl stop ibgateway-vnc.service"
```

If SSH itself fails right after apply, check the instance status and serial console:

```bash
gcloud compute instances describe rans2025-live \
  --project=rans2025-dev \
  --zone=us-central1-a \
  --format="get(status,networkInterfaces[0].accessConfigs[0].natIP)"
```

```bash
gcloud compute instances get-serial-port-output rans2025-live \
  --project=rans2025-dev \
  --zone=us-central1-a \
  --port=1 | tail -200
```

Create the two IB secrets once in GCP before `apply`:

```bash
printf '%s' 'YOUR_IB_USERNAME' | gcloud secrets create rans-ib-username \
  --project=rans2025-dev \
  --data-file=-

printf '%s' 'YOUR_IB_PASSWORD' | gcloud secrets create rans-ib-password \
  --project=rans2025-dev \
  --data-file=-
```

Create Telegram secrets the same way:

```bash
printf '%s' 'YOUR_TELEGRAM_BOT_TOKEN' | gcloud secrets create rans-telegram-bot-token \
  --project=rans2025-dev \
  --data-file=-

printf '%s' 'YOUR_TELEGRAM_CHAT_ID' | gcloud secrets create rans-telegram-chat-id \
  --project=rans2025-dev \
  --data-file=-
```

If the secret already exists, add a new version instead:

```bash
printf '%s' 'YOUR_IB_USERNAME' | gcloud secrets versions add rans-ib-username \
  --project=rans2025-dev \
  --data-file=-

printf '%s' 'YOUR_IB_PASSWORD' | gcloud secrets versions add rans-ib-password \
  --project=rans2025-dev \
  --data-file=-
```

Practical caveat:
- this removes most manual host setup, but IBKR security policy and second-factor prompts can still require occasional operational attention
- keep the API bound to `127.0.0.1` and let the bot connect locally on port `4002`

## TODO

- Rotate any previously committed Telegram credentials and keep all runtime secrets in Google Secret Manager.
