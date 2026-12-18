# BigQuery AI Simulation & Analytics Demo (`bqsim`)

Turnkey, single-region (`asia-southeast1`) BigQuery showcase demonstrating zero-shot forecasting, counterfactual campaign ROI simulation, explainable ML, multilingual VoC enrichment, autonomous vector search, multimodal PDF risk extraction, and geospatial analytics on an anonymized destination resort dataset (**Coralis Island Resort**).

## TL;DR — 3-Step Pilot Path & Ownership Boundaries

1. **Try the turnkey synthetic demo today (Data Analytics Specialist):** Deploy this repo as-is on a baseline GCP project (`$0/hr` idle) to explore all 8 BigQuery AI acts, notebooks, Knowledge Catalog UI tabs, and Conversational Analytics agents hands-on.
2. **Customize to your data or schema (Data Analytics Specialist + Platform Architect):** Share either real CSV/Parquet exports (under NDA in your GCP tenant) or table schemas only (to tailor the synthetic generator) via one `schema_map.yaml` edit—while your **Platform Architect / IT team** owns the customer GCP project, landing zone, VPC-SC, and security controls.
3. **Production / live system integration (Delivery Partner / Consulting — out of CE demo scope):** Live pipelines into existing warehouses (Snowflake/Iceberg), enterprise platforms, and production IaC hardening are scoped separately with a Delivery Partner or Consulting team.

## Architecture

```text
Synthetic / Customer CSV & Parquet + GCS PDFs
   │  (--data-dir + schema_map.yaml)
   ▼
raw_* tables ──▶ stg_* views ──▶ vw_* modeling views (asia-southeast1)
                                     │
   ┌─────────────────────────────────┼─────────────────────────────────┐
   ▼                                 ▼                                 ▼
Forecasting & What-If (Acts 1-4)  Multimodal & Geo AI (Acts 5-8)   Optional Governance
• AI.FORECAST / AI.DETECT_ANOMALIES • AI.GENERATE / CLASSIFY / IF   • --with-knowledge-catalog
• ARIMA_PLUS_XREG + EXPLAIN_FORECAST• AI.SCORE / AI.GENERATE_TABLE  • --with-data-insights
• BOOSTED_TREE + CONTRIBUTION_ANALY.• AI.EMBED + VECTOR_SEARCH      • --with-bq-ca
                                    • OBJ.MAKE_REF + ST_* / S2_*
```

## Quickstart

```bash
uv sync --extra notebooks          # installs CLI + bigframes/plotly for notebooks
cp .env.example .env               # set BQSIM_PROJECT=<your-gcp-project-id>

# 1. Strict Singapore-only baseline (Acts 1–8 pinned to asia-southeast1)
uv run python scripts/demo_cli.py preflight
uv run python scripts/demo_cli.py generate
uv run python scripts/demo_cli.py up --dry-run
uv run python scripts/demo_cli.py up
uv run python scripts/demo_cli.py run
uv run python scripts/demo_cli.py verify

# 2. Full sandbox showcase (adds all-table Studio Profile/Insights + auto-applied descriptions + 2 BQ CA Agents)
uv run python scripts/demo_cli.py preflight --with-knowledge-catalog --with-data-insights --with-bq-ca
uv run python scripts/demo_cli.py run \
  --with-knowledge-catalog --with-data-insights --with-bq-ca

# 3. Refresh/re-label Studio UI scans or BQ CA agents standalone (without re-running SQL acts)
uv run python scripts/demo_cli.py run --acts none \
  --with-knowledge-catalog --with-data-insights --with-bq-ca
```

### BigQuery Studio UI Tabs & Dual BQ CA Agents

- **Data profile, Insights & auto-applied descriptions (`--with-knowledge-catalog --with-data-insights`):** Dynamically discovers every BigQuery `TABLE` in the dataset (26 tables in `resort_campaigns`: `raw_*`, `sim_scenarios`, and all `act1_*`–`act8_*`; logical `VIEW`s are platform-excluded from Dataplex DataScans), runs Data Profiles first so Gemini grounds insights on real statistics, attaches `dataplex-*-published-*` BigQuery Studio UI labels, and automatically writes Gemini's dataset overview, table descriptions, and column descriptions directly to BigQuery Details & Schema metadata (equivalent to clicking *Save to details* + *Save to schema*). *(Re-running SQL acts alone replaces tables and clears table labels/descriptions; append `--acts none --with-knowledge-catalog --with-data-insights` to re-apply.)*
- **Dual Conversational Analytics Data Agents (`--with-bq-ca`):** Provisions two complementary agents in BigQuery Studio (both use `python.enabled=true`, `10 GiB` query cap, and default model supporting **Thinking mode**—toggle **Thinking** in BigQuery Studio UI for complex prompts):
  1. `bqsim-decision-simulator-agent` (**Curated Acts 1–8**): Grounded strictly on the 12 materialized `act1_*`–`act8_*` tables for fast, reproducible executive readouts.
  2. `bqsim-live-explorer-agent` (**Raw Views · No Notebooks**): Attached only to base staging/modeling views (zero `act*` tables) with explicit demo-truth system instructions—runs live `AI.FORECAST`, GIS `ST_*`, prompt-capped `LIMIT 20` `AI.*` (hard-capped at `250` rows by `vw_feedback_ai_sample`), and exploratory Python what-if estimates while noting BQ CA's read-only platform boundary (no `CREATE MODEL` DDL) and refusing raw GCS PDF guessing.

### Notebooks & Teardown

Open `notebooks/01_campaign_simulation_and_forecasting.ipynb` (Acts 1–4) and `notebooks/02_multimodal_voc_and_geospatial.ipynb` (Acts 5–8) in BigQuery Studio or Colab Enterprise; both read `agent-config.json` automatically (generated by `up`).

```bash
uv run python scripts/demo_cli.py down --confirm <your-gcp-project-id>
uv run python scripts/demo_cli.py verify --zero-cost
```

## 8-Act BigQuery AI Showcase

| Act | Capability & BigQuery Features | Output Tables | Reference |
| :--- | :--- | :--- | :--- |
| 1 | Zero-shot TimesFM 2.5 forecast & anomalies (`AI.FORECAST`, `AI.DETECT_ANOMALIES`) | `act1_baseline_forecast`, `act1_anomalies` | [AI.FORECAST](https://docs.cloud.google.com/bigquery/docs/reference/standard-sql/bigqueryml-syntax-ai-forecast) · [AI.DETECT_ANOMALIES](https://docs.cloud.google.com/bigquery/docs/reference/standard-sql/bigqueryml-syntax-ai-detect-anomalies) |
| 2 | Counterfactual What-If ROI simulator (`ARIMA_PLUS_XREG`, `ML.EXPLAIN_FORECAST`) | `act2_whatif_forecast`, `act2_scenario_roi` | [ARIMA_PLUS_XREG](https://docs.cloud.google.com/bigquery/docs/reference/standard-sql/bigqueryml-syntax-create-time-series) |
| 3 | Proposal ROI scoring & Shapley attributions (`BOOSTED_TREE_REGRESSOR`, `ML.EXPLAIN_PREDICT`) | `act3_proposal_predictions`, `act3_global_explain` | [BOOSTED_TREE](https://docs.cloud.google.com/bigquery/docs/reference/standard-sql/bigqueryml-syntax-create-boosted-tree) · [ML.EXPLAIN_PREDICT](https://docs.cloud.google.com/bigquery/docs/reference/standard-sql/bigqueryml-syntax-explain-predict) |
| 4 | Multi-dimensional uplift root cause (`CONTRIBUTION_ANALYSIS`, `ML.GET_INSIGHTS`) | `act4_insights` | [CONTRIBUTION_ANALYSIS](https://docs.cloud.google.com/bigquery/docs/reference/standard-sql/bigqueryml-syntax-create-contribution-analysis) |
| 5 | Multilingual VoC enrichment (`AI.GENERATE`, `AI.CLASSIFY`, `AI.IF`, `AI.SCORE`, `AI.GENERATE_TABLE`) | `act5_voc_enriched`, `act5_safety_alerts`, `act5_complaint_actions` | [AI.GENERATE](https://docs.cloud.google.com/bigquery/docs/reference/standard-sql/bigqueryml-syntax-ai-generate) · [AI.GENERATE_TABLE](https://docs.cloud.google.com/bigquery/docs/reference/standard-sql/bigqueryml-syntax-generate-table) |
| 6 | Autonomous embeddings & semantic search (`AI.EMBED`, `VECTOR_SEARCH`, `AI.SEARCH`) | `act6_voc_semantic`, `act6_semantic_matches` | [Autonomous Embeddings](https://docs.cloud.google.com/bigquery/docs/autonomous-embedding-generation) · [AI.SEARCH](https://docs.cloud.google.com/bigquery/docs/reference/standard-sql/bigqueryml-syntax-ai-search) |
| 7 | Multimodal GCS PDF risk extraction (`OBJ.MAKE_REF`, `AI.GENERATE`) | `act7_doc_risks` | [Multimodal ObjectRef](https://docs.cloud.google.com/bigquery/docs/analyze-multimodal-data) · [ObjectRef](https://docs.cloud.google.com/bigquery/docs/work-with-objectref) |
| 8 | Precinct spatial catchment & GPS mismatch (`ST_DWITHIN`, `ST_INTERSECTS`, `S2_CELLIDFROMPOINT`) | `act8_precinct_geo_summary`, `act8_gps_mismatches` | [Geospatial](https://docs.cloud.google.com/bigquery/docs/geospatial-data) · [Geo Viz](https://docs.cloud.google.com/bigquery/docs/geospatial-visualize) |

Additional Act 5/6/1 docs: [TimesFM](https://docs.cloud.google.com/bigquery/docs/timesfm-model) · [AI.CLASSIFY](https://docs.cloud.google.com/bigquery/docs/reference/standard-sql/bigqueryml-syntax-ai-classify) · [AI.IF](https://docs.cloud.google.com/bigquery/docs/reference/standard-sql/bigqueryml-syntax-ai-if) · [AI.SCORE](https://docs.cloud.google.com/bigquery/docs/reference/standard-sql/bigqueryml-syntax-ai-score) · [VECTOR_SEARCH](https://docs.cloud.google.com/bigquery/docs/reference/standard-sql/search_functions) · [Programmatic Analysis](https://docs.cloud.google.com/bigquery/docs/programmatic-analysis)

## Single-Region Residency & Modular Add-Ons

All core datasets, GCS PDFs, Cloud Resource Connections, TimesFM 2.5, `gemini-3.5-flash`, and `gemini-embedding-001` endpoints pin strictly to `asia-southeast1` by default.

| Mode / Flag | Scope & Residency | Cost / Behavior | Docs |
| :--- | :--- | :--- | :--- |
| Default (`preflight`/`up`/`run`) | Core Acts 1–8 pinned to `asia-southeast1` | On-demand BQ + regional Vertex AI; `$0/hr` idle | [Programmatic Analysis](https://docs.cloud.google.com/bigquery/docs/programmatic-analysis) |
| `--with-knowledge-catalog` | Knowledge Catalog Data Profiling across all dataset `TABLE`s (SG GA) | Publishes + labels BigQuery Studio **Data profile** tab (supports `--acts none`) | [Data Profiling](https://docs.cloud.google.com/knowledge-catalog/docs/data-profiling-overview) |
| `--with-data-insights` | Opt-in Dataset + all-table Data Insights + auto-applied Details/Schema descriptions | Publishes + labels Studio **Insights** tabs and saves Gemini descriptions to BQ metadata (global Gemini outside US/EU today) | [Data Insights](https://docs.cloud.google.com/bigquery/docs/data-insights) |
| `--with-bq-ca` | Provisions 2 BQ CA Data Agents (`decision-simulator` + `live-explorer`) | Global outside US/EU today; 1:1 deleted by `down` | [Conversational Analytics](https://docs.cloud.google.com/bigquery/docs/conversational-analytics) |
| `--with-reservation` / `--with-colab-runtime` | Opt-in `0->50` Enterprise slots / Colab runtime template | Auto-scales to `0`; 1:1 deleted by `down` | — |

## Extending & Swapping Data

- **Bring Customer Data:** See [docs/customer-data-swap.md](docs/customer-data-swap.md) to map external CSV or Parquet schemas via `--data-dir` and `schema_map.yaml`.
- **Add Domain Packs:** See [packs/urban_geospatial/README.md](packs/urban_geospatial/README.md) for the multi-pack plugin contract.
- **Agent & Contributor Index:** See [AGENTS.md](AGENTS.md) and [docs/llms.txt](docs/llms.txt) for architecture invariants, verification commands, and fail-closed `hooks/pre-push` setup.
