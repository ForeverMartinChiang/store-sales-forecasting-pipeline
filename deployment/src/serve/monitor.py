"""Monitoring report for the deployed model (rubric 7.6), one table per layer of DSD3 p13
(data quality, system health, model performance, business outcomes).

    python -m src.serve.monitor                  # all four tables, CSVs in reports/serve/monitor_*.csv

1  Model performance: RMSLE of the model and of the benchmark (`swd_mean4`, seasonal naive) and the gain,
   per regular fold R1-R4 and per demand class, from the saved backtest files; must equal the leaderboard.
2  Input drift (Proposal p4 "input-drift checks", implemented with PSI): PSI of six inputs between the
   deployed model's training rows (fold origin 2017-07-31) and (a) the R4 window, where the model is known
   to beat the benchmark, (b) the latest 16 days (origin 2017-08-16). Bins: deciles of the training values
   (unique edges, open-ended first/last bin), plus one bin for missing values; empty bins get 1e-6.
   PSI needs spread inside a window: `oil_last` has one value per origin (national series), so its PSI is
   huge by construction (also on R4, where the model did best); for it the check is the percentile of the
   latest value within the training values.
3  Business outcome: ordering cost of the 16-day order (sum of the daily q10 / q50 / q90, stock on hand 0)
   against the current rule's 16-day order (sum of `swd_mean4`), per fold and cost ratio. It reuses the
   business block's own function (src.business.replenish.orders_for_series), so the savings equal the
   orders files and the deck (e.g. R4 at 1:1: 4.2 %).
4  System health: every batch log line in reports/serve and reports/serve/aws.

Production forecasts (2017-08-16..31, the Kaggle test period) have no actuals, so layer 1 and 3 can only be
shown on the backtest; in production the score needs y_true back-filled 16 days after the origin.
`fact_forecast` stores no benchmark column: the benchmark is recomputed from `build_features` (`swd_mean4`).
"""
from __future__ import annotations

import json
import warnings
from pathlib import Path

import numpy as np
import pandas as pd

from src.common import PAL_ROOT, ensure_dir, load_config
from src.business.replenish import orders_for_series
from src.eval.metrics import score_by, score_frame
from src.features.build import build_features, build_training_set
from src.run_backtest import load_panel

RUN_ID = "xgb_20261016_214216"
REGULAR = {1: "R1", 2: "R2", 3: "R3", 4: "R4"}
TRAIN_ORIGIN = "2017-07-31"          # deployed model = fold_4 (manifest fold_origin)
LATEST_ORIGIN = "2017-08-16"
DRIFT_FEATURES = ["onpromotion", "oil_last", "trans_mean_7", "trans_mean_28", "lag_16", "roll_mean_28"]
EPS = 1e-6
OUT = PAL_ROOT / "reports" / "serve"


def performance(cfg: dict) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    folds, classes, business = [], [], []
    for k, name in REGULAR.items():
        p = pd.read_parquet(Path(cfg["paths"]["preds"]) / "xgb" / RUN_ID / f"fold_{k}.parquet")
        s = score_frame(p, cfg)
        folds.append({"fold": name, "n_rows": s["n_rows"], "rmsle_model": s["rmsle"],
                      "rmsle_benchmark": s["rmsle_benchmark"], "gain": s["gain_vs_benchmark"]})
        business.append(order_cost_16d(p, cfg, name))
        c = score_by(p, "demand_class", cfg)
        c.insert(0, "fold", name)
        classes.append(c[["fold", "demand_class", "n_rows", "rmsle", "rmsle_benchmark", "gain_vs_benchmark"]])
    f = pd.DataFrame(folds)
    mean = {"fold": "R1-R4 mean", "n_rows": int(f.n_rows.sum()), "rmsle_model": f.rmsle_model.mean(),
            "rmsle_benchmark": f.rmsle_benchmark.mean()}
    mean["gain"] = 1 - mean["rmsle_model"] / mean["rmsle_benchmark"]
    f = pd.concat([f, pd.DataFrame([mean])], ignore_index=True)
    return f, pd.concat(classes, ignore_index=True), pd.concat(business, ignore_index=True)


def order_cost_16d(p: pd.DataFrame, cfg: dict, name: str) -> pd.DataFrame:
    """Chain-level ordering cost of the 16-day orders in one window, quantile order vs the current rule."""
    d = p[(p["is_available"] == 1) & p["y_true"].notna()]
    parts = [orders_for_series(g, cfg) for _, g in d.groupby(["store_nbr", "family"])]
    t = pd.concat(parts, ignore_index=True).groupby(["scenario", "order_rule"])["newsvendor_cost"].sum().unstack()
    out = pd.DataFrame({"fold": name, "scenario": t.index, "cost_quantile_order": t["quantile"].to_numpy(),
                        "cost_current_rule": t["benchmark"].to_numpy()})
    out["saving"] = 1 - out["cost_quantile_order"] / out["cost_current_rule"]
    return out


def psi(reference: pd.Series, current: pd.Series) -> float:
    ref, cur = reference.to_numpy("float64"), current.to_numpy("float64")
    edges = np.unique(np.nanquantile(ref, np.linspace(0.1, 0.9, 9)))
    def shares(x):
        miss = np.isnan(x)
        idx = np.searchsorted(edges, x[~miss], side="left")          # bins (-inf, e1], (e1, e2], ..., (ek, inf)
        counts = np.bincount(idx, minlength=len(edges) + 1).astype(float)
        counts = np.append(counts, miss.sum())
        return np.maximum(counts / max(len(x), 1), EPS)
    p, q = shares(ref), shares(cur)
    return float(np.sum((q - p) * np.log(q / p)))


def drift(cfg: dict) -> pd.DataFrame:
    panel = load_panel(cfg)
    train = build_training_set(panel, TRAIN_ORIGIN, cfg)
    r4 = build_features(panel, TRAIN_ORIGIN, cfg)
    latest = build_features(panel, LATEST_ORIGIN, cfg)
    rows = []
    for c in DRIFT_FEATURES:
        ref = train[c].dropna().to_numpy()
        rows.append({"feature": c, "psi_R4_window": psi(train[c], r4[c]), "psi_latest_16_days": psi(train[c], latest[c]),
                     "distinct_latest": int(latest[c].nunique()),
                     "latest_median_pctile_in_train": float((ref <= latest[c].median()).mean()),
                     "train_mean": float(train[c].mean()), "latest_mean": float(latest[c].mean()),
                     "train_missing": float(train[c].isna().mean()), "latest_missing": float(latest[c].isna().mean())})
    out = pd.DataFrame(rows)
    out.attrs["rows"] = {"train": len(train), "R4": len(r4), "latest": len(latest)}
    return out


def system_health() -> pd.DataFrame:
    rows = []
    for f in sorted(OUT.glob("batch_*.log")) + sorted((OUT / "aws").glob("batch_*.log")):
        d = json.loads(f.read_text(encoding="utf-8").splitlines()[0])
        rows.append({"log": str(f.relative_to(OUT)), "where": "aws" if f.parent.name == "aws" else "local",
                     "status": d.get("status"), "source": d.get("source"), "target": d.get("target"),
                     "dry_run": d.get("dry_run"), "origin": d.get("origin"), "rows_written": d.get("rows_written"),
                     "runtime_s": d.get("runtime_s"), "fallback": d.get("fallback"),
                     "crossings": d.get("quantile_crossings_raw")})
    return pd.DataFrame(rows)


def main() -> int:
    warnings.filterwarnings("ignore", message="Mean of empty slice", category=RuntimeWarning)   # stores without transactions in a window
    cfg = load_config(preset="full")
    pd.set_option("display.width", 200)
    ensure_dir(OUT)
    f, c, b = performance(cfg)
    d = drift(cfg)
    h = system_health()
    for name, df in (("performance_folds", f), ("performance_demand_class", c), ("business", b), ("drift_psi", d),
                     ("system_health", h)):
        df.to_csv(OUT / f"monitor_{name}.csv", index=False)

    print(f"Table 1 - model performance, run {RUN_ID} (backtest files; leaderboard: rmsle_regular, gain_regular)")
    print(f.round(5).to_string(index=False))
    print("\nTable 1b - by demand class (gain = 1 - RMSLE model / RMSLE benchmark)")
    print(c.pivot(index="demand_class", columns="fold", values="gain_vs_benchmark").round(4).to_string())
    print(f"\nTable 2 - input drift, PSI vs the deployed model's training rows {d.attrs['rows']}")
    print(d.round(4).to_string(index=False))
    print("\nTable 3 - business outcome, cost of the 16-day order vs the current rule's 16-day order (saving per window)")
    print(b.pivot(index="scenario", columns="fold", values="saving").round(4).to_string())
    print("\nTable 4 - system health, batch log lines")
    print(h.to_string(index=False) if len(h) else "(no batch logs)")
    print(f"\nCSV files: reports/serve/monitor_*.csv")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
