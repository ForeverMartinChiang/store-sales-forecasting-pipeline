"""Load the six Favorita CSVs into the store_sales_dw MySQL warehouse (T2.4, JJ-03).

Run from pal_code/ (needs sql/01_ddl.sql executed first):

    pip install mysql-connector-python
    python -m src.etl.load_dw --mode full                      # full load
    python -m src.etl.load_dw --mode full --until 2017-07-31   # demo: load up to the end of July first
    python -m src.etl.load_dw --mode incremental --since 2017-08-01   # then add August incrementally
    python -m src.etl.load_dw --dry-run                        # no database: read the CSVs and print counts only

Login: reads the [client] section of %USERPROFILE%\favorita.cnf (host/user/password) by default;
      without that file, uses --user and reads MYSQL_PWD from the environment or prompts in the terminal. Passwords never go into code or the repository.

Rules
- dims (dim_date/store/family/locale/holiday, bridge) are upserted on every run, never truncated,
  so surrogate keys stay stable and older rows in fact_forecast keep their links.
- full mode: TRUNCATE fact_sales / fact_transactions / fact_oil first (no table references them), then reload.
- incremental mode: load only fact rows with date >= --since; natural keys carry PK/UNIQUE constraints,
  so INSERT ... ON DUPLICATE KEY UPDATE keeps row counts unchanged when a window is rerun (idempotent).
- one transaction per batch (COMMIT, or ROLLBACK on error); etl_load_log gets one row per table with rows_read / rows_loaded.
- holiday-to-store rules match resolve_holidays: National -> all stores,
  Regional -> locale_name = state, Local -> locale_name = city (exact match; unmatched names are printed).
"""
from __future__ import annotations

import argparse
import datetime as dt
import getpass
import os
import re
import sys
import uuid
from decimal import Decimal
from pathlib import Path

import pandas as pd

# Kept in line with add_perishable in src/eval/metrics.py; if they ever differ, that one wins and this is updated
PERISHABLE_FAMILIES = {
    "BREAD/BAKERY", "DAIRY", "DELI", "EGGS", "MEATS", "POULTRY",
    "PREPARED FOODS", "PRODUCE", "SEAFOOD", "FROZEN FOODS",
}
DATE_MIN, DATE_MAX = dt.date(2012, 1, 1), dt.date(2017, 12, 31)   # holidays_events covers 2012-03 to 2017-12
FACT_TABLES = ("fact_sales", "fact_transactions", "fact_oil")


# ---------------------------------------------------------------- helpers
def dkey(s) -> int:
    """'2017-08-16' / Timestamp -> 20170816"""
    return int(pd.Timestamp(s).strftime("%Y%m%d"))


def read_csvs(data_dir: Path) -> dict[str, pd.DataFrame]:
    def rd(name, **kw):
        p = data_dir / name
        if not p.exists():
            sys.exit(f"missing file: {p}")
        return pd.read_csv(p, **kw)

    return {
        # read sales as strings to avoid float error; MySQL parses them as DECIMAL on insert
        "train": rd("train.csv", dtype={"sales": str}),
        "test": rd("test.csv"),
        "stores": rd("stores.csv"),
        "oil": rd("oil.csv", dtype={"dcoilwtico": str}),
        "holidays": rd("holidays_events.csv"),
        "transactions": rd("transactions.csv"),
    }


def window(df: pd.DataFrame, since, until) -> pd.DataFrame:
    m = pd.Series(True, index=df.index)
    if since:
        m &= df["date"] >= since
    if until:
        m &= df["date"] <= until
    return df[m]


def build_dim_date() -> list[tuple]:
    rows = []
    d = DATE_MIN
    while d <= DATE_MAX:
        nxt = d + dt.timedelta(days=1)
        rows.append((
            dkey(d), d, d.year, (d.month - 1) // 3 + 1, d.month, d.strftime("%B"),
            d.day, d.isoweekday(), d.strftime("%A"), d.isocalendar()[1],
            int(d.isoweekday() >= 6), int(d.day == 15 or nxt.month != d.month),
        ))
        d = nxt
    return rows


def locale_level_name(h: pd.DataFrame) -> pd.DataFrame:
    out = h[["locale", "locale_name"]].drop_duplicates()
    return out.rename(columns={"locale": "locale_level"}).sort_values(["locale_level", "locale_name"])


def bridge_pairs(stores: pd.DataFrame, locales: pd.DataFrame) -> tuple[list[tuple], list[str]]:
    """(store_nbr, level, name) triples + the list of locales that could not be matched"""
    pairs, unmatched = [], []
    for lvl, name in locales.itertuples(index=False):
        if lvl == "National":
            hit = stores
        elif lvl == "Regional":
            hit = stores[stores["state"] == name]
        else:
            hit = stores[stores["city"] == name]
        if hit.empty:
            unmatched.append(f"{lvl}:{name}")
        pairs += [(int(s), lvl, name) for s in hit["store_nbr"]]
    return pairs, unmatched


def max_decimals(s: pd.Series) -> int:
    frac = s.dropna().str.partition(".")[2]
    return int(frac.str.len().max() or 0)


from src.etl.common import ROOT, connect, connection_args


# ---------------------------------------------------------------- DB layer
class Loader:
    def __init__(self, conn, batch_id: str, mode: str, batch_size: int):
        self.conn, self.cur = conn, conn.cursor()
        self.batch_id, self.mode, self.bs = batch_id, mode, batch_size

    def run_batches(self, sql: str, rows: list[tuple]) -> None:
        """sql holds one VALUES (%s,...) group; expanded here into multi-row INSERTs, one transaction per batch."""
        head, sep, tail = sql.partition("VALUES ")
        m = re.match(r"(\([^)]*\))(.*)", tail, re.S)
        one, rest = m.group(1), m.group(2)
        for i in range(0, len(rows), self.bs):
            chunk = rows[i:i + self.bs]
            stmt = head + sep + ",".join([one] * len(chunk)) + rest
            try:
                self.cur.execute(stmt, [v for r in chunk for v in r])
                self.conn.commit()
            except Exception:
                self.conn.rollback()
                raise
        if rows:
            print(f"    {len(rows):>10,} rows sent")

    def scalar(self, sql: str, params=()) -> int:
        self.cur.execute(sql, params)
        return int(self.cur.fetchone()[0])

    def keymap(self, sql: str) -> dict:
        self.cur.execute(sql)
        return {tuple(r[:-1]) if len(r) > 2 else r[0]: r[-1] for r in self.cur.fetchall()}

    def log(self, table, src, d_from, d_to, read, loaded, note=None):
        status = "OK" if read == loaded else "MISMATCH"
        self.cur.execute(
            "INSERT INTO etl_load_log (batch_id, load_mode, table_name, source_file, date_from,"
            " date_to, rows_read, rows_loaded, status, note) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (self.batch_id, self.mode, table, src, d_from, d_to, read, loaded, status, note))
        self.conn.commit()
        flag = "" if status == "OK" else "   <-- MISMATCH"
        print(f"  {table:<22} read {read:>10,}  loaded {loaded:>10,}  {status}{flag}")
        return status


def count_window(ld: Loader, table: str, since, until, extra: str = "") -> int:
    sql = f"SELECT COUNT(*) FROM {table} WHERE 1=1"
    p = []
    if since:
        sql += " AND date_key >= %s"; p.append(dkey(since))
    if until:
        sql += " AND date_key <= %s"; p.append(dkey(until))
    return ld.scalar(sql + extra, tuple(p))


# ---------------------------------------------------------------- main
def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data-dir", default=str(ROOT / "data/raw"))
    connection_args(ap)
    ap.add_argument("--mode", choices=["full", "incremental"], default="full")
    ap.add_argument("--since", help="incremental: load only fact rows with date >= since (YYYY-MM-DD)")
    ap.add_argument("--until", help="load only fact rows with date <= until (for the staged-load demo)")
    ap.add_argument("--batch-size", type=int, default=20000)
    ap.add_argument("--dry-run", action="store_true", help="no database: read the CSVs and print counts only")
    a = ap.parse_args()
    if a.mode == "incremental" and not a.since:
        ap.error("--mode incremental needs --since")

    raw = read_csvs(Path(a.data_dir))
    tr, te, st, oil, hol, trans = (raw[k] for k in
                                   ("train", "test", "stores", "oil", "holidays", "transactions"))
    tr_w, te_w = window(tr, a.since, a.until), window(te, a.since, a.until)
    oil_w, trans_w = window(oil, a.since, a.until), window(trans, a.since, a.until)
    locales = locale_level_name(hol)
    pairs, unmatched = bridge_pairs(st, locales)
    if unmatched:
        raise ValueError(f"Unmatched holiday scopes: {unmatched}")
    families = sorted(set(tr["family"]) | set(te["family"]))

    total = sum(Decimal(x) for x in tr["sales"])
    total_15 = sum(Decimal(x) for x in tr.loc[tr["date"] >= "2015-06-01", "sales"])
    print("CSV rows: " + ", ".join(f"{k} {len(v):,}" for k, v in raw.items()))
    print(f"window rows: train {len(tr_w):,}, test {len(te_w):,}, oil {len(oil_w):,}, "
          f"transactions {len(trans_w):,}")
    print(f"families {len(families)}, locales {len(locales)}, bridge pairs {len(pairs)}, "
          f"unmatched locales {unmatched or 'none'}")
    print(f"sales max decimals {max_decimals(tr['sales'])}; Python Decimal SUM(sales) "
          f"all {total:,.2f}, date>=2015-06-01 {total_15:,.2f}")
    print(f"oil null {oil['dcoilwtico'].isna().sum()}, holiday full-row duplicates "
          f"{hol.duplicated().sum()}")
    if a.dry_run:
        return

    conn = connect(a)
    batch_id = dt.datetime.now().strftime("%Y%m%d_%H%M%S_") + uuid.uuid4().hex[:4]
    ld = Loader(conn, batch_id, a.mode, a.batch_size)
    print(f"\nbatch {batch_id}  mode {a.mode}  since {a.since}  until {a.until}")

    # ---- dims (always upsert) ----
    dates = build_dim_date()
    ld.run_batches(
        "INSERT INTO dim_date VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) AS n "
        "ON DUPLICATE KEY UPDATE is_payday = n.is_payday, is_weekend = n.is_weekend", dates)
    ld.run_batches(
        "INSERT INTO dim_store (store_nbr, city, state, store_type, cluster) "
        "VALUES (%s,%s,%s,%s,%s) AS n ON DUPLICATE KEY UPDATE city = n.city, state = n.state, "
        "store_type = n.store_type, cluster = n.cluster",
        [(int(r.store_nbr), r.city, r.state, r.type, int(r.cluster)) for r in st.itertuples()])
    ld.run_batches(
        "INSERT INTO dim_family (family, perishable_group) VALUES (%s,%s) AS n "
        "ON DUPLICATE KEY UPDATE perishable_group = n.perishable_group",
        [(f, int(f in PERISHABLE_FAMILIES)) for f in families])
    ld.run_batches(
        "INSERT IGNORE INTO dim_locale (locale_level, locale_name) VALUES (%s,%s)",
        list(locales.itertuples(index=False, name=None)))

    store_k = ld.keymap("SELECT store_nbr, store_key FROM dim_store")
    fam_k = ld.keymap("SELECT family, family_key FROM dim_family")
    loc_k = ld.keymap("SELECT locale_level, locale_name, locale_key FROM dim_locale")

    ld.run_batches(
        "INSERT INTO dim_holiday (src_row_no, date_key, holiday_type, locale_key, description,"
        " transferred) VALUES (%s,%s,%s,%s,%s,%s) AS n ON DUPLICATE KEY UPDATE "
        "date_key = n.date_key, holiday_type = n.holiday_type, locale_key = n.locale_key, "
        "description = n.description, transferred = n.transferred",
        [(i + 1, dkey(r.date), r.type, loc_k[(r.locale, r.locale_name)], r.description,
          int(str(r.transferred).lower() == "true")) for i, r in enumerate(hol.itertuples())])
    # Rebuild memberships after Type-1 store updates; stale scope links must not survive.
    ld.cur.execute("DELETE FROM bridge_store_locale")
    conn.commit()
    ld.run_batches(
        "INSERT IGNORE INTO bridge_store_locale (store_key, locale_key) VALUES (%s,%s)",
        [(store_k[s], loc_k[(lvl, nm)]) for s, lvl, nm in pairs])

    ld.log("dim_date", None, DATE_MIN, DATE_MAX, len(dates), ld.scalar("SELECT COUNT(*) FROM dim_date"))
    ld.log("dim_store", "stores.csv", None, None, len(st), ld.scalar("SELECT COUNT(*) FROM dim_store"))
    ld.log("dim_family", "train+test", None, None, len(families),
           ld.scalar("SELECT COUNT(*) FROM dim_family"))
    ld.log("dim_locale", "holidays_events.csv", None, None, len(locales),
           ld.scalar("SELECT COUNT(*) FROM dim_locale"))
    ld.log("dim_holiday", "holidays_events.csv", None, None, len(hol),
           ld.scalar("SELECT COUNT(*) FROM dim_holiday"))
    ld.log("bridge_store_locale", "derived", None, None, len(pairs),
           ld.scalar("SELECT COUNT(*) FROM bridge_store_locale"),
           f"unmatched: {','.join(unmatched)}" if unmatched else None)

    # ---- facts ----
    if a.mode == "full":
        for t in FACT_TABLES:
            ld.cur.execute(f"TRUNCATE TABLE {t}")
        conn.commit()
        print("  fact tables truncated (full mode)")

    upsert_sales = ("INSERT INTO fact_sales (date_key, store_key, family_key, sales, onpromotion,"
                    " is_test, src_id) VALUES (%s,%s,%s,%s,%s,%s,%s) AS n ON DUPLICATE KEY UPDATE "
                    "sales = n.sales, onpromotion = n.onpromotion, is_test = n.is_test, src_id = n.src_id")
    ld.run_batches(upsert_sales, [
        (dkey(r.date), store_k[r.store_nbr], fam_k[r.family], r.sales, int(r.onpromotion), 0, int(r.id))
        for r in tr_w.itertuples()])
    ld.run_batches(upsert_sales, [
        (dkey(r.date), store_k[r.store_nbr], fam_k[r.family], None, int(r.onpromotion), 1, int(r.id))
        for r in te_w.itertuples()])
    ld.run_batches(
        "INSERT INTO fact_transactions VALUES (%s,%s,%s) AS n "
        "ON DUPLICATE KEY UPDATE transactions = n.transactions",
        [(dkey(r.date), store_k[r.store_nbr], int(r.transactions)) for r in trans_w.itertuples()])
    ld.run_batches(
        "INSERT INTO fact_oil VALUES (%s,%s) AS n ON DUPLICATE KEY UPDATE dcoilwtico = n.dcoilwtico",
        [(dkey(r.date), None if pd.isna(r.dcoilwtico) else r.dcoilwtico) for r in oil_w.itertuples()])

    s, u = a.since, a.until
    res = [
        ld.log("fact_sales (train)", "train.csv", s, u, len(tr_w),
               count_window(ld, "fact_sales", s, u, " AND is_test = 0")),
        ld.log("fact_sales (test)", "test.csv", s, u, len(te_w),
               count_window(ld, "fact_sales", s, u, " AND is_test = 1")),
        ld.log("fact_transactions", "transactions.csv", s, u, len(trans_w),
               count_window(ld, "fact_transactions", s, u)),
        ld.log("fact_oil", "oil.csv", s, u, len(oil_w), count_window(ld, "fact_oil", s, u)),
    ]
    conn.close()
    print(f"\ndone. batch {batch_id}. Next: run sql/99_checks.sql in Workbench")
    if "MISMATCH" in res:
        sys.exit(1)


if __name__ == "__main__":
    main()
