# BigQuery AI Simulation & Analytics Demo (`bqsim`)

> [!IMPORTANT]
> **PUBLIC APACHE-2.0 REPOSITORY.** Every tracked file and commit must remain strictly public, anonymized, and free of credentials, private/internal identifiers, customer data, `.env`, `uv.lock`, `agent-config.json`, `.opus_evals/`, `data/generated/`, `temp/`, `scratch/`, `*.pem`, `*.key`, and `*.tmp`.

## Workspace Layout

| Path | Layer / Purpose |
| :--- | :--- |
| `AGENTS.md` / `GEMINI.md` / `CLAUDE.md` | Layer 1 — Bootloader & invariants (`<=80` lines; symlinks -> `AGENTS.md`) |
| `docs/llms.txt` | Machine-readable index of topology, CLI, domain packs, tables, and invariants |
| `docs/SECURITY.md` | Threat model, trust boundaries, residency split, and accepted trade-offs |
| `docs/customer-data-swap.md` | Schema-mapping guide for swapping synthetic data with customer CSV/Parquet |
| `bqsim/` | Core engine (`cli.py`, `config.py`, `ops.py`, `pdf.py`, `schema_map.py`) |
| `packs/<pack>/` | Self-contained domain packs (`resort_campaigns/` active; `urban_geospatial/` stub) |
| `sql/engine/` | Shared dataset bootstrap SQL (`00_engine_setup.sql`) |
| `notebooks/` | Walkthroughs (`01_*` Acts 1–4, `02_*` Acts 5–8; **output-free in git**) |
| `scripts/` | Entrypoints (`demo_cli.py`, Layer 5 hygiene gate `check_hygiene.py`) |
| `hooks/pre-push` | Fail-closed push gate (`git config core.hooksPath hooks`) |
| `tests/test_core.py` | Offline unit, schema-map, SQL-lint, and hygiene tests |

## Progressive Disclosure

1. Read `docs/llms.txt` first to locate engine modules, pack manifests, SQL acts, and invariants before scanning files.
2. For pack changes or adding a domain pack, inspect `packs/resort_campaigns/pack.yaml` and `packs/urban_geospatial/README.md` before touching `bqsim/`.
3. For customer-data onboarding, follow `docs/customer-data-swap.md` and `packs/<pack>/schema_map.default.yaml` rather than editing pack SQL.

## Key Invariants

- **Residency boundary:** Core Acts 1–8 and `--with-knowledge-catalog` pin to `asia-southeast1`. Keep `--with-data-insights` and `--with-bq-ca` strictly opt-in (global Gemini processing outside US/EU today).
- **Staging isolation & model policy:** Pack SQL acts must query `stg_*`/`vw_*` views only (never `raw_*`), and must not reference retired or non-Singapore-regional models (`gemini-2.5-*`, `text-embedding-005`, `gemini-embedding-2`, `TimesFM 3.x`).
- **BQ CA Thinking mode:** Keep `options.model = "MODEL_UNSPECIFIED"` in `bq_ca_agents.yaml` (`LATEST_GA_MODEL` pins Gemini 2.5 Flash and rejects `thinkingMode` with HTTP 400).
- **1:1 teardown & clean notebooks:** Every resource created by `up`/`run` must be label-guarded and removed by `down --confirm <project_id>`. Tracked `.ipynb` files must keep empty `outputs` and `execution_count: null`.

## Verification Loop

Before every commit or push, run:

```bash
uv run ruff check bqsim packs scripts tests
uv run pytest -q
uv run python scripts/check_hygiene.py
```

On a fresh clone, enable the pre-push hook once (requires a local regex denylist at `~/.config/git-hygiene/public_denylist.regex` or `BQSIM_DENYLIST_FILE`; CI runs built-in checks without a local denylist):

```bash
git config core.hooksPath hooks
```
