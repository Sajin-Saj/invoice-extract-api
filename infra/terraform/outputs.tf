output "api_url" {
  description = "Public URL of the API (HTTP; terminate TLS with ACM/HTTPS before real use)."
  value       = "http://${aws_lb.api.dns_name}"
}

output "ecr_repository_url" {
  value = aws_ecr_repository.api.repository_url
}

output "docker_push_commands" {
  value = <<-EOT
    aws ecr get-login-password --region ${var.aws_region} | docker login --username AWS --password-stdin ${split("/", aws_ecr_repository.api.repository_url)[0]}
    docker build -t ${aws_ecr_repository.api.repository_url}:${var.image_tag} .
    docker push ${aws_ecr_repository.api.repository_url}:${var.image_tag}
  EOT
}

output "s3_bucket" {
  value = aws_s3_bucket.invoices.bucket
}

output "budget_name" {
  value = aws_budgets_budget.monthly.name
}

output "rds_address" {
  value = aws_db_instance.main.address
}

output "redis_address" {
  value = aws_elasticache_cluster.main.cache_nodes[0].address
}

output "cloudwatch_log_groups" {
  value = [aws_cloudwatch_log_group.api.name, aws_cloudwatch_log_group.worker.name]
}
