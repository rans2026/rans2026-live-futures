# RANS2025-live Cloud Deployment

This project is best deployed to GCP as a single long-running VM, not Cloud Run.

Why:
- live trading needs a long-lived IBKR connection
- the app keeps local runtime state in `runtime/live/`
- IB Gateway is operationally simpler on the same host as the bot

## Recommended Minimal Architecture

- `1 x Compute Engine VM`
- machine type: `e2-medium`
- boot disk: `30 GB`
- static external IP
- SSH locked to your IP
- `IB Gateway` on the VM
- `RANS2025-live` on the VM
- SQLite stays local on disk

## Host Layout

- app directory: `/opt/rans2025-live`
- runtime directory: `/var/lib/rans2025-live`
- env file: `/etc/rans2025-live.env`
- system user: `rans`

## Services

Two `systemd` services are recommended:

1. `ibgateway.service`
2. `rans-live.service`

`rans-live.service` should start after `ibgateway.service` and reconnect to `127.0.0.1:4002`.

## Terraform Shape

The existing Terraform repo at `RANS2025/terraform` should get a new environment:

- `terraform/environments/live/backend.tf`
- `terraform/environments/live/main.tf`
- `terraform/environments/live/variables.tf`
- `terraform/environments/live/outputs.tf`
- `terraform/environments/live/terraform.tfvars.example`
- `terraform/environments/live/README.md`

That environment should create:

- one VM
- one firewall rule for SSH
- one static IP
- one service account
- one startup script that installs:
  - Python 3
  - git
  - rsync
  - virtualenv tooling
  - basic system packages

## Code Sync Workflow

Keep development local and sync tested code to cloud with `rsync`.

Use:
- [scripts/sync_to_cloud.sh](../scripts/sync_to_cloud.sh)
- [scripts/remote_deploy.sh](../scripts/remote_deploy.sh)

Flow:

1. edit and test locally
2. sync repo to VM
3. install/update dependencies on VM
4. restart `rans-live.service`

## Example Remote Workflow

```bash
scripts/sync_to_cloud.sh rans@<vm-ip>
ssh rans@<vm-ip> 'sudo /opt/rans2025-live/scripts/remote_deploy.sh'
```

## Notes

- do not expose the IB API port publicly
- use SSH to access the VM
- keep secrets out of git
- start with SQLite on disk; migrate later only if needed

## TODO

- Keep the VM bootstrap/deploy flow stable so future changes land through config/secrets without requiring VM replacement.
