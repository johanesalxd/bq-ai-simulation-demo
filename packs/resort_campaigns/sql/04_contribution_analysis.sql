-- Act 04: Multi-Dimensional Uplift Root-Cause Attribution (CONTRIBUTION_ANALYSIS + ML.GET_INSIGHTS)

DECLARE test_month DATE DEFAULT (
  SELECT MAX(DATE_TRUNC(date, MONTH))
  FROM `{{project_id}}.{{dataset_id}}.stg_daily_performance`
  WHERE EXTRACT(MONTH FROM date) = 6
);

CREATE OR REPLACE MODEL `{{project_id}}.{{dataset_id}}.act4_contrib_model`
OPTIONS (
  MODEL_TYPE = 'CONTRIBUTION_ANALYSIS',
  CONTRIBUTION_METRIC = 'SUM(revenue_sgd)',
  IS_TEST_COL = 'is_test',
  DIMENSION_ID_COLS = ['origin_market', 'channel', 'partner_tier', 'precinct_id'],
  MIN_APRIORI_SUPPORT = 0.02,
  PRUNING_METHOD = 'PRUNE_REDUNDANT_INSIGHTS'
) AS
SELECT
  COALESCE(origin_market, 'UNKNOWN') AS origin_market,
  COALESCE(channel, 'UNKNOWN') AS channel,
  COALESCE(partner_tier, 'UNKNOWN') AS partner_tier,
  COALESCE(precinct_id, 'UNKNOWN') AS precinct_id,
  CAST(revenue_sgd AS FLOAT64) AS revenue_sgd,
  (DATE_TRUNC(date, MONTH) = test_month) AS is_test
FROM `{{project_id}}.{{dataset_id}}.stg_daily_performance`
WHERE DATE_TRUNC(date, MONTH) IN (test_month, DATE_SUB(test_month, INTERVAL 1 YEAR));

CREATE OR REPLACE TABLE `{{project_id}}.{{dataset_id}}.act4_insights` AS
SELECT *
FROM ML.GET_INSIGHTS(MODEL `{{project_id}}.{{dataset_id}}.act4_contrib_model`)
ORDER BY ABS(unexpected_difference) DESC;
