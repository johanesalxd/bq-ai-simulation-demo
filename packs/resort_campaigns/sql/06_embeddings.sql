-- Act 06: Autonomous Embedding Generation (GA in asia-southeast1 with regional gemini-embedding-001)

CREATE OR REPLACE TABLE `{{project_id}}.{{dataset_id}}.act6_voc_semantic` (
  feedback_id STRING,
  source STRING,
  precinct_id STRING,
  created_at TIMESTAMP,
  feedback_text STRING,
  embedding STRUCT<result ARRAY<FLOAT64>, status STRING>
    GENERATED ALWAYS AS (
      AI.EMBED(
        feedback_text,
        connection_id => '{{connection_ref}}',
        endpoint => '{{embedding_endpoint}}'
      )
    ) STORED OPTIONS (asynchronous = TRUE)
);

INSERT INTO `{{project_id}}.{{dataset_id}}.act6_voc_semantic`
  (feedback_id, source, precinct_id, created_at, feedback_text)
SELECT
  feedback_id,
  source,
  precinct_id,
  created_at,
  feedback_text
FROM `{{project_id}}.{{dataset_id}}.vw_feedback_ai_sample`;

-- Empty sync fallback table populated by runner hook only if async embeddings are still catching up
CREATE OR REPLACE TABLE `{{project_id}}.{{dataset_id}}.act6_voc_embeddings_sync` (
  feedback_id STRING,
  embedding ARRAY<FLOAT64>
);
