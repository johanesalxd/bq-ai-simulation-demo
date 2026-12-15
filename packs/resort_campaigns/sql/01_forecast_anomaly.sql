-- Act 01: Zero-shot baseline forecast & anomaly detection (TimesFM 2.5 GA in asia-southeast1)

DECLARE anomaly_cutoff DATE DEFAULT (
  SELECT DATE_SUB(MAX(date), INTERVAL 59 DAY)
  FROM `{{project_id}}.{{dataset_id}}.vw_daily_precinct`
);

CREATE OR REPLACE TABLE `{{project_id}}.{{dataset_id}}.act1_baseline_forecast` AS
SELECT *
FROM AI.FORECAST(
  (
    SELECT date_ts, precinct_id, visitors
    FROM `{{project_id}}.{{dataset_id}}.vw_daily_precinct`
  ),
  data_col => 'visitors',
  timestamp_col => 'date_ts',
  id_cols => ['precinct_id'],
  model => 'TimesFM 2.5',
  horizon => {{horizon}},
  confidence_level => 0.9
);

CREATE OR REPLACE TABLE `{{project_id}}.{{dataset_id}}.act1_anomalies` AS
SELECT *
FROM AI.DETECT_ANOMALIES(
  (
    SELECT date_ts, precinct_id, visitors
    FROM `{{project_id}}.{{dataset_id}}.vw_daily_precinct`
    WHERE date < anomaly_cutoff
  ),
  (
    SELECT date_ts, precinct_id, visitors
    FROM `{{project_id}}.{{dataset_id}}.vw_daily_precinct`
    WHERE date >= anomaly_cutoff
  ),
  data_col => 'visitors',
  timestamp_col => 'date_ts',
  id_cols => ['precinct_id'],
  model => 'TimesFM 2.5',
  anomaly_prob_threshold => 0.95
);
