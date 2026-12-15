-- Act 03: Partnership Proposal ROI Prediction & Shapley Feature Explainability

CREATE OR REPLACE MODEL `{{project_id}}.{{dataset_id}}.act3_roi_model`
OPTIONS (
  MODEL_TYPE = 'BOOSTED_TREE_REGRESSOR',
  INPUT_LABEL_COLS = ['roi_actual'],
  DATA_SPLIT_METHOD = 'CUSTOM',
  DATA_SPLIT_COL = 'is_eval',
  ENABLE_GLOBAL_EXPLAIN = TRUE,
  APPROX_GLOBAL_FEATURE_CONTRIB = TRUE,
  MAX_TREE_DEPTH = 4,
  MAX_ITERATIONS = 15
) AS
SELECT
  partner_tier,
  partner_tier_index,
  campaign_type,
  precinct_id,
  origin_market,
  channel,
  duration_days,
  start_month,
  marketing_budget_sgd,
  partner_fee_sgd,
  production_cost_sgd,
  promo_discount_pct,
  is_flagship_int,
  is_beach_monsoon,
  roi_actual,
  is_eval
FROM `{{project_id}}.{{dataset_id}}.vw_campaign_features`
WHERE status = 'completed' AND roi_actual IS NOT NULL;

CREATE OR REPLACE TABLE `{{project_id}}.{{dataset_id}}.act3_model_eval` AS
SELECT * FROM ML.EVALUATE(MODEL `{{project_id}}.{{dataset_id}}.act3_roi_model`);

CREATE OR REPLACE TABLE `{{project_id}}.{{dataset_id}}.act3_global_explain` AS
SELECT * FROM ML.GLOBAL_EXPLAIN(MODEL `{{project_id}}.{{dataset_id}}.act3_roi_model`);

CREATE OR REPLACE TABLE `{{project_id}}.{{dataset_id}}.act3_proposal_predictions` AS
SELECT
  campaign_id,
  campaign_name,
  partner_name,
  partner_tier,
  precinct_id,
  origin_market,
  channel,
  marketing_budget_sgd,
  ROUND(predicted_roi_actual, 3) AS predicted_roi,
  ROUND(baseline_prediction_value, 3) AS baseline_roi,
  top_feature_attributions
FROM ML.EXPLAIN_PREDICT(
  MODEL `{{project_id}}.{{dataset_id}}.act3_roi_model`,
  (
    SELECT
      campaign_id,
      campaign_name,
      partner_name,
      partner_tier,
      partner_tier_index,
      campaign_type,
      precinct_id,
      origin_market,
      channel,
      duration_days,
      start_month,
      marketing_budget_sgd,
      partner_fee_sgd,
      production_cost_sgd,
      promo_discount_pct,
      is_flagship_int,
      is_beach_monsoon
    FROM `{{project_id}}.{{dataset_id}}.vw_campaign_features`
    WHERE status = 'proposed'
  ),
  STRUCT(5 AS top_k_features, TRUE AS approx_feature_contrib)
)
ORDER BY predicted_roi DESC;
