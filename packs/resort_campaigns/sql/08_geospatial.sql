-- Act 08: Native BigQuery Geospatial Precinct Summary, Entry Catchment & GPS Mismatch Detection

CREATE OR REPLACE TABLE `{{project_id}}.{{dataset_id}}.act8_precinct_geo_summary`
CLUSTER BY boundary AS
WITH perf AS (
  SELECT
    precinct_id,
    SUM(visitors) AS total_visitors,
    ROUND(SUM(CAST(revenue_sgd AS FLOAT64)), 2) AS total_revenue_sgd,
    ROUND(SUM(CAST(marketing_spend_sgd AS FLOAT64)), 2) AS total_spend_sgd
  FROM `{{project_id}}.{{dataset_id}}.stg_daily_performance`
  GROUP BY precinct_id
),
voc AS (
  SELECT
    p.precinct_id,
    COUNT(f.feedback_id) AS voc_count,
    COUNTIF(f.sentiment = 'negative') AS negative_voc_count,
    COUNTIF(f.location IS NOT NULL AND ST_DWITHIN(f.location, p.entry_point, 300)) AS entry_300m_reports
  FROM `{{project_id}}.{{dataset_id}}.stg_precincts_geo` p
  LEFT JOIN `{{project_id}}.{{dataset_id}}.act5_voc_enriched` f
    ON f.precinct_id = p.precinct_id
  GROUP BY p.precinct_id
)
SELECT
  p.precinct_id,
  p.precinct_name,
  p.precinct_type,
  p.centroid,
  p.boundary,
  S2_CELLIDFROMPOINT(p.centroid, 13) AS s2_cell_l13,
  ROUND(p.area_sqm / 10000.0, 2) AS area_hectares,
  COALESCE(perf.total_visitors, 0) AS total_visitors,
  COALESCE(perf.total_revenue_sgd, 0.0) AS total_revenue_sgd,
  COALESCE(perf.total_spend_sgd, 0.0) AS total_spend_sgd,
  COALESCE(voc.voc_count, 0) AS voc_count,
  COALESCE(voc.negative_voc_count, 0) AS negative_voc_count,
  COALESCE(voc.entry_300m_reports, 0) AS entry_300m_reports
FROM `{{project_id}}.{{dataset_id}}.stg_precincts_geo` p
LEFT JOIN perf USING (precinct_id)
LEFT JOIN voc USING (precinct_id);

CREATE OR REPLACE TABLE `{{project_id}}.{{dataset_id}}.act8_gps_mismatches` AS
SELECT
  f.feedback_id,
  f.source,
  f.precinct_id AS declared_precinct_id,
  actual_p.precinct_id AS gps_precinct_id,
  actual_p.precinct_name AS gps_precinct_name,
  ROUND(ST_DISTANCE(f.location, decl_p.centroid), 1) AS dist_from_declared_m,
  f.location,
  f.feedback_text
FROM `{{project_id}}.{{dataset_id}}.stg_customer_feedback` f
JOIN `{{project_id}}.{{dataset_id}}.stg_precincts_geo` actual_p
  ON f.location IS NOT NULL AND ST_INTERSECTS(actual_p.boundary, f.location)
LEFT JOIN `{{project_id}}.{{dataset_id}}.stg_precincts_geo` decl_p
  ON decl_p.precinct_id = f.precinct_id
WHERE f.precinct_id IS NOT NULL
  AND actual_p.precinct_id != f.precinct_id;
