variable "project_id" {
  description = "GCP Project ID (must stay on personal project)"
  type        = string
  default     = "rans2025-dev"
}

variable "region" {
  description = "GCP region"
  type        = string
  default     = "us-east1"
}

variable "zone" {
  description = "GCP zone"
  type        = string
  default     = "us-east1-b"
}

variable "instance_name" {
  description = "Compute Engine instance name"
  type        = string
  default     = "rans2025-live"
}

variable "machine_type" {
  description = "VM machine type"
  type        = string
  default     = "e2-medium"
}

variable "boot_disk_gb" {
  description = "Boot disk size in GB"
  type        = number
  default     = 30
}

variable "allowed_ssh_cidr" {
  description = "CIDR allowed to SSH into the VM. Default opens to all — always override in terraform.tfvars with your IP: curl ifconfig.me"
  type        = string
  default     = "0.0.0.0/0"
}

variable "ssh_user" {
  description = "Default SSH username used in helper outputs"
  type        = string
  default     = "nagaraju"
}

variable "artifact_bucket_name" {
  description = "Bucket used to store deployable application artifacts"
  type        = string
  default     = "rans2025-live-artifacts"
}

variable "artifact_bucket_location" {
  description = "GCS bucket location — independent of VM region, defaults to us-central1 where bucket was created"
  type        = string
  default     = "us-central1"
}

variable "artifact_object_name" {
  description = "Object name for the latest deployable artifact"
  type        = string
  default     = "releases/rans2025-live-latest.zip"
}

variable "ib_gateway_installer_url" {
  description = "Official IB Gateway Linux installer URL"
  type        = string
  default     = "https://download.interactivebrokers.com/installers/ibgateway/stable-standalone/ibgateway-stable-standalone-linux-x64.sh"
}

variable "ib_gateway_major_version" {
  description = "IB Gateway major version used by IBC launcher scripts"
  type        = string
  default     = "1037"
}

variable "ibc_version" {
  description = "IBC release version used to automate IB Gateway"
  type        = string
  default     = "3.23.0"
}

variable "app_env_content" {
  description = "Contents of /etc/rans2025-live.env written by Terraform"
  type        = string
  default     = ""
  sensitive   = true
}

variable "enable_secret_manager" {
  description = "Enable Secret Manager access for the VM"
  type        = bool
  default     = true
}

variable "enable_instance_schedule" {
  description = "Enable automatic VM start/stop schedule"
  type        = bool
  default     = false
}

variable "instance_start_schedule" {
  description = "Cron schedule for VM start"
  type        = string
  default     = "0 8 * * 1-5"
}

variable "instance_stop_schedule" {
  description = "Cron schedule for VM stop"
  type        = string
  default     = "0 18 * * 1-5"
}

variable "instance_schedule_time_zone" {
  description = "Time zone for VM start/stop schedule (Eastern — markets run on ET/EDT)"
  type        = string
  default     = "America/New_York"
}
