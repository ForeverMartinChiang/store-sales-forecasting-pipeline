"""Self-check SQL on RDS for the demo (T7): fetches the RDS-managed master secret at run time (never written
or printed) and prints the fact_forecast check of run guide step 10.

    .venv/bin/python jj_rds_check.py
"""
from __future__ import annotations

import json
import subprocess

import mysql.connector

DB_ID = "pal-store-sales-dw"
SQL = """SELECT COUNT(*) AS n_rows, MIN(target_date_key) AS first_day, MAX(target_date_key) AS last_day,
       SUM(y_true IS NULL) AS y_true_null, MIN(cost_ratio) AS ratio, MIN(model_name) AS model,
       MAX(created_at) AS written_at_utc
FROM fact_forecast WHERE run_id = 'xgb_20261016_214216' AND fold = -1"""


def aws(*args: str) -> str:
    return subprocess.run(["aws", *args], capture_output=True, text=True, check=True).stdout.strip()


def main() -> int:
    inst = json.loads(aws("rds", "describe-db-instances", "--db-instance-identifier", DB_ID, "--query",
                          "DBInstances[0].{h:Endpoint.Address,p:Endpoint.Port,s:MasterUserSecret.SecretArn}",
                          "--output", "json"))
    secret = json.loads(aws("secretsmanager", "get-secret-value", "--secret-id", inst["s"],
                            "--query", "SecretString", "--output", "text"))
    try:
        cn = mysql.connector.connect(host=inst["h"], port=int(inst["p"]), user=secret["username"],
                                     password=secret["password"], database="store_sales_dw", connection_timeout=10)
    except mysql.connector.Error as e:
        print(f"  RDS not reachable from this laptop ({e.errno}): its IP is probably not admitted in pal-rds-sg")
        return 1
    finally:
        del secret
    cur = cn.cursor()
    cur.execute(SQL)
    cols = [d[0] for d in cur.description]
    for c, v in zip(cols, cur.fetchone()):
        print(f"  {c:15s} {v}")
    cn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
