-- DQL: (a) geography; (b) type; (c) day type; (d/d2) promotion; (e) perishables; (f) monitor.
-- Each result carries its data window. Roll-up levels must not be summed together.
USE store_sales_dw;

SELECT * FROM v_sales_geography_rollup ORDER BY state,aggregation_level,city;

SELECT * FROM v_sales_by_store_type;

SELECT * FROM v_sales_holiday_vs_normal;

SELECT * FROM v_sales_by_promo_band;

SELECT * FROM v_sales_family_promotion;

SELECT * FROM v_perishable_share;

SELECT 'fact_forecast (monitoring)' AS data_window,
       COUNT(*) AS forecast_rows,
       COUNT(actual_sales) AS rows_with_actual
FROM v_forecast_vs_actual;
