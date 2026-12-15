-- Act 07: Multimodal ObjectRef PDF Proposal Risk Extraction directly from GCS in SQL

CREATE OR REPLACE TABLE `{{project_id}}.{{dataset_id}}.act7_doc_risks` AS
WITH scored AS (
  SELECT
    doc_id,
    campaign_id,
    file_name,
    gcs_uri,
    AI.GENERATE(
      prompt => (
        'Review this partnership proposal PDF. Extract the partner name, proposed fee/budget summary, ',
        'any commercial or operational risk flags (exclusivity clauses, monsoon/weather risks, unrealistic visitor guarantees, cancellation penalties), ',
        'and a concise Approve / Negotiate / Reject recommendation.',
        doc_ref
      ),
      connection_id => '{{connection_ref}}',
      endpoint => '{{gemini_endpoint}}',
      output_schema => 'partner_name STRING, fee_summary STRING, risk_flags STRING, recommendation STRING'
    ) AS out
  FROM `{{project_id}}.{{dataset_id}}.stg_campaign_docs`
)
SELECT
  doc_id,
  campaign_id,
  file_name,
  gcs_uri,
  out.partner_name AS partner_name,
  out.fee_summary AS fee_summary,
  out.risk_flags AS risk_flags,
  out.recommendation AS recommendation
FROM scored
ORDER BY doc_id;
