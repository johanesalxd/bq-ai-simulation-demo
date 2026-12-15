-- Engine-level regional remote Gemini model (for AI.GENERATE_TABLE) and execution log
CREATE OR REPLACE MODEL `{{project_id}}.{{dataset_id}}.gemini_remote`
REMOTE WITH CONNECTION `{{connection_ref}}`
OPTIONS (
  ENDPOINT = '{{gemini_endpoint}}'
);
