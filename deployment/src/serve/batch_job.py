"""Daily batch inference (rubric 7.3, D-075): warehouse -> 16-day forecast -> fact_forecast.

DSD2 p6 steps: Collect/Store = store_sales_dw; Trigger = this command (EventBridge in the cloud);
Preprocess = sql/03_extract_modelling.sql + the team's build_features; Score = the model named by
the manifest (src.serve.registry); Store = fact_forecast; Consume = order_qty / v_forecast_vs_actual.

    python -m src.serve.batch_job --source parquet --dry-run
    python -m src.serve.batch_job --source mysql --target local --env-file .env

Rows written: fold = -1, y_true NULL, cost_ratio '1:1', order_qty = q50 (y_pred on the fallback),
is_available from the features. Idempotent: one transaction deletes this run_id's fold = -1 rows
and inserts the new ones. On an xgb failure the job retries once, then uses the fallback the
manifest registers (model_name 'seasonal_naive(fallback)'). One JSON line per run goes to stdout
and reports/serve/batch_<UTC timestamp>Z.log, copied to S3 when LOG_S3_URI is set.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import time
import traceback
from pathlib import Path

import numpy as np
import pandas as pd
import xgboost as xgb

from src.common import PAL_ROOT, apply_subset, ensure_dir, load_config
from src.data.build_modelling_table import COLUMNS, check
from src.eval.schema import validate_pred_frame
from src.features.build import Panel, build_features
from src.serve.registry import Deployed, load_deployed, load_fallback, read_manifest

DEFAULT_MANIFEST = "models/xgb_20261016_214216/manifest.json"
EXTRACT_SQL = Path(__file__).with_name("sql") / "03_extract_modelling.sql"   # verbatim copy of T2's file
FLAGS = ["is_holiday_national", "is_holiday_regional", "is_holiday_local", "is_workday",
         "is_event", "is_available", "series_launched"]
HORIZON = 16
LOCAL_HOSTS = {"127.0.0.1", "localhost", "host.docker.internal"}
INSERT_SQL = ("INSERT INTO fact_forecast (run_id, model_name, fold, origin_date_key, target_date_key, store_key, "
              "family_key, h, y_pred, q10, q50, q90, y_true, is_available, order_qty, cost_ratio) "
              "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)")
DELETE_SQL = "DELETE FROM fact_forecast WHERE run_id = %s AND fold = -1"


class BatchError(RuntimeError):
    pass


# ----------------------------------------------------------------------------- connection

def load_env_file(path: str | None) -> None:
    """KEY=VALUE lines into os.environ (local runs; in Docker / ECS the variables come from the runtime)."""
    if not path:
        return
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v)


def connect(target: str):
    import mysql.connector
    missing = [k for k in ("DB_HOST", "DB_PORT", "DB_USER", "DB_NAME", "DB_PASSWORD") if not os.environ.get(k)]
    if missing:
        raise BatchError(f"missing environment variables {missing}")
    host = os.environ["DB_HOST"]
    is_rds = host.endswith(".rds.amazonaws.com")
    if (target == "rds") != is_rds or (target == "local" and host not in LOCAL_HOSTS):
        raise BatchError(f"--target {target} does not match DB_HOST {host!r}")     # never write to the wrong database
    return mysql.connector.connect(host=host, port=int(os.environ["DB_PORT"]), user=os.environ["DB_USER"],
                                   password=os.environ["DB_PASSWORD"], database=os.environ["DB_NAME"],
                                   connection_timeout=20)


# ----------------------------------------------------------------------------- 1. read

def normalize(df: pd.DataFrame) -> pd.DataFrame:
    """Same rules as T2's normalize() (PAL_Group2_T2_Final/src/etl/extract_modelling.py lines 19-28, md5
    b4e4133e12814b1df68bd2a1cfd6a9a2). Re-stated here because that module imports T2's own `src` package,
    which clashes with pal_code's `src`; equality with modelling.parquet is checked in the T7 work log."""
    df = df[COLUMNS].copy()
    df["date"] = pd.to_datetime(df["date"]).astype("datetime64[ns]")
    for c in ("sales", "dcoilwtico", "transactions"):
        df[c] = pd.to_numeric(df[c], errors="raise").astype("float64")
    for c in ("store_nbr", "onpromotion", "cluster"):
        df[c] = df[c].astype("int64")
    for c in FLAGS:
        df[c] = df[c].astype("int8")
    return df.sort_values(["store_nbr", "family", "date"]).reset_index(drop=True)


def read_mysql(cn) -> pd.DataFrame:
    cur = cn.cursor()
    cur.execute(EXTRACT_SQL.read_text(encoding="utf-8").strip().rstrip(";"))
    cols = [c[0] for c in cur.description]
    rows = cur.fetchall()
    cur.close()
    return normalize(pd.DataFrame.from_records(rows, columns=cols))


def read_table(source: str, cfg: dict, cn=None) -> pd.DataFrame:
    if source == "parquet":
        table = pd.read_parquet(cfg["paths"]["modelling_table"])
    else:
        table = read_mysql(cn)
    return apply_subset(table, cfg)


# ----------------------------------------------------------------------------- 4. score

def raw_quantile_crossings(dep: Deployed, horizon: pd.DataFrame) -> int:
    """Rows whose raw quantile-booster output is not q10 <= q50 <= q90, counted before make_pred_frame sorts
    them (src/eval/schema.py); reported, never repaired here. expm1 is monotone, so log space is enough."""
    if "quantile" not in dep.model.estimator:
        return 0
    q = np.asarray(dep.model.estimator["quantile"].predict(xgb.DMatrix(dep.model.encoder.transform(horizon))))
    return int(((q[:, 0] > q[:, 1]) | (q[:, 1] > q[:, 2])).sum())


def score(dep: Deployed, horizon: pd.DataFrame, cfg: dict) -> pd.DataFrame:
    return dep.module.predict(dep.model, horizon, cfg, run_id=dep.run_id, fold=-1)


def score_with_fallback(manifest: str, horizon: pd.DataFrame, cfg: dict, force_fallback: bool):
    """xgb (load + predict), one retry, then the registered fallback. Returns (preds, deployed, fallback, errors)."""
    errors = []
    for attempt in (1, 2):
        try:
            if force_fallback:
                raise BatchError("--force-fallback")
            dep = load_deployed(manifest, cfg)
            return score(dep, horizon, cfg), dep, False, errors
        except Exception as e:                                    # any failure on the primary path
            errors.append(f"attempt {attempt}: {type(e).__name__}: {e}")
            if force_fallback:
                break
    primary, _ = read_manifest(manifest)
    dep = load_fallback(primary, cfg)
    return score(dep, horizon, cfg), dep, True, errors


# ----------------------------------------------------------------------------- 5. self-check

def self_check(preds: pd.DataFrame, n_series: int, fallback: bool) -> dict:
    expected = n_series * HORIZON
    if len(preds) != expected:
        raise BatchError(f"{len(preds)} forecast rows, expected {expected}")
    validate_pred_frame(preds)
    q = preds[["q10", "q50", "q90"]]
    if fallback:
        if q.notna().any().any():
            raise BatchError("fallback rows carry quantiles")
    else:
        if q.isna().any().any():
            raise BatchError("missing quantiles on the xgb path")
        if not ((q["q10"] <= q["q50"]) & (q["q50"] <= q["q90"])).all():
            raise BatchError("quantiles cross after the team sort")
        if (q < 0).any().any():
            raise BatchError("negative quantile")
    if (preds["y_pred"] < 0).any():
        raise BatchError("negative y_pred")
    return {"rows": int(len(preds)), "y_pred_sum": round(float(preds["y_pred"].sum()), 3),
            "q50_sum": None if fallback else round(float(preds["q50"].sum()), 3)}


# ----------------------------------------------------------------------------- 6. store

def date_key(s: pd.Series) -> np.ndarray:
    return pd.to_datetime(s).dt.strftime("%Y%m%d").astype(int).to_numpy()


def to_rows(preds: pd.DataFrame, cn, fallback: bool) -> list[tuple]:
    cur = cn.cursor()
    cur.execute("SELECT store_nbr, store_key FROM dim_store")
    store_key = dict(cur.fetchall())
    cur.execute("SELECT family, family_key FROM dim_family")
    family_key = dict(cur.fetchall())
    cur.close()
    unknown = sorted(set(preds["store_nbr"]) - set(store_key)) + sorted(set(preds["family"]) - set(family_key))
    if unknown:
        raise BatchError(f"keys missing from the dimension tables: {unknown[:5]}")
    model_name = "seasonal_naive(fallback)" if fallback else preds["model_name"].iloc[0]
    order = preds["y_pred"] if fallback else preds["q50"]
    none_if_nan = lambda v: None if pd.isna(v) else float(v)
    return [(r.run_id, model_name, -1, int(ok), int(tk), int(store_key[r.store_nbr]), int(family_key[r.family]), int(r.h),
             float(r.y_pred), none_if_nan(r.q10), none_if_nan(r.q50), none_if_nan(r.q90), None,
             int(r.is_available), float(oq), "1:1")
            for r, ok, tk, oq in zip(preds.itertuples(index=False), date_key(preds["origin"]),
                                     date_key(preds["date"]), order)]


def write(cn, run_id: str, rows: list[tuple]) -> dict:
    """One transaction: delete this run_id's fold = -1 rows, insert the new ones, count them back."""
    if cn.in_transaction:                    # the extract / key lookups opened an implicit read transaction
        cn.commit()
    cur = cn.cursor()
    try:
        cn.start_transaction()
        cur.execute(DELETE_SQL, (run_id,))
        deleted = cur.rowcount
        for i in range(0, len(rows), 5000):
            cur.executemany(INSERT_SQL, rows[i:i + 5000])
        cur.execute("SELECT COUNT(*) FROM fact_forecast WHERE run_id = %s AND fold = -1", (run_id,))
        written = int(cur.fetchone()[0])
        if written != len(rows):
            raise BatchError(f"wrote {written} rows, expected {len(rows)}")
        cn.commit()
    except Exception:
        cn.rollback()
        raise
    finally:
        cur.close()
    return {"rows_deleted": int(deleted), "rows_written": written}


# ----------------------------------------------------------------------------- main

def default_origin(table: pd.DataFrame) -> pd.Timestamp:
    return pd.Timestamp(table.loc[table["sales"].notna(), "date"].max()) + pd.Timedelta(days=1)


def upload_log(path: Path, uri: str) -> str:
    """Copy the run log to s3://bucket/prefix/ (cloud runs; LOG_S3_URI set in the task definition)."""
    import boto3
    bucket, _, prefix = uri.removeprefix("s3://").partition("/")
    key = f"{prefix.rstrip('/')}/{path.name}" if prefix else path.name
    boto3.client("s3").upload_file(str(path), bucket, key)
    return f"s3://{bucket}/{key}"


def log_line(record: dict) -> None:
    out = ensure_dir(PAL_ROOT / "reports" / "serve") / f"batch_{dt.datetime.now(dt.timezone.utc):%Y%m%d_%H%M%S}Z.log"
    record["log_file"] = str(out.relative_to(PAL_ROOT))
    if os.environ.get("LOG_S3_URI"):
        record["log_s3"] = f"{os.environ['LOG_S3_URI'].rstrip('/')}/{out.name}"
    line = json.dumps(record, default=str)
    print(line, flush=True)
    out.write_text(line + "\n", encoding="utf-8")
    if os.environ.get("LOG_S3_URI"):
        try:
            upload_log(out, os.environ["LOG_S3_URI"])
        except Exception as e:                    # the forecast is already stored; report, do not fail the run
            print(json.dumps({"log_upload_error": f"{type(e).__name__}: {e}"}), file=sys.stderr, flush=True)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="T7 daily batch inference -> fact_forecast")
    ap.add_argument("--source", choices=["mysql", "parquet"], default="mysql")
    ap.add_argument("--origin", help="first forecast day (default: last date with sales + 1)")
    ap.add_argument("--manifest", default=DEFAULT_MANIFEST)
    ap.add_argument("--dry-run", action="store_true", help="compute and check, write nothing to the database")
    ap.add_argument("--target", choices=["local", "rds"], default="local")
    ap.add_argument("--env-file", help="KEY=VALUE file for DB_* (local runs only)")
    ap.add_argument("--save-preds", help="also write the forecast frame to this parquet (checks)")
    ap.add_argument("--force-fallback", action="store_true", help="skip xgb to exercise the fallback path")
    a = ap.parse_args(argv)

    t0 = time.time()
    rec = {"run_id": None, "model_name": None, "origin": None, "rows_read": 0, "rows_written": 0,
           "runtime_s": None, "source": a.source, "target": None if a.dry_run else a.target,
           "fallback": False, "dry_run": a.dry_run, "status": "failed"}
    cn = None
    try:
        load_env_file(a.env_file)
        cfg = load_config(preset="full")
        need_db = a.source == "mysql" or not a.dry_run
        cn = connect(a.target) if need_db else None

        table = read_table(a.source, cfg, cn)                                     # 1. read
        rec["rows_read"] = int(len(table))
        gate = check(table, cfg)                                                  # 2. data-quality gate
        rec["gate_ok"] = bool(gate["ok"])
        if not gate["ok"]:
            raise BatchError(f"data-quality gate failed: {gate['mismatches']}")

        origin = pd.Timestamp(a.origin) if a.origin else default_origin(table)
        rec["origin"] = origin.date().isoformat()
        if origin + pd.Timedelta(days=HORIZON - 1) > table["date"].max():
            raise BatchError(f"origin {rec['origin']}: the table ends {table['date'].max().date()}, "
                             f"16 days of promotion plan are needed")
        panel = Panel(table, cfg)
        horizon = build_features(panel, origin, cfg)                              # 3. features
        rec["feature_rows"] = int(len(horizon))

        preds, dep, fallback, errors = score_with_fallback(a.manifest, horizon, cfg, a.force_fallback)  # 4. score
        preds["y_true"] = np.nan                                                  # production rows: actuals unknown
        rec.update({"run_id": dep.run_id, "fallback": fallback,
                    "model_name": "seasonal_naive(fallback)" if fallback else dep.model_name})
        if errors:
            rec["primary_errors"] = errors
        rec["quantile_crossings_raw"] = None if fallback else raw_quantile_crossings(dep, horizon)
        rec.update(self_check(preds, panel.n_series, fallback))                   # 5. self-check

        if a.save_preds:
            ensure_dir(Path(a.save_preds).parent)
            preds.to_parquet(a.save_preds, index=False)
        if not a.dry_run:                                                         # 6. store
            rec.update(write(cn, dep.run_id, to_rows(preds, cn, fallback)))
        rec["status"] = "ok"
        return 0
    except Exception as e:
        rec["error"] = f"{type(e).__name__}: {e}"
        rec["traceback"] = traceback.format_exc(limit=3)
        return 1
    finally:
        if cn is not None:
            cn.close()
        rec["runtime_s"] = round(time.time() - t0, 2)
        log_line(rec)                                                             # 7. log


if __name__ == "__main__":
    sys.exit(main())
