# Notenscraper (DHBW Dualis Grade Monitor)

An automated, serverless pipeline that monitors DHBW Dualis for grade changes, calculates semantic diffs against previous snapshots in DynamoDB, and sends readable email alerts via AWS SNS.

---

## Architecture Overview

```text
EventBridge Scheduler (no retries)
       │ (Every 2h Mon-Fri)
       ▼
  AWS Lambda ──(Scrapes)──► DHBW Dualis Portal
       │
       ├── Optional ────────► AWS SSM Parameter Store (SecureString credentials)
       ├── Reads/Writes ────► AWS DynamoDB (Grade snapshot storage)
       └── On Diff ─────────► AWS SNS Topic ──► Email Alert Subscriber
```

* **AWS Lambda (`src/index.py` + `src/scraper.py`)**: Executes the hardened Dualis scraper (retries with backoff, thread-safe sessions, HTTP status verification, fail-fast detail fetches), compares semantically with the last checkpoint in DynamoDB, and sends prioritized readable change summaries plus raw diffs on changes (60s timeout, 256 MB memory).
* **AWS DynamoDB**: Stores the latest grades report (`id = "latest_report"`) for stateful diffing across invocations (fixed at 1 RCU / 1 WCU Always Free).
* **AWS SNS**: Delivers formatted change summary and unified diff alerts (truncated safely below the 256 KB SNS limit).
* **EventBridge Scheduler**: Triggers the Lambda during business hours (`cron(0 9,11,13,15,17 ? * MON-FRI *)` in `Europe/Berlin`) with `maximum_retry_attempts = 0` to prevent Dualis account lockouts on expired passwords.
* **AWS Budgets ($0.01 Cap)**: Active monthly cost budget that immediately emails alerts if actual or forecasted spend exceeds $0.01.
* **OpenTofu (>= 1.10) & GitHub Actions**: Infrastructure-as-Code with native S3 state locking (`use_lockfile = true`), server-side encryption, a secret-free CI `test` job (`ruff`, `unittest`, `tofu fmt`/`validate`), and keyless least-privilege AWS OIDC deployment.

---

## Free Tier & Zero-Spend Cost Protection

This architecture is designed to remain **100% free** within AWS Always-Free allowances:

| Component | Architecture Setting | AWS Free Tier Allowance | Monthly Cost |
| :--- | :--- | :--- | :--- |
| **DynamoDB** | 1 RCU / 1 WCU Provisioned | 25 RCU / 25 WCU Always Free | **0.00 €** |
| **Lambda** | 256 MB, ~110 runs/mo, 60s timeout | 1,000,000 invocations + 1.6M GB-s/mo | **0.00 €** |
| **SNS** | Diff notification emails | 1,000 emails/mo Always Free | **0.00 €** |
| **EventBridge** | 5 invocations / weekday, 0 retries | 14,000,000 events/mo Always Free | **0.00 €** |
| **SSM Parameter Store** | Standard tier (optional credentials) | 10,000 Standard parameters Always Free | **0.00 €** |
| **CloudWatch** | 14-day log retention | 5 GB ingestion / storage Always Free | **0.00 €** |
| **AWS Budgets** | $0.01 hard alert threshold | 2 Free Budgets per account | **0.00 €** |

---

## Prerequisites

* AWS Account with administrative access (for one-time bootstrap only).
* GitHub repository (`owner/repo`).
* Dualis credentials (username & password).
* OpenTofu (`>= 1.10`) installed locally (for bootstrap and native S3 state locking).

---

## Setup & Deployment

### 1. One-Time AWS Bootstrap (Least-Privilege OIDC & Hardened State Bucket)

From the project root:

```bash
cd bootstrap
tofu init
tofu apply \
  -var="github_repo=<owner>/<repo>" \
  -var="github_owner_id=<numeric-owner-id>" \
  -var="github_repo_id=<numeric-repo-id>"
```

Outputs provided:
* `role_arn`: Least-privilege IAM Role ARN for GitHub Actions OIDC (`arn:aws:iam::<account-id>:role/github-actions-infra-deployer`).
* `state_bucket_name`: Encrypted, private, TLS-enforced S3 bucket created for OpenTofu remote state and native `.tflock` locking.

> [!NOTE]
> Supplying `github_owner_id` and `github_repo_id` (from `gh api repos/<owner>/<repo> --jq '{owner_id: .owner.id, repo_id: .id}'`) locks the OIDC trust policy to exact `StringEquals` matching on `refs/heads/main`. Without them, the policy still pins literal `@` characters and `refs/heads/main` to prevent prefix spoofing.

---

### 2. Configure GitHub Actions Secrets & Variables

In your repository on GitHub (**Settings > Secrets and variables > Actions**):

#### Repository Variables (**Variables tab**)
| Name | Description | Example |
| :--- | :--- | :--- |
| `AWS_ROLE_ARN` | IAM Role ARN from bootstrap | `arn:aws:iam::123456789012:role/github-actions-infra-deployer` |
| `STATE_BUCKET_NAME` | S3 bucket name from bootstrap | `tofu-state-owner-repo-xxxx` |
| `NOTIFICATION_EMAIL` | Email address for change alerts | `alerts@example.com` |
| `SCRAPER_USERNAME` | Dualis login username (fallback if SSM not set) | `s123456` |
| `SCRAPER_USERNAME_SSM_PARAM` | *(Optional)* SSM parameter name for username | `/json-change-monitor/dualis_username` |
| `SCRAPER_PASSWORD_SSM_PARAM` | *(Optional)* SSM SecureString name for password | `/json-change-monitor/dualis_password` |

#### Repository Secrets (**Secrets tab**)
| Name | Description |
| :--- | :--- |
| `SCRAPER_PASSWORD` | Dualis login password (fallback if `SCRAPER_PASSWORD_SSM_PARAM` is not set) |

#### Optional: Migrate Credentials Out of Terraform State (Recommended)

To avoid storing `SCRAPER_USERNAME` / `SCRAPER_PASSWORD` in OpenTofu state or Lambda environment variables, create Standard-tier SSM parameters (free):

```bash
aws ssm put-parameter --region eu-central-1 --name "/json-change-monitor/dualis_username" --type "String" --value "<your-username>"
aws ssm put-parameter --region eu-central-1 --name "/json-change-monitor/dualis_password" --type "SecureString" --value "<your-password>"
```

Then set `SCRAPER_USERNAME_SSM_PARAM` and `SCRAPER_PASSWORD_SSM_PARAM` in GitHub Actions Variables and remove `SCRAPER_USERNAME` / `SCRAPER_PASSWORD`.

---

### 3. Deploy via GitHub Actions

Push changes to `main` (or run **Actions > Deploy Infrastructure > Run workflow**):

* The **`test` job** runs on every push and PR without AWS credentials (`ruff check`, `unittest`, `tofu fmt -check`, and `tofu validate`).
* The **`deploy` job** runs on pushes to `main` only when `src/`, `infra/`, or `.github/workflows/deploy.yml` changes (or on manual `workflow_dispatch`). It builds a deterministic Python 3.12 Lambda layer from pinned `src/requirements.txt` and applies OpenTofu changes with S3 state locking.

---

### 4. Confirm SNS Subscription

After the first deployment:
1. Open the inbox of the email configured in `NOTIFICATION_EMAIL`.
2. Open the confirmation email from **AWS Notifications**.
3. Click **Confirm subscription**.

---

### 5. Manual Smoke Test

```bash
aws lambda invoke \
  --function-name json-change-monitor-reporter \
  --region eu-central-1 \
  response.json && cat response.json
```

* **Run 1:** Returns `"initial_run_recorded"` (snapshots initial grades in DynamoDB).
* **Run 2:** Returns `"unchanged"` (no semantic grade changes).
* **When grades change:** Returns `"diff_detected"` and sends an SNS alert email with a prioritized readable summary and unified diff.

---

## Local Development & Testing

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt

# Run unit tests (does not require boto3 or AWS access)
python3 -m unittest discover -s tests -v

# Run scraper locally (reads SCRAPER_USERNAME and SCRAPER_PASSWORD from env or .env)
python3 src/scraper.py
```
