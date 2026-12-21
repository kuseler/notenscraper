terraform {
  required_version = ">= 1.10.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
    archive = {
      source  = "hashicorp/archive"
      version = "~> 2.4"
    }
  }

  backend "s3" {
    # Bucket name can be supplied dynamically via -backend-config="bucket=$STATE_BUCKET_NAME"
    # or via the STATE_BUCKET_NAME environment variable in CI/CD.
    key          = "pipeline/terraform.tfstate"
    region       = "eu-central-1"
    encrypt      = true
    use_lockfile = true
  }
}

provider "aws" {
  region = var.aws_region
}

data "aws_caller_identity" "current" {}

locals {
  use_ssm_username = var.scraper_username_ssm_param != null && var.scraper_username_ssm_param != ""
  use_ssm_password = var.scraper_password_ssm_param != null && var.scraper_password_ssm_param != ""

  ssm_param_arns = compact([
    local.use_ssm_username ? "arn:aws:ssm:${var.aws_region}:${data.aws_caller_identity.current.account_id}:parameter/${trimprefix(var.scraper_username_ssm_param, "/")}" : "",
    local.use_ssm_password ? "arn:aws:ssm:${var.aws_region}:${data.aws_caller_identity.current.account_id}:parameter/${trimprefix(var.scraper_password_ssm_param, "/")}" : "",
  ])

  lambda_env_vars = merge(
    {
      TABLE_NAME    = aws_dynamodb_table.state_table.name
      SNS_TOPIC_ARN = aws_sns_topic.alerts.arn
    },
    local.use_ssm_username ? {
      SCRAPER_USERNAME_SSM_PARAM = var.scraper_username_ssm_param
    } : (var.scraper_username != null && var.scraper_username != "" ? { SCRAPER_USERNAME = var.scraper_username } : {}),
    local.use_ssm_password ? {
      SCRAPER_PASSWORD_SSM_PARAM = var.scraper_password_ssm_param
    } : (var.scraper_password != null && var.scraper_password != "" ? { SCRAPER_PASSWORD = var.scraper_password } : {}),
  )
}

# 1. State Persistence (DynamoDB - 1 RCU / 1 WCU Provisioned Always Free)
resource "aws_dynamodb_table" "state_table" {
  name           = "${var.project_name}-state"
  billing_mode   = "PROVISIONED"
  read_capacity  = 1
  write_capacity = 1
  hash_key       = "id"

  attribute {
    name = "id"
    type = "S"
  }
}

# 2. SNS Alerting
resource "aws_sns_topic" "alerts" {
  name = "${var.project_name}-alerts"
}

resource "aws_sns_topic_subscription" "email_subscription" {
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.notification_email
}

# 3. CloudWatch Log Group (14-day retention prevents free tier storage exhaustion)
resource "aws_cloudwatch_log_group" "lambda_logs" {
  name              = "/aws/lambda/${var.project_name}-reporter"
  retention_in_days = 14
}

# 4. Lambda Crash Alarm (Fires if the scraper throws uncaught errors)
resource "aws_cloudwatch_metric_alarm" "lambda_errors" {
  alarm_name          = "${var.project_name}-lambda-errors"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "Errors"
  namespace           = "AWS/Lambda"
  period              = 60
  statistic           = "Sum"
  threshold           = 0
  treat_missing_data  = "notBreaching"
  alarm_description   = "Triggered when the scraper Lambda crashes or fails execution."
  alarm_actions       = [aws_sns_topic.alerts.arn]

  dimensions = {
    FunctionName = aws_lambda_function.reporter.function_name
  }
}

# 5. Dependency Layer Archive
data "archive_file" "layer_zip" {
  type        = "zip"
  source_dir  = "${path.module}/build_layer"
  output_path = "${path.module}/layer.zip"
}

resource "aws_lambda_layer_version" "python_deps" {
  layer_name          = "${var.project_name}-dependencies"
  filename            = data.archive_file.layer_zip.output_path
  source_code_hash    = data.archive_file.layer_zip.output_base64sha256
  compatible_runtimes = ["python3.12"]
}

# 6. Lambda Packaging & Execution
data "archive_file" "lambda_zip" {
  type        = "zip"
  output_path = "${path.module}/lambda.zip"

  source {
    content  = file("${path.module}/../src/index.py")
    filename = "index.py"
  }

  source {
    content  = file("${path.module}/../src/scraper.py")
    filename = "scraper.py"
  }
}

resource "aws_iam_role" "lambda_exec_role" {
  name = "${var.project_name}-lambda-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action    = "sts:AssumeRole"
      Effect    = "Allow"
      Principal = { Service = "lambda.amazonaws.com" }
    }]
  })
}

resource "aws_iam_policy" "lambda_policy" {
  name = "${var.project_name}-lambda-policy"

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [
        {
          Effect   = "Allow"
          Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
          Resource = "${aws_cloudwatch_log_group.lambda_logs.arn}:*"
        },
        {
          Effect   = "Allow"
          Action   = ["dynamodb:GetItem", "dynamodb:PutItem"]
          Resource = aws_dynamodb_table.state_table.arn
        },
        {
          Effect   = "Allow"
          Action   = "sns:Publish"
          Resource = aws_sns_topic.alerts.arn
        }
      ],
      length(local.ssm_param_arns) > 0 ? [
        {
          Effect   = "Allow"
          Action   = ["ssm:GetParameter"]
          Resource = local.ssm_param_arns
        }
      ] : []
    )
  })
}

resource "aws_iam_role_policy_attachment" "lambda_attach" {
  role       = aws_iam_role.lambda_exec_role.name
  policy_arn = aws_iam_policy.lambda_policy.arn
}

resource "aws_lambda_function" "reporter" {
  function_name    = "${var.project_name}-reporter"
  role             = aws_iam_role.lambda_exec_role.arn
  handler          = "index.lambda_handler"
  runtime          = "python3.12"
  filename         = data.archive_file.lambda_zip.output_path
  source_code_hash = data.archive_file.lambda_zip.output_base64sha256
  timeout          = 60
  memory_size      = 256
  layers           = [aws_lambda_layer_version.python_deps.arn]

  environment {
    variables = local.lambda_env_vars
  }

  depends_on = [aws_cloudwatch_log_group.lambda_logs]
}

# 7. EventBridge Scheduler
resource "aws_iam_role" "scheduler_role" {
  name = "${var.project_name}-scheduler-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Action    = "sts:AssumeRole"
      Effect    = "Allow"
      Principal = { Service = "scheduler.amazonaws.com" }
    }]
  })
}

resource "aws_iam_policy" "scheduler_invoke_lambda" {
  name = "${var.project_name}-scheduler-policy"

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "lambda:InvokeFunction"
      Resource = aws_lambda_function.reporter.arn
    }]
  })
}

resource "aws_iam_role_policy_attachment" "scheduler_attach" {
  role       = aws_iam_role.scheduler_role.name
  policy_arn = aws_iam_policy.scheduler_invoke_lambda.arn
}

resource "aws_scheduler_schedule" "business_hours_schedule" {
  name       = "${var.project_name}-schedule"
  group_name = "default"

  flexible_time_window {
    mode = "OFF"
  }

  # Every 2 hours: 9am, 11am, 1pm, 3pm, 5pm Monday-Friday
  schedule_expression          = "cron(0 9,11,13,15,17 ? * MON-FRI *)"
  schedule_expression_timezone = var.schedule_timezone

  target {
    arn      = aws_lambda_function.reporter.arn
    role_arn = aws_iam_role.scheduler_role.arn

    retry_policy {
      maximum_retry_attempts       = 0
      maximum_event_age_in_seconds = 60
    }
  }
}

# 8. Zero-Spend Cost Budget Alert ($0.01 / ~0.01€ cap)
resource "aws_budgets_budget" "zero_spend_budget" {
  name         = "${var.project_name}-budget-cap"
  budget_type  = "COST"
  limit_amount = "0.01"
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  # Alert immediately when actual spend exceeds $0.01
  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 100
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = [var.notification_email]
  }

  # Alert immediately if forecasted spend exceeds $0.01
  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 100
    threshold_type             = "PERCENTAGE"
    notification_type          = "FORECASTED"
    subscriber_email_addresses = [var.notification_email]
  }
}
