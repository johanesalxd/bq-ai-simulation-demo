-- Act 05: Multilingual VoC Enrichment (AI.GENERATE, AI.CLASSIFY, AI.IF, AI.SCORE, AI.GENERATE_TABLE)

CREATE OR REPLACE TABLE `{{project_id}}.{{dataset_id}}.act5_voc_enriched` AS
WITH base AS (
  SELECT
    feedback_id,
    source,
    created_at,
    precinct_id,
    campaign_id,
    origin_market,
    language,
    rating,
    feedback_text,
    location,
    AI.GENERATE(
      prompt => CONCAT(
        'Analyze this resort guest comment. Return concise topic, sentiment (positive/neutral/negative), ',
        'English translation, urgency (1-5), and whether it mentions a campaign/event: ',
        feedback_text
      ),
      connection_id => '{{connection_ref}}',
      endpoint => '{{gemini_endpoint}}',
      output_schema => 'topic STRING, sentiment STRING, english_translation STRING, urgency INT64, mentions_campaign BOOL'
    ) AS gen,
    AI.CLASSIFY(
      feedback_text,
      [
        'transport_ferry',
        'crowding_safety',
        'event_experience',
        'pricing_value',
        'food_dining',
        'cleanliness_facilities',
        'staff_service',
        'digital_ticketing'
      ],
      connection_id => '{{connection_ref}}',
      endpoint => '{{gemini_endpoint}}'
    ) AS category,
    AI.SCORE(
      CONCAT('Score operational urgency from 1 (routine praise) to 10 (immediate safety or outage risk): ', feedback_text),
      connection_id => '{{connection_ref}}',
      endpoint => '{{gemini_endpoint}}'
    ) AS severity_score
  FROM `{{project_id}}.{{dataset_id}}.vw_feedback_ai_sample`
)
SELECT
  feedback_id,
  source,
  created_at,
  precinct_id,
  campaign_id,
  origin_market,
  language,
  rating,
  feedback_text,
  location,
  gen.topic AS topic,
  LOWER(gen.sentiment) AS sentiment,
  gen.english_translation AS english_translation,
  gen.urgency AS urgency,
  gen.mentions_campaign AS mentions_campaign,
  category,
  ROUND(severity_score, 1) AS severity_score
FROM base;

CREATE OR REPLACE TABLE `{{project_id}}.{{dataset_id}}.act5_safety_alerts` AS
WITH candidates AS (
  SELECT *
  FROM `{{project_id}}.{{dataset_id}}.act5_voc_enriched`
  WHERE category = 'crowding_safety' OR severity_score >= 7.0 OR sentiment = 'negative'
)
SELECT
  feedback_id,
  created_at,
  precinct_id,
  category,
  severity_score,
  english_translation
FROM candidates
WHERE AI.IF(
  CONCAT(
    'Does this guest report describe a physical safety risk, crowd crush, barrier failure, or medical hazard? ',
    COALESCE(english_translation, feedback_text)
  ),
  connection_id => '{{connection_ref}}',
  endpoint => '{{gemini_endpoint}}'
);

CREATE OR REPLACE TABLE `{{project_id}}.{{dataset_id}}.act5_complaint_actions` AS
SELECT
  feedback_id,
  precinct_id,
  category,
  severity_score,
  root_cause,
  recommended_action,
  owner_team
FROM AI.GENERATE_TABLE(
  MODEL `{{project_id}}.{{dataset_id}}.gemini_remote`,
  (
    SELECT
      feedback_id,
      precinct_id,
      category,
      severity_score,
      CONCAT(
        'Identify the concise operational root cause, immediate recommended action, and owner team ',
        '(Transport Ops, Crowd Safety, Venue Ops, Partner Mgmt, Guest Care) for this complaint: ',
        COALESCE(english_translation, feedback_text)
      ) AS prompt
    FROM `{{project_id}}.{{dataset_id}}.act5_voc_enriched`
    WHERE source = 'crm_complaint' OR severity_score >= 7.0
    ORDER BY severity_score DESC
    LIMIT 25
  ),
  STRUCT('root_cause STRING, recommended_action STRING, owner_team STRING' AS output_schema)
);
