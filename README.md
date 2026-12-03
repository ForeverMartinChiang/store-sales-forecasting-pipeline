# Store-Level Demand Forecasting: Data Warehouse and Cloud Deployment

End-to-end pipeline for 16-day demand forecasts across 1,782 store–product-family series (54 stores × 33 families) of the Corporación Favorita grocery chain in Ecuador. This was a group project for the NUS ISS *Predictive Analytics Lifecycle* course (Sep–Oct 2026).

**My scope:** I built the **MySQL data warehouse and Python ETL** (`warehouse/`) and the **automated daily batch forecasting on AWS** (`deployment/`). The forecasting models were built and selected by the team and are not included in this repository.

![Pipeline flowchart](docs/pipeline_flowchart.png)

## Highlights

| | |
|---|---|
| Warehouse | MySQL 8.0 star/snowflake schema: 11 tables, 14 foreign keys |
| Data quality | 21 SQL checks after every load, all passing ([results](warehouse/results/warehouse_checks/result_1.csv)) |
| Modelling extract | 1,463,022 rows × 19 columns, produced by one SQL query and checked row by row against the team's data contract |
| Daily batch | EventBridge Scheduler → ECS Fargate, 06:00 SGT; writes 28,512 forecast rows (1,782 series × 16 days) to Amazon RDS in about 2 minutes |
| What-if API | FastAPI on ECS: 16-day forecast with q10 / q50 / q90 and order quantities for three cost scenarios |
| Model in production | Team-selected XGBoost: mean RMSLE 0.386 vs 0.461 for the seasonal-naive benchmark across four backtest windows ([monitoring output](deployment/results/monitor_performance_folds.csv)) |

## 1. Data warehouse (`warehouse/`)

**Source data.** The six CSV files of the Kaggle competition [Store Sales – Time Series Forecasting](https://www.kaggle.com/competitions/store-sales-time-series-forecasting): `train`, `test`, `stores`, `oil`, `holidays_events`, `transactions`. They are not redistributed here; download them into `warehouse/data/raw/`.

**Schema** ([DDL](warehouse/sql/01_ddl.sql), [diagrams](warehouse/data_model/)):

- Facts: `fact_sales` (store × family × day), `fact_transactions` (store × day), `fact_oil` (day), `fact_forecast` (forecast write-back)
- Dimensions: `dim_date`, `dim_store`, `dim_family`, `dim_locale`, `dim_holiday`
- `bridge_store_locale` maps national, regional and local holidays to the stores they apply to, which avoids a fan trap when one date has several holidays
- `etl_load_log` records rows read and loaded per table for each ETL run

**Design choices:**

- Sales are stored as `DECIMAL(19,7)`, not float, so totals match the source to the cent (1,073,644,952.20 across all 3,000,888 training rows).
- Full and incremental loads. Incremental loads use `INSERT ... ON DUPLICATE KEY UPDATE` on natural keys, so rerunning a window does not duplicate rows. Each batch runs in one transaction.
- Dimensions are upserted rather than truncated, so surrogate keys stay stable and older forecasts keep their links.
- Credentials are read from `local_db.cnf` or the `MYSQL_PWD` environment variable and never go into code.

**Data quality.** [`99_checks.sql`](warehouse/sql/99_checks.sql) checks row counts, the 1,782 × 16 test grid, foreign-key orphans, holiday coverage and sales totals against reference values. All 21 checks pass.

**Run it** (MySQL 8.0, Python 3.12):

```bash
cd warehouse
pip install -r requirements.txt
cp local_db.cnf.example local_db.cnf                      # fill in your local MySQL user and password
python scripts/init_database.py                           # creates store_sales_dw from sql/01_ddl.sql
python -m src.etl.load_dw --mode full                     # loads the six CSVs from data/raw/
python -m src.etl.run_sql sql/02_views.sql
python -m src.etl.run_sql sql/99_checks.sql --csv-dir results/warehouse_checks
python -m src.etl.extract_modelling                       # writes data/interim/modelling.parquet
```

## 2. Cloud deployment (`deployment/`)

One Docker image (Python 3.12, non-root user) serves two commands: the daily batch job and the what-if API.

**Daily batch job** ([`batch_job.py`](deployment/src/serve/batch_job.py)):

1. EventBridge Scheduler starts an ECS Fargate task every day at 06:00 Singapore time.
2. A model registry check compares the model files, feature-set version and feature names with an MD5 manifest ([`registry.py`](deployment/src/serve/registry.py)).
3. A data-quality gate compares warehouse counts with expected values before anything is written.
4. The job reads the warehouse extract from Amazon RDS (MySQL), builds features and forecasts with XGBoost (y_pred, q10, q50, q90). If XGBoost fails twice, it falls back to the seasonal-naive benchmark.
5. It writes 28,512 rows to `fact_forecast` in one transaction, replacing that run's earlier rows, so a rerun is safe.
6. A one-line JSON log goes to CloudWatch and S3. The database password comes from AWS Secrets Manager at run time.

**What-if API** ([`api.py`](deployment/src/serve/api.py)): `GET /health` and `POST /api/v1/favorita/forecast`. For one store and family it returns the 16-day forecast with quantiles and order quantities for three under-/over-stock cost ratios (1:9, 1:1 and 9:1, ordering at q10, q50 and q90). Invalid input returns 422. Example: [request](deployment/docs/api_example_request_44_PRODUCE_plan.json), [response](deployment/docs/api_example_response_44_PRODUCE_plan.json).

**Monitoring** ([`monitor.py`](deployment/src/serve/monitor.py), [plan](deployment/docs/monitoring.md)): RMSLE against the benchmark per backtest window, PSI drift on model inputs, newsvendor cost comparison, and a table of batch-run health. Operating steps are in the [runbook](deployment/docs/runbook.md).

**Access control:** a separate least-privilege IAM role for task execution, the task itself and the scheduler. The database only accepts connections from the batch task's security group and the operator's IP address.

| ECS batch task | EventBridge schedule |
|---|---|
| ![ECS](docs/evidence/ecs_batch_task_running.png) | ![EventBridge](docs/evidence/eventbridge_daily_schedule.png) |
| **CloudWatch log line** | **What-if API in the cloud** |
| ![CloudWatch](docs/evidence/cloudwatch_batch_log.png) | ![Swagger](docs/evidence/swagger_cloud_forecast.png) |

The batch job and API import the team's feature and model package (`src.features`, `src.models`, `src.common`, `config/`), which is not included here, so `deployment/` is shared for review rather than as a standalone runnable package.

## Repository layout

```
docs/                pipeline flowchart and redacted deployment screenshots
warehouse/           DDL, views, data-quality checks, OLAP queries, Python ETL, data model diagrams, check results
deployment/          batch job, FastAPI app, model registry, monitoring, Dockerfile, runbook, monitoring outputs
```

## Notes

- Group project: Team Kent Lions (Group 2), NUS ISS. I owned the data warehouse and the cloud deployment; teammates built the features and models.
- AWS account identifiers, network IDs and IP addresses have been removed. The cloud resources were shut down after the course demo in October 2026.
