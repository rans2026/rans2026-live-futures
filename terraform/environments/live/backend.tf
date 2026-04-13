terraform {
  backend "gcs" {
    bucket = "rans2025-dev-terraform-state"
    prefix = "terraform/state/rans2025-live"
  }

  required_version = ">= 1.0"

  required_providers {
    archive = {
      source  = "hashicorp/archive"
      version = "~> 2.0"
    }
    google = {
      source  = "hashicorp/google"
      version = "~> 5.0"
    }
    null = {
      source  = "hashicorp/null"
      version = "~> 3.0"
    }
  }
}
