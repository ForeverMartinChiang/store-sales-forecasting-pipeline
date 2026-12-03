-- DDL: final OLAP and modelling foundation views. Run after ETL.
USE store_sales_dw;

CREATE OR REPLACE VIEW v_sales_enriched AS
SELECT f.date_key, d.full_date, d.year_num, d.month_num, d.is_weekend,
       s.store_key, s.store_nbr, s.city, s.state, s.store_type, s.cluster,
       fm.family, fm.perishable_group,
       f.sales, f.onpromotion
FROM fact_sales f
JOIN dim_date   d  ON d.date_key    = f.date_key
JOIN dim_store  s  ON s.store_key   = f.store_key
JOIN dim_family fm ON fm.family_key = f.family_key
WHERE f.is_test = 0;

CREATE OR REPLACE VIEW v_store_day_type AS
WITH hol AS (
    SELECT b.store_key, h.date_key,
           MAX(l.locale_level = 'National' AND ((h.holiday_type = 'Holiday' AND h.transferred = 0)
               OR h.holiday_type IN ('Transfer', 'Bridge', 'Additional'))) AS hol_national,
           MAX(l.locale_level IN ('Regional', 'Local') AND ((h.holiday_type = 'Holiday' AND h.transferred = 0)
               OR h.holiday_type IN ('Transfer', 'Bridge', 'Additional'))) AS hol_regional_local,
           MAX(h.holiday_type = 'Work Day')                                 AS is_work_day,
           MAX(h.description LIKE 'Terremoto%')                             AS is_earthquake,
           MAX(h.holiday_type = 'Event')                                    AS is_event
    FROM dim_holiday h
    JOIN dim_locale l          ON l.locale_key = h.locale_key
    JOIN bridge_store_locale b ON b.locale_key = h.locale_key
    GROUP BY b.store_key, h.date_key
),
sd AS (
    SELECT store_key, date_key, SUM(sales) AS store_day_sales
    FROM fact_sales
    WHERE is_test = 0
    GROUP BY store_key, date_key
)
SELECT sd.store_key, sd.date_key, sd.store_day_sales,
       CASE WHEN hol.hol_national = 1       THEN '1 national holiday (day off)'
            WHEN hol.hol_regional_local = 1 THEN '2 regional/local holiday (day off)'
            WHEN hol.is_work_day = 1        THEN '3 make-up work day'
            WHEN hol.is_earthquake = 1      THEN '4 earthquake window (2016-04-16..05-16)'
            WHEN hol.is_event = 1           THEN '5 other event'
            WHEN d.is_weekend = 1           THEN '6 normal weekend'
            ELSE                                 '7 normal weekday' END AS day_type
FROM sd
JOIN dim_date d ON d.date_key = sd.date_key
LEFT JOIN hol   ON hol.store_key = sd.store_key AND hol.date_key = sd.date_key;

CREATE OR REPLACE VIEW v_forecast_vs_actual AS
SELECT fc.run_id, fc.model_name, fc.fold, fc.h,
       od.full_date AS origin_date, td.full_date AS target_date,
       s.store_nbr, fm.family,
       fc.y_pred, fc.q10, fc.q50, fc.q90,
       fs.sales AS actual_sales,
       fs.sales - fc.y_pred AS error
FROM fact_forecast fc
JOIN dim_date   od ON od.date_key   = fc.origin_date_key
JOIN dim_date   td ON td.date_key   = fc.target_date_key
JOIN dim_store  s  ON s.store_key   = fc.store_key
JOIN dim_family fm ON fm.family_key = fc.family_key
LEFT JOIN fact_sales fs ON fs.date_key = fc.target_date_key AND fs.store_key = fc.store_key
                       AND fs.family_key = fc.family_key AND fs.is_test = 0;

CREATE OR REPLACE VIEW v_sales_by_state_month AS
 SELECT year_num,month_num,state,city,SUM(sales) AS sales
 FROM v_sales_enriched WHERE date_key BETWEEN 20150601 AND 20170815
 GROUP BY year_num,month_num,state,city;

CREATE OR REPLACE VIEW v_sales_geography_rollup AS
SELECT '2015-06-01..2017-08-15' AS data_window,
 IF(GROUPING(state)=1,'(all states)',state) AS state,
 IF(GROUPING(city)=1,'(all cities)',city) AS city,
 CASE WHEN GROUPING(state)=1 THEN 'national' WHEN GROUPING(city)=1 THEN 'state' ELSE 'city' END AS aggregation_level,
 COUNT(DISTINCT store_nbr) AS stores, ROUND(SUM(sales),2) AS total_sales,
 ROUND(100*SUM(sales)/646828330.14,2) AS pct_of_total,
 ROUND(SUM(sales)/COUNT(DISTINCT store_nbr,date_key),2) AS avg_sales_per_store_day
 FROM v_sales_enriched WHERE date_key BETWEEN 20150601 AND 20170815
 GROUP BY state,city WITH ROLLUP;

CREATE OR REPLACE VIEW v_sales_by_store_type AS
SELECT '2015-06-01..2017-08-15' AS data_window,
       IF(GROUPING(store_type) = 1, '(all)', store_type) AS store_type,
       IF(GROUPING(year_num) = 1, '(all years)', year_num) AS year,
       COUNT(DISTINCT store_nbr) AS stores,
       ROUND(SUM(sales), 2) AS total_sales,
       ROUND(SUM(sales) / COUNT(DISTINCT store_nbr, date_key), 2) AS avg_sales_per_store_day
FROM v_sales_enriched
WHERE date_key BETWEEN 20150601 AND 20170815
GROUP BY store_type, year_num WITH ROLLUP
ORDER BY GROUPING(store_type), store_type, GROUPING(year_num), year_num;

CREATE OR REPLACE VIEW v_sales_holiday_vs_normal AS
WITH t AS (
    SELECT day_type, COUNT(*) AS store_days, AVG(store_day_sales) AS avg_sales
    FROM v_store_day_type
    WHERE date_key BETWEEN 20150601 AND 20170815 AND store_day_sales > 0
    GROUP BY day_type
)
SELECT '2015-06-01..2017-08-15 (open store-days)' AS data_window,
       day_type, store_days,
       ROUND(avg_sales, 2) AS avg_sales_per_store_day,
       ROUND(100 * avg_sales / (SELECT avg_sales FROM t WHERE day_type = '7 normal weekday'), 1)
           AS index_vs_normal_weekday
FROM t
ORDER BY day_type;

CREATE OR REPLACE VIEW v_sales_by_promo_band AS
WITH b AS (
    SELECT CASE WHEN onpromotion = 0 THEN '0 none'
                WHEN onpromotion <= 5 THEN '1 low (1-5)'
                WHEN onpromotion <= 20 THEN '2 medium (6-20)'
                WHEN onpromotion <= 50 THEN '3 high (21-50)'
                ELSE '4 very high (>50)' END AS promo_band,
           sales
    FROM v_sales_enriched
    WHERE date_key BETWEEN 20150601 AND 20170815
),
t AS (
    SELECT promo_band, COUNT(*) AS n_rows, SUM(sales) AS total_sales, AVG(sales) AS avg_sales
    FROM b GROUP BY promo_band
)
SELECT '2015-06-01..2017-08-15' AS data_window,
       promo_band, n_rows,
       ROUND(100 * n_rows / 1434510, 1) AS pct_of_rows,
       ROUND(total_sales, 2) AS total_sales,
       ROUND(avg_sales, 2) AS avg_sales_per_row,
       ROUND(100 * avg_sales / (SELECT avg_sales FROM t WHERE promo_band = '0 none'), 1) AS index_vs_no_promo
FROM t
ORDER BY promo_band;

CREATE OR REPLACE VIEW v_sales_family_promotion AS
SELECT '2015-06-01..2017-08-15' AS data_window,
       family,
       ROUND(100 * SUM(onpromotion > 0) / COUNT(*), 1) AS pct_rows_on_promo,
       ROUND(AVG(CASE WHEN onpromotion = 0 THEN sales END), 2) AS avg_sales_no_promo,
       ROUND(AVG(CASE WHEN onpromotion > 0 THEN sales END), 2) AS avg_sales_on_promo,
       ROUND(AVG(CASE WHEN onpromotion > 0 THEN sales END)
             / NULLIF(AVG(CASE WHEN onpromotion = 0 THEN sales END), 0), 2) AS promo_ratio
FROM v_sales_enriched
WHERE date_key BETWEEN 20150601 AND 20170815
GROUP BY family
HAVING SUM(onpromotion > 0) >= 1000 AND SUM(onpromotion = 0) >= 1000
ORDER BY promo_ratio DESC
LIMIT 10;

CREATE OR REPLACE VIEW v_perishable_share AS
SELECT '2015-06-01..2017-08-15' AS data_window,
       IF(GROUPING(year_num) = 1, '(all years)', year_num) AS year,
       ROUND(SUM(sales), 2) AS total_sales,
       ROUND(SUM(CASE WHEN perishable_group = 1 THEN sales ELSE 0 END), 2) AS perishable_sales,
       ROUND(100 * SUM(CASE WHEN perishable_group = 1 THEN sales ELSE 0 END) / SUM(sales), 1) AS perishable_pct
FROM v_sales_enriched
WHERE date_key BETWEEN 20150601 AND 20170815
GROUP BY year_num WITH ROLLUP
ORDER BY GROUPING(year_num), year_num;

CREATE OR REPLACE VIEW v_modelling_base AS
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
