"""Write the deployment manifests (rubric 7.2): the minimal model registry for T7.

models/xgb_20261016_214216/manifest.json             deployed model (fold_4 = R4)
models/seasonal_naive_20261016_214156/manifest.json  fallback (no quantiles)

Every value is read from a file (experiments.csv, reports/leaderboard.csv, data/folds.json,
meta.json, the booster JSON, reports/serve/roundtrip_*.json, git) or computed here (md5, hashes);
nothing is typed in by hand. The batch job and the API load models only through these files
(src/serve/registry.py).

Run from pal_code/ after jj_roundtrip.py:  .venv/bin/python jj_make_manifest.py
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import platform
import subprocess
from pathlib import Path

import numpy as np
import pandas as pd
import sklearn
import xgboost

from src.common import PAL_ROOT, load_config

DEPLOYED = {"run_id": "xgb_20261016_214216", "model_name": "xgb", "fold": 4}
FALLBACK = {"run_id": "seasonal_naive_20261016_214156", "model_name": "seasonal_naive", "fold": 4}
CODE_MANIFEST = "docs/code_manifest_v1.2_2026-10-18.csv"
GATE_COLS = ["rmsle_regular", "rmsle_benchmark_regular", "gain_regular", "meets_10pct",
             "selection_eligible", "passes_seasonal_gate"]


def md5(path: Path) -> str:
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def feature_names_hash(names: list[str]) -> str:
    """sha256 of the ordered feature list as compact JSON (order matters to the booster)."""
    return hashlib.sha256(json.dumps(list(names), separators=(",", ":")).encode("utf-8")).hexdigest()


def plain(v):
    """numpy / pandas scalars -> JSON types."""
    if isinstance(v, (np.bool_, bool)):
        return bool(v)
    if isinstance(v, (np.integer,)):
        return int(v)
    if isinstance(v, (np.floating, float)):
        return None if np.isnan(v) else float(v)
    return v


def rel(p: Path) -> str:
    return str(Path(p).resolve().relative_to(PAL_ROOT))


def one_row(df: pd.DataFrame, run_id: str, source: str) -> pd.Series:
    r = df[df["run_id"] == run_id]
    if len(r) != 1:
        raise KeyError(f"{run_id}: expected one row in {source}, found {len(r)}")
    return r.iloc[0]


def fold_entry(cfg: dict, fold: int) -> tuple[dict, str]:
    folds = json.loads(Path(cfg["paths"]["folds_file"]).read_text(encoding="utf-8"))
    return next(x for x in folds["folds"] if x["fold"] == fold), folds["version"]


def git_state() -> dict:
    def run(*args):
        return subprocess.run(["git", *args], cwd=PAL_ROOT, capture_output=True, text=True).stdout.strip()
    dirty = run("status", "--porcelain", "--", "src", "config")
    return {"git_commit": run("rev-parse", "HEAD"), "src_config_dirty": bool(dirty)}


def file_table(folder: Path) -> dict:
    return {p.name: {"md5": md5(p), "bytes": p.stat().st_size} for p in sorted(folder.iterdir()) if p.is_file()}


def common_block(cfg, spec, exp_row, lb_row) -> dict:
    fold, folds_version = fold_entry(cfg, spec["fold"])
    model_dir = Path(cfg["paths"]["models"]) / spec["run_id"] / f"fold_{spec['fold']}"
    return {
        "run_id": spec["run_id"],
        "model_name": spec["model_name"],
        "fold": fold["fold"], "fold_name": fold["name"], "fold_origin": fold["origin"], "fold_train_end": fold["train_end"],
        "model_dir": rel(model_dir),
        "feature_set_version": exp_row["feature_set_version"],
        "folds_version": exp_row["folds_version"],
        "folds_json_version": folds_version,
        "gate": {"source": "reports/leaderboard.csv", **{c: plain(lb_row[c]) for c in GATE_COLS}},
        "training": {"source": "experiments.csv", "hardware": exp_row["hardware"],
                     "runtime_min": plain(exp_row["runtime_min"]), "preset": exp_row["preset"],
                     "member": exp_row["member"]},
        "files": file_table(model_dir),
    }, model_dir


def main() -> int:
    cfg = load_config(preset="full")
    exp = pd.read_csv(cfg["paths"]["experiments_log"])
    lb = pd.read_csv(Path(cfg["paths"]["reports"]) / "leaderboard.csv")
    now = dt.datetime.now().isoformat(timespec="seconds")
    serving = {"python": platform.python_version(), "pandas": pd.__version__, "numpy": np.__version__,
               "scikit-learn": sklearn.__version__, "xgboost": xgboost.__version__,
               "platform": f"{platform.system()} {platform.machine()}"}
    code = {**git_state(), "code_manifest": CODE_MANIFEST, "code_manifest_md5": md5(PAL_ROOT / CODE_MANIFEST)}

    # fallback first, so the deployed manifest can point at it
    fb_exp = one_row(exp, FALLBACK["run_id"], "experiments.csv")
    fb_lb = one_row(lb, FALLBACK["run_id"], "leaderboard.csv")
    fb, fb_dir = common_block(cfg, FALLBACK, fb_exp, fb_lb)
    fb.update({"role": "fallback", "fallback_for": DEPLOYED["run_id"], "quantiles": False,
               "predicts": "y_pred = swd_mean4 from build_features (no booster; q10/q50/q90 NULL)",
               "versions": {"serving": serving}, "code": code, "created_at": now,
               "created_by": "jj_make_manifest.py"})
    fb_path = fb_dir.parent / "manifest.json"
    fb_path.write_text(json.dumps(fb, indent=2), encoding="utf-8")

    ex_row = one_row(exp, DEPLOYED["run_id"], "experiments.csv")
    lb_row = one_row(lb, DEPLOYED["run_id"], "leaderboard.csv")
    man, model_dir = common_block(cfg, DEPLOYED, ex_row, lb_row)
    meta = json.loads((model_dir / "meta.json").read_text(encoding="utf-8"))
    saved_with = {p.name: ".".join(map(str, json.loads(p.read_text(encoding="utf-8"))["version"]))
                  for p in sorted(model_dir.glob("booster_*.json"))}
    rt_path = Path(cfg["paths"]["reports"]) / "serve" / f"roundtrip_{DEPLOYED['run_id']}_fold_{DEPLOYED['fold']}.json"
    rt = json.loads(rt_path.read_text(encoding="utf-8"))
    if not rt.get("passed"):
        raise SystemExit(f"round-trip in {rt_path} did not pass; run jj_roundtrip.py first")
    man.update({
        "role": "deployed",
        "quantiles": bool(meta["params"].get("quantiles")),
        "feature_names": {"count": len(meta["feature_names"]), "sha256": feature_names_hash(meta["feature_names"]),
                          "hash_rule": "sha256 of json.dumps(feature_names, separators=(',', ':'))"},
        "versions": {"saved_with_xgboost": saved_with, "serving": serving},
        "training": {**man["training"], "device": meta["params"].get("device"),
                     "fit_seconds_fold": meta["info"].get("fit_seconds"),
                     "best_iteration_point": meta["info"].get("best_iteration_point"),
                     "best_iteration_quantile": meta["info"].get("best_iteration_quantile")},
        "code": code,
        "fallback": {"run_id": FALLBACK["run_id"], "model_name": FALLBACK["model_name"], "fold": FALLBACK["fold"],
                     "model_dir": fb["model_dir"], "manifest": rel(fb_path),
                     "model_name_when_used": "seasonal_naive(fallback)"},
        "roundtrip": {"source": rel(rt_path), **{k: rt[k] for k in
                      ("passed", "pass_rule", "rows_new", "max_log1p_diff", "max_rel_diff_strict", "rmsle",
                       "reference_file", "created_at")}},
        "created_at": now,
        "created_by": "jj_make_manifest.py",
    })
    out = model_dir.parent / "manifest.json"
    out.write_text(json.dumps(man, indent=2), encoding="utf-8")
    print(f"wrote {rel(out)} and {rel(fb_path)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
