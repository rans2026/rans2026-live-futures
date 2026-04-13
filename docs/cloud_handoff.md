# Cloud Handoff

## Current State

- Terraform-managed GCP VM bootstrap is in place under [terraform/environments/live](../terraform/environments/live).
- App artifact deploy via GCS works.
- `rans-sync.service` and `rans-live.service` are working.
- Runtime env propagation from Terraform metadata works.
- Telegram runtime error spam was disabled in code.
- IB Gateway + IBC automation was added to Terraform bootstrap.
- IB credentials were switched from plaintext env vars to Secret Manager secret names.
- App/runtime secrets can now be supplied as Secret Manager-backed `*_SECRET` env references at service start.
- VM schedule is configured for weekdays, `9:00 AM` to `5:00 PM`, `America/New_York`.

## Important Files

- [terraform/environments/live/main.tf](../terraform/environments/live/main.tf)
- [terraform/environments/live/variables.tf](../terraform/environments/live/variables.tf)
- [terraform/environments/live/terraform.tfvars](../terraform/environments/live/terraform.tfvars)
- [terraform/environments/live/README.md](../terraform/environments/live/README.md)
- [src/rans/config.py](../src/rans/config.py)
- [src/rans/engine/runner.py](../src/rans/engine/runner.py)

## Remaining Steps

1. Create Secret Manager secrets for IB credentials and Telegram runtime credentials:
```bash
printf '%s' 'YOUR_IB_USERNAME' | gcloud secrets create rans-ib-username \
  --project=rans2025-dev \
  --data-file=-

printf '%s' 'YOUR_IB_PASSWORD' | gcloud secrets create rans-ib-password \
  --project=rans2025-dev \
  --data-file=-

printf '%s' 'YOUR_TELEGRAM_BOT_TOKEN' | gcloud secrets create rans-telegram-bot-token \
  --project=rans2025-dev \
  --data-file=-

printf '%s' 'YOUR_TELEGRAM_CHAT_ID' | gcloud secrets create rans-telegram-chat-id \
  --project=rans2025-dev \
  --data-file=-
```

2. If the secrets already exist, add new versions instead:
```bash
printf '%s' 'YOUR_IB_USERNAME' | gcloud secrets versions add rans-ib-username \
  --project=rans2025-dev \
  --data-file=-

printf '%s' 'YOUR_IB_PASSWORD' | gcloud secrets versions add rans-ib-password \
  --project=rans2025-dev \
  --data-file=-

printf '%s' 'YOUR_TELEGRAM_BOT_TOKEN' | gcloud secrets versions add rans-telegram-bot-token \
  --project=rans2025-dev \
  --data-file=-

printf '%s' 'YOUR_TELEGRAM_CHAT_ID' | gcloud secrets versions add rans-telegram-chat-id \
  --project=rans2025-dev \
  --data-file=-
```

3. Run Terraform:
```bash
cd ../terraform/environments/live
./tf-safe plan
./tf-safe apply
```

4. Verify on the VM:
```bash
sudo systemctl status ibgateway.service --no-pager
sudo journalctl -u ibgateway.service -n 200 --no-pager
sudo systemctl status rans-live.service --no-pager
```

## Expected Outcome

- `ibgateway.service` starts successfully
- `rans-live.service` connects to `127.0.0.1:4002`
- Telegram no longer receives repeated IB connection-refused runtime alerts

## Notes

- This may still be the last VM replacement because `startup_script` changed again.
- After this apply, future changes should mostly be config/secret driven.
- Telegram bot token was exposed in an earlier thread and should be rotated later.
- Any previously exposed Telegram credentials should be rotated before the next apply.
