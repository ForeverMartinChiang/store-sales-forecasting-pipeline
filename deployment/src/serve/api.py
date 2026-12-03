"""What-if forecast API (rubric 7.4, D-075). Same model, features and order rule as the batch job.

    uvicorn src.serve.api:app --host 0.0.0.0 --port 8000        # local
    docker run -p 80:80 pal-t7-serve:local uvicorn src.serve.api:app --host 0.0.0.0 --port 80

GET  /health                      run_id, model_name, feature_set_version
POST /api/v1/favorita/forecast    one store-family, 16 days from `origin`: y_pred, q10, q50, q90 and the
                                  order quantity for the 1:9 / 1:1 / 9:1 scenarios (orders_for_series)

The promotion scenario overrides `onpromotion` of that one series on the 16 target days (one number for
every day, or 16 numbers); the features are then rebuilt with the team's build_features, so derived
columns such as promo_win_sum follow. Some features are store-level (store_open_7,
days_since_store_first_sale use every family of the store), so a request builds its panel from the whole
store (33 series); that gives exactly the full-panel features and forecasts (checked in the T7 work log).

What-if answers are the model's response to a changed input with everything else held fixed: an
association learned from history, not a causal effect of running the promotion.

Routes follow the course template ml-fastapi-main (config.ini [API]: /api/v1/<domain>/<resource>).
"""
from __future__ import annotations

import os
import time
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from enum import Enum
from typing import Annotated

import pandas as pd
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field, field_validator

from src.business.replenish import orders_for_series
from src.common import apply_subset, load_config
from src.features.build import Panel, build_features
from src.serve.registry import load_deployed

API_PREFIX = "/api/v1/favorita"
HORIZON = 16
MANIFEST = os.environ.get("MODEL_MANIFEST", "models/xgb_20261016_214216/manifest.json")
NOTE = ("What-if output is the model's response with all other inputs held fixed: an association learned "
        "from history, not a causal effect of the promotion.")

CFG = load_config(preset="full")
Family = Enum("Family", {name: name for name in CFG["data"]["expected_family_names"]}, type=str)
PromoCount = Annotated[int, Field(ge=0, le=1000)]
STATE: dict = {}


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Load the model (through its manifest) and the modelling table once, at start-up."""
    t0 = time.time()
    STATE["deployed"] = load_deployed(MANIFEST, CFG)
    t1 = time.time()
    table = apply_subset(pd.read_parquet(CFG["paths"]["modelling_table"]), CFG)
    STATE["by_store"] = {k: g.reset_index(drop=True) for k, g in table.groupby("store_nbr", sort=False)}
    m = STATE["deployed"].manifest
    STATE["origin_min"] = (pd.Timestamp(m["fold_train_end"]) + pd.Timedelta(days=1)).date()
    STATE["origin_max"] = (table["date"].max() - pd.Timedelta(days=HORIZON - 1)).date()
    STATE["loaded_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    STATE["load_seconds"] = {"model": round(t1 - t0, 2), "data": round(time.time() - t1, 2)}
    yield
    STATE.clear()


app = FastAPI(title="Favorita 16-day forecast - what-if API (PAL Group 2, T7)", version="1.0.0", lifespan=lifespan)


class ForecastRequest(BaseModel):
    store_nbr: int = Field(ge=1, le=54, description="Store number, 1-54")
    family: Family = Field(description="One of the 33 product families")
    origin: date = Field(default=date(2017, 8, 16), description="First forecast day")
    onpromotion: PromoCount | list[PromoCount] | None = Field(
        default=None, description="Promotion scenario for the 16 target days: one count for every day or 16 "
                                  "counts; omit to use the promotion plan in the data")

    @field_validator("onpromotion")
    @classmethod
    def sixteen_days(cls, v):
        if isinstance(v, list) and len(v) != HORIZON:
            raise ValueError(f"a list must hold {HORIZON} values, one per target day (got {len(v)})")
        return v

    model_config = {"json_schema_extra": {"examples": [
        {"store_nbr": 44, "family": "PRODUCE", "origin": "2017-08-16"},
        {"store_nbr": 44, "family": "PRODUCE", "origin": "2017-08-16", "onpromotion": 300}]}}


class DayForecast(BaseModel):
    date: date
    h: int
    onpromotion: int
    y_pred: float
    q10: float
    q50: float
    q90: float


class Order(BaseModel):
    scenario: str
    critical_ratio: float
    order_at: str
    order_qty: float


class ForecastResponse(BaseModel):
    run_id: str
    model_name: str
    feature_set_version: str
    store_nbr: int
    family: str
    origin: date
    promotion: str
    forecast: list[DayForecast]
    orders: list[Order]
    note: str
    latency_ms: float


@app.get("/health")
def health():
    d = STATE["deployed"]
    return {"status": "ok", "run_id": d.run_id, "model_name": d.model_name,
            "feature_set_version": d.manifest["feature_set_version"], "fold_name": d.manifest["fold_name"],
            "origin_range": [str(STATE["origin_min"]), str(STATE["origin_max"])],
            "loaded_at": STATE["loaded_at"], "load_seconds": STATE["load_seconds"]}


@app.post(f"{API_PREFIX}/forecast", response_model=ForecastResponse)
def forecast(req: ForecastRequest):
    t0 = time.time()
    d = STATE["deployed"]
    if not STATE["origin_min"] <= req.origin <= STATE["origin_max"]:
        raise HTTPException(422, f"origin must be between {STATE['origin_min']} (the day after the model's training "
                                 f"data) and {STATE['origin_max']} (16 days of promotion plan needed)")
    family = req.family.value
    store = STATE["by_store"].get(req.store_nbr)
    if store is None or not (store["family"] == family).any():
        raise HTTPException(404, f"no data for store {req.store_nbr}, family {family}")

    origin = pd.Timestamp(req.origin)
    days = pd.date_range(origin, periods=HORIZON, freq="D")
    table = store.copy()
    promotion = "plan"
    if req.onpromotion is not None:                 # only this series, only the 16 target days
        values = req.onpromotion if isinstance(req.onpromotion, list) else [req.onpromotion] * HORIZON
        on = (table["family"] == family) & table["date"].isin(days)
        table.loc[on, "onpromotion"] = table.loc[on, "date"].map(dict(zip(days, values))).astype("int64")
        promotion = "override"

    horizon = build_features(Panel(table, CFG), origin, CFG)
    horizon = horizon[horizon["family"] == family].sort_values("h")
    preds = d.module.predict(d.model, horizon, CFG, run_id=d.run_id, fold=-1).sort_values("h")
    if len(preds) != HORIZON or preds[["q10", "q50", "q90"]].isna().any().any():
        raise HTTPException(500, "forecast is incomplete")
    promo = table[table["family"] == family].set_index("date").loc[pd.to_datetime(preds["date"]), "onpromotion"].to_numpy()

    orders = orders_for_series(preds.assign(swd_mean4=horizon["swd_mean4"].to_numpy()), CFG)
    orders = orders[orders["order_rule"] == "quantile"]
    order_at = {s["name"]: s["order_at"] for s in CFG["metrics"]["newsvendor_scenarios"]}
    return {
        "run_id": d.run_id, "model_name": d.model_name, "feature_set_version": d.manifest["feature_set_version"],
        "store_nbr": req.store_nbr, "family": family, "origin": req.origin, "promotion": promotion,
        "forecast": [{"date": r.date, "h": int(r.h), "onpromotion": int(p), "y_pred": float(r.y_pred),
                      "q10": float(r.q10), "q50": float(r.q50), "q90": float(r.q90)}
                     for r, p in zip(preds.itertuples(index=False), promo)],
        "orders": [{"scenario": o.scenario, "critical_ratio": float(o.critical_ratio), "order_at": order_at[o.scenario],
                    "order_qty": float(o.order_qty)} for o in orders.itertuples(index=False)],
        "note": NOTE,
        "latency_ms": round((time.time() - t0) * 1000, 1),
    }
