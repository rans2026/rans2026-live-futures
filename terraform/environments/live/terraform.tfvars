project_id           = "rans2025-dev"
region               = "us-central1"
zone                 = "us-central1-a"
instance_name        = "rans2025-live"
machine_type         = "e2-small"
boot_disk_gb         = 30
allowed_ssh_cidr     = "107.218.125.17/32"
ssh_user             = "rans"
artifact_bucket_name = "rans2025-live-artifacts"
artifact_object_name = "releases/rans2025-live-latest.zip"

app_env_content = <<-EOT
IB_HOST=127.0.0.1
IB_PORT=4002
IB_CLIENT_ID=404
IB_TRADING_MODE=paper
IB_ORDER_ROUTING_HOST=ndc1.ibllc.com
IB_ORDER_ROUTING_PORT=4001
TELEGRAM_RUNTIME_ERROR_ALERTS_ENABLED=false

TWS_USERID_SECRET=rans-ib-username
TWS_PASSWORD_SECRET=rans-ib-password

TELEGRAM_BOT_TOKEN_SECRET=rans-telegram-bot-token
TELEGRAM_CHAT_ID_SECRET=rans-telegram-chat-id

TIMEZONE=America/New_York
LIVE_NODE_NAME=cloud
RR_TARGET=2.0
LIVE_TRADE_DB_PATH=/var/lib/rans2025-live/runtime/live/live_trades.db
LIVE_STATE_FILE=/var/lib/rans2025-live/runtime/live/state.json
LIVE_ACTIVE_NODE_STATE_FILE=/var/lib/rans2025-live/runtime/live/active_node.json
ALERT_FALLBACK_FILE=/var/lib/rans2025-live/runtime/alerts_fallback.log
EOT

enable_instance_schedule    = true
instance_start_schedule     = "0 8 * * 1-5"
instance_stop_schedule      = "0 20 * * 1-5"
instance_schedule_time_zone = "America/New_York"
