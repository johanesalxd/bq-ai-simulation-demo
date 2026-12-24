# Security and threat model

This document states who `bqsim` is built for, where data crosses trust boundaries, and which trade-offs are intentional. For architecture, CLI commands, and pack layouts, see [llms.txt](llms.txt).

## Operator and blast radius

A single developer or solutions engineer runs `bqsim` from a local CLI against a dedicated sandbox Google Cloud project. Idle cost after `run` for core Acts 1 through 8 is `$0/hr`. Provisioned buckets, datasets, scans, or CA agents can expose customer data if pointed at a shared project; reservations and Colab runtimes mainly create ongoing cost if left running.

## What hurts if broken

- Private data, customer exports, credentials, or internal identifiers pushed into this public Apache-2.0 repository.
- Customer records sent outside `asia-southeast1` without the operator opting in.
- Deleting or modifying existing non-demo datasets, buckets, or agents during `up` or `down`.
- Orphaned billable resources left behind after a demo finishes.
- Broken or misleading SQL generated from untrusted customer CSV/Parquet schemas or filenames.

## Trust boundaries and controls

- **Public repo boundary:** `scripts/check_hygiene.py` scans tracked git files (`git ls-files` via `is_forbidden_path()`), staged diffs, and non-skipped working-tree files. It blocks secrets, forbidden tracked paths (`data/generated/`, `.env`, `uv.lock`, `agent-config.json`, private keys), non-empty notebook outputs, and retired Gemini 2.5 references. Any `data/` directory segment (tracked or not) is skipped by the working-tree walk, so local `data/` relies on `.gitignore` and tracked-path/diff checks. `hooks/pre-push` fails closed when the local regex denylist is missing; CI runs built-in checks without it.
- **Customer data ingestion (`bqsim/schema_map.py`):** External CSV/Parquet paths, column names, date formats, and scaling multipliers are validated strictly (`extra="forbid"`, `DATE_FMT_RE`, finite `Decimal`, identifier/literal escaping) before compiling `stg_*` views. Pack SQL reads `stg_*` and `vw_*` views rather than `raw_*`.
- **LLM over untrusted content:** Act 5 (`AI.GENERATE` family over feedback text), Act 7 (`AI.GENERATE` over GCS PDFs), and optional BQ CA agents treat customer text and PDFs as untrusted data. Prompt injection can corrupt classifications, summaries, or agent answers, so do not wire downstream destructive actions directly to model output.
- **Regional residency boundary:** Core Acts 1 through 8 and `--with-knowledge-catalog` pin to `asia-southeast1`; `--with-data-insights` and `--with-bq-ca` process Gemini globally outside US/EU today and stay opt-in (see [../AGENTS.md](../AGENTS.md)).
- **Resource ownership boundary:** Provisioned resources carry the demo label; `up` refuses unlabeled existing datasets/buckets and `down --confirm <project_id>` requires the exact project ID plus matching labels (see `bqsim/ops.py`).

## Accepted trade-offs

- **No multi-tenant app auth or RBAC:** `bqsim` is a single-operator CLI and notebook demo. Access control relies on the operator's GCP IAM and project isolation. Do not add an application auth layer.
- **Opt-in cross-region Gemini flags are intentional:** Keep `--with-data-insights` and `--with-bq-ca` available as opt-in flags, off by default and documented as global processing.
- **BQ CA agent scoping relies on curated tables:** See [llms.txt](llms.txt) for exact `act*` table vs base-view scoping and why `options.model` stays `MODEL_UNSPECIFIED`.
- **Prompt docs are context, not enforcement:** `AGENTS.md` and this file guide agents and reviewers; real enforcement lives in `bqsim/schema_map.py`, `bqsim/ops.py` label guards, `scripts/check_hygiene.py`, `hooks/pre-push`, and CI.
