variable "aws_region" {
  description = "AWS region. ap-south-1 (Mumbai) keeps latency low for India-based users."
  type        = string
  default     = "ap-south-1"
}

variable "project_name" {
  type    = string
  default = "invoice-extract"
}

variable "environment" {
  type    = string
  default = "dev"
}

variable "alert_email" {
  description = "Email address that receives AWS Budget alerts. Confirm the subscription email after the first apply."
  type        = string
}

variable "monthly_budget_limit" {
  description = "Monthly USD budget for the account. Alerts fire at 80% actual and 100% forecasted spend."
  type        = number
  default     = 25
}

variable "image_tag" {
  description = "Container image tag deployed to ECS (set to your git SHA after pushing to ECR)."
  type        = string
  default     = "latest"
}

variable "desired_count" {
  type    = number
  default = 1
}

variable "db_instance_class" {
  type    = string
  default = "db.t4g.micro"
}

variable "redis_node_type" {
  type    = string
  default = "cache.t4g.micro"
}

variable "llm_provider" {
  type    = string
  default = "openai"
}

variable "llm_model" {
  type    = string
  default = "openai/gpt-oss-120b"
}

variable "llm_base_url" {
  type    = string
  default = "https://api.groq.com/openai/v1"
}

variable "llm_api_key" {
  description = "LLM API key passed to the tasks. For production prefer AWS Secrets Manager (see infra/terraform/README.md)."
  type        = string
  sensitive   = true
  default     = ""
}
