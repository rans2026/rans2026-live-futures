output "vm_name" {
  description = "Compute Engine VM name"
  value       = google_compute_instance.live_vm.name
}

output "vm_ip" {
  description = "Static external IP address"
  value       = google_compute_address.live_ip.address
}

output "ssh_command" {
  description = "SSH command for the VM"
  value       = "gcloud compute ssh ${var.ssh_user}@${google_compute_instance.live_vm.name} --project=${var.project_id} --zone=${var.zone}"
}

output "sync_command" {
  description = "Suggested code deployment command"
  value       = "cd terraform/environments/live && ./tf-safe apply"
}

output "artifact_bucket" {
  description = "Artifact bucket name"
  value       = google_storage_bucket.artifacts.name
}

output "dashboard_tunnel_command" {
  description = "SSH tunnel command for the private VM dashboard"
  value       = "gcloud compute ssh ${var.ssh_user}@${google_compute_instance.live_vm.name} --project=${var.project_id} --zone=${var.zone} -- -L 8080:127.0.0.1:8080"
}

output "dashboard_status_command" {
  description = "Check dashboard service status on the VM"
  value       = "gcloud compute ssh ${var.ssh_user}@${google_compute_instance.live_vm.name} --project=${var.project_id} --zone=${var.zone} --command \"sudo systemctl status rans-dashboard.service --no-pager\""
}

output "dashboard_open_url" {
  description = "Local URL to open after starting the SSH tunnel"
  value       = "http://127.0.0.1:8080"
}
