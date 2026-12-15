# Customer Data Swap Guide (`--data-dir` + `schema_map.yaml`)

Swap the synthetic CSVs for real customer CSV or Parquet exports without editing any SQL act. `bqsim` loads each file into `raw_<entity>` and compiles a typed, sanitized `stg_<entity>` view against `packs/resort_campaigns/pack.yaml`.

## How It Works

1. Place your customer files (CSV or Parquet) in a local directory (for example `./customer_drop/`), plus an optional `docs/*.pdf` folder for Act 7.
2. Copy and adapt the `schema_map.yaml` below to map your raw column names to the pack contract.
3. Pass `--schema-map` to **both** `up` (creates `stg_*` views) and `run` (injects any `extra_regressors` into `vw_daily_precinct` and Act 2).

## Complete Working `schema_map.yaml` Example

This example demonstrates every supported mapping primitive: `date_format`, `transform`, `value_map` (+ `unmapped`), `scale`, `default`, `geo_from` (`lat`/`lon` and `wkt`), and `extra_regressors`.

```yaml
schema_map_version: 1
pack: resort_campaigns

entities:
  precincts_geo:
    source: { path: "zones.parquet", format: parquet }
    columns:
      precinct_id: { from: "ZONE_CODE", transform: [trim, upper] }
      precinct_name: { from: "ZONE_NAME", transform: [trim] }
      precinct_type: { from: "CATEGORY", transform: [trim, lower] }
      centroid: { geo_from: { lat: "LAT_DEG", lon: "LON_DEG" } }
      boundary: { geo_from: { wkt: "POLYGON_WKT" } }
      capacity_daily: { from: "DAILY_CAP" }

  campaigns:
    source:
      path: "campaigns_export.csv"
      format: csv
      csv: { delimiter: ",", skip_leading_rows: 1, encoding: "UTF-8" }
    columns:
      campaign_id: { from: "CAMP_ID", transform: [trim, upper] }
      campaign_name: { from: "CAMP_TITLE", transform: [trim] }
      partner_name: { from: "PARTNER", transform: [trim] }
      partner_tier:
        from: "PARTNER_LEVEL"
        transform: [trim, upper]
        value_map: { "TIER_1": "PLATINUM", "TIER_2": "GOLD", "TIER_3": "SILVER" }
        unmapped: "COMMUNITY"
      precinct_id: { from: "ZONE_CODE", transform: [trim, upper] }
      origin_market: { from: "MARKET", transform: [trim, upper] }
      channel: { default: "paid_social" }
      start_date: { from: "START_DT", parse: { date_format: "%d/%m/%Y" } }
      end_date: { from: "END_DT", parse: { date_format: "%d/%m/%Y" } }
      marketing_budget_sgd: { from: "BUDGET_K_SGD", scale: 1000 }
      promo_discount_pct: { from: "DISC_PCT" }
      is_flagship_event: { from: "FLAGSHIP_YN", parse: { true_values: ["Y", "YES", "1"] } }
      roi_actual: { from: "REALIZED_ROI" }
      status: { from: "STATE", transform: [trim, lower] }

  daily_performance:
    source: { path: "daily_kpis.csv", format: csv }
    columns:
      date: { from: "TXN_DATE", parse: { date_format: "%Y-%m-%d" } }
      precinct_id: { from: "ZONE_CODE", transform: [trim, upper] }
      origin_market: { from: "MARKET", transform: [trim, upper] }
      channel: { from: "CHANNEL", transform: [trim, lower] }
      campaign_id: { from: "CAMP_ID", transform: [trim, upper] }
      partner_tier: { from: "PARTNER_TIER", transform: [trim, upper] }
      visitors: { from: "FOOTFALL" }
      revenue_sgd: { from: "GROSS_REV_SGD" }
      marketing_spend_sgd: { from: "AD_SPEND_K", scale: 1000 }
      promo_discount_pct: { default: 0.0 }
      is_flagship_event: { default: false }
      rain_index: { from: "RAINFALL_IDX" }
    extra_regressors:
      - name: hotel_occupancy_pct
        from: "HOTEL_OCC_PCT"
        type: FLOAT64
        agg: avg
        future_default: 0.78

  customer_feedback:
    source:
      path: "guest_voc.csv"
      format: csv
      csv: { allow_quoted_newlines: true }
    columns:
      feedback_id: { from: "TICKET_ID", transform: [trim, upper] }
      source: { from: "SOURCE_APP", transform: [trim, lower] }
      created_at: { from: "CREATED_TS" }
      precinct_id: { from: "ZONE_CODE", transform: [trim, upper] }
      language: { from: "LANG", transform: [trim, lower] }
      rating: { from: "STARS" }
      feedback_text: { from: "COMMENT_BODY" }
      location: { geo_from: { lat: "GPS_LAT", lon: "GPS_LON" } }

  campaign_docs:
    source: { path: "proposals_index.csv", format: csv }
    columns:
      doc_id: { from: "DOC_ID", transform: [trim, upper] }
      campaign_id: { from: "CAMP_ID", transform: [trim, upper] }
      file_name: { from: "PDF_FILENAME", transform: [trim] }
```

## Mapping Reference & Guardrails

| Key | Purpose | Notes |
| :--- | :--- | :--- |
| `from` / `default` / `geo_from` | Column source mode | Exactly one per column; `geo_from` takes `{lat, lon}` or `{wkt}` |
| `transform` | String cleanup | Ordered list of `trim`, `upper`, `lower` |
| `parse` | Date or boolean parsing | `date_format` (BigQuery `%Y-%m-%d` format tokens), `true_values` |
| `value_map` + `unmapped` | Categorical normalization | Compiles to `CASE ... WHEN ... ELSE ... END` |
| `scale` | Numeric multiplier | Finite `Decimal` (e.g. `1000` to convert thousands to units) |
| `extra_regressors` | Custom Act 2 signals | Exposed as `xreg_<name>` in `vw_daily_precinct` (`max`, `sum`, `avg`) |

## Dry-Run Verification & Execution

Validate paths, headers, and BigQuery `stg_*` DDL before writing tables:

```bash
uv run python scripts/demo_cli.py up \
  --data-dir ./customer_drop \
  --schema-map ./customer_drop/schema_map.yaml \
  --dry-run

uv run python scripts/demo_cli.py run \
  --schema-map ./customer_drop/schema_map.yaml \
  --dry-run
```

Remove `--dry-run` on both commands once the dry-run passes, then run `uv run python scripts/demo_cli.py verify`.
