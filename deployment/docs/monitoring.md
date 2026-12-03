# Monitoring plan — deployed model `xgb_20261016_214216` (fold_4, R4)

T7, JIANG JUNXI, 2026-10-20. Layers from DSD3 p13 ("Continuous monitoring and improvement": data quality,
system health, model performance, business outcomes). The numbers come from `python -m src.serve.monitor`
(CSV files `reports/serve/monitor_*.csv`) and the batch logs; nothing is estimated.
Input-drift checks (Proposal p4) are implemented with PSI, a method the team chose; the 0.10 / 0.25 PSI bands
are the common industry convention, not course content.

**What can be measured today.** Production forecasts start 2017-08-16 (the Kaggle test period), which has no
actual sales, so model performance and business outcome are shown on the backtest windows R1–R4. In live use
the score of a forecast window is complete 16 days after its origin (the h = 16 actual arrives last); input
drift and system health need no actuals and are checked on every run.

## 1. Metrics, sources, thresholds, actions

| Layer | Metric | Source | Measured | Threshold | Action |
|---|---|---|---|---|---|
| Data quality | Reference counts of the modelling table (rows, series, test rows, sales total, … `data.expected_*`) | data-quality gate inside the batch job (`src.data.build_modelling_table.check`) | all equal on every run (gate_ok true; 1,463,022 rows) | any mismatch | job stops before scoring, nothing written; owner checks the warehouse load (T2) |
| Data quality | Input drift, PSI vs the model's training rows (1,222,947 rows), per-row inputs: `onpromotion`, `trans_mean_7`, `trans_mean_28`, `lag_16`, `roll_mean_28` | `monitor.py` Table 2 | R4 window (model gain 0.238): max 0.1424 (`trans_mean_28`); latest 16 days: max **0.2237** (`trans_mean_7`), others ≤ 0.0472 | watch 0.10–0.25; act > 0.25 | watch: note in the run log, look at the series behind it; act: retraining review (§2) |
| Data quality | National inputs with one value per origin (`oil_last`): PSI is not meaningful (R4: 12.62 with the best gain) | `monitor.py` Table 2 | latest value at the 64.8th percentile of training values | outside the 1st–99th percentile | retraining review (§2) |
| System health | Task outcome: exit code, `status`, `fallback` | ECS task (exit code), batch log line in CloudWatch `/ecs/pal-t7` and S3 `pal-t7-batch-logs-<AWS_ACCOUNT_ID>` | all cloud runs ok, fallback false | exit ≠ 0, status failed, or fallback true | rerun once (`aws ecs run-task …`, run guide step 12); if it fails again use the runbook |
| System health | Rows written | log `rows_written` | 28,512 every write | ≠ 1,782 × 16 = 28,512 | job already refuses to commit; check the gate and the key mapping |
| System health | Runtime | log `runtime_s` | AWS Fargate 98.14 s and 138.01 s | > 300 s | look at RDS load and the task's memory |
| System health | Raw quantile crossings | log `quantile_crossings_raw` | 0 on every run | > 0 | report the count; the team code sorts them, the database CHECK rejects unsorted rows |
| Model performance | RMSLE and gain vs the seasonal-naive benchmark (`swd_mean4`), per 16-day window | `monitor.py` Table 1 (backtest); live: y_true back-filled into `fact_forecast` after 16 days, benchmark recomputed with `build_features` (`fact_forecast` has no benchmark column) | gain R1 0.1463, R2 0.1273, R3 0.1198, R4 0.2379; mean RMSLE 0.38614 vs 0.46076 (= leaderboard) | gain < 0.10 (Proposal target BO2: RMSLE ≥ 10 % below the benchmark) | §2 |
| Model performance | Gain per demand class | `monitor.py` Table 1b | smooth 0.0895–0.1190; `insufficient` unstable (−0.2894 R3, 0.6446 R4; few rows) | smooth < 0.05 two windows running | look at the class; no retrain on `insufficient` alone |
| Business outcome | Ordering cost of the 16-day order (sum of the daily quantile, stock on hand 0) vs the current rule's 16-day order, per window and cost ratio; same function as the business block (`src.business.replenish.orders_for_series`) | `monitor.py` Table 3 | saving at 1:1 R1 0.43, R2 0.11, R3 0.07, R4 0.04; at 1:9 0.82 / 0.36 / 0.67 / 0.69; at 9:1 −0.32 / 0.41 / 0.28 / 0.44 (= orders files and deck) | saving < 0.10 two windows running, at the cost ratio in use | review the order rule with planners before retraining; at 1:1 this holds for R3–R4, so pilot before roll-out |

## 2. Retraining rule

Start a retraining review when **either** holds:
1. the gain is below **0.10** in **two consecutive** scored 16-day windows (backtest minimum so far 0.1198, R3), or
2. a per-row input has **PSI > 0.25**, or a national input lies outside the 1st–99th percentile of the training values.

Retraining is not automated (D-074: no full-history refit entry point). The review reruns the team's
backtest on the new data (`python -m src.run_backtest --model xgb --preset full --params config/params/xgb_best.yaml`),
checks the gate (`reports/leaderboard.csv`), then writes a new manifest (`jj_make_manifest.py`) and image;
the registry refuses to load the new model until its manifest matches.

## 3. Not done

- Live back-fill of `y_true` into `fact_forecast` and a scheduled `monitor.py` run (no actuals exist for the production window).
- Alerts (CloudWatch alarm or e-mail) on the thresholds above.
- Ageing experiment (model age 16 / 32 / 48 days with the fold_1 model on R2–R4): optional, not run.
