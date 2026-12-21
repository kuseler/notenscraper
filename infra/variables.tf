variable "aws_region" {
  type        = string
  default     = "eu-central-1"
  description = "AWS deployment region."
}

variable "project_name" {
  type        = string
  default     = "json-change-monitor"
  description = "Prefix for all resource names."
}

variable "notification_email" {
  type        = string
  description = "Destination email for SNS change alerts."
}

variable "schedule_timezone" {
  type        = string
  default     = "Europe/Berlin"
  description = "IANA timezone for business hours (e.g., America/Chicago, Europe/London)."
}

variable "scraper_username" {
  type        = string
  default     = null
  sensitive   = true
  description = "Username for target site scraper (fallback when scraper_username_ssm_param is not set)."
}

variable "scraper_password" {
  type        = string
  default     = null
  sensitive   = true
  description = "Password for target site scraper (fallback when scraper_password_ssm_param is not set)."
}

variable "scraper_username_ssm_param" {
  type        = string
  default     = null
  description = "Optional SSM Parameter Store name containing the scraper username (e.g., /json-change-monitor/dualis_username)."
}

variable "scraper_password_ssm_param" {
  type        = string
  default     = null
  description = "Optional SSM Parameter Store SecureString name containing the scraper password (e.g., /json-change-monitor/dualis_password)."
}
