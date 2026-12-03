# Runbook — daily batch forecast and what-if API (T7)

2026-10-20. AWS account <AWS_ACCOUNT_ID>, region ap-southeast-2 (Sydney). Commands run from `pal_code/`.

## Owner and access

| Role | Person | Access today |
|---|---|---|
| Owner | JIANG JUNXI | AWS CLI as IAM user `<iam-user>`; local MySQL; this repository |
| Backup operator | Teammate | local path (Docker + local MySQL or parquet) from this runbook; **AWS access still to be given** (own IAM user or console role — owner to arrange; do not share `<iam-user>`'s key) |

Credentials: never in the repository, image or logs. Local database password only in `pal_code/.env`
(written by the operator with `read -s`; git- and docker-ignored). In AWS the batch task gets the database
user and password from the RDS-managed secret (Secrets Manager, rotated every 7 days) through the task
definition; the API needs no credentials.

## Schedule

- EventBridge Scheduler `pal-t7-daily-batch`: every day **06:00 Asia/Singapore**, starts ECS Fargate task
  `pal-t7-batch` in cluster `pal-t7`. Writes `fact_forecast` on RDS: 28,512 rows, `fold = -1`, run
  `xgb_20261016_214216` (the old rows of that run are deleted in the same transaction, so a rerun is safe).
- Runtime on Fargate: 98–138 s (2026-10-20). Disable the schedule after the report is submitted on 27 Oct (run guide step 13).

## Daily check (2 minutes)

1. Last task: ECS console → cluster `pal-t7` → Tasks → Stopped, or
   `aws ecs list-tasks --cluster pal-t7 --family pal-t7-batch --desired-status STOPPED`; exit code 0.
2. Log line: CloudWatch `/ecs/pal-t7`, stream `batch/batch/<task id>`, or
   `aws s3 ls s3://pal-t7-batch-logs-<AWS_ACCOUNT_ID>/batch-logs/` → `"status": "ok"`, `"rows_written": 28512`, `"fallback": false`.
3. Thresholds in `reports/monitoring.md` §1.

## Failure handling

| Symptom | Meaning | Action |
|---|---|---|
| `"fallback": true`, `model_name` `seasonal_naive(fallback)` | xgb failed twice inside the job; the benchmark wrote the day's rows under run `seasonal_naive_20261016_214156` | read `primary_errors` in the log; fix; rerun (step 12 of the run guide) |
| `status` failed, `data-quality gate failed` | warehouse counts differ from `config.yaml data.expected_*` | nothing written; ask T2 to check the load; rerun after the fix |
| `RegistryError` | model files, feature-set version or feature names differ from the manifest | do not bypass; restore the files listed in `models/*/manifest.json` (md5) |
| task exit ≠ 0 before any log line (`CannotPullContainerError`, `ResourceInitializationError`) | image pull or secret read failed | check the task's stopped reason; roles `pal-t7-task-execution-role`; rerun |
| database connection timeout | security group / network | RDS admits 3306 only from `pal-t7-task-sg` and the owner's laptop IP; from a new laptop IP add a rule to `pal-rds-sg` first |
| AWS unavailable or account blocked | — | **local fallback** below |

## Local fallback (no AWS needed)

1. `docker build --platform linux/arm64 -t pal-t7-serve:local .` (or use the existing image).
2. With the local warehouse: write `.env` (run guide step 10), then
   `docker run --rm --env-file .env -e DB_HOST=host.docker.internal pal-t7-serve:local` → 28,512 rows in local `fact_forecast`.
3. Without any database: `docker run --rm pal-t7-serve:local python -m src.serve.batch_job --source parquet --dry-run` (forecasts computed and checked, nothing written).
4. API: `docker run -d --name t7-api -p 8080:8080 pal-t7-serve:local uvicorn src.serve.api:app --host 0.0.0.0 --port 8080`, then `curl http://127.0.0.1:8080/health`; stop with `docker rm -f t7-api`.

## What-if API in the cloud (demo only)

- Start: `aws ecs update-service --cluster pal-t7 --service pal-t7-api --desired-count 1`; wait ~1 min; public IP in the ECS console (task → Networking).
- Port **8080**, open only to the presenter's IP in `pal-t7-api-sg`; add the IP of a new location before the demo.
- Warm up with `curl http://<ip>:8080/health` (first call after idle can take ~1 s).
- Stop right after: `--desired-count 0`.

## Logs and retention

| What | Where | Kept |
|---|---|---|
| Batch log line | CloudWatch `/ecs/pal-t7` (`batch/…`); S3 `pal-t7-batch-logs-<AWS_ACCOUNT_ID>/batch-logs/` | 7 days; until the bucket is deleted |
| API access log | CloudWatch `/ecs/pal-t7` (`api/…`) | 7 days |
| Local runs | `reports/serve/batch_<UTC>Z.log` | in the repository |
| Monitoring tables | `python -m src.serve.monitor` → `reports/serve/monitor_*.csv` | in the repository |

## Access control (AWS)

- `pal-t7-task-execution-role`: pull the image, write task logs, read the one RDS secret.
- `pal-t7-task-role`: `s3:PutObject` on `batch-logs/*` only.
- `pal-t7-scheduler-role`: run task family `pal-t7-batch` in cluster `pal-t7`, pass the two roles above.
- Security groups: `pal-t7-task-sg` (no inbound), `pal-t7-api-sg` (8080 from the presenter's IP), `pal-rds-sg` (3306 from `pal-t7-task-sg` and the owner's IP).
- `<iam-user>` has AdministratorAccess for the project: narrow or delete after the course (run guide step 13).
