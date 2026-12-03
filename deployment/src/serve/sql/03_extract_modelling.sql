-- =====================================================================
-- 03_extract_modelling.sql   Type: DQL
-- Purpose: extract the modelling dataset from store_sales_dw with a single SQL query ("extract the modelling
--         dataset with SQL"; SQL extraction from June 2015, as in the proposal)
-- Input: fact_sales, dim_date, dim_store, dim_family, dim_holiday, dim_locale,
--        bridge_store_locale, fact_transactions, fact_oil
-- Output: one row = one store x family x day; 2015-06-01 -> 2017-08-31
--         (2017-08-16..31 is the test period, sales = NULL)
-- Run: python -m src.etl.extract_modelling   (exports to data/interim/modelling.parquet and self-checks)
--
-- Holiday rules: mapped to stores through bridge_store_locale
--   National -> all stores; Regional -> same state; Local -> same city
--   Day off = Holiday with transferred = 0, or Transfer / Bridge / Additional
--   Holiday with transferred = 1 -> a normal working day (not a day off)
--   Work Day -> make-up working day (is_work_day = 1); Event -> is_event = 1
-- Aggregate by (store, date) in a CTE first, then LEFT JOIN, to avoid a fan trap when one date has several holidays
-- Oil prices and transactions keep raw values (weekend oil is NULL); lags and imputation happen at the feature stage
-- Outputs exactly the team's 19 COLUMNS; checked row by row against the team's build_modelling_table.build.
-- holiday_type: Holiday > Transfer > Bridge > Additional; a National Work Day overrides the type.
-- This table is not the model's X: observed fields such as oil/transactions must be cut at the origin by feature engineering.
-- =====================================================================

WITH hol AS (
    SELECT b.store_key,
           h.date_key,
           MAX(l.locale_level = 'National' AND ((h.holiday_type = 'Holiday' AND h.transferred = 0)
               OR h.holiday_type IN ('Transfer', 'Bridge', 'Additional')))  AS is_holiday_national,
           MAX(l.locale_level = 'Regional' AND ((h.holiday_type = 'Holiday' AND h.transferred = 0)
               OR h.holiday_type IN ('Transfer', 'Bridge', 'Additional')))  AS is_holiday_regional,
           MAX(l.locale_level = 'Local'    AND ((h.holiday_type = 'Holiday' AND h.transferred = 0)
               OR h.holiday_type IN ('Transfer', 'Bridge', 'Additional')))  AS is_holiday_local,
           MAX(l.locale_level = 'National' AND h.holiday_type = 'Event') AS is_event,
           MAX(l.locale_level = 'National' AND h.holiday_type = 'Work Day') AS is_workday,
           MIN(CASE WHEN (h.holiday_type = 'Holiday' AND h.transferred = 0)
                          OR h.holiday_type IN ('Transfer', 'Bridge', 'Additional')
                    THEN CASE h.holiday_type WHEN 'Holiday' THEN 0 WHEN 'Transfer' THEN 1
                              WHEN 'Bridge' THEN 2 WHEN 'Additional' THEN 3 END END) AS off_rank
    FROM dim_holiday h
    JOIN dim_locale l          ON l.locale_key = h.locale_key
    JOIN bridge_store_locale b ON b.locale_key = h.locale_key
    GROUP BY b.store_key, h.date_key
),
first_sale AS (                       -- first date with positive sales per series (stable period from 2015-06-01; matches the 107,903-row reference)
    SELECT store_key, family_key, MIN(date_key) AS first_sale_key
    FROM fact_sales
    WHERE is_test = 0 AND sales > 0 AND date_key >= 20150601
    GROUP BY store_key, family_key
),
store_day AS (                        -- store total sales per day, used to tell whether the store was open (availability mask)
    SELECT store_key, date_key, SUM(sales) AS store_day_sales
    FROM fact_sales
    WHERE is_test = 0 AND date_key >= 20150601
    GROUP BY store_key, date_key
)
SELECT
    d.full_date                                   AS date,
    s.store_nbr,
    fm.family,
    f.sales,
    f.onpromotion,
    s.city,
    s.state,
    s.store_type,
    s.cluster,
    COALESCE(hol.is_holiday_national, 0) AS is_holiday_national,
    COALESCE(hol.is_holiday_regional, 0) AS is_holiday_regional,
    COALESCE(hol.is_holiday_local, 0) AS is_holiday_local,
    COALESCE(hol.is_workday, 0) AS is_workday,
    COALESCE(hol.is_event, 0)                     AS is_event,
    CASE WHEN hol.is_workday = 1 THEN 'Work Day'
         ELSE CASE hol.off_rank WHEN 0 THEN 'Holiday' WHEN 1 THEN 'Transfer'
                    WHEN 2 THEN 'Bridge' WHEN 3 THEN 'Additional' ELSE 'None' END END AS holiday_type,
    t.transactions,
    o.dcoilwtico,
    CASE WHEN f.is_test = 1 THEN 1
         WHEN sd.store_day_sales > 0 THEN 1
         ELSE 0 END                               AS is_available,
    CASE WHEN fs.first_sale_key IS NOT NULL AND f.date_key >= fs.first_sale_key
         THEN 1 ELSE 0 END                        AS series_launched
FROM fact_sales f
JOIN dim_date   d  ON d.date_key    = f.date_key
JOIN dim_store  s  ON s.store_key   = f.store_key
JOIN dim_family fm ON fm.family_key = f.family_key
LEFT JOIN hol               ON hol.store_key = f.store_key AND hol.date_key = f.date_key
LEFT JOIN fact_transactions t ON t.store_key = f.store_key AND t.date_key = f.date_key
LEFT JOIN fact_oil          o ON o.date_key  = f.date_key
LEFT JOIN store_day        sd ON sd.store_key = f.store_key AND sd.date_key = f.date_key
LEFT JOIN first_sale       fs ON fs.store_key = f.store_key AND fs.family_key = f.family_key
WHERE f.date_key >= 20150601
ORDER BY s.store_nbr, fm.family, d.full_date;
