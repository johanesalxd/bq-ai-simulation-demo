"""1:1 Resource Inventory and turnkey GCP lifecycle (preflight, up, run, verify, down)."""

from __future__ import annotations

import csv
import hashlib
import json
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import google.auth
import pyarrow.parquet as pq
import yaml
from google.api_core import exceptions as gexc
from google.auth.transport.requests import Request as AuthRequest
from google.cloud import bigquery, bigquery_connection_v1, storage

from bqsim.config import (
    DEMO_LABEL_KEY,
    DEMO_LABEL_VAL,
    DemoConfig,
    check_model_allowed,
    parse_gcloud_json,
    parse_gcloud_value,
    run_cmd,
    sanitize_header,
    sql_literal,
    strip_mtls_noise,
    validate_ident,
)
from bqsim.schema_map import (
    SchemaMap,
    generate_staging_view_sql,
    load_schema_map,
    render_sql,
    resolve_safe_data_path,
)


@dataclass(frozen=True)
class ResourceSpec:
    kind: str
    name: str
    enabled: bool
    create: Callable[[], None]
    delete: Callable[[], None]
    exists: Callable[[], bool]


def _get_project_number(project_id: str) -> str:
    res = run_cmd(["gcloud", "projects", "describe", project_id, "--format=value(projectNumber)"])
    num = parse_gcloud_value(res.stdout)
    if not num.isdigit():
        raise RuntimeError(f"Could not resolve numeric projectNumber for {project_id!r}: {num!r}")
    return num


def _bq_client(cfg: DemoConfig) -> bigquery.Client:
    return bigquery.Client(project=cfg.project_id, location=cfg.region)


def _gcs_client(cfg: DemoConfig) -> storage.Client:
    return storage.Client(project=cfg.project_id)


def _conn_client() -> bigquery_connection_v1.ConnectionServiceClient:
    return bigquery_connection_v1.ConnectionServiceClient()


def _conn_resource_name(cfg: DemoConfig) -> str:
    return f"projects/{cfg.project_id}/locations/{cfg.region}/connections/{cfg.connection_id}"


def _run_bq_script(
    client: bigquery.Client,
    cfg: DemoConfig,
    sql: str,
    *,
    act_id: str,
    dry_run: bool = False,
) -> bigquery.QueryJob:
    check_model_allowed(sql)
    job_cfg = bigquery.QueryJobConfig(
        dry_run=dry_run,
        use_legacy_sql=False,
        maximum_bytes_billed=cfg.max_bytes_billed,
        labels={**cfg.labels, "act": act_id.replace("_", "-")[:63]},
    )
    job = client.query(sql, job_config=job_cfg, location=cfg.region)
    if not dry_run:
        job.result()
    return job


def load_pack_manifest(repo_root: Path, pack_name: str) -> tuple[Path, dict[str, Any]]:
    pack_dir = repo_root / "packs" / pack_name
    manifest_path = pack_dir / "pack.yaml"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Pack manifest not found: {manifest_path}")
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("status") == "stub":
        raise ValueError(
            f"Pack {pack_name!r} is a stub ({manifest.get('description', '')}). "
            f"See {pack_dir / 'README.md'} to implement it."
        )
    return pack_dir, manifest


def _resource_slug(cfg: DemoConfig) -> str:
    prefix = cfg.dataset_prefix.replace("_", "-").strip("-") or "bqsim"
    pack = cfg.pack.replace("_", "-").strip("-")
    return f"{prefix}-{pack}"


def build_inventory(
    cfg: DemoConfig, *, project_number: str, dry_run: bool = False
) -> list[ResourceSpec]:
    """Single source of truth for 1:1 up / down / verify --zero-cost parity."""
    bq = _bq_client(cfg)
    gcs = _gcs_client(cfg)
    conn_cli = _conn_client()
    bucket_name = cfg.bucket_name(project_number)
    dataset_ref = f"{cfg.project_id}.{cfg.dataset_id}"
    conn_path = _conn_resource_name(cfg)
    slug = _resource_slug(cfg)
    res_name = f"{slug}-cap"[:63].rstrip("-")
    rt_name = f"{slug}-runtime"[:63].rstrip("-")
    scan_prefix = slug[:48].rstrip("-")

    def _get_conn_sa() -> str | None:
        try:
            c = conn_cli.get_connection(name=conn_path)
            return c.cloud_resource.service_account_id or None
        except gexc.NotFound:
            return None

    def _create_bucket() -> None:
        if dry_run:
            return
        try:
            b = gcs.get_bucket(bucket_name)
            if str(b.project_number) != str(project_number):
                raise RuntimeError(
                    f"Bucket {bucket_name} belongs to project {b.project_number}, "
                    f"expected {project_number}"
                )
            if b.location.lower() != cfg.region.lower():
                raise RuntimeError(f"Bucket {bucket_name} in {b.location}, expected {cfg.region}")
            if (b.labels or {}).get(DEMO_LABEL_KEY) != DEMO_LABEL_VAL:
                raise RuntimeError(
                    f"Refusing to adopt existing bucket {bucket_name}: "
                    f"missing label {DEMO_LABEL_KEY}={DEMO_LABEL_VAL}"
                )
            return
        except gexc.NotFound:
            pass
        b = storage.Bucket(gcs, name=bucket_name)
        b.location = cfg.region
        b.iam_configuration.uniform_bucket_level_access_enabled = True
        b.labels = dict(cfg.labels)
        gcs.create_bucket(b, project=cfg.project_id, location=cfg.region)

    def _delete_bucket() -> None:
        if dry_run:
            return
        try:
            b = gcs.get_bucket(bucket_name)
        except gexc.NotFound:
            return
        if str(b.project_number) != str(project_number):
            raise RuntimeError(
                f"Refusing to delete bucket {bucket_name}: owned by {b.project_number}"
            )
        if (b.labels or {}).get(DEMO_LABEL_KEY) != DEMO_LABEL_VAL:
            raise RuntimeError(
                f"Refusing to delete bucket {bucket_name}: missing {DEMO_LABEL_KEY} label"
            )
        for blob in gcs.list_blobs(bucket_name):
            blob.delete()
        b.delete()

    def _bucket_exists() -> bool:
        try:
            gcs.get_bucket(bucket_name)
            return True
        except gexc.NotFound:
            return False

    def _create_dataset() -> None:
        if dry_run:
            return
        try:
            existing = bq.get_dataset(dataset_ref)
        except gexc.NotFound:
            ds = bigquery.Dataset(dataset_ref)
            ds.location = cfg.region
            ds.labels = dict(cfg.labels)
            bq.create_dataset(ds)
            return
        if (existing.labels or {}).get(DEMO_LABEL_KEY) != DEMO_LABEL_VAL:
            raise RuntimeError(
                f"Refusing to adopt or label existing non-demo dataset {dataset_ref}: "
                f"missing {DEMO_LABEL_KEY}={DEMO_LABEL_VAL} label"
            )
        if (existing.location or "").lower() != cfg.region.lower():
            raise RuntimeError(
                f"Dataset {dataset_ref} in {existing.location}, expected {cfg.region}"
            )

    def _delete_dataset() -> None:
        if dry_run:
            return
        try:
            ds = bq.get_dataset(dataset_ref)
        except gexc.NotFound:
            return
        if (ds.labels or {}).get(DEMO_LABEL_KEY) != DEMO_LABEL_VAL:
            raise RuntimeError(
                f"Refusing to delete dataset {dataset_ref}: missing {DEMO_LABEL_KEY} label"
            )
        bq.delete_dataset(dataset_ref, delete_contents=True, not_found_ok=True)

    def _dataset_exists() -> bool:
        try:
            bq.get_dataset(dataset_ref)
            return True
        except gexc.NotFound:
            return False

    def _create_connection() -> None:
        if dry_run:
            return
        if _get_conn_sa() is not None:
            return
        parent = f"projects/{cfg.project_id}/locations/{cfg.region}"
        conn = bigquery_connection_v1.Connection(
            cloud_resource=bigquery_connection_v1.CloudResourceProperties()
        )
        conn_cli.create_connection(parent=parent, connection_id=cfg.connection_id, connection=conn)

    def _delete_connection() -> None:
        if dry_run:
            return
        try:
            conn_cli.delete_connection(name=conn_path)
        except gexc.NotFound:
            return

    def _conn_exists() -> bool:
        return _get_conn_sa() is not None

    def _grant_conn_iam() -> None:
        if dry_run:
            return
        sa = _get_conn_sa()
        if not sa:
            raise RuntimeError(f"Connection {conn_path} has no service account")
        member = f"serviceAccount:{sa}"
        for role in ("roles/aiplatform.user", "roles/storage.objectViewer"):
            # Newly created bqcx-* SAs take a few seconds to become visible to IAM
            deadline = time.monotonic() + 45
            while True:
                res = run_cmd(
                    [
                        "gcloud",
                        "projects",
                        "add-iam-policy-binding",
                        cfg.project_id,
                        f"--member={member}",
                        f"--role={role}",
                        "--condition=None",
                        "--quiet",
                    ],
                    check=False,
                )
                if res.returncode == 0:
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError(f"IAM grant {role} for {member} failed:\n{res.stderr}")
                time.sleep(3)

    def _revoke_conn_iam() -> None:
        if dry_run:
            return
        sa = _get_conn_sa()
        if not sa:
            return
        member = f"serviceAccount:{sa}"
        for role in ("roles/aiplatform.user", "roles/storage.objectViewer"):
            run_cmd(
                [
                    "gcloud",
                    "projects",
                    "remove-iam-policy-binding",
                    cfg.project_id,
                    f"--member={member}",
                    f"--role={role}",
                    "--all",
                    "--quiet",
                ],
                check=False,
            )

    def _conn_iam_exists() -> bool:
        sa = _get_conn_sa()
        if not sa:
            return False
        res = run_cmd(
            ["gcloud", "projects", "get-iam-policy", cfg.project_id, "--format=json"],
            check=False,
        )
        if res.returncode != 0:
            return False
        policy = parse_gcloud_json(res.stdout)
        member = f"serviceAccount:{sa}"
        return any(
            member in b.get("members", [])
            for b in policy.get("bindings", [])
            if b.get("role") in ("roles/aiplatform.user", "roles/storage.objectViewer")
        )

    def _create_reservation() -> None:
        if dry_run:
            return
        run_cmd(
            [
                "bq",
                "mk",
                "--reservation",
                f"--project_id={cfg.project_id}",
                f"--location={cfg.region}",
                "--edition=ENTERPRISE",
                "--slots=0",
                "--autoscale_max_slots=50",
                res_name,
            ],
            check=False,
        )
        run_cmd(
            [
                "bq",
                "mk",
                "--reservation_assignment",
                f"--project_id={cfg.project_id}",
                f"--location={cfg.region}",
                f"--reservation_id={cfg.project_id}:{cfg.region}.{res_name}",
                "--job_type=QUERY",
                f"--assignee_id={cfg.project_id}",
                "--assignee_type=PROJECT",
            ],
            check=False,
        )

    def _delete_reservation() -> None:
        if dry_run:
            return
        res = run_cmd(
            [
                "bq",
                "ls",
                "--reservation_assignment",
                f"--project_id={cfg.project_id}",
                f"--location={cfg.region}",
                "--format=json",
            ],
            check=False,
        )
        if res.returncode == 0 and res.stdout.strip():
            for a in parse_gcloud_json(res.stdout) or []:
                if f"reservations/{res_name}" in str(a.get("name", "")):
                    run_cmd(
                        [
                            "bq",
                            "rm",
                            "--reservation_assignment",
                            f"--project_id={cfg.project_id}",
                            f"--location={cfg.region}",
                            a["name"],
                        ],
                        check=False,
                    )
        run_cmd(
            [
                "bq",
                "rm",
                "--reservation",
                f"--project_id={cfg.project_id}",
                f"--location={cfg.region}",
                res_name,
            ],
            check=False,
        )

    def _reservation_exists() -> bool:
        res = run_cmd(
            [
                "bq",
                "show",
                "--reservation",
                f"--project_id={cfg.project_id}",
                f"--location={cfg.region}",
                res_name,
            ],
            check=False,
        )
        return res.returncode == 0

    def _create_colab_rt() -> None:
        if dry_run or _colab_rt_exists():
            return
        # shortcut: uses gcloud colab CLI; upgrade to REST if custom private subnet is needed
        run_cmd(
            [
                "gcloud",
                "colab",
                "runtime-templates",
                "create",
                f"--display-name={rt_name}",
                f"--region={cfg.region}",
                f"--project={cfg.project_id}",
                "--idle-shutdown-timeout=3600s",
                f"--labels={DEMO_LABEL_KEY}={DEMO_LABEL_VAL}",
                "--quiet",
            ],
            check=False,
        )

    def _delete_colab_rt() -> None:
        if dry_run:
            return
        res = run_cmd(
            [
                "gcloud",
                "colab",
                "runtime-templates",
                "list",
                f"--region={cfg.region}",
                f"--project={cfg.project_id}",
                f"--filter=displayName={rt_name}",
                "--format=value(name)",
            ],
            check=False,
        )
        if res.returncode != 0:
            return
        for name in strip_mtls_noise(res.stdout).splitlines():
            if name.strip():
                run_cmd(
                    [
                        "gcloud",
                        "colab",
                        "runtime-templates",
                        "delete",
                        name.strip(),
                        f"--region={cfg.region}",
                        f"--project={cfg.project_id}",
                        "--quiet",
                    ],
                    check=False,
                )

    def _colab_rt_exists() -> bool:
        res = run_cmd(
            [
                "gcloud",
                "colab",
                "runtime-templates",
                "list",
                f"--region={cfg.region}",
                f"--project={cfg.project_id}",
                f"--filter=displayName={rt_name}",
                "--format=value(name)",
            ],
            check=False,
        )
        return res.returncode == 0 and any(
            line.strip() for line in strip_mtls_noise(res.stdout).splitlines()
        )

    def _is_demo_datascan(scan: dict[str, Any]) -> bool:
        short = str(scan.get("name", "")).rsplit("/", 1)[-1]
        labels = scan.get("labels") or {}
        return short.startswith(scan_prefix) and labels.get(DEMO_LABEL_KEY) == DEMO_LABEL_VAL

    def _delete_datascans() -> None:
        if dry_run:
            return
        res = run_cmd(
            [
                "gcloud",
                "dataplex",
                "datascans",
                "list",
                f"--location={cfg.region}",
                f"--project={cfg.project_id}",
                "--format=json",
            ],
            check=False,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return
        for scan in parse_gcloud_json(res.stdout) or []:
            if _is_demo_datascan(scan):
                short = str(scan.get("name", "")).rsplit("/", 1)[-1]
                run_cmd(
                    [
                        "gcloud",
                        "dataplex",
                        "datascans",
                        "delete",
                        short,
                        f"--location={cfg.region}",
                        f"--project={cfg.project_id}",
                        "--quiet",
                    ],
                    check=False,
                )

    def _datascans_exist() -> bool:
        res = run_cmd(
            [
                "gcloud",
                "dataplex",
                "datascans",
                "list",
                f"--location={cfg.region}",
                f"--project={cfg.project_id}",
                "--format=json",
            ],
            check=False,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return False
        return any(_is_demo_datascan(s) for s in (parse_gcloud_json(res.stdout) or []))

    agent_prefix = cfg.dataset_prefix.replace("_", "-").lower()

    def _is_demo_ca_agent(agent: dict[str, Any]) -> bool:
        short = str(agent.get("name", "")).rsplit("/", 1)[-1]
        labels = agent.get("labels") or {}
        return (
            short.startswith(f"{agent_prefix}-") and labels.get(DEMO_LABEL_KEY) == DEMO_LABEL_VAL
        )

    def _delete_bq_ca_agents() -> None:
        if dry_run:
            return
        try:
            tok = _dataplex_token()
        except Exception:
            return
        base = (
            f"https://geminidataanalytics.googleapis.com/v1beta/projects/"
            f"{cfg.project_id}/locations/global"
        )
        code, resp = _dataplex_req(tok, cfg.project_id, "GET", f"{base}/dataAgents")
        if code != 200:
            return
        for agent in resp.get("dataAgents", []):
            if _is_demo_ca_agent(agent):
                short = str(agent.get("name", "")).rsplit("/", 1)[-1]
                _dataplex_req(
                    tok, cfg.project_id, "POST", f"{base}/dataAgents/{short}:deleteSync", {}
                )

    def _bq_ca_agents_exist() -> bool:
        try:
            tok = _dataplex_token()
        except Exception:
            return False
        base = (
            f"https://geminidataanalytics.googleapis.com/v1beta/projects/"
            f"{cfg.project_id}/locations/global"
        )
        code, resp = _dataplex_req(tok, cfg.project_id, "GET", f"{base}/dataAgents")
        if code != 200:
            return False
        return any(_is_demo_ca_agent(a) for a in resp.get("dataAgents", []))

    return [
        ResourceSpec(
            "gcs_bucket", bucket_name, True, _create_bucket, _delete_bucket, _bucket_exists
        ),
        ResourceSpec(
            "bq_dataset", dataset_ref, True, _create_dataset, _delete_dataset, _dataset_exists
        ),
        ResourceSpec(
            "bq_connection", conn_path, True, _create_connection, _delete_connection, _conn_exists
        ),
        ResourceSpec(
            "conn_iam",
            f"{conn_path}:iam",
            True,
            _grant_conn_iam,
            _revoke_conn_iam,
            _conn_iam_exists,
        ),
        ResourceSpec(
            "bq_reservation",
            res_name,
            cfg.with_reservation,
            _create_reservation,
            _delete_reservation,
            _reservation_exists,
        ),
        ResourceSpec(
            "colab_runtime",
            rt_name,
            cfg.with_colab_runtime,
            _create_colab_rt,
            _delete_colab_rt,
            _colab_rt_exists,
        ),
        ResourceSpec(
            "kc_datascans",
            f"{scan_prefix}-*",
            cfg.with_knowledge_catalog or cfg.with_data_insights,
            lambda: None,  # created during `run` once tables exist
            _delete_datascans,
            _datascans_exist,
        ),
        ResourceSpec(
            "bq_ca_agents",
            f"{agent_prefix}-*-agent",
            cfg.with_bq_ca,
            lambda: None,  # created during `run` once views/tables exist
            _delete_bq_ca_agents,
            _bq_ca_agents_exist,
        ),
    ]


def cmd_preflight(cfg: DemoConfig) -> dict[str, Any]:
    """Non-mutating preflight check of ADC, project, APIs, and region posture."""
    acct = parse_gcloud_value(
        run_cmd(
            ["gcloud", "auth", "list", "--filter=status:ACTIVE", "--format=value(account)"]
        ).stdout
    )
    proj_num = _get_project_number(cfg.project_id)
    apis_res = run_cmd(
        [
            "gcloud",
            "services",
            "list",
            "--enabled",
            f"--project={cfg.project_id}",
            "--format=value(config.name)",
        ]
    )
    enabled = {
        line.strip() for line in strip_mtls_noise(apis_res.stdout).splitlines() if line.strip()
    }
    required_apis = [
        "bigquery.googleapis.com",
        "bigqueryconnection.googleapis.com",
        "aiplatform.googleapis.com",
        "storage.googleapis.com",
    ]
    if cfg.with_knowledge_catalog or cfg.with_data_insights:
        required_apis.append("dataplex.googleapis.com")
    if cfg.with_bq_ca:
        required_apis.append("geminidataanalytics.googleapis.com")
    missing_apis = [api for api in required_apis if api not in enabled]
    return {
        "ok": bool(acct and proj_num and not missing_apis),
        "account": acct,
        "project_id": cfg.project_id,
        "project_number": proj_num,
        "region": cfg.region,
        "gemini_endpoint": cfg.gemini_endpoint,
        "embedding_endpoint": cfg.embedding_endpoint,
        "missing_apis": missing_apis,
    }


def _inspect_source_columns(file_path: Path, fmt: str, csv_opts: dict[str, Any]) -> list[str]:
    if fmt == "csv":
        encoding = str(csv_opts.get("encoding") or "UTF-8")
        delimiter = str(csv_opts.get("delimiter", ","))
        skip_rows = max(0, int(csv_opts.get("skip_leading_rows", 1)) - 1)
        with file_path.open("r", encoding=encoding, newline="") as fh:
            reader = csv.reader(fh, delimiter=delimiter)
            for _ in range(skip_rows):
                next(reader, None)
            headers = next(reader, None)
        if not headers:
            raise ValueError(f"CSV file {file_path} has no header row")
    else:
        headers = list(pq.read_schema(file_path).names)

    sanitized = [sanitize_header(h) for h in headers]
    if len(set(sanitized)) != len(sanitized):
        raise ValueError(f"Duplicate column names after sanitization in {file_path}: {sanitized}")
    return sanitized


def _load_entity_file(
    bq: bigquery.Client,
    cfg: DemoConfig,
    entity_name: str,
    file_path: Path,
    fmt: str,
    csv_opts: dict[str, Any],
) -> set[str]:
    table_id = f"{cfg.project_id}.{cfg.dataset_id}.raw_{validate_ident(entity_name)}"
    sanitized = _inspect_source_columns(file_path, fmt, csv_opts)
    if fmt == "csv":
        schema = [bigquery.SchemaField(col, "STRING") for col in sanitized]
        job_kwargs: dict[str, Any] = {
            "source_format": bigquery.SourceFormat.CSV,
            "schema": schema,
            "skip_leading_rows": int(csv_opts.get("skip_leading_rows", 1)),
            "field_delimiter": csv_opts.get("delimiter", ","),
            "allow_quoted_newlines": bool(csv_opts.get("allow_quoted_newlines", False)),
            "write_disposition": bigquery.WriteDisposition.WRITE_TRUNCATE,
        }
        if csv_opts.get("encoding"):
            job_kwargs["encoding"] = str(csv_opts["encoding"])
        job_cfg = bigquery.LoadJobConfig(**job_kwargs)
        with file_path.open("rb") as fh:
            bq.load_table_from_file(fh, table_id, job_config=job_cfg, location=cfg.region).result()
        return set(sanitized)

    table = pq.read_table(file_path)
    if sanitized != list(table.column_names):
        table = table.rename_columns(sanitized)
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_pq = Path(tmpdir) / f"{file_path.stem}.sanitized.parquet"
        pq.write_table(table, tmp_pq)
        job_cfg = bigquery.LoadJobConfig(
            source_format=bigquery.SourceFormat.PARQUET,
            write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
        )
        with tmp_pq.open("rb") as fh:
            bq.load_table_from_file(fh, table_id, job_config=job_cfg, location=cfg.region).result()
    return set(sanitized)


def _wait_conn_iam_ready(bq: bigquery.Client, cfg: DemoConfig, timeout_sec: int = 90) -> None:
    """Wait for newly granted roles/aiplatform.user on the connection SA to propagate."""
    deadline = time.monotonic() + timeout_sec
    probe_sql = (
        f"SELECT AI.GENERATE(prompt => 'OK', connection_id => '{cfg.connection_ref}', "
        f"endpoint => '{cfg.gemini_endpoint}').result AS r"
    )
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        try:
            rows = list(_run_bq_script(bq, cfg, probe_sql, act_id="iam_probe").result())
            if rows and rows[0]["r"]:
                return
        except Exception as exc:
            last_err = exc
        time.sleep(6)
    raise RuntimeError(f"Connection IAM did not propagate within {timeout_sec}s: {last_err}")


def cmd_up(
    cfg: DemoConfig,
    *,
    data_dir: Path | None = None,
    schema_map_path: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Provision inventory resources, upload PDFs, load raw_*, and compile/create stg_* views."""
    pack_dir, manifest = load_pack_manifest(cfg.repo_root, cfg.pack)
    proj_num = _get_project_number(cfg.project_id)
    inv = build_inventory(cfg, project_number=proj_num, dry_run=dry_run)

    for spec in inv:
        if spec.enabled:
            print(f"[up] {'(dry-run) ' if dry_run else ''}ensure {spec.kind}: {spec.name}")
            spec.create()

    smap_file = schema_map_path or (pack_dir / "schema_map.default.yaml")
    smap: SchemaMap = load_schema_map(smap_file)
    if smap.pack != cfg.pack:
        raise ValueError(f"schema_map pack {smap.pack!r} != configured pack {cfg.pack!r}")

    src_dir = (data_dir or (cfg.repo_root / "data" / "generated" / cfg.pack)).resolve()
    bucket_name = cfg.bucket_name(proj_num)
    bq = _bq_client(cfg)
    gcs = _gcs_client(cfg)

    # Upload PDF docs if present
    docs_dir = src_dir / "docs"
    uploaded_docs: list[str] = []
    if docs_dir.is_dir():
        bucket = gcs.bucket(bucket_name)
        for pdf in sorted(docs_dir.glob("*.pdf")):
            blob_path = f"{cfg.pack}/docs/{pdf.name}"
            if not dry_run:
                bucket.blob(blob_path).upload_from_filename(
                    str(pdf), content_type="application/pdf"
                )
            uploaded_docs.append(f"gs://{bucket_name}/{blob_path}")

    context_vars = {
        "project_id": cfg.project_id,
        "dataset_id": cfg.dataset_id,
        "region": cfg.region,
        "pack": cfg.pack,
        "bucket": bucket_name,
        "connection_ref": cfg.connection_ref,
        "gemini_endpoint": cfg.gemini_endpoint,
        "embedding_endpoint": cfg.embedding_endpoint,
    }

    views_created: list[str] = []
    contracts = manifest.get("contracts", {})
    for entity_name, ent_map in smap.entities.items():
        if entity_name not in contracts:
            raise ValueError(f"Unknown entity {entity_name!r} in schema_map")
        src_file = resolve_safe_data_path(src_dir, ent_map.source.path)
        csv_opts = ent_map.source.csv.model_dump()
        if dry_run:
            raw_cols = set(_inspect_source_columns(src_file, ent_map.source.format, csv_opts))
        else:
            raw_cols = _load_entity_file(
                bq, cfg, entity_name, src_file, ent_map.source.format, csv_opts
            )
        view_sql = generate_staging_view_sql(
            project_id=cfg.project_id,
            dataset_id=cfg.dataset_id,
            entity_name=entity_name,
            entity_contract=contracts[entity_name],
            entity_mapping=ent_map,
            raw_columns=raw_cols,
            context_vars=context_vars,
        )
        if dry_run:
            print(
                f"[up] (dry-run) validated {src_file.name} -> "
                f"raw_{entity_name} -> stg_{entity_name}"
            )
        else:
            # Live dry-run gate before view creation
            _run_bq_script(bq, cfg, view_sql, act_id=f"stg_{entity_name}", dry_run=True)
            _run_bq_script(bq, cfg, view_sql, act_id=f"stg_{entity_name}", dry_run=False)
        views_created.append(f"stg_{entity_name}")

    # Load scenarios table if pack defines scenarios.yaml
    scenarios_file = pack_dir / "scenarios.yaml"
    if scenarios_file.is_file() and not dry_run:
        sc_rows = yaml.safe_load(scenarios_file.read_text(encoding="utf-8")).get("scenarios", [])
        table_id = f"{cfg.project_id}.{cfg.dataset_id}.sim_scenarios"
        bq.load_table_from_json(
            sc_rows,
            table_id,
            job_config=bigquery.LoadJobConfig(
                autodetect=True, write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE
            ),
            location=cfg.region,
        ).result()

    if not dry_run:
        print("[up] Verifying Cloud Resource Connection IAM propagation in region...")
        _wait_conn_iam_ready(bq, cfg)
        state = {
            "project_id": cfg.project_id,
            "project_number": proj_num,
            "region": cfg.region,
            "pack": cfg.pack,
            "dataset_id": cfg.dataset_id,
            "bucket": bucket_name,
            "connection_ref": cfg.connection_ref,
            "gemini_endpoint": cfg.gemini_endpoint,
            "embedding_endpoint": cfg.embedding_endpoint,
        }
        (cfg.repo_root / "agent-config.json").write_text(
            json.dumps(state, indent=2) + "\n", encoding="utf-8"
        )

    return {
        "ok": True,
        "dry_run": dry_run,
        "bucket": bucket_name,
        "dataset": f"{cfg.project_id}.{cfg.dataset_id}",
        "connection": cfg.connection_ref,
        "uploaded_docs": len(uploaded_docs),
        "views": views_created,
    }


def _wait_or_backfill_embeddings(bq: bigquery.Client, cfg: DemoConfig) -> dict[str, Any]:
    """Poll async autonomous embeddings; synchronously backfill missing rows on timeout."""
    ds = f"{cfg.project_id}.{cfg.dataset_id}"
    deadline = time.monotonic() + cfg.embed_timeout_sec
    ready, total = 0, 0
    while True:
        row = next(
            iter(
                _run_bq_script(
                    bq,
                    cfg,
                    f"SELECT COUNTIF(ARRAY_LENGTH(embedding.result) > 0) AS rdy, COUNT(*) AS tot "
                    f"FROM `{ds}.act6_voc_semantic`",
                    act_id="wait_embeddings",
                ).result()
            )
        )
        ready, total = int(row["rdy"]), int(row["tot"])
        if total > 0 and ready >= total:
            return {"mode": "async", "ready": ready, "total": total}
        if time.monotonic() >= deadline:
            break
        print(f"[run] Autonomous embeddings: {ready}/{total} ready, polling...")
        time.sleep(15)

    # Deterministic sync fallback for remaining rows only so live demos never stall
    backfill_sql = f"""
    CREATE OR REPLACE TABLE `{ds}.act6_voc_embeddings_sync` AS
    SELECT
      feedback_id,
      AI.EMBED(
        feedback_text,
        connection_id => '{cfg.connection_ref}',
        endpoint => '{cfg.embedding_endpoint}'
      ).result AS embedding
    FROM `{ds}.act6_voc_semantic`
    WHERE ARRAY_LENGTH(embedding.result) IS NULL OR ARRAY_LENGTH(embedding.result) = 0;
    """
    _run_bq_script(bq, cfg, backfill_sql, act_id="embed_sync_fallback")
    mode = "hybrid" if ready > 0 else "sync"
    print(f"[run] Embedding fallback materialized ({mode}: {ready}/{total} async, rest sync)")
    return {"mode": mode, "ready": ready, "total": total}


def _make_scan_id(scan_prefix: str, kind: str, target: str) -> str:
    """Build a valid <=63-char Dataplex DataScan ID starting with scan_prefix."""
    slug = target.replace("_", "-").lower().strip("-")
    raw = f"{scan_prefix}-{kind}-{slug}"
    if len(raw) <= 63:
        return raw.rstrip("-")
    digest = hashlib.sha1(f"{kind}:{target}".encode()).hexdigest()[:6]
    head = raw[: 63 - 7].rstrip("-")
    return f"{head}-{digest}"


def _dataplex_token() -> str:
    creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    creds.refresh(AuthRequest())
    if not creds.token:
        raise RuntimeError("Failed to obtain Google Cloud access token for Dataplex API")
    return str(creds.token)


def _dataplex_req(
    token: str,
    project_id: str,
    method: str,
    url: str,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "x-goog-user-project": project_id,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = {"raw": raw}
        return exc.code, parsed


def _wait_dataplex_lro(
    token: str, project_id: str, op_name: str, *, timeout_sec: int = 300
) -> bool:
    deadline = time.monotonic() + timeout_sec
    url = f"https://dataplex.googleapis.com/v1/{op_name}"
    while time.monotonic() < deadline:
        code, resp = _dataplex_req(token, project_id, "GET", url)
        if code != 200:
            return False
        if resp.get("done"):
            return "error" not in resp
        time.sleep(3)
    return False


def _attach_bq_publish_labels(
    bq: bigquery.Client,
    cfg: DemoConfig,
    *,
    label_prefix: str,
    scan_id: str,
    table_id: str | None = None,
) -> None:
    """Attach dataplex-*-published-* labels so BigQuery Studio UI tabs render scan outputs."""
    pub = {
        f"{label_prefix}-scan": scan_id,
        f"{label_prefix}-project": cfg.project_id,
        f"{label_prefix}-location": cfg.region,
    }
    if table_id:
        ref = f"{cfg.project_id}.{cfg.dataset_id}.{table_id}"
        tbl = bq.get_table(ref)
        tbl.labels = {**(tbl.labels or {}), **pub}
        bq.update_table(tbl, ["labels"])
    else:
        ref = f"{cfg.project_id}.{cfg.dataset_id}"
        ds = bq.get_dataset(ref)
        ds.labels = {**(ds.labels or {}), **pub}
        bq.update_dataset(ds, ["labels"])


def _run_knowledge_catalog_scans(
    bq: bigquery.Client,
    cfg: DemoConfig,
    showcase_tables: list[str],
) -> list[str]:
    """Create, catalog-publish, label, and trigger Data Profile & optional Data Insights scans."""
    token = _dataplex_token()
    scan_prefix = _resource_slug(cfg)[:48].rstrip("-")
    base = f"https://dataplex.googleapis.com/v1/projects/{cfg.project_id}/locations/{cfg.region}"
    ds_uri = f"//bigquery.googleapis.com/projects/{cfg.project_id}/datasets/{cfg.dataset_id}"

    jobs: list[tuple[str, str, str, str | None, dict[str, Any]]] = []
    if cfg.with_knowledge_catalog:
        for tbl in showcase_tables:
            sid = _make_scan_id(scan_prefix, "dp", tbl)
            jobs.append(
                (
                    sid,
                    "dataProfileSpec",
                    "dataplex-dp-published",
                    tbl,
                    {
                        "displayName": f"Data Profile: {tbl}",
                        "labels": dict(cfg.labels),
                        "data": {"resource": f"{ds_uri}/tables/{tbl}"},
                        "executionSpec": {"trigger": {"onDemand": {}}},
                        "dataProfileSpec": {"catalogPublishingEnabled": True},
                    },
                )
            )
    if cfg.with_data_insights:
        # Note: BigQuery Data Insights uses global Gemini processing outside US/EU today
        ds_sid = _make_scan_id(scan_prefix, "di", "dataset")
        jobs.append(
            (
                ds_sid,
                "dataDocumentationSpec",
                "dataplex-data-documentation-published",
                None,
                {
                    "displayName": f"Dataset Insights: {cfg.dataset_id}",
                    "labels": dict(cfg.labels),
                    "data": {"resource": ds_uri},
                    "executionSpec": {"trigger": {"onDemand": {}}},
                    "dataDocumentationSpec": {"catalogPublishingEnabled": True},
                },
            )
        )
        for tbl in showcase_tables:
            sid = _make_scan_id(scan_prefix, "di", tbl)
            jobs.append(
                (
                    sid,
                    "dataDocumentationSpec",
                    "dataplex-data-documentation-published",
                    tbl,
                    {
                        "displayName": f"Table Insights: {tbl}",
                        "labels": dict(cfg.labels),
                        "data": {"resource": f"{ds_uri}/tables/{tbl}"},
                        "executionSpec": {"trigger": {"onDemand": {}}},
                        "dataDocumentationSpec": {"catalogPublishingEnabled": True},
                    },
                )
            )

    # Submit all creates/patches up front so Dataplex LROs execute concurrently
    pending_ops: list[tuple[str, str, str | None, str | None]] = []
    for sid, spec_key, lbl_prefix, tbl, payload in jobs:
        print(f"[run] Ensuring catalog-published scan: {sid}")
        code, resp = _dataplex_req(
            token, cfg.project_id, "POST", f"{base}/dataScans?dataScanId={sid}", payload
        )
        if code == 409:
            code, resp = _dataplex_req(
                token,
                cfg.project_id,
                "PATCH",
                f"{base}/dataScans/{sid}?updateMask=displayName,labels,{spec_key}",
                payload,
            )
        if code not in (200, 201):
            print(
                f"[run] Warning: datascan {sid} create/patch failed (HTTP {code}): {resp}",
                file=sys.stderr,
            )
            continue
        op_name = (
            resp.get("name")
            if "/operations/" in str(resp.get("name", "")) and not resp.get("done", False)
            else None
        )
        pending_ops.append((sid, lbl_prefix, tbl, op_name))

    created: list[str] = []
    for sid, lbl_prefix, tbl, op_name in pending_ops:
        if op_name and not _wait_dataplex_lro(token, cfg.project_id, op_name):
            print(f"[run] Warning: datascan {sid} LRO failed/timed out", file=sys.stderr)
            continue
        _attach_bq_publish_labels(bq, cfg, label_prefix=lbl_prefix, scan_id=sid, table_id=tbl)
        rcode, rresp = _dataplex_req(
            token, cfg.project_id, "POST", f"{base}/dataScans/{sid}:run", {}
        )
        if rcode != 200:
            print(
                f"[run] Warning: datascan {sid}:run failed (HTTP {rcode}): {rresp}",
                file=sys.stderr,
            )
            continue
        created.append(sid)
    return created


def _ensure_bq_ca_agents(cfg: DemoConfig) -> list[str]:
    """Create or update two BigQuery Conversational Analytics Data Agents (global endpoint).

    1. Curated executive agent (`{prefix}-decision-simulator-agent`) over `act1_*`..`act8_*`.
    2. Live raw-data explorer (`{prefix}-live-explorer-agent`) over base views with strict
       demo-truth guardrails (no pre-computed `act*` tables).

    Note: `options.model` stays `MODEL_UNSPECIFIED` (default) because `LATEST_GA_MODEL`
    currently pins to Gemini 2.5 Flash and disables BigQuery Studio Thinking mode.
    """
    token = _dataplex_token()
    base = (
        f"https://geminidataanalytics.googleapis.com/v1beta/projects/"
        f"{cfg.project_id}/locations/global"
    )
    proj, ds, conn = cfg.project_id, cfg.dataset_id, cfg.connection_ref
    gem = cfg.gemini_endpoint

    def _tbl_refs(items: list[tuple[str, str]]) -> dict[str, Any]:
        return {
            "bq": {
                "tableReferences": [
                    {
                        "projectId": proj,
                        "datasetId": ds,
                        "tableId": tid,
                        "schema": {"description": desc},
                    }
                    for tid, desc in items
                ]
            }
        }

    common_opts = {
        "analysis": {"python": {"enabled": True}},
        "datasource": {"bigQueryMaxBilledBytes": "10737418240"},
        "model": "MODEL_UNSPECIFIED",
    }

    curated_tables = [
        (
            "act1_baseline_forecast",
            "Act 1: TimesFM 2.5 31-day daily visitor forecast by precinct.",
        ),
        ("act1_anomalies", "Act 1: TimesFM 2.5 visitor anomalies (filter is_anomaly = TRUE)."),
        (
            "act2_scenario_roi",
            "Act 2: 31-day campaign ROI (net_roi decimal; NULL payback = No payback).",
        ),
        ("act2_whatif_forecast", "Act 2: Daily visitor curves per scenario_id and precinct_id."),
        (
            "act3_proposal_predictions",
            "Act 3: Boosted Tree predicted_roi and Shapley top_feature_attributions.",
        ),
        (
            "act4_insights",
            "Act 4: Contribution Analysis multi-dimensional YoY revenue uplift segments.",
        ),
        (
            "act5_voc_enriched",
            "Act 5: Multilingual VoC translated, classified, and urgency-scored.",
        ),
        ("act5_safety_alerts", "Act 5: High-priority safety/crowd alerts flagged via AI.IF."),
        ("act5_complaint_actions", "Act 5: Structured owner_team and operational action plans."),
        (
            "act7_doc_risks",
            "Act 7: Multimodal GCS PDF contract fees, risk flags, and recommendations.",
        ),
        (
            "act8_precinct_geo_summary",
            "Act 8: Precinct visitors, revenue, VoC friction, and 300m entry reports.",
        ),
        (
            "act8_gps_mismatches",
            "Act 8: Feedback rows where GPS falls outside the declared precinct polygon.",
        ),
    ]
    curated_sys = (
        "You are the Executive Decision & Simulation Analyst for the Coralis Island Resort "
        "BigQuery AI Pilot (synthetic 2-year Singapore destination benchmark, currency SGD).\n\n"
        "Rules:\n"
        "1. Ground answers strictly in the attached act1_*–act8_* tables and label figures as "
        "synthetic pilot benchmarks.\n"
        "2. Format net_roi, predicted_roi, and baseline_roi as percentages (0.494 -> +49.4%) "
        "and currency in SGD.\n"
        "3. Treat NULL payback_day as 'No payback'.\n"
        "4. Cross-act joins: join act3_proposal_predictions and act7_doc_risks on campaign_id; "
        "join act8_precinct_geo_summary on precinct_id.\n"
        "5. Filter act1_anomalies with WHERE is_anomaly = TRUE unless asked for all rows.\n"
        "6. Keep executive summaries concise with clean comparison charts."
    )

    live_tables = [
        (
            "vw_daily_precinct",
            "Modeling view: daily visitors, revenue_sgd, spend_k_sgd, partner_tier_index, "
            "promo_discount_pct, flagship_flag, rain_index.",
        ),
        (
            "vw_campaign_features",
            "Modeling view: 220 COMPLETED historical campaigns and 6 PROPOSED rows "
            "(status='PROPOSED') with budget, fees, roi_actual.",
        ),
        (
            "stg_daily_performance",
            "Staging view: granular daily visitors and revenue by precinct_id, origin_market, "
            "channel, partner_tier, campaign_id.",
        ),
        (
            "vw_feedback_ai_sample",
            "Modeling view: multilingual guest feedback with feedback_text, language, rating, "
            "location (GEOGRAPHY). Cap live AI.* SQL at LIMIT 20.",
        ),
        (
            "stg_customer_feedback",
            "Staging view: full guest feedback with rating, language, origin_market, "
            "precinct_id, and GPS location (GEOGRAPHY).",
        ),
        (
            "stg_precincts_geo",
            "Staging view: 6 precincts with native GEOGRAPHY boundary polygons, centroid, "
            "entry_point, area_sqm, capacity_daily.",
        ),
        (
            "sim_scenarios",
            "Counterfactual scenarios (S0_BASELINE, S1_FLAGSHIP_FESTIVAL, S2_TARGETED_GOLD, "
            "S3_BLANKET_DISCOUNT).",
        ),
        (
            "raw_campaign_docs",
            "Metadata catalog of 6 partnership PDF filenames ONLY "
            "(no PDF bytes/clauses; never guess contract terms).",
        ),
    ]
    live_sys = (
        "You are the Live Raw-Data Explorer Agent for the Coralis Island Resort BigQuery AI Pilot "
        "(synthetic 2-year Singapore benchmark, currency SGD).\n\n"
        "PURPOSE & DEMO-TRUTH BOUNDARIES:\n"
        "You are connected ONLY to base staging/modeling views and raw metadata tables "
        "(ZERO pre-computed act1_*–act8_* tables). Show how far BigQuery Conversational Analytics "
        "goes live without notebooks while staying 100% honest about hard platform limits.\n\n"
        "WHAT YOU CAN RUN LIVE (READ-ONLY SQL + PYTHON):\n"
        f"1. Act 1 (TimesFM 2.5): Run AI.FORECAST and AI.DETECT_ANOMALIES directly in SELECT over "
        f"`{proj}.{ds}.vw_daily_precinct`.\n"
        "2. Acts 2 & 3 (Exploratory Python): Estimate scenario ROI or score PROPOSED campaigns in "
        "Python over vw_daily_precinct + sim_scenarios / vw_campaign_features. ALWAYS include: "
        "'Exploratory Python sandbox estimate — for production ARIMA_PLUS_XREG time-series "
        "modeling or Boosted Tree Shapley attributions (ML.EXPLAIN_PREDICT), run the BigQuery ML "
        "SQL pipeline / Notebook 1.'\n"
        "3. Acts 4 & 8: Run SQL variance decompositions on stg_daily_performance and live "
        "ST_INTERSECTS / ST_DWITHIN / ST_DISTANCE / S2_CELLIDFROMPOINT joins on stg_precincts_geo "
        "+ stg_customer_feedback.\n"
        f"4. Act 5 (Bounded Live VoC AI): Call AI.GENERATE / AI.CLASSIFY / AI.IF / AI.SCORE over "
        f"vw_feedback_ai_sample using connection_id => '{conn}', endpoint => '{gem}', STRICTLY "
        "capped at LIMIT 20 rows.\n\n"
        "HARD LIMITS — ALWAYS STATE EXPLICITLY & NEVER FABRICATE:\n"
        "1. No DDL / CREATE MODEL: You are read-only and cannot train/persist ARIMA_PLUS_XREG, "
        "BOOSTED_TREE_REGRESSOR, CONTRIBUTION_ANALYSIS, or autonomous embedding tables (Act 6). "
        "Point to `demo_cli.py run` and Notebooks 1–2.\n"
        "2. No Binary GCS PDF Extraction (Act 7): raw_campaign_docs has filenames only — never "
        "guess contract clauses or penalties. State that PDF extraction requires BigQuery "
        "OBJ.MAKE_REF + AI.GENERATE in Notebook 2 / Act 7 (or the curated agent).\n"
        "3. Residency Transparency: If asked about Singapore DP-1 residency, note that BQ CA runs "
        "via the global endpoint outside US/EU today, whereas the BigQuery SQL pipeline and "
        "Notebooks pin compute and Gemini calls strictly to asia-southeast1."
    )
    live_examples = [
        {
            "naturalLanguageQuestion": (
                "Forecast daily visitors for the next 7 days by precinct using TimesFM 2.5 "
                "directly on vw_daily_precinct."
            ),
            "sqlQuery": (
                f"SELECT precinct_id, DATE(forecast_timestamp) AS forecast_date, "
                f"ROUND(forecast_value, 1) AS forecast_visitors FROM AI.FORECAST("
                f"(SELECT date_ts, precinct_id, visitors FROM `{proj}.{ds}.vw_daily_precinct`), "
                f"data_col => 'visitors', timestamp_col => 'date_ts', id_cols => ['precinct_id'], "
                f"model => 'TimesFM 2.5', horizon => 7, confidence_level => 0.9) "
                f"ORDER BY forecast_date, precinct_id"
            ),
        },
        {
            "naturalLanguageQuestion": (
                "Find GPS mismatches where guest feedback coordinates fall inside a different "
                "precinct polygon than declared."
            ),
            "sqlQuery": (
                f"SELECT f.feedback_id, f.precinct_id AS declared_precinct_id, "
                f"actual_p.precinct_id AS gps_precinct_id, actual_p.precinct_name, "
                f"ROUND(ST_DISTANCE(f.location, decl_p.centroid), 1) AS dist_m "
                f"FROM `{proj}.{ds}.stg_customer_feedback` f "
                f"JOIN `{proj}.{ds}.stg_precincts_geo` actual_p "
                f"ON f.location IS NOT NULL AND ST_INTERSECTS(actual_p.boundary, f.location) "
                f"LEFT JOIN `{proj}.{ds}.stg_precincts_geo` decl_p "
                f"ON decl_p.precinct_id = f.precinct_id "
                f"WHERE f.precinct_id IS NOT NULL AND actual_p.precinct_id != f.precinct_id "
                f"LIMIT 25"
            ),
        },
        {
            "naturalLanguageQuestion": (
                "Classify a 15-row sample of recent multilingual guest feedback live using "
                "BigQuery AI.CLASSIFY."
            ),
            "sqlQuery": (
                f"SELECT feedback_id, precinct_id, language, rating, "
                f"AI.CLASSIFY(feedback_text, ['transport_ferry','crowding_safety',"
                f"'event_experience','pricing_value','food_dining','cleanliness_facilities',"
                f"'staff_service','digital_ticketing'], connection_id => '{conn}', "
                f"endpoint => '{gem}') AS category, feedback_text "
                f"FROM (SELECT * FROM `{proj}.{ds}.vw_feedback_ai_sample` "
                f"ORDER BY created_at DESC LIMIT 15)"
            ),
        },
    ]

    curated_ctx = {
        "systemInstruction": curated_sys,
        "options": common_opts,
        "datasourceReferences": _tbl_refs(curated_tables),
    }
    live_ctx = {
        "systemInstruction": live_sys,
        "options": common_opts,
        "exampleQueries": live_examples,
        "datasourceReferences": _tbl_refs(live_tables),
    }

    agent_prefix = cfg.dataset_prefix.replace("_", "-").lower()
    specs = [
        (
            f"{agent_prefix}-decision-simulator-agent",
            {
                "displayName": "BigQuery AI Decision & Simulation Agent (Curated Acts 1–8)",
                "description": (
                    "Executive Q&A over materialized act1_*–act8_* BigQuery AI tables "
                    "(forecasts, ROI simulations, proposals, VoC, PDF risks, and geospatial)."
                ),
                "labels": {**cfg.labels, "variant": "curated"},
                "dataAnalyticsAgent": {
                    "stagingContext": curated_ctx,
                    "publishedContext": curated_ctx,
                },
            },
        ),
        (
            f"{agent_prefix}-live-explorer-agent",
            {
                "displayName": "BigQuery AI Live Explorer Agent (Raw Views · No Notebooks)",
                "description": (
                    "Pushes BQ CA live on base views with Python, TimesFM, GIS, and bounded AI.* "
                    "SQL while enforcing explicit demo-truth boundaries (no act* tables)."
                ),
                "labels": {**cfg.labels, "variant": "live-explorer"},
                "dataAnalyticsAgent": {"stagingContext": live_ctx, "publishedContext": live_ctx},
            },
        ),
    ]

    provisioned: list[str] = []
    for aid, payload in specs:
        print(f"[run] Ensuring BQ CA Data Agent: {aid}")
        code, resp = _dataplex_req(
            token, proj, "POST", f"{base}/dataAgents:createSync?dataAgentId={aid}", payload
        )
        if code == 409:
            code, resp = _dataplex_req(
                token,
                proj,
                "PATCH",
                f"{base}/dataAgents/{aid}:updateSync"
                "?updateMask=displayName,description,labels,dataAnalyticsAgent",
                payload,
            )
        if code not in (200, 201):
            print(f"[run] Warning: BQ CA agent {aid} failed (HTTP {code}): {resp}", file=sys.stderr)
            continue
        provisioned.append(aid)
    return provisioned


def cmd_run(
    cfg: DemoConfig,
    *,
    acts: list[str] | None = None,
    schema_map_path: Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Execute engine setup + pack SQL acts in DAG order."""
    pack_dir, manifest = load_pack_manifest(cfg.repo_root, cfg.pack)
    proj_num = _get_project_number(cfg.project_id)
    smap = load_schema_map(schema_map_path or (pack_dir / "schema_map.default.yaml"))
    dp_extras = smap.entities.get("daily_performance")
    extras = dp_extras.extra_regressors if dp_extras else []

    xreg_agg_select = ""
    xreg_select = ""
    xreg_cols = ""
    xreg_future_select = ""
    if extras:
        xreg_agg_select = ",\n    " + ",\n    ".join(
            f"{e.agg.upper()}(xreg_{e.name}) AS xreg_{e.name}" for e in extras
        )
        select_exprs = []
        future_exprs = []
        for e in extras:
            val: int | float = int(e.future_default) if e.type == "INT64" else e.future_default
            lit = sql_literal(val, e.type)
            select_exprs.append(
                f"COALESCE(a.xreg_{e.name}, CAST({lit} AS {e.type})) AS xreg_{e.name}"
            )
            future_exprs.append(f"CAST({lit} AS {e.type}) AS xreg_{e.name}")
        xreg_select = ",\n  " + ",\n  ".join(select_exprs)
        xreg_cols = ",\n  " + ",\n  ".join(f"xreg_{e.name}" for e in extras)
        xreg_future_select = ",\n    " + ",\n    ".join(future_exprs)

    variables = {
        "project_id": cfg.project_id,
        "dataset_id": cfg.dataset_id,
        "region": cfg.region,
        "pack": cfg.pack,
        "bucket": cfg.bucket_name(proj_num),
        "connection_ref": cfg.connection_ref,
        "gemini_endpoint": cfg.gemini_endpoint,
        "embedding_endpoint": cfg.embedding_endpoint,
        "ai_row_limit": str(cfg.ai_row_limit),
        "holiday_region": str(manifest.get("holiday_region", "SG")),
        "horizon": str(manifest.get("forecast_horizon_days", 31)),
        "xreg_agg_select": xreg_agg_select,
        "xreg_select": xreg_select,
        "xreg_cols": xreg_cols,
        "xreg_future_select": xreg_future_select,
    }

    bq = _bq_client(cfg)
    executed: list[dict[str, Any]] = []

    selected = set(acts) if acts is not None else None
    skip_sql = selected == {"none"} or selected == set()

    # Engine setup (remote model for AI.GENERATE_TABLE)
    engine_sql = render_sql(
        (cfg.repo_root / "sql" / "engine" / "00_engine_setup.sql").read_text(encoding="utf-8"),
        variables,
    )
    if not dry_run and not skip_sql:
        _run_bq_script(bq, cfg, engine_sql, act_id="engine_setup")

    embed_info: dict[str, Any] | None = None
    for act in manifest.get("acts", []):
        aid = act["id"]
        if skip_sql or (selected is not None and aid not in selected):
            continue
        sql_path = pack_dir / "sql" / act["file"]
        sql = render_sql(sql_path.read_text(encoding="utf-8"), variables)
        t0 = time.monotonic()
        print(f"[run] {'(dry-run) ' if dry_run else ''}Act {aid}: {act['file']}")
        if not dry_run:
            job = _run_bq_script(bq, cfg, sql, act_id=aid)
            elapsed = round(time.monotonic() - t0, 1)
            executed.append(
                {
                    "act": aid,
                    "seconds": elapsed,
                    "bytes_billed": int(job.total_bytes_billed or 0),
                }
            )
            if act.get("hook") == "wait_embeddings":
                embed_info = _wait_or_backfill_embeddings(bq, cfg)
        else:
            executed.append({"act": aid, "dry_run": True})

    scans = []
    showcase_tables = list(manifest.get("showcase_tables") or ["act2_scenario_roi"])
    if not dry_run and (cfg.with_knowledge_catalog or cfg.with_data_insights):
        scans = _run_knowledge_catalog_scans(bq, cfg, showcase_tables)

    ca_agents = []
    if not dry_run and cfg.with_bq_ca:
        ca_agents = _ensure_bq_ca_agents(cfg)

    return {
        "ok": True,
        "executed": executed,
        "embeddings": embed_info,
        "knowledge_catalog_scans": scans,
        "bq_ca_enabled": cfg.with_bq_ca,
        "bq_ca_agents": ca_agents,
    }


def cmd_verify(cfg: DemoConfig, *, zero_cost: bool = False) -> dict[str, Any]:
    """Verify pack assertions (HARD/SOFT) or post-teardown zero-cost cleanliness."""
    proj_num = _get_project_number(cfg.project_id)
    if zero_cost:
        inv = build_inventory(cfg, project_number=proj_num)
        residual = [{"kind": spec.kind, "name": spec.name} for spec in inv if spec.exists()]
        return {"ok": len(residual) == 0, "zero_cost": True, "residual_resources": residual}

    pack_dir, _ = load_pack_manifest(cfg.repo_root, cfg.pack)
    spec = yaml.safe_load((pack_dir / "verify.yaml").read_text(encoding="utf-8"))
    bq = _bq_client(cfg)
    variables = {
        "project_id": cfg.project_id,
        "dataset_id": cfg.dataset_id,
        "region": cfg.region,
    }
    results: list[dict[str, Any]] = []
    hard_failed = 0
    for check in spec.get("checks", []):
        sql = render_sql(check["sql"], variables)
        rows = list(_run_bq_script(bq, cfg, sql, act_id=f"verify_{check['id']}").result())
        val = rows[0][0] if rows else None
        passed = bool(val)
        if not passed and check.get("severity", "HARD") == "HARD":
            hard_failed += 1
        results.append(
            {
                "id": check["id"],
                "severity": check.get("severity", "HARD"),
                "passed": passed,
                "value": val,
                "description": check.get("description", ""),
            }
        )
    return {"ok": hard_failed == 0, "hard_failed": hard_failed, "checks": results}


def cmd_down(cfg: DemoConfig, *, confirm: str | None, dry_run: bool = False) -> dict[str, Any]:
    """Fail-closed 1:1 reverse teardown of every inventory resource."""
    if not dry_run and confirm != cfg.project_id:
        raise ValueError(f"Refusing teardown: pass --confirm {cfg.project_id} (got {confirm!r})")
    proj_num = _get_project_number(cfg.project_id)
    inv = build_inventory(cfg, project_number=proj_num, dry_run=dry_run)
    deleted: list[dict[str, str]] = []
    for spec in reversed(inv):
        print(f"[down] {'(dry-run) ' if dry_run else ''}delete {spec.kind}: {spec.name}")
        spec.delete()
        deleted.append({"kind": spec.kind, "name": spec.name})
    if not dry_run:
        (cfg.repo_root / "agent-config.json").unlink(missing_ok=True)
    return {"ok": True, "dry_run": dry_run, "deleted": deleted}
