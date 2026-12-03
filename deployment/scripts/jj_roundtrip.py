"""T7 round-trip check (rubric 7.2): reload the deployed model in the serving environment and
reproduce its saved backtest predictions.

Rebuilds the R4 horizon features with the team's own build_features, predicts with the saved
fold_4 boosters on CPU, and compares y_pred / q10 / q50 / q90 with
data/preds/xgb/<run_id>/fold_4.parquet (written on the training machine). The model was trained
on a GPU, so float-level differences are expected.

Pass rule (decided 2026-10-19, see docs/T7_worklog.md stage 1): the model predicts log1p(sales),
so the check is made in that space: max |log1p(new) - log1p(ref)| <= 1e-4 for all four columns,
the fold RMSLE (src.eval.metrics.score_frame) equals experiments.csv at 5 decimals, and the
carried-through columns are identical. Raw-unit relative differences are still reported; they
blow up on forecasts near 0 and are not the pass rule.

Run from pal_code/:  .venv/bin/python jj_roundtrip.py
Writes reports/serve/roundtrip_<run_id>_fold_<k>.json (read by the manifest).
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import platform
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd
import xgboost

from src.common import load_config, ensure_dir
from src.eval.metrics import score_frame
from src.features.build import build_features
from src.models import xgb as xgb_mod
from src.run_backtest import load_panel

RUN_ID = "xgb_20261016_214216"
FOLD = 4
KEYS = ["store_nbr", "family", "date"]
PRED_COLS = ["y_pred", "q10", "q50", "q90"]
EXACT_COLS = ["y_true", "is_available", "h"]          # inputs carried through from the features
LOG_TOL = 1e-4                                         # pass rule: max |log1p(new) - log1p(ref)|
STRICT_FLOOR = 1e-3                                    # strict relative diff only where |reference| >= this


def logged_fold_rmsle(cfg: dict, run_id: str, fold_name: str) -> float:
    log = pd.read_csv(cfg["paths"]["experiments_log"])
    row = log[log["run_id"] == run_id]
    if len(row) != 1:
        raise KeyError(f"{run_id}: expected one row in {cfg['paths']['experiments_log']}, found {len(row)}")
    return float(json.loads(row["rmsle_by_fold"].iloc[0])[fold_name])


def fold_entry(cfg: dict, fold: int) -> dict:
    with open(cfg["paths"]["folds_file"], encoding="utf-8") as f:
        folds = json.load(f)
    hit = [x for x in folds["folds"] if x["fold"] == fold]
    if not hit:
        raise KeyError(f"fold {fold} not in {cfg['paths']['folds_file']}")
    return {**hit[0], "folds_version": folds["version"]}


def compare(new: pd.DataFrame, ref: pd.DataFrame) -> dict:
    a = new.assign(date=pd.to_datetime(new["date"])).set_index(KEYS).sort_index()
    b = ref.assign(date=pd.to_datetime(ref["date"])).set_index(KEYS).sort_index()
    out = {"rows_new": int(len(a)), "rows_ref": int(len(b)),
           "keys_identical": bool(a.index.equals(b.index))}
    if not out["keys_identical"]:
        return out
    cols = {}
    for c in PRED_COLS:
        x, y = a[c].to_numpy("float64"), b[c].to_numpy("float64")
        d = np.abs(x - y)
        big = np.abs(y) >= STRICT_FLOOR
        cols[c] = {
            "max_log1p_diff": float(np.abs(np.log1p(x) - np.log1p(y)).max()),
            "max_abs_diff": float(d.max()),
            "max_rel_diff_strict": float((d[big] / np.abs(y[big])).max()) if big.any() else 0.0,
            "max_rel_diff_floor1": float((d / np.maximum(np.abs(y), 1.0)).max()),
            "rows_identical": int((d == 0).sum()),
            "nan_new": int(np.isnan(x).sum()), "nan_ref": int(np.isnan(y).sum()),
        }
    out["columns"] = cols
    out["exact_columns_equal"] = {c: bool((a[c].to_numpy() == b[c].to_numpy()).all()) for c in EXACT_COLS}
    out["max_log1p_diff"] = max(v["max_log1p_diff"] for v in cols.values())
    out["max_rel_diff_strict"] = max(v["max_rel_diff_strict"] for v in cols.values())
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--run-id", default=RUN_ID)
    ap.add_argument("--fold", type=int, default=FOLD)
    args = ap.parse_args(argv)

    cfg = load_config(preset="full")
    fold = fold_entry(cfg, args.fold)
    model_dir = Path(cfg["paths"]["models"]) / args.run_id / f"fold_{args.fold}"
    ref_path = Path(cfg["paths"]["preds"]) / "xgb" / args.run_id / f"fold_{args.fold}.parquet"
    print(f"fold {fold['fold']} ({fold['name']}), origin {fold['origin']}, model {model_dir}")

    t0 = time.time()
    panel = load_panel(cfg)
    t1 = time.time()
    horizon = build_features(panel, fold["origin"], cfg)
    t2 = time.time()
    model = xgb_mod.load(model_dir)
    t3 = time.time()
    pred = xgb_mod.predict(model, horizon, cfg, run_id=args.run_id, fold=args.fold)
    t4 = time.time()

    ref = pd.read_parquet(ref_path)
    res = compare(pred, ref)
    rmsle_logged = logged_fold_rmsle(cfg, args.run_id, fold["name"])
    res["rmsle"] = {"new": score_frame(pred, cfg)["rmsle"], "reference_file": score_frame(ref, cfg)["rmsle"],
                    "experiments_csv": rmsle_logged}
    res["rmsle"]["new_equals_logged_5dp"] = bool(round(res["rmsle"]["new"], 5) == round(rmsle_logged, 5))
    res["passed"] = bool(res["keys_identical"] and res["max_log1p_diff"] <= LOG_TOL
                         and all(res["exact_columns_equal"].values()) and res["rmsle"]["new_equals_logged_5dp"]) \
        if res["keys_identical"] else False
    res.update({
        "run_id": args.run_id, "fold": fold["fold"], "fold_name": fold["name"], "fold_origin": fold["origin"],
        "reference_file": str(ref_path.relative_to(Path.cwd())) if ref_path.is_relative_to(Path.cwd()) else str(ref_path),
        "pass_rule": f"max |log1p diff| <= {LOG_TOL}, fold RMSLE == experiments.csv at 5 dp, carried-through columns equal",
        "log_tol": LOG_TOL, "strict_floor": STRICT_FLOOR,
        "horizon_rows": int(len(horizon)), "n_features_model": len(model.feature_names),
        "timing_s_local": {"load_panel": round(t1 - t0, 2), "build_features": round(t2 - t1, 2),
                           "load_model": round(t3 - t2, 2), "predict": round(t4 - t3, 2)},
        "env": {"python": platform.python_version(), "pandas": pd.__version__, "numpy": np.__version__,
                "xgboost": xgboost.__version__, "machine": platform.machine(), "system": platform.system()},
        "created_at": dt.datetime.now().isoformat(timespec="seconds"),
    })

    print(f"rows: new {res['rows_new']}, reference {res['rows_ref']}, keys identical: {res['keys_identical']}")
    for c, v in res.get("columns", {}).items():
        print(f"  {c:6s} max_log1p {v['max_log1p_diff']:.3e}  max_abs {v['max_abs_diff']:.3e}  "
              f"max_rel_strict {v['max_rel_diff_strict']:.3e}  max_rel_floor1 {v['max_rel_diff_floor1']:.3e}  "
              f"identical rows {v['rows_identical']}/{res['rows_new']}")
    if "exact_columns_equal" in res:
        print(f"  carried-through columns equal: {res['exact_columns_equal']}")
    r = res["rmsle"]
    print(f"RMSLE {fold['name']}: new {r['new']:.7f}  reference file {r['reference_file']:.7f}  "
          f"experiments.csv {r['experiments_csv']:.5f}  equal at 5 dp: {r['new_equals_logged_5dp']}")
    print(f"timing (local, s): {res['timing_s_local']}")
    print(f"PASSED: {res['passed']} ({res['pass_rule']})")

    out = ensure_dir(Path("reports") / "serve") / f"roundtrip_{args.run_id}_fold_{args.fold}.json"
    out.write_text(json.dumps(res, indent=2), encoding="utf-8")
    print(f"wrote {out}")
    return 0 if res.get("passed") else 1


if __name__ == "__main__":
    sys.exit(main())
