-- Act 06b: Semantic Retrieval over Unified Async/Sync Embeddings (VECTOR_SEARCH)

CREATE OR REPLACE TABLE `{{project_id}}.{{dataset_id}}.act6_voc_vectors` AS
SELECT
  s.feedback_id,
  s.source,
  s.precinct_id,
  s.created_at,
  s.feedback_text,
  COALESCE(
    IF(ARRAY_LENGTH(s.embedding.result) > 0, s.embedding.result, NULL),
    f.embedding
  ) AS embedding
FROM `{{project_id}}.{{dataset_id}}.act6_voc_semantic` s
LEFT JOIN `{{project_id}}.{{dataset_id}}.act6_voc_embeddings_sync` f
  USING (feedback_id)
WHERE ARRAY_LENGTH(
  COALESCE(
    IF(ARRAY_LENGTH(s.embedding.result) > 0, s.embedding.result, NULL),
    f.embedding
  )
) > 0;

CREATE OR REPLACE TABLE `{{project_id}}.{{dataset_id}}.act6_semantic_matches` AS
SELECT
  base.feedback_id,
  base.source,
  base.precinct_id,
  base.created_at,
  base.feedback_text,
  ROUND(distance, 4) AS cosine_distance
FROM VECTOR_SEARCH(
  TABLE `{{project_id}}.{{dataset_id}}.act6_voc_vectors`,
  'embedding',
  (
    SELECT
      AI.EMBED(
        'ferry pier queue delay, shuttle wait, and crowd barrier safety issue',
        connection_id => '{{connection_ref}}',
        endpoint => '{{embedding_endpoint}}'
      ).result AS query_embedding
  ),
  top_k => 5,
  distance_type => 'COSINE'
)
ORDER BY cosine_distance ASC;
