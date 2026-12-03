-- =====================================================================
-- 99_checks.sql   Type: DQL
-- Purpose: validate the warehouse after the ETL load. One check per row; every result should be PASS
-- Input: all tables in store_sales_dw   Output: one result table of check / expected / actual / result
-- Reference values: the team's data row-count notes; the sales total was recomputed on 2026-10-14
-- Run: open in Workbench -> Execute All, screenshot the last result table (for the two-person sign-off)
-- =====================================================================
USE store_sales_dw;

WITH c AS (
              SELECT 'rows train (fact_sales is_test=0)'  AS chk, 3000888 AS expected,
                     (SELECT COUNT(*) FROM fact_sales WHERE is_test = 0) AS actual
    UNION ALL SELECT 'rows test (fact_sales is_test=1)', 28512,
                     (SELECT COUNT(*) FROM fact_sales WHERE is_test = 1)
    UNION ALL SELECT 'rows dim_store', 54,      (SELECT COUNT(*) FROM dim_store)
    UNION ALL SELECT 'rows fact_oil', 1218,     (SELECT COUNT(*) FROM fact_oil)
    UNION ALL SELECT 'rows dim_holiday', 350,   (SELECT COUNT(*) FROM dim_holiday)
    UNION ALL SELECT 'rows fact_transactions', 83488, (SELECT COUNT(*) FROM fact_transactions)
    UNION ALL SELECT 'rows dim_family', 33,     (SELECT COUNT(*) FROM dim_family)
    UNION ALL SELECT 'rows dim_date (2012-01-01..2017-12-31)', 2192, (SELECT COUNT(*) FROM dim_date)
    UNION ALL SELECT 'oil null dcoilwtico', 43, (SELECT COUNT(*) FROM fact_oil WHERE dcoilwtico IS NULL)
    UNION ALL SELECT 'distinct series (store, family)', 1782,
                     (SELECT COUNT(*) FROM (SELECT DISTINCT store_key, family_key FROM fact_sales) s)
    UNION ALL SELECT 'distinct dates train >= 2015-06-01', 805,
                     (SELECT COUNT(DISTINCT date_key) FROM fact_sales
                       WHERE is_test = 0 AND date_key >= 20150601)
    UNION ALL SELECT 'rows train >= 2015-06-01', 1434510,
                     (SELECT COUNT(*) FROM fact_sales WHERE is_test = 0 AND date_key >= 20150601)
    UNION ALL SELECT 'test rows = 1782 x 16', 1782 * 16,
                     (SELECT COUNT(*) FROM fact_sales WHERE is_test = 1
                         AND date_key BETWEEN 20170816 AND 20170831)
    -- FK orphan rows (impossible with FK constraints in place; kept as explicit evidence)
    UNION ALL SELECT 'orphans fact_sales -> dim_store', 0,
                     (SELECT COUNT(*) FROM fact_sales f LEFT JOIN dim_store d USING (store_key)
                       WHERE d.store_key IS NULL)
    UNION ALL SELECT 'orphans fact_sales -> dim_family', 0,
                     (SELECT COUNT(*) FROM fact_sales f LEFT JOIN dim_family d USING (family_key)
                       WHERE d.family_key IS NULL)
    UNION ALL SELECT 'orphans fact_sales -> dim_date', 0,
                     (SELECT COUNT(*) FROM fact_sales f LEFT JOIN dim_date d USING (date_key)
                       WHERE d.date_key IS NULL)
    UNION ALL SELECT 'orphans fact_transactions -> dim_store', 0,
                     (SELECT COUNT(*) FROM fact_transactions f LEFT JOIN dim_store d USING (store_key)
                       WHERE d.store_key IS NULL)
    -- bridge: National holidays should cover all 54 stores
    UNION ALL SELECT 'bridge National covers all stores', 54,
                     (SELECT COUNT(*) FROM bridge_store_locale b JOIN dim_locale l USING (locale_key)
                       WHERE l.locale_level = 'National')
    UNION ALL SELECT 'locales with no store in bridge', 0,
                     (SELECT COUNT(*) FROM dim_locale l
                       WHERE NOT EXISTS (SELECT 1 FROM bridge_store_locale b
                                          WHERE b.locale_key = l.locale_key))
)
SELECT chk AS `check`, expected, actual,
       CASE WHEN expected = actual THEN 'PASS' ELSE 'FAIL' END AS result
FROM c
UNION ALL
-- Sales total (DECIMAL, ROUND to 2 decimals)
SELECT 'SUM(sales) all train', 1073644952.20, ROUND(SUM(sales), 2),
       CASE WHEN ROUND(SUM(sales), 2) = 1073644952.20 THEN 'PASS' ELSE 'FAIL' END
FROM fact_sales WHERE is_test = 0
UNION ALL
SELECT 'SUM(sales) date >= 2015-06-01', 646828330.14, ROUND(SUM(sales), 2),
       CASE WHEN ROUND(SUM(sales), 2) = 646828330.14 THEN 'PASS' ELSE 'FAIL' END
FROM fact_sales WHERE is_test = 0 AND date_key >= 20150601;

-- ---------------------------------------------------------------------
-- Informational queries (no PASS/FAIL; results copied into the report's verification section)
-- ---------------------------------------------------------------------

-- Earthquake window: row count and date range of 'Terremoto Manabi', against the agreed 2016-04-16 -> 05-16
SELECT COUNT(*) AS terremoto_rows, MIN(d.full_date) AS first_day, MAX(d.full_date) AS last_day
FROM dim_holiday h JOIN dim_date d USING (date_key)
WHERE h.description LIKE 'Terremoto%';

-- Number of dates with several holidays (why a direct join is unsafe and EXISTS / DISTINCT is needed)
SELECT COUNT(*) AS dates_with_multiple_holidays
FROM (SELECT date_key FROM dim_holiday GROUP BY date_key HAVING COUNT(*) > 1) t;

-- Load log of the latest ETL run (rows_read should equal rows_loaded)
SELECT table_name, source_file, date_from, date_to, rows_read, rows_loaded, status, note
FROM etl_load_log
WHERE batch_id = (SELECT batch_id FROM etl_load_log ORDER BY log_id DESC LIMIT 1)
ORDER BY log_id;

-- Manual spot check of 3 rows against the row with the same id in train.csv (third layer of the validation chain)
SELECT f.src_id, d.full_date, s.store_nbr, fm.family, f.sales, f.onpromotion
FROM fact_sales f
JOIN dim_date d USING (date_key) JOIN dim_store s USING (store_key) JOIN dim_family fm USING (family_key)
WHERE f.src_id IN (0, 1500000, 3000887)
ORDER BY f.src_id;
