# Pack 2 Stub: `urban_geospatial`

Blueprint proving `bqsim` generalizes cleanly to spatial planning and public-service catchment analysis without modifying core CLI code.

## Plug-In Contract (To Activate)

1. Change `status: stub` -> `status: ready` in `pack.yaml` and register `contracts:` + `acts:`.
2. Add `generator.py` implementing `generate(out_dir, seed, end_date)` for:
   - `stg_planning_zones` (`zone_id`, `boundary GEOGRAPHY`, demographic cohorts)
   - `stg_facilities` (`facility_id`, `location GEOGRAPHY`, capacity, operating hours)
   - `stg_catchment_requests` (Excel/CSV postal-code drop-ins via `schema_map.yaml`)
3. Add SQL acts under `sql/` using native BigQuery `GEOGRAPHY` (`ST_DWITHIN`, `ST_INTERSECTS`, `S2_CELLIDFROMPOINT`), `CONTRIBUTION_ANALYSIS` for cross-boundary service gaps, and `AI.GENERATE` for natural-language planning briefs.
