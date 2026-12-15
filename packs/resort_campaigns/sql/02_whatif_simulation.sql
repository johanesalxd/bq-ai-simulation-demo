-- Act 02: Counterfactual What-If Campaign ROI Simulation (ARIMA_PLUS_XREG + ML.EXPLAIN_FORECAST)

DECLARE max_hist_date DATE DEFAULT (
  SELECT MAX(date) FROM `{{project_id}}.{{dataset_id}}.vw_daily_precinct`
);

CREATE OR REPLACE MODEL `{{project_id}}.{{dataset_id}}.act2_visitors_xreg`
OPTIONS (
  MODEL_TYPE = 'ARIMA_PLUS_XREG',
  TIME_SERIES_TIMESTAMP_COL = 'date_ts',
  TIME_SERIES_DATA_COL = 'visitors',
  TIME_SERIES_ID_COL = 'precinct_id',
  HOLIDAY_REGION = '{{holiday_region}}',
  DATA_FREQUENCY = 'DAILY',
  AUTO_ARIMA = TRUE
) AS
SELECT
  date_ts,
  precinct_id,
  visitors,
  spend_k_sgd,
  partner_tier_index,
  promo_discount_pct,
  flagship_flag,
  rain_index{{xreg_cols}}
FROM `{{project_id}}.{{dataset_id}}.vw_daily_precinct`;

CREATE OR REPLACE TABLE `{{project_id}}.{{dataset_id}}.act2_xreg_coefficients` AS
SELECT *
FROM ML.ARIMA_COEFFICIENTS(MODEL `{{project_id}}.{{dataset_id}}.act2_visitors_xreg`);

-- Build 31-day future regressor grid for each scenario in sim_scenarios
CREATE OR REPLACE TABLE `{{project_id}}.{{dataset_id}}.act2_scenario_regressors` AS
WITH bau AS (
  SELECT
    precinct_id,
    AVG(spend_k_sgd) AS bau_spend_k
  FROM `{{project_id}}.{{dataset_id}}.vw_daily_precinct`
  WHERE date > DATE_SUB(max_hist_date, INTERVAL 28 DAY)
  GROUP BY precinct_id
),
rain_clim AS (
  SELECT
    EXTRACT(MONTH FROM date) AS month_num,
    AVG(rain_index) AS avg_rain
  FROM `{{project_id}}.{{dataset_id}}.vw_daily_precinct`
  GROUP BY month_num
),
future_dates AS (
  SELECT
    day_offset,
    DATE_ADD(max_hist_date, INTERVAL day_offset DAY) AS f_date,
    TIMESTAMP(DATE_ADD(max_hist_date, INTERVAL day_offset DAY)) AS date_ts
  FROM UNNEST(GENERATE_ARRAY(1, {{horizon}})) AS day_offset
),
precincts AS (
  SELECT DISTINCT precinct_id FROM `{{project_id}}.{{dataset_id}}.stg_precincts_geo`
),
scn_counts AS (
  SELECT
    s.scenario_id,
    COUNT(p.precinct_id) AS n_target_precincts
  FROM `{{project_id}}.{{dataset_id}}.sim_scenarios` s
  JOIN precincts p
    ON s.target_precincts = 'ALL'
    OR p.precinct_id IN UNNEST(SPLIT(s.target_precincts, ','))
  GROUP BY s.scenario_id
)
SELECT
  s.scenario_id,
  fd.day_offset,
  fd.date_ts,
  p.precinct_id,
  bau.bau_spend_k + IF(
    (s.target_precincts = 'ALL' OR p.precinct_id IN UNNEST(SPLIT(s.target_precincts, ',')))
      AND fd.day_offset BETWEEN s.start_day_offset AND (s.start_day_offset + s.duration_days - 1),
    (s.incremental_budget_sgd / 1000.0) / (s.duration_days * sc.n_target_precincts),
    0.0
  ) AS spend_k_sgd,
  CAST(IF(
    (s.target_precincts = 'ALL' OR p.precinct_id IN UNNEST(SPLIT(s.target_precincts, ',')))
      AND fd.day_offset BETWEEN s.start_day_offset AND (s.start_day_offset + s.duration_days - 1),
    s.partner_tier_index,
    0
  ) AS FLOAT64) AS partner_tier_index,
  CAST(IF(
    (s.target_precincts = 'ALL' OR p.precinct_id IN UNNEST(SPLIT(s.target_precincts, ',')))
      AND fd.day_offset BETWEEN s.start_day_offset AND (s.start_day_offset + s.duration_days - 1),
    s.promo_discount_pct,
    0.0
  ) AS FLOAT64) AS promo_discount_pct,
  CAST(IF(
    (s.target_precincts = 'ALL' OR p.precinct_id IN UNNEST(SPLIT(s.target_precincts, ',')))
      AND fd.day_offset BETWEEN s.start_day_offset AND (s.start_day_offset + s.duration_days - 1),
    s.is_flagship_event,
    0
  ) AS FLOAT64) AS flagship_flag,
  COALESCE(rc.avg_rain, 0.35) AS rain_index{{xreg_future_select}}
FROM `{{project_id}}.{{dataset_id}}.sim_scenarios` s
JOIN scn_counts sc USING (scenario_id)
CROSS JOIN future_dates fd
CROSS JOIN precincts p
JOIN bau USING (precinct_id)
LEFT JOIN rain_clim rc ON rc.month_num = EXTRACT(MONTH FROM fd.f_date);

CREATE OR REPLACE TABLE `{{project_id}}.{{dataset_id}}.act2_whatif_forecast` (
  scenario_id STRING,
  precinct_id STRING,
  time_series_timestamp TIMESTAMP,
  time_series_type STRING,
  time_series_data FLOAT64,
  prediction_interval_lower_bound FLOAT64,
  prediction_interval_upper_bound FLOAT64
);

FOR rec IN (SELECT scenario_id FROM `{{project_id}}.{{dataset_id}}.sim_scenarios` ORDER BY scenario_id)
DO
  INSERT INTO `{{project_id}}.{{dataset_id}}.act2_whatif_forecast`
  SELECT
    rec.scenario_id AS scenario_id,
    precinct_id,
    time_series_timestamp,
    time_series_type,
    time_series_data,
    prediction_interval_lower_bound,
    prediction_interval_upper_bound
  FROM ML.EXPLAIN_FORECAST(
    MODEL `{{project_id}}.{{dataset_id}}.act2_visitors_xreg`,
    STRUCT({{horizon}} AS horizon, 0.9 AS confidence_level),
    (
      SELECT
        date_ts,
        precinct_id,
        spend_k_sgd,
        partner_tier_index,
        promo_discount_pct,
        flagship_flag,
        rain_index{{xreg_cols}}
      FROM `{{project_id}}.{{dataset_id}}.act2_scenario_regressors`
      WHERE scenario_id = rec.scenario_id
    )
  )
  WHERE time_series_type = 'forecast';
END FOR;

-- Compute net ROI, incremental visitors, margin, discount cannibalization & payback day
CREATE OR REPLACE TABLE `{{project_id}}.{{dataset_id}}.act2_scenario_roi` AS
WITH rpv AS (
  SELECT
    precinct_id,
    SAFE_DIVIDE(SUM(CAST(revenue_sgd AS FLOAT64)), SUM(CAST(visitors AS FLOAT64))) AS rpv_sgd
  FROM `{{project_id}}.{{dataset_id}}.stg_daily_performance`
  WHERE date > DATE_SUB(max_hist_date, INTERVAL 365 DAY)
  GROUP BY precinct_id
),
base_fc AS (
  SELECT precinct_id, time_series_timestamp, time_series_data AS base_visitors
  FROM `{{project_id}}.{{dataset_id}}.act2_whatif_forecast`
  WHERE scenario_id = 'S0_BASELINE'
),
daily_delta AS (
  SELECT
    f.scenario_id,
    r.day_offset,
    SUM(GREATEST(f.time_series_data - b.base_visitors, 0.0)) AS incr_visitors,
    SUM(
      GREATEST(f.time_series_data - b.base_visitors, 0.0)
      * rpv.rpv_sgd * (1.0 - r.promo_discount_pct * 0.5 / 100.0) * 0.55
    ) AS incr_margin_sgd,
    SUM(b.base_visitors * rpv.rpv_sgd * (r.promo_discount_pct * 0.5 / 100.0)) AS discount_cost_sgd
  FROM `{{project_id}}.{{dataset_id}}.act2_whatif_forecast` f
  JOIN base_fc b USING (precinct_id, time_series_timestamp)
  JOIN `{{project_id}}.{{dataset_id}}.act2_scenario_regressors` r
    ON r.scenario_id = f.scenario_id
    AND r.precinct_id = f.precinct_id
    AND r.date_ts = f.time_series_timestamp
  JOIN rpv ON rpv.precinct_id = f.precinct_id
  GROUP BY f.scenario_id, r.day_offset
),
cum_payback AS (
  SELECT
    d.scenario_id,
    MIN(IF(cum_margin >= (s.incremental_budget_sgd + s.partner_fee_sgd + s.production_cost_sgd + cum_disc), d.day_offset, NULL)) AS payback_day
  FROM (
    SELECT
      scenario_id,
      day_offset,
      SUM(incr_margin_sgd) OVER (PARTITION BY scenario_id ORDER BY day_offset) AS cum_margin,
      SUM(discount_cost_sgd) OVER (PARTITION BY scenario_id ORDER BY day_offset) AS cum_disc
    FROM daily_delta
  ) d
  JOIN `{{project_id}}.{{dataset_id}}.sim_scenarios` s USING (scenario_id)
  GROUP BY d.scenario_id
)
SELECT
  s.scenario_id,
  s.scenario_name,
  ROUND(SUM(d.incr_visitors)) AS incremental_visitors,
  ROUND(SUM(d.incr_margin_sgd), 2) AS incremental_margin_sgd,
  ROUND(SUM(d.discount_cost_sgd), 2) AS discount_cost_sgd,
  ROUND(s.incremental_budget_sgd + s.partner_fee_sgd + s.production_cost_sgd + SUM(d.discount_cost_sgd), 2) AS total_investment_sgd,
  ROUND(
    SAFE_DIVIDE(
      SUM(d.incr_margin_sgd) - (s.incremental_budget_sgd + s.partner_fee_sgd + s.production_cost_sgd + SUM(d.discount_cost_sgd)),
      NULLIF(s.incremental_budget_sgd + s.partner_fee_sgd + s.production_cost_sgd + SUM(d.discount_cost_sgd), 0.0)
    ),
    4
  ) AS net_roi,
  cp.payback_day
FROM `{{project_id}}.{{dataset_id}}.sim_scenarios` s
JOIN daily_delta d USING (scenario_id)
LEFT JOIN cum_payback cp USING (scenario_id)
GROUP BY
  s.scenario_id,
  s.scenario_name,
  s.incremental_budget_sgd,
  s.partner_fee_sgd,
  s.production_cost_sgd,
  cp.payback_day
ORDER BY net_roi DESC NULLS LAST;
