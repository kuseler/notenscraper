terraform {
  required_version = ">= 1.6.0"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
  }
}

provider "aws" {
  region = var.aws_region
}

data "aws_caller_identity" "current" {}

variable "aws_region" {
  type    = string
  default = "eu-central-1"
}

variable "project_name" {
  type        = string
  default     = "json-change-monitor"
  description = "Resource name prefix managed by infra/main.tf for least-privilege scoping."
}

variable "github_repo" {
  type        = string
  description = "Format: 'organization/repo-name' or 'username/repo-name'"
}

variable "github_owner_id" {
  type        = string
  default     = null
  description = "Optional numeric GitHub owner ID for exact immutable OIDC subject matching."
}

variable "github_repo_id" {
  type        = string
  default     = null
  description = "Optional numeric GitHub repository ID for exact immutable OIDC subject matching."
}

variable "allowed_refs" {
  type        = list(string)
  default     = ["refs/heads/main"]
  description = "Git refs allowed to assume the GitHub Actions deployment role."
}

variable "role_name" {
  type        = string
  default     = "github-actions-infra-deployer"
  description = "Name of the IAM role for GitHub Actions. Can be set via TF_VAR_role_name."
}

variable "state_bucket_name" {
  type        = string
  default     = null
  description = "Explicit S3 bucket name for state. Can be set via TF_VAR_state_bucket_name."
}

locals {
  account_id        = data.aws_caller_identity.current.account_id
  github_owner      = split("/", var.github_repo)[0]
  github_repo_name  = split("/", var.github_repo)[1]
  has_immutable_ids = var.github_owner_id != null && var.github_owner_id != "" && var.github_repo_id != null && var.github_repo_id != ""

  exact_subs = flatten([
    for ref in var.allowed_refs : [
      "repo:${var.github_repo}:ref:${ref}",
      "repo:${local.github_owner}@${var.github_owner_id}/${local.github_repo_name}@${var.github_repo_id}:ref:${ref}",
    ]
  ])

  # Literal '@' cannot appear in GitHub usernames or repository names, preventing
  # spoofing by accounts/repos sharing a prefix when numeric IDs are not set.
  pinned_at_subs = flatten([
    for ref in var.allowed_refs : [
      "repo:${var.github_repo}:ref:${ref}",
      "repo:${local.github_owner}@*/${local.github_repo_name}@*:ref:${ref}",
    ]
  ])
}

# 1. GitHub OIDC Identity Provider
resource "aws_iam_openid_connect_provider" "github" {
  url            = "https://token.actions.githubusercontent.com"
  client_id_list = ["sts.amazonaws.com"]
  thumbprint_list = [
    "6938fd4d98bab03faadb97b34396831e3780aea1",
    "1c58e3a859067b07c1144143a5796248da50f0e0"
  ]
}

# 2. IAM Role for GitHub Actions (Least-Privilege)
resource "aws_iam_role" "github_actions_role" {
  name = var.role_name

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow"
      Principal = {
        Federated = aws_iam_openid_connect_provider.github.arn
      }
      Action = "sts:AssumeRoleWithWebIdentity"
      Condition = merge(
        {
          StringEquals = merge(
            {
              "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
            },
            local.has_immutable_ids ? {
              "token.actions.githubusercontent.com:sub" = local.exact_subs
            } : {}
          )
        },
        local.has_immutable_ids ? {} : {
          StringLike = {
            "token.actions.githubusercontent.com:sub" = local.pinned_at_subs
          }
        }
      )
    }]
  })
}

resource "aws_iam_policy" "deployer_policy" {
  name        = "${var.role_name}-policy"
  description = "Least-privilege deployment policy scoped to ${var.project_name} resources."

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "CallerIdentity"
        Effect   = "Allow"
        Action   = ["sts:GetCallerIdentity"]
        Resource = "*"
      },
      {
        Sid      = "StateBucketList"
        Effect   = "Allow"
        Action   = ["s3:ListBucket"]
        Resource = aws_s3_bucket.tf_state.arn
      },
      {
        Sid    = "StateBucketObjects"
        Effect = "Allow"
        Action = [
          "s3:GetObject",
          "s3:PutObject",
          "s3:DeleteObject",
        ]
        Resource = "${aws_s3_bucket.tf_state.arn}/*"
      },
      {
        Sid    = "DynamoDB"
        Effect = "Allow"
        Action = [
          "dynamodb:CreateTable",
          "dynamodb:DeleteTable",
          "dynamodb:DescribeTable",
          "dynamodb:DescribeContinuousBackups",
          "dynamodb:DescribeTimeToLive",
          "dynamodb:ListTagsOfResource",
          "dynamodb:TagResource",
          "dynamodb:UntagResource",
          "dynamodb:UpdateTable",
        ]
        Resource = "arn:aws:dynamodb:${var.aws_region}:${local.account_id}:table/${var.project_name}-*"
      },
      {
        Sid    = "SNS"
        Effect = "Allow"
        Action = [
          "sns:CreateTopic",
          "sns:DeleteTopic",
          "sns:GetTopicAttributes",
          "sns:SetTopicAttributes",
          "sns:ListTagsForResource",
          "sns:TagResource",
          "sns:UntagResource",
          "sns:Subscribe",
          "sns:Unsubscribe",
          "sns:GetSubscriptionAttributes",
          "sns:SetSubscriptionAttributes",
        ]
        Resource = "arn:aws:sns:${var.aws_region}:${local.account_id}:${var.project_name}-*"
      },
      {
        Sid      = "CloudWatchLogsDescribe"
        Effect   = "Allow"
        Action   = ["logs:DescribeLogGroups"]
        Resource = "*"
      },
      {
        Sid    = "CloudWatchLogsManage"
        Effect = "Allow"
        Action = [
          "logs:CreateLogGroup",
          "logs:DeleteLogGroup",
          "logs:PutRetentionPolicy",
          "logs:DeleteRetentionPolicy",
          "logs:ListTagsForResource",
          "logs:ListTagsLogGroup",
          "logs:TagResource",
          "logs:UntagResource",
        ]
        Resource = "arn:aws:logs:${var.aws_region}:${local.account_id}:log-group:/aws/lambda/${var.project_name}-*"
      },
      {
        Sid      = "CloudWatchAlarmsDescribe"
        Effect   = "Allow"
        Action   = ["cloudwatch:DescribeAlarms"]
        Resource = "*"
      },
      {
        Sid    = "CloudWatchAlarmsManage"
        Effect = "Allow"
        Action = [
          "cloudwatch:PutMetricAlarm",
          "cloudwatch:DeleteAlarms",
          "cloudwatch:ListTagsForResource",
          "cloudwatch:TagResource",
          "cloudwatch:UntagResource",
        ]
        Resource = "arn:aws:cloudwatch:${var.aws_region}:${local.account_id}:alarm:${var.project_name}-*"
      },
      {
        Sid    = "Lambda"
        Effect = "Allow"
        Action = [
          "lambda:CreateFunction",
          "lambda:DeleteFunction",
          "lambda:GetFunction",
          "lambda:GetFunctionCodeSigningConfig",
          "lambda:GetFunctionConfiguration",
          "lambda:ListVersionsByFunction",
          "lambda:UpdateFunctionCode",
          "lambda:UpdateFunctionConfiguration",
          "lambda:PublishLayerVersion",
          "lambda:DeleteLayerVersion",
          "lambda:GetLayerVersion",
          "lambda:ListTags",
          "lambda:TagResource",
          "lambda:UntagResource",
        ]
        Resource = [
          "arn:aws:lambda:${var.aws_region}:${local.account_id}:function:${var.project_name}-*",
          "arn:aws:lambda:${var.aws_region}:${local.account_id}:layer:${var.project_name}-*",
          "arn:aws:lambda:${var.aws_region}:${local.account_id}:layer:${var.project_name}-*:*",
        ]
      },
      {
        Sid    = "IAMRoles"
        Effect = "Allow"
        Action = [
          "iam:CreateRole",
          "iam:DeleteRole",
          "iam:GetRole",
          "iam:UpdateRole",
          "iam:UpdateAssumeRolePolicy",
          "iam:AttachRolePolicy",
          "iam:DetachRolePolicy",
          "iam:ListRolePolicies",
          "iam:ListAttachedRolePolicies",
          "iam:ListInstanceProfilesForRole",
          "iam:TagRole",
          "iam:UntagRole",
        ]
        Resource = "arn:aws:iam::${local.account_id}:role/${var.project_name}-*"
      },
      {
        Sid    = "IAMPolicies"
        Effect = "Allow"
        Action = [
          "iam:CreatePolicy",
          "iam:DeletePolicy",
          "iam:GetPolicy",
          "iam:GetPolicyVersion",
          "iam:ListPolicyVersions",
          "iam:CreatePolicyVersion",
          "iam:DeletePolicyVersion",
          "iam:SetDefaultPolicyVersion",
          "iam:TagPolicy",
          "iam:UntagPolicy",
        ]
        Resource = "arn:aws:iam::${local.account_id}:policy/${var.project_name}-*"
      },
      {
        Sid      = "IAMPassRole"
        Effect   = "Allow"
        Action   = ["iam:PassRole"]
        Resource = "arn:aws:iam::${local.account_id}:role/${var.project_name}-*"
        Condition = {
          StringEquals = {
            "iam:PassedToService" = [
              "lambda.amazonaws.com",
              "scheduler.amazonaws.com",
            ]
          }
        }
      },
      {
        Sid    = "EventBridgeScheduler"
        Effect = "Allow"
        Action = [
          "scheduler:CreateSchedule",
          "scheduler:DeleteSchedule",
          "scheduler:GetSchedule",
          "scheduler:UpdateSchedule",
          "scheduler:ListTagsForResource",
          "scheduler:TagResource",
          "scheduler:UntagResource",
        ]
        Resource = "arn:aws:scheduler:${var.aws_region}:${local.account_id}:schedule/default/${var.project_name}-*"
      },
      {
        Sid      = "BudgetsView"
        Effect   = "Allow"
        Action   = ["budgets:ViewBudget"]
        Resource = "*"
      },
      {
        Sid    = "BudgetsManage"
        Effect = "Allow"
        Action = [
          "budgets:ModifyBudget",
          "budgets:ListTagsForResource",
          "budgets:TagResource",
          "budgets:UntagResource",
        ]
        Resource = "arn:aws:budgets::${local.account_id}:budget/${var.project_name}-*"
      },
      {
        Sid      = "SSMDescribe"
        Effect   = "Allow"
        Action   = ["ssm:DescribeParameters"]
        Resource = "*"
      },
      {
        Sid      = "SSMReadProjectParameters"
        Effect   = "Allow"
        Action   = ["ssm:GetParameter"]
        Resource = "arn:aws:ssm:${var.aws_region}:${local.account_id}:parameter/${var.project_name}/*"
      },
    ]
  })
}

resource "aws_iam_role_policy_attachment" "deployer_policy" {
  role       = aws_iam_role.github_actions_role.name
  policy_arn = aws_iam_policy.deployer_policy.arn
}

# 3. S3 Bucket for OpenTofu Remote State
resource "aws_s3_bucket" "tf_state" {
  bucket        = var.state_bucket_name
  bucket_prefix = var.state_bucket_name == null ? "tofu-state-${replace(var.github_repo, "/", "-")}-" : null
}

resource "aws_s3_bucket_versioning" "tf_state_versioning" {
  bucket = aws_s3_bucket.tf_state.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_public_access_block" "tf_state" {
  bucket = aws_s3_bucket.tf_state.id

  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_server_side_encryption_configuration" "tf_state" {
  bucket = aws_s3_bucket.tf_state.id

  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_policy" "tf_state_tls_only" {
  bucket = aws_s3_bucket.tf_state.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid       = "EnforceTLSOnly"
      Effect    = "Deny"
      Principal = "*"
      Action    = "s3:*"
      Resource = [
        aws_s3_bucket.tf_state.arn,
        "${aws_s3_bucket.tf_state.arn}/*",
      ]
      Condition = {
        Bool = {
          "aws:SecureTransport" = "false"
        }
      }
    }]
  })
}

output "role_arn" {
  value       = aws_iam_role.github_actions_role.arn
  description = "Add this value as AWS_ROLE_ARN in GitHub Actions Variables or Secrets."
}

output "state_bucket_name" {
  value       = aws_s3_bucket.tf_state.bucket
  description = "Add this value as STATE_BUCKET_NAME in GitHub Actions Variables or Secrets."
}
