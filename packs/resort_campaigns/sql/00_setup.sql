-- Act 00: Canonical modeling views over stg_* (zero raw_* references)

CREATE OR REPLACE VIEW `{{project_id}}.{{dataset_id}}.vw_daily_precinct` AS
WITH bounds AS (
  SELECT MIN(date) AS min_d, MAX(date) AS max_d
  FROM `{{project_id}}.{{dataset_id}}.stg_daily_performance`
),
grid AS (
  SELECT d AS date, p.precinct_id
  FROM bounds,
  UNNEST(GENERATE_DATE_ARRAY(bounds.min_d, bounds.max_d)) AS d
  CROSS JOIN (SELECT DISTINCT precinct_id FROM `{{project_id}}.{{dataset_id}}.stg_precincts_geo`) p
),
agg AS (
  SELECT
    date,
    precinct_id,
    CAST(SUM(visitors) AS FLOAT64) AS visitors,
    CAST(SUM(revenue_sgd) AS FLOAT64) AS revenue_sgd,
    CAST(SUM(marketing_spend_sgd) / 1000.0 AS FLOAT64) AS spend_k_sgd,
    CAST(MAX(partner_tier_index) AS FLOAT64) AS partner_tier_index,
    CAST(MAX(promo_discount_pct) AS FLOAT64) AS promo_discount_pct,
    CAST(MAX(IF(is_flagship_event, 1, 0)) AS FLOAT64) AS flagship_flag,
    CAST(AVG(rain_index) AS FLOAT64) AS rain_index{{xreg_agg_select}}
  FROM `{{project_id}}.{{dataset_id}}.stg_daily_performance`
  GROUP BY date, precinct_id
)
SELECT
  g.date,
  TIMESTAMP(g.date) AS date_ts,
  g.precinct_id,
  COALESCE(a.visitors, 0.0) AS visitors,
  COALESCE(a.revenue_sgd, 0.0) AS revenue_sgd,
  COALESCE(a.spend_k_sgd, 0.0) AS spend_k_sgd,
  COALESCE(a.partner_tier_index, 0.0) AS partner_tier_index,
  COALESCE(a.promo_discount_pct, 0.0) AS promo_discount_pct,
  COALESCE(a.flagship_flag, 0.0) AS flagship_flag,
  COALESCE(a.rain_index, 0.3) AS rain_index{{xreg_select}},
  (a.visitors IS NULL) AS is_imputed
FROM grid g
LEFT JOIN agg a
  USING (date, precinct_id);

CREATE OR REPLACE VIEW `{{project_id}}.{{dataset_id}}.vw_campaign_features` AS
SELECT
  campaign_id,
  campaign_name,
  partner_name,
  status,
  partner_tier,
  partner_tier_index,
  campaign_type,
  precinct_id,
  origin_market,
  channel,
  duration_days,
  start_month,
  CAST(marketing_budget_sgd AS FLOAT64) AS marketing_budget_sgd,
  CAST(partner_fee_sgd AS FLOAT64) AS partner_fee_sgd,
  CAST(production_cost_sgd AS FLOAT64) AS production_cost_sgd,
  CAST(promo_discount_pct AS FLOAT64) AS promo_discount_pct,
  IF(is_flagship_event, 1, 0) AS is_flagship_int,
  IF(precinct_id = 'P1' AND start_month IN (11, 12, 1), 1, 0) AS is_beach_monsoon,
  roi_actual,
  (MOD(ABS(FARM_FINGERPRINT(campaign_id)), 5) = 0) AS is_eval
FROM `{{project_id}}.{{dataset_id}}.stg_campaigns`;

CREATE OR REPLACE VIEW `{{project_id}}.{{dataset_id}}.vw_feedback_ai_sample` AS
SELECT *
FROM `{{project_id}}.{{dataset_id}}.stg_customer_feedback`
QUALIFY ROW_NUMBER() OVER (ORDER BY FARM_FINGERPRINT(feedback_id)) <= {{ai_row_limit}};
