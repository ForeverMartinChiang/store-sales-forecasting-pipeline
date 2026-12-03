-- =====================================================================
-- 01_ddl.sql   Type: DDL
-- Purpose: build the Favorita starflake data warehouse store_sales_dw
-- Input: none (structure only)   Output: 11 tables (incl. etl_load_log) + indexes + constraints
-- Run: open this file in MySQL Workbench -> lightning icon (Execute All)
--      or from the command line: mysql -u root -p < sql/01_ddl.sql
-- Note: for a first build only; to rebuild a non-empty database use the backup-protected init_database.py --rebuild
--
-- Three design choices agreed with the team (following the course guidance, see the design notes):
--   Q1 = (b) oil prices get their own fact_oil (not stored in dim_date)
--   Q2 = (a) the 28,512 rows of test.csv go into fact_sales with is_test = 1 and sales = NULL
--   Q3 = (b) fact_forecast carries two nullable columns, order_qty and cost_ratio
-- Key choice: fact tables use composite PKs with identifying relationships throughout
-- =====================================================================

-- Rebuilds are handled by scripts/init_database.py after backup verification.
CREATE DATABASE IF NOT EXISTS store_sales_dw CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_as_cs;   -- accent- and case-sensitive, so holiday locale names match exactly
USE store_sales_dw;

-- ---------------------------------------------------------------------
-- Dimension tables
-- ---------------------------------------------------------------------

-- dim_date: 2012-01-01 -> 2017-12-31 (holidays_events runs from 2012-03 to 2017-12), date_key = yyyymmdd
CREATE TABLE dim_date (
    date_key      INT          NOT NULL,
    full_date     DATE         NOT NULL,
    year_num      SMALLINT     NOT NULL,
    quarter_num   TINYINT      NOT NULL,
    month_num     TINYINT      NOT NULL,
    month_name    VARCHAR(9)   NOT NULL,
    day_of_month  TINYINT      NOT NULL,
    day_of_week   TINYINT      NOT NULL,          -- 1 = Monday ... 7 = Sunday
    day_name      VARCHAR(9)   NOT NULL,
    week_of_year  TINYINT      NOT NULL,          -- ISO week
    is_weekend    TINYINT(1)   NOT NULL,
    is_payday     TINYINT(1)   NOT NULL,          -- calendar hint: the 15th and month-end; not an observed payroll record
    CONSTRAINT pk_dim_date PRIMARY KEY (date_key),
    CONSTRAINT uq_dim_date_full UNIQUE (full_date),
    CONSTRAINT ck_dim_date_month CHECK (month_num BETWEEN 1 AND 12),
    CONSTRAINT ck_dim_date_dow   CHECK (day_of_week BETWEEN 1 AND 7)
) ENGINE = InnoDB;

-- dim_store: flat (store -> city -> state is not split out; only 54 stores)
CREATE TABLE dim_store (
    store_key     SMALLINT     NOT NULL AUTO_INCREMENT,
    store_nbr     SMALLINT     NOT NULL,          -- natural key
    city          VARCHAR(40)  NOT NULL,
    state         VARCHAR(40)  NOT NULL,
    store_type    CHAR(1)      NOT NULL,
    cluster       TINYINT      NOT NULL,
    CONSTRAINT pk_dim_store PRIMARY KEY (store_key),
    CONSTRAINT uq_dim_store_nbr UNIQUE (store_nbr),
    CONSTRAINT ck_dim_store_type    CHECK (store_type IN ('A','B','C','D','E')),
    CONSTRAINT ck_dim_store_cluster CHECK (cluster BETWEEN 1 AND 17)
) ENGINE = InnoDB;

-- dim_family: 33 product families
CREATE TABLE dim_family (
    family_key        SMALLINT UNSIGNED      NOT NULL AUTO_INCREMENT,
    family            VARCHAR(40)  NOT NULL,      -- natural key
    perishable_group  TINYINT(1)   NOT NULL,      -- 1 = the team's ten-family perishable list in config.yaml, incl. FROZEN FOODS
    CONSTRAINT pk_dim_family PRIMARY KEY (family_key),
    CONSTRAINT uq_dim_family UNIQUE (family)
) ENGINE = InnoDB;

-- dim_locale: where a holiday applies (normalised: holiday -> locale split out)
CREATE TABLE dim_locale (
    locale_key    SMALLINT     NOT NULL AUTO_INCREMENT,
    locale_level  VARCHAR(8)   NOT NULL,          -- National / Regional / Local
    locale_name   VARCHAR(40)  NOT NULL,          -- Ecuador / state name / city name
    CONSTRAINT pk_dim_locale PRIMARY KEY (locale_key),
    CONSTRAINT uq_dim_locale UNIQUE (locale_level, locale_name),
    CONSTRAINT ck_dim_locale_level CHECK (locale_level IN ('National','Regional','Local'))
) ENGINE = InnoDB;

-- dim_holiday: one row per line of holidays_events.csv; a date can have several
CREATE TABLE dim_holiday (
    holiday_key   SMALLINT     NOT NULL AUTO_INCREMENT,
    src_row_no    SMALLINT     NOT NULL,          -- CSV line number (from 1), natural key, so reruns do not duplicate
    date_key      INT          NOT NULL,
    holiday_type  VARCHAR(10)  NOT NULL,          -- Holiday/Transfer/Bridge/Additional/Work Day/Event
    locale_key    SMALLINT     NOT NULL,
    description   VARCHAR(80)  NOT NULL,
    transferred   TINYINT(1)   NOT NULL,
    CONSTRAINT pk_dim_holiday PRIMARY KEY (holiday_key),
    CONSTRAINT uq_dim_holiday_src UNIQUE (src_row_no),
    CONSTRAINT fk_holiday_date   FOREIGN KEY (date_key)   REFERENCES dim_date (date_key),
    CONSTRAINT fk_holiday_locale FOREIGN KEY (locale_key) REFERENCES dim_locale (locale_key),
    CONSTRAINT ck_holiday_type CHECK (holiday_type IN
        ('Holiday','Transfer','Bridge','Additional','Work Day','Event'))
) ENGINE = InnoDB;

-- bridge_store_locale: which holiday locales apply to each store
--   National -> all 54 stores; Regional -> same state; Local -> same city
--   dim_holiday is not joined to fact_sales directly (several holidays on one date would cause a fan trap)
CREATE TABLE bridge_store_locale (
    store_key     SMALLINT     NOT NULL,
    locale_key    SMALLINT     NOT NULL,
    CONSTRAINT pk_bridge PRIMARY KEY (store_key, locale_key),
    CONSTRAINT fk_bridge_store  FOREIGN KEY (store_key)  REFERENCES dim_store (store_key),
    CONSTRAINT fk_bridge_locale FOREIGN KEY (locale_key) REFERENCES dim_locale (locale_key)
) ENGINE = InnoDB;

-- ---------------------------------------------------------------------
-- Fact tables
-- ---------------------------------------------------------------------

-- fact_sales: grain = one store x one family x one day
--   sales is DECIMAL, not FLOAT, so SUM matches 646,828,330.14 to the last digit
--   DECIMAL(19,7) rather than (14,3): sales in train.csv has up to 7 decimals (written from floats);
--   keeping them as-is makes the 3M-row total match to 2 decimals; the ETL prints the max decimals as evidence
CREATE TABLE fact_sales (
    date_key      INT            NOT NULL,
    store_key     SMALLINT       NOT NULL,
    family_key    SMALLINT UNSIGNED        NOT NULL,
    sales         DECIMAL(19,7)  NULL,            -- NULL for test rows (Q2); train.csv has up to 7 decimals
    onpromotion   SMALLINT       NOT NULL,        -- number of items in the family on promotion that day
    is_test       TINYINT(1)     NOT NULL DEFAULT 0,
    src_id        INT            NOT NULL,        -- Kaggle id column
    CONSTRAINT pk_fact_sales PRIMARY KEY (date_key, store_key, family_key),
    CONSTRAINT uq_fact_sales_src UNIQUE (src_id),
    CONSTRAINT fk_sales_date   FOREIGN KEY (date_key)   REFERENCES dim_date (date_key),
    CONSTRAINT fk_sales_store  FOREIGN KEY (store_key)  REFERENCES dim_store (store_key),
    CONSTRAINT fk_sales_family FOREIGN KEY (family_key) REFERENCES dim_family (family_key),
    CONSTRAINT ck_sales_nonneg CHECK (sales >= 0),
    CONSTRAINT ck_promo_nonneg CHECK (onpromotion >= 0),
    CONSTRAINT ck_sales_test   CHECK ((is_test = 1 AND sales IS NULL)
                                   OR (is_test = 0 AND sales IS NOT NULL))
) ENGINE = InnoDB;

-- fact_transactions: grain = one store x one day (transactions do not depend on family, hence a separate fact)
CREATE TABLE fact_transactions (
    date_key      INT          NOT NULL,
    store_key     SMALLINT     NOT NULL,
    transactions  INT          NOT NULL,          -- number of transactions, not footfall
    CONSTRAINT pk_fact_trans PRIMARY KEY (date_key, store_key),
    CONSTRAINT fk_trans_date  FOREIGN KEY (date_key)  REFERENCES dim_date (date_key),
    CONSTRAINT fk_trans_store FOREIGN KEY (store_key) REFERENCES dim_store (store_key),
    CONSTRAINT ck_trans_nonneg CHECK (transactions >= 0)
) ENGINE = InnoDB;

-- fact_oil: grain = one day (Q1 = b). The 43 nulls are loaded as-is; weekends have no rows by design
CREATE TABLE fact_oil (
    date_key      INT           NOT NULL,
    dcoilwtico    DECIMAL(8,2)  NULL,
    CONSTRAINT pk_fact_oil PRIMARY KEY (date_key),
    CONSTRAINT fk_oil_date FOREIGN KEY (date_key) REFERENCES dim_date (date_key)
) ENGINE = InnoDB;

-- fact_forecast: forecast write-back. grain = one run x one store-family x one target date
--   INSERT only; y_true is back-filled from fact_sales by src/serve/monitor.py
--   column names follow the team's code contract (section 7); the contract wins if they ever differ
CREATE TABLE fact_forecast (
    run_id           VARCHAR(64)    NOT NULL,
    model_name       VARCHAR(32)    NOT NULL,
    fold             SMALLINT       NOT NULL,     -- -1 = production batch; backtest folds follow folds.json
    origin_date_key  INT            NOT NULL,
    target_date_key  INT            NOT NULL,
    store_key        SMALLINT       NOT NULL,
    family_key       SMALLINT UNSIGNED        NOT NULL,
    h                TINYINT        NOT NULL,
    y_pred           DECIMAL(18,6)  NOT NULL,
    q10              DECIMAL(18,6)  NULL,
    q50              DECIMAL(18,6)  NULL,
    q90              DECIMAL(18,6)  NULL,
    y_true           DECIMAL(18,6)  NULL,
    is_available     TINYINT(1)     NOT NULL,     -- D-070: 0 = store-day without any sale; production rows (test period) are 1
    order_qty        DECIMAL(18,6)  NULL,         -- Q3 = b
    cost_ratio       VARCHAR(5)     NULL,         -- '1:9' / '1:1' / '9:1' (Q3 = b)
    created_at       TIMESTAMP      NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT pk_fact_forecast PRIMARY KEY (run_id, fold, target_date_key, store_key, family_key),
    CONSTRAINT fk_fc_origin FOREIGN KEY (origin_date_key) REFERENCES dim_date (date_key),
    CONSTRAINT fk_fc_target FOREIGN KEY (target_date_key) REFERENCES dim_date (date_key),
    CONSTRAINT fk_fc_store  FOREIGN KEY (store_key)       REFERENCES dim_store (store_key),
    CONSTRAINT fk_fc_family FOREIGN KEY (family_key)      REFERENCES dim_family (family_key),
    CONSTRAINT ck_fc_h        CHECK (h BETWEEN 1 AND 16),
    CONSTRAINT ck_fc_nonneg   CHECK (y_pred >= 0),
    CONSTRAINT ck_fc_quantile CHECK ((q10 IS NULL OR q10 >= 0) AND (q50 IS NULL OR q50 >= 0)
        AND (q90 IS NULL OR q90 >= 0) AND (q10 IS NULL OR q50 IS NULL OR q10 <= q50)
        AND (q50 IS NULL OR q90 IS NULL OR q50 <= q90)
        AND (q10 IS NULL OR q90 IS NULL OR q10 <= q90)),
    CONSTRAINT ck_fc_ratio    CHECK (cost_ratio IS NULL OR cost_ratio IN ('1:9','1:1','9:1')),
    CONSTRAINT ck_fc_available CHECK (is_available IN (0, 1))
) ENGINE = InnoDB;

-- ---------------------------------------------------------------------
-- Load log (the ETL writes one row per table; rows_read should equal rows_loaded)
-- ---------------------------------------------------------------------
CREATE TABLE etl_load_log (
    log_id        INT          NOT NULL AUTO_INCREMENT,
    batch_id      VARCHAR(32)  NOT NULL,          -- one id per ETL run
    load_mode     VARCHAR(12)  NOT NULL,          -- full / incremental
    table_name    VARCHAR(40)  NOT NULL,
    source_file   VARCHAR(64)  NULL,
    date_from     DATE         NULL,
    date_to       DATE         NULL,
    rows_read     INT          NOT NULL,
    rows_loaded   INT          NOT NULL,
    status        VARCHAR(8)   NOT NULL,          -- OK / MISMATCH
    note          VARCHAR(255) NULL,
    logged_at     TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT pk_etl_log PRIMARY KEY (log_id)
) ENGINE = InnoDB;

-- FK indexes on fact tables: InnoDB creates one per FK automatically (store_key, family_key, ...);
-- date_key leads the composite PK, so it gets no separate index. Composite indexes for common OLAP queries follow.
CREATE INDEX ix_sales_store_family ON fact_sales (store_key, family_key, date_key);
CREATE INDEX ix_holiday_date_locale ON dim_holiday (date_key, locale_key);

-- Check after the build: should list 11 tables
SHOW TABLES;
