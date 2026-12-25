# AWS deployment (Terraform)

This folder provisions a small, budget-aware AWS deployment of `invoice-extract-api`:

- **Budget alert first** (`budget.tf`) at 80% actual and 100% forecasted monthly spend.
- **Networking**: VPC with two public subnets (ALB) and two private subnets (ECS tasks, RDS, Redis), one NAT gateway.
- **Storage**: private, encrypted, versioned S3 bucket for uploads + ECR repository for the image.
- **Data**: RDS PostgreSQL 16 (`db.t4g.micro`) and ElastiCache Redis (`cache.t4g.micro`).
- **Compute**: ECS Fargate API service behind an ALB (`/healthz` health check) and a Celery worker service.
- **Logs**: CloudWatch log groups for API and worker (14-day retention).
- **IAM**: separate execution role and task role; tasks read S3 through the task role (no static AWS keys in the task definition).

## What was validated here

`terraform fmt -check` and `terraform validate` pass. A real `terraform apply` was **not** run because no AWS
account/credentials were available in the build environment. Expect to tune instance sizes and account limits on
your first apply.

## Apply

```bash
cd infra/terraform
terraform init
cp terraform.tfvars.example terraform.tfvars   # edit alert_email, llm_api_key, region

# 1) Create ONLY the budget alert first
terraform apply -target=aws_budgets_budget.monthly

# 2) Create the rest
terraform apply
```

Confirm the SNS email subscription that AWS sends to `alert_email`.

Build and push the image, then roll the services:

```bash
terraform output -raw docker_push_commands | bash
terraform apply -var="image_tag=<git-sha-or-tag>"
curl "$(terraform output -raw api_url)/healthz"
```

## Cost notes

- The NAT gateway and ALB are the main fixed costs. RDS/ElastiCache micro instances and Fargate tasks add more.
  Destroy the stack when you are done: `terraform destroy`.
- This is a learning/dev topology (single NAT, single-AZ database, no HTTPS listener, LLM key in task env).
  For production: add an ACM certificate + HTTPS listener, Secrets Manager for `DATABASE_URL` and `LLM_API_KEY`,
  Multi-AZ RDS, Redis AUTH/TLS, WAF, and remote Terraform state (S3 + DynamoDB lock).
- Terraform state may contain generated passwords; use an encrypted remote backend for anything beyond a sandbox.
