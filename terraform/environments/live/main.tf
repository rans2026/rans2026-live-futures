locals {
  required_project_id = "rans2025-dev"
  required_region     = var.region
  work_project_id     = "pantheon-sandbox"

  app_root_dir     = "/opt/rans2025-live"
  current_link_dir = "/opt/rans2025-live/current"
  release_base_dir = "/opt/rans2025-live/releases"
  runtime_dir      = "/var/lib/rans2025-live"

  startup_script = <<-EOT
#!/usr/bin/env bash
set -euxo pipefail

export DEBIAN_FRONTEND=noninteractive

# Recover from interrupted dpkg (e.g. SPOT VM preempted mid-install)
dpkg --configure -a || true

apt-get update
apt-get install -y \
  python3 \
  python3-venv \
  python3-pip \
  curl \
  ca-certificates \
  unzip \
  xvfb \
  x11vnc \
  xauth \
  libxtst6 \
  libxrender1 \
  libxi6 \
  libxrandr2 \
  libxinerama1 \
  libxcursor1 \
  libnss3 \
  libxss1 \
  libasound2 \
  libatk-bridge2.0-0 \
  libgtk-3-0 \
  xdotool \
  scrot

id rans >/dev/null 2>&1 || useradd --system --create-home --home-dir /var/lib/rans --shell /usr/sbin/nologin rans

mkdir -p ${local.app_root_dir}
mkdir -p ${local.release_base_dir}
mkdir -p ${local.runtime_dir}/runtime/live
mkdir -p /opt/ibgateway
mkdir -p /opt/ibc
mkdir -p ${local.runtime_dir}/ibc
chown -R rans:rans ${local.app_root_dir} ${local.runtime_dir} /opt/ibgateway /opt/ibc

METADATA_URL="http://metadata.google.internal/computeMetadata/v1/instance/attributes"
curl_md() {
  curl -fsS -H "Metadata-Flavor: Google" "$1"
}

APP_ENV_B64="$(curl_md "${"$"}{METADATA_URL}/app-env-b64" || true)"
if [[ -n "${"$"}APP_ENV_B64" ]]; then
  export APP_ENV_B64
  python3 - <<'PY'
import base64
from pathlib import Path
import os

Path("/etc/rans2025-live.env").write_text(
    base64.b64decode(os.environ["APP_ENV_B64"]).decode("utf-8")
)
PY
else
  touch /etc/rans2025-live.env
fi

cat >/usr/local/bin/rans-ensure-ibgateway.sh <<'SCRIPT'
#!/usr/bin/env bash
set -euo pipefail

ENV_FILE="/etc/rans2025-live.env"
if [[ -f "${"$"}ENV_FILE" ]]; then
  # shellcheck disable=SC1090
  source "${"$"}ENV_FILE"
fi

IB_TRADING_MODE="${"$"}{IB_TRADING_MODE:-paper}"
IB_PORT="${"$"}{IB_PORT:-4002}"
IB_GATEWAY_MAJOR_VERSION="${var.ib_gateway_major_version}"
IBC_VERSION="${var.ibc_version}"
IBC_ROOT="/opt/ibc"
IBG_ROOT="/opt/ibgateway"
RUNTIME_IBC_DIR="/run/rans-ibc"
IBC_CONFIG="${"$"}RUNTIME_IBC_DIR/config.ini"
TMP_DIR="$(mktemp -d /tmp/rans-ibg.XXXXXX)"
trap 'rm -rf "${"$"}TMP_DIR"' EXIT
IBC_ZIP="${"$"}TMP_DIR/IBCLinux-${var.ibc_version}.zip"
IBG_INSTALLER="${"$"}TMP_DIR/ibgateway-installer.sh"
PROJECT_ID="$(curl -fsS -H "Metadata-Flavor: Google" \
  http://metadata.google.internal/computeMetadata/v1/project/project-id)"
ACCESS_TOKEN="$({
  curl -fsS -H "Metadata-Flavor: Google" \
    http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["access_token"])'
})"

fetch_secret() {
  local secret_name="${"$"}1"
  local encoded_name
  encoded_name="$(python3 - <<'PY' "${"$"}secret_name"
import sys
from urllib.parse import quote
print(quote(sys.argv[1], safe=''))
PY
)"
  curl -fsS -H "Authorization: Bearer ${"$"}ACCESS_TOKEN" \
    "https://secretmanager.googleapis.com/v1/projects/${"$"}PROJECT_ID/secrets/${"$"}encoded_name/versions/latest:access" \
  | python3 -c 'import base64,json,sys; print(base64.b64decode(json.load(sys.stdin)["payload"]["data"]).decode("utf-8"))'
}

if [[ -z "${"$"}{TWS_USERID:-}" ]] && [[ -n "${"$"}{TWS_USERID_SECRET:-}" ]]; then
  TWS_USERID="$(fetch_secret "${"$"}TWS_USERID_SECRET")"
fi
if [[ -z "${"$"}{TWS_PASSWORD:-}" ]] && [[ -n "${"$"}{TWS_PASSWORD_SECRET:-}" ]]; then
  TWS_PASSWORD="$(fetch_secret "${"$"}TWS_PASSWORD_SECRET")"
fi

: "${"$"}{TWS_USERID:?TWS_USERID or TWS_USERID_SECRET must be set in /etc/rans2025-live.env}"
: "${"$"}{TWS_PASSWORD:?TWS_PASSWORD or TWS_PASSWORD_SECRET must be set in /etc/rans2025-live.env}"

if [[ ! -x "${"$"}IBG_ROOT/ibgateway" ]]; then
  curl -fsSL "${var.ib_gateway_installer_url}" -o "${"$"}IBG_INSTALLER"
  chmod +x "${"$"}IBG_INSTALLER"
  "${"$"}IBG_INSTALLER" -q -overwrite -dir "${"$"}IBG_ROOT"
fi

if [[ ! -f "${"$"}IBC_ROOT/IBC.jar" ]]; then
  curl -fsSL "https://github.com/IbcAlpha/IBC/releases/download/${var.ibc_version}/IBCLinux-${var.ibc_version}.zip" -o "${"$"}IBC_ZIP"
  rm -rf "${"$"}IBC_ROOT"
  mkdir -p "${"$"}IBC_ROOT"
  unzip -q "${"$"}IBC_ZIP" -d "${"$"}IBC_ROOT"

  IBC_EXTRACTED_DIR="$(find "${"$"}IBC_ROOT" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
  if [[ -n "${"$"}IBC_EXTRACTED_DIR" ]] && [[ "${"$"}IBC_EXTRACTED_DIR" != "${"$"}IBC_ROOT" ]]; then
    cp -R "${"$"}IBC_EXTRACTED_DIR"/. "${"$"}IBC_ROOT"/
    rm -rf "${"$"}IBC_EXTRACTED_DIR"
  fi
fi

GATEWAYSTART_PATH="$(find "${"$"}IBC_ROOT" -name gatewaystart.sh -type f | head -n 1)"
if [[ -z "${"$"}GATEWAYSTART_PATH" ]]; then
  echo "gatewaystart.sh not found after installing IBC" >&2
  exit 1
fi
chmod +x "${"$"}GATEWAYSTART_PATH"
mkdir -p "${"$"}IBC_ROOT/scripts"
mkdir -p /var/lib/rans/ibc/logs
chown -R rans:rans /var/lib/rans/ibc
chmod 700 /var/lib/rans/ibc /var/lib/rans/ibc/logs
touch /var/lib/rans/ibc/logs/launcher.log
chown rans:rans /var/lib/rans/ibc/logs/launcher.log
if [[ "${"$"}(id -u)" -eq 0 ]]; then
  ln -sfn /var/lib/rans/ibc/logs/launcher.log /opt/launcher.log
fi
ln -sfn . "${"$"}IBG_ROOT/${"$"}IB_GATEWAY_MAJOR_VERSION"
for script_path in "${"$"}IBC_ROOT"/*.sh; do
  [[ -e "${"$"}script_path" ]] || continue
  script_name="$(basename "${"$"}script_path")"
  if [[ "${"$"}script_name" != "gatewaystart.sh" ]]; then
    ln -sfn "../${"$"}script_name" "${"$"}IBC_ROOT/scripts/${"$"}script_name"
  fi
done
find "${"$"}IBC_ROOT" -type d -path "*/scripts*" -exec chmod a+rx {} +
find "${"$"}IBC_ROOT" -type f \( -name "*.sh" -o -path "*/scripts/*" \) -exec chmod a+rx {} +
if [[ "${"$"}GATEWAYSTART_PATH" != "${"$"}IBC_ROOT/gatewaystart.sh" ]]; then
  ln -sfn "${"$"}GATEWAYSTART_PATH" "${"$"}IBC_ROOT/gatewaystart.sh"
fi
python3 - <<'PY' "${"$"}GATEWAYSTART_PATH" "${"$"}IB_GATEWAY_MAJOR_VERSION"
from pathlib import Path
import sys

path = Path(sys.argv[1])
major = sys.argv[2]
text = path.read_text()
replacements = {
    "TWS_MAJOR_VRSN=1019": f"TWS_MAJOR_VRSN={major}",
    "IBC_INI=~/ibc/config.ini": "IBC_INI=/opt/ibc/config.ini",
    "IBC_PATH=/opt/ibc": "IBC_PATH=/opt/ibc",
    "TWS_PATH=~/Jts": "TWS_PATH=/opt",
    "LOG_PATH=~/ibc/logs": "LOG_PATH=/var/lib/rans/ibc/logs",
}
for old, new in replacements.items():
    text = text.replace(old, new)
path.write_text(text)
PY
mkdir -p "${"$"}RUNTIME_IBC_DIR"

cat >"${"$"}IBC_CONFIG" <<EOF
IbDir=${"$"}IBG_ROOT
StoreSettingsOnServer=no
AcceptIncomingConnectionAction=accept
TrustedTwsApiClientIPs=127.0.0.1
RemoteHostOrderRouting=${"$"}IB_ORDER_ROUTING_HOST
RemotePortOrderRouting=${"$"}IB_ORDER_ROUTING_PORT
ApiOnly=yes
IbLoginId=${"$"}TWS_USERID
IbPassword=${"$"}TWS_PASSWORD
TradingMode=${"$"}IB_TRADING_MODE
OverrideTwsApiPort=${"$"}IB_PORT
ReadOnlyApi=no
MinimizeMainWindow=yes
ExistingSessionDetectedAction=primary
ClosedownAt=
EOF

chmod 600 "${"$"}IBC_CONFIG"
ln -sfn "${"$"}IBC_CONFIG" "${"$"}IBC_ROOT/config.ini"
chown -R rans:rans "${"$"}IBG_ROOT" "${"$"}IBC_ROOT" /var/lib/rans2025-live "${"$"}RUNTIME_IBC_DIR"
SCRIPT

chmod +x /usr/local/bin/rans-ensure-ibgateway.sh

cat >/usr/local/bin/rans-exec-with-secrets.sh <<'SCRIPT'
#!/usr/bin/env bash
set -euo pipefail

ENV_FILE="/etc/rans2025-live.env"
if [[ -f "${"$"}ENV_FILE" ]]; then
  # shellcheck disable=SC1090
  source "${"$"}ENV_FILE"
fi

PROJECT_ID="$(curl -fsS -H "Metadata-Flavor: Google" \
  http://metadata.google.internal/computeMetadata/v1/project/project-id)"
ACCESS_TOKEN="$({
  curl -fsS -H "Metadata-Flavor: Google" \
    http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["access_token"])'
})"

fetch_secret() {
  local secret_name="${"$"}1"
  local encoded_name
  encoded_name="$(python3 - <<'PY' "${"$"}secret_name"
import sys
from urllib.parse import quote
print(quote(sys.argv[1], safe=''))
PY
)"
  curl -fsS -H "Authorization: Bearer ${"$"}ACCESS_TOKEN" \
    "https://secretmanager.googleapis.com/v1/projects/${"$"}PROJECT_ID/secrets/${"$"}encoded_name/versions/latest:access" \
  | python3 -c 'import base64,json,sys; print(base64.b64decode(json.load(sys.stdin)["payload"]["data"]).decode("utf-8"))'
}

resolve_secret_var() {
  local target_var="${"$"}1"
  local secret_var="${"$"}{target_var}_SECRET"
  local current_value="${"$"}{!target_var:-}"
  local secret_name="${"$"}{!secret_var:-}"
  if [[ -n "${"$"}current_value" || -z "${"$"}secret_name" ]]; then
    return
  fi
  export "${"$"}target_var=$(fetch_secret "${"$"}secret_name")"
}

resolve_secret_var "TWS_USERID"
resolve_secret_var "TWS_PASSWORD"
resolve_secret_var "TELEGRAM_BOT_TOKEN"
resolve_secret_var "TELEGRAM_CHAT_ID"

exec "$@"
SCRIPT

chmod +x /usr/local/bin/rans-exec-with-secrets.sh

cat >/usr/local/bin/rans-fetch-artifact.sh <<'SCRIPT'
#!/usr/bin/env bash
set -euo pipefail

METADATA_URL="http://metadata.google.internal/computeMetadata/v1/instance/attributes"
md() {
  curl -fsS -H "Metadata-Flavor: Google" "$1"
}

TOKEN="$({
  curl -fsS -H "Metadata-Flavor: Google" \
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token" \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["access_token"])'
})"

BUCKET="$(md "${"$"}{METADATA_URL}/app-artifact-bucket")"
OBJECT="$(md "${"$"}{METADATA_URL}/app-artifact-object")"
APP_ROOT="${local.app_root_dir}"
RELEASE_DIR="${local.release_base_dir}"
CURRENT_LINK="${local.current_link_dir}"
RUNTIME_DIR="${local.runtime_dir}"
STATE_FILE="${local.runtime_dir}/artifact_generation"
ENV_STATE_FILE="${local.runtime_dir}/env_hash"
ENV_CHANGED=0
ARTIFACT_CHANGED=0

APP_ENV_B64="$(md "${"$"}{METADATA_URL}/app-env-b64" || true)"
if [[ -n "${"$"}APP_ENV_B64" ]]; then
  NEW_ENV_HASH="$(printf '%s' "${"$"}APP_ENV_B64" | sha256sum | awk '{print $1}')"
  OLD_ENV_HASH=""
  if [[ -f "${"$"}ENV_STATE_FILE" ]]; then
    OLD_ENV_HASH="$(cat "${"$"}ENV_STATE_FILE")"
  fi
  export APP_ENV_B64
  python3 - <<'PY'
import base64
from pathlib import Path
import os

Path("/etc/rans2025-live.env").write_text(
    base64.b64decode(os.environ["APP_ENV_B64"]).decode("utf-8")
)
PY
  if [[ "${"$"}NEW_ENV_HASH" != "${"$"}OLD_ENV_HASH" ]]; then
    printf '%s' "${"$"}NEW_ENV_HASH" > "${"$"}ENV_STATE_FILE"
    ENV_CHANGED=1
  fi
fi

ENCODED_OBJECT="$(python3 - <<'PY' "${"$"}OBJECT"
import sys
from urllib.parse import quote
print(quote(sys.argv[1], safe=''))
PY
)"

META_JSON="$({
  curl -fsS -H "Authorization: Bearer ${"$"}TOKEN" \
    "https://storage.googleapis.com/storage/v1/b/${"$"}BUCKET/o/${"$"}ENCODED_OBJECT"
})"

GENERATION="$(printf '%s' "${"$"}META_JSON" | python3 -c 'import json,sys; print(json.load(sys.stdin)["generation"])')"

if [[ ! -f "${"$"}STATE_FILE" ]] || [[ "$(cat "${"$"}STATE_FILE")" != "${"$"}GENERATION" ]]; then
  TMP_ZIP="/tmp/rans2025-live.zip"
  curl -fsS -H "Authorization: Bearer ${"$"}TOKEN" \
    "https://storage.googleapis.com/storage/v1/b/${"$"}BUCKET/o/${"$"}ENCODED_OBJECT?alt=media" \
    -o "${"$"}TMP_ZIP"

  TARGET_DIR="${"$"}RELEASE_DIR/${"$"}GENERATION"
  rm -rf "${"$"}TARGET_DIR"
  mkdir -p "${"$"}TARGET_DIR"
  unzip -q "${"$"}TMP_ZIP" -d "${"$"}TARGET_DIR"

  cd "${"$"}TARGET_DIR"
  if [[ ! -d .venv ]]; then
    python3 -m venv .venv
  fi
  .venv/bin/pip install --upgrade pip setuptools wheel
  .venv/bin/pip install -e .

  ln -sfn "${"$"}TARGET_DIR" "${"$"}CURRENT_LINK"
  chown -R rans:rans "${"$"}APP_ROOT" "${"$"}RUNTIME_DIR"
  printf '%s' "${"$"}GENERATION" > "${"$"}STATE_FILE"
  ARTIFACT_CHANGED=1
else
  TARGET_DIR="${"$"}CURRENT_LINK"
fi

/usr/local/bin/rans-ensure-ibgateway.sh
systemctl daemon-reload
systemctl enable ibgateway.service
systemctl enable rans-dashboard.service
systemctl enable rans-live.service
PENDING_RESTART_FILE="${local.runtime_dir}/runtime/pending_restart"
FORCE_RESTART_FILE="${local.runtime_dir}/runtime/force_restart"

HOUR_ET="$(TZ=America/New_York date +%-H)"
MINUTE_ET="$(TZ=America/New_York date +%-M)"
WDAY="$(TZ=America/New_York date +%u)"
IN_SESSION=0
if [[ "${"$"}WDAY" -le 5 ]] && \
   ( [[ "${"$"}HOUR_ET" -gt 9 ]] || ( [[ "${"$"}HOUR_ET" -eq 9 ]] && [[ "${"$"}MINUTE_ET" -ge 30 ]] ) ) && \
   [[ "${"$"}HOUR_ET" -lt 16 ]]; then
  IN_SESSION=1
fi

FORCE_RESTART=0
if [[ -f "${"$"}FORCE_RESTART_FILE" ]]; then
  FORCE_RESTART=1
  rm -f "${"$"}FORCE_RESTART_FILE"
  logger -t rans-sync "Force restart flag detected — bypassing market-hours gate"
fi

if [[ "${"$"}ARTIFACT_CHANGED" -eq 1 ]] || [[ "${"$"}ENV_CHANGED" -eq 1 ]]; then
  systemctl restart rans-dashboard.service || true
  if [[ "${"$"}IN_SESSION" -eq 1 ]] && [[ "${"$"}FORCE_RESTART" -eq 0 ]]; then
    echo "${"$"}(date): Deployment deferred — market hours active" >> "${"$"}PENDING_RESTART_FILE"
    logger -t rans-sync "New artifact ready but market is open. RANS will restart after 4 PM ET."
  else
    rm -f "${"$"}PENDING_RESTART_FILE"
    systemctl restart ibgateway.service || true
    systemctl restart rans-live.service || true
  fi
elif [[ -f "${"$"}PENDING_RESTART_FILE" ]] && [[ "${"$"}IN_SESSION" -eq 0 ]]; then
  logger -t rans-sync "Applying deferred deployment — market is closed"
  rm -f "${"$"}PENDING_RESTART_FILE"
  systemctl restart ibgateway.service || true
  systemctl restart rans-dashboard.service || true
  systemctl restart rans-live.service || true
else
  systemctl start ibgateway.service || true
  systemctl start rans-dashboard.service || true
  systemctl start rans-live.service || true
fi
SCRIPT

chmod +x /usr/local/bin/rans-fetch-artifact.sh

cat >/usr/local/bin/rans-ssl-dismiss.sh <<'SCRIPT'
#!/usr/bin/env bash
# Auto-dismiss IB Gateway "Reconnect using SSL" dialog.
# Runs after ibgateway starts. Exits cleanly if dialog never appears.
set -euo pipefail

XAUTH=""
for i in $(seq 1 12); do
  XAUTH=$(ps aux | grep 'Xvfb :99' | grep -o '\-auth [^ ]*' | awk '{print $2}' || true)
  [[ -n "$XAUTH" ]] && break
  sleep 5
done

if [[ -z "$XAUTH" ]]; then
  logger -t rans-ssl-dismiss "Xvfb auth not found — skipping"
  exit 0
fi

export DISPLAY=:99
export XAUTHORITY="$XAUTH"

for i in $(seq 1 24); do
  SSL_WID=$(xdotool search --name "SSL" 2>/dev/null | head -1 || true)
  if [[ -n "$SSL_WID" ]]; then
    xdotool mousemove 551 558 click 1
    logger -t rans-ssl-dismiss "SSL dialog dismissed — clicking Reconnect using SSL"
    # Wait for the JAR version error dialog that follows SSL reconnect and click OK
    sleep 8
    JAR_WID=$(xdotool search --name "" 2>/dev/null | head -1 || true)
    if [[ -n "$JAR_WID" ]]; then
      xdotool mousemove 612 572 click 1
      logger -t rans-ssl-dismiss "JAR error dialog dismissed — IB Gateway will restart"
    fi
    exit 0
  fi
  sleep 5
done

logger -t rans-ssl-dismiss "SSL dialog not found within 120s — not needed"
exit 0
SCRIPT

chmod +x /usr/local/bin/rans-ssl-dismiss.sh

cat >/etc/systemd/system/ibgateway.service <<'SERVICE'
[Unit]
Description=Interactive Brokers Gateway via IBC
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=rans
Group=rans
WorkingDirectory=/opt/ibc
EnvironmentFile=/etc/rans2025-live.env
ExecStartPre=+/bin/sh -c 'mkdir -p /opt/ibgateway /opt/ibc && chown -R rans:rans /opt/ibgateway /opt/ibc'
ExecStartPre=/usr/local/bin/rans-ensure-ibgateway.sh
ExecStart=/usr/bin/xvfb-run -a /opt/ibc/gatewaystart.sh -inline
ExecStartPost=/usr/local/bin/rans-ssl-dismiss.sh
Restart=always
RestartSec=20

[Install]
WantedBy=multi-user.target
SERVICE

cat >/usr/local/bin/rans-start-vnc.sh <<'SCRIPT'
#!/usr/bin/env bash
set -euo pipefail
XAUTH=$(ps aux | grep 'Xvfb :99' | grep -o '\-auth [^ ]*' | awk '{print $2}')
if [[ -z "$XAUTH" ]]; then
  echo "Xvfb auth not found" >&2
  exit 1
fi
exec /usr/bin/x11vnc -display :99 -auth "$XAUTH" -localhost -forever -shared -nopw -xkb
SCRIPT

chmod +x /usr/local/bin/rans-start-vnc.sh

cat >/etc/systemd/system/ibgateway-vnc.service <<'SERVICE'
[Unit]
Description=Temporary VNC bridge into the IB Gateway Xvfb display
After=ibgateway.service
Requires=ibgateway.service

[Service]
Type=simple
User=rans
Group=rans
ExecStart=/usr/local/bin/rans-start-vnc.sh
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
SERVICE

cat >/etc/systemd/system/rans-dashboard.service <<'SERVICE'
[Unit]
Description=RANS2025 Dashboard
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=rans
Group=rans
WorkingDirectory=${local.current_link_dir}
EnvironmentFile=/etc/rans2025-live.env
ExecStart=/usr/local/bin/rans-exec-with-secrets.sh ${local.current_link_dir}/.venv/bin/python -m rans.main dashboard --host 127.0.0.1 --port 8080
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
SERVICE

cat >/etc/systemd/system/rans-live.service <<'SERVICE'
[Unit]
Description=RANS2025 Live Trader
After=network-online.target ibgateway.service
Wants=network-online.target
StartLimitIntervalSec=300
StartLimitBurst=5
OnFailure=rans-alert@%n.service

[Service]
Type=simple
User=rans
Group=rans
WorkingDirectory=${local.current_link_dir}
EnvironmentFile=/etc/rans2025-live.env
ExecStart=/usr/local/bin/rans-exec-with-secrets.sh ${local.current_link_dir}/.venv/bin/python -m rans.main trade
Restart=on-failure
RestartSec=15s
MemoryMax=2G
MemorySwapMax=0
StandardOutput=journal
StandardError=journal
SyslogIdentifier=rans2025-live

[Install]
WantedBy=multi-user.target
SERVICE

cat >/etc/systemd/system/rans-alert@.service <<'SERVICE'
[Unit]
Description=RANS2025 failure alert for %i

[Service]
Type=oneshot
User=rans
Group=rans
WorkingDirectory=${local.current_link_dir}
EnvironmentFile=/etc/rans2025-live.env
ExecStart=/usr/local/bin/rans-exec-with-secrets.sh ${local.current_link_dir}/.venv/bin/python -c "\
import os, urllib.request, json; \
token = os.environ.get('TELEGRAM_BOT_TOKEN',''); \
chat  = os.environ.get('TELEGRAM_CHAT_ID',''); \
msg   = 'CRITICAL: RANS2025 trading engine (%i) has stopped after repeated failures. Manual intervention required — check open positions in TWS immediately.'; \
data  = json.dumps({'chat_id': chat, 'text': msg}).encode(); \
req   = urllib.request.Request(f'https://api.telegram.org/bot{token}/sendMessage', data=data, headers={'Content-Type':'application/json'}); \
urllib.request.urlopen(req, timeout=10) if token and chat else print(msg) \
"
SERVICE

cat >/etc/systemd/system/rans-sync.service <<'SERVICE'
[Unit]
Description=Deploy latest RANS2025-live artifact from GCS
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/usr/local/bin/rans-fetch-artifact.sh
SERVICE

cat >/etc/systemd/system/rans-sync.timer <<'SERVICE'
[Unit]
Description=Poll latest RANS2025-live artifact

[Timer]
OnBootSec=2min
OnUnitActiveSec=5min
Unit=rans-sync.service

[Install]
WantedBy=timers.target
SERVICE

systemctl daemon-reload
systemctl enable rans-sync.timer
systemctl enable ibgateway.service
systemctl enable ibgateway-vnc.service
systemctl enable rans-dashboard.service
systemctl enable rans-live.service
systemctl start rans-sync.timer
systemctl start rans-sync.service
  EOT
}

resource "null_resource" "project_validation" {
  lifecycle {
    precondition {
      condition     = var.project_id == local.required_project_id
      error_message = <<-EOT

        Terraform safety check failed.

        This configuration is only for project: ${local.required_project_id}
        You are trying to use: ${var.project_id}
        ${var.project_id == local.work_project_id ? "This matches your work project. Stopping." : ""}

      EOT
    }
    precondition {
      condition     = var.region == local.required_region
      error_message = "Terraform safety check failed. Region must stay ${local.required_region}, got ${var.region}."
    }
  }
}

provider "google" {
  project = var.project_id
  region  = var.region
  zone    = var.zone
}

resource "google_project_service" "compute" {
  project            = var.project_id
  service            = "compute.googleapis.com"
  disable_on_destroy = false
}

resource "google_project_service" "storage" {
  project            = var.project_id
  service            = "storage.googleapis.com"
  disable_on_destroy = false
}

resource "google_project_service" "secretmanager" {
  count              = var.enable_secret_manager ? 1 : 0
  project            = var.project_id
  service            = "secretmanager.googleapis.com"
  disable_on_destroy = false
}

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
    "config/universe_symbols*.txt",
  ]
}

resource "google_storage_bucket" "artifacts" {
  name                        = var.artifact_bucket_name
  location                    = var.artifact_bucket_location
  uniform_bucket_level_access = true
  force_destroy               = false

  depends_on = [google_project_service.storage]
}

resource "google_storage_bucket_object" "app_bundle" {
  name         = var.artifact_object_name
  bucket       = google_storage_bucket.artifacts.name
  source       = data.archive_file.app_bundle.output_path
  content_type = "application/zip"
}

resource "google_compute_address" "live_ip" {
  name         = "${var.instance_name}-ip"
  region       = var.region
  address_type = "EXTERNAL"

  depends_on = [google_project_service.compute]
}

resource "google_service_account" "live_vm" {
  account_id   = "rans2025-live-vm"
  display_name = "RANS2025 Live VM"

  depends_on = [google_project_service.compute]
}

resource "google_project_iam_member" "live_vm_secret_accessor" {
  count   = var.enable_secret_manager ? 1 : 0
  project = var.project_id
  role    = "roles/secretmanager.secretAccessor"
  member  = "serviceAccount:${google_service_account.live_vm.email}"
}

resource "google_storage_bucket_iam_member" "live_vm_artifact_reader" {
  bucket = google_storage_bucket.artifacts.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.live_vm.email}"
}

resource "google_compute_firewall" "allow_ssh" {
  name    = "${var.instance_name}-allow-ssh"
  network = "default"

  allow {
    protocol = "tcp"
    ports    = ["22"]
  }

  source_ranges = [var.allowed_ssh_cidr]
  target_tags   = ["rans2025-live"]

  depends_on = [google_project_service.compute]
}

resource "google_compute_resource_policy" "live_schedule" {
  count       = var.enable_instance_schedule ? 1 : 0
  name        = "${var.instance_name}-schedule"
  region      = var.region
  description = "Start and stop schedule for ${var.instance_name}"

  instance_schedule_policy {
    vm_start_schedule {
      schedule = var.instance_start_schedule
    }

    vm_stop_schedule {
      schedule = var.instance_stop_schedule
    }

    time_zone = var.instance_schedule_time_zone
  }

  depends_on = [google_project_service.compute]
}

resource "google_compute_instance" "live_vm" {
  name         = var.instance_name
  machine_type = var.machine_type
  zone         = var.zone
  tags         = ["rans2025-live"]

  boot_disk {
    initialize_params {
      image = "projects/debian-cloud/global/images/family/debian-12"
      size  = var.boot_disk_gb
      type  = "pd-standard"
    }
  }

  network_interface {
    network = "default"
    access_config {
      nat_ip = google_compute_address.live_ip.address
    }
  }

  service_account {
    email  = google_service_account.live_vm.email
    scopes = ["cloud-platform"]
  }

  metadata = {
    enable-oslogin      = "TRUE"
    app-artifact-bucket = google_storage_bucket.artifacts.name
    app-artifact-object = google_storage_bucket_object.app_bundle.name
    app-env-b64         = base64encode(var.app_env_content)
  }

  metadata_startup_script = local.startup_script

  scheduling {
    preemptible                 = true
    automatic_restart           = false
    on_host_maintenance         = "TERMINATE"
    provisioning_model          = "SPOT"
    instance_termination_action = "STOP"
  }
  resource_policies = var.enable_instance_schedule ? [
    google_compute_resource_policy.live_schedule[0].self_link
  ] : []

  depends_on = [
    null_resource.project_validation,
    google_project_service.compute,
    google_storage_bucket_object.app_bundle,
    google_storage_bucket_iam_member.live_vm_artifact_reader,
    google_project_service.storage,
    google_project_service.secretmanager,
    google_project_iam_member.live_vm_secret_accessor,
  ]
}
