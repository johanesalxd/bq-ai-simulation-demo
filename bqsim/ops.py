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

    def _bq_ca_expected_ids() -> set[str]:
        specs = _load_pack_ca_agents(cfg)
        return {_bq_ca_agent_id(cfg, str(s["suffix"])) for s in specs}

    def _is_demo_ca_agent(agent: dict[str, Any], expected_ids: set[str]) -> bool:
        short = str(agent.get("name", "")).rsplit("/", 1)[-1]
        labels = agent.get("labels") or {}
        return (
            short in expected_ids
            and labels.get(DEMO_LABEL_KEY) == DEMO_LABEL_VAL
            and labels.get("pack") == cfg.labels.get("pack")
        )

    def _list_bq_ca_agents(tok: str) -> tuple[bool, list[dict[str, Any]]]:
        """Paginated list of DataAgents. Returns (ok, agents); ok=False on API failure."""
        base = (
            f"https://geminidataanalytics.googleapis.com/v1beta/projects/"
            f"{cfg.project_id}/locations/global"
        )
        items: list[dict[str, Any]] = []
        page_token: str | None = None
        while True:
            q = f"?pageToken={page_token}" if page_token else ""
            code, resp = _gcp_rest_req(tok, cfg.project_id, "GET", f"{base}/dataAgents{q}")
            if code != 200:
                msg = str(resp)
                # Treat disabled API cleanly as "no agents exist" for strict SG-only projects
                if code == 403 and (
                    "SERVICE_DISABLED" in msg or "has not been used in project" in msg
                ):
                    return True, []
                print(
                    f"[ops] Warning: listing BQ CA agents failed (HTTP {code}): {msg[:200]}",
                    file=sys.stderr,
                )
                return False, items
            items.extend(resp.get("dataAgents") or [])
            page_token = resp.get("nextPageToken")
            if not page_token:
                return True, items

    def _delete_bq_ca_agents() -> None:
        if dry_run:
            return
        expected_ids = _bq_ca_expected_ids()
        if not expected_ids:
            return
        try:
            tok = _gcp_token()
        except Exception as exc:
            print(
                f"[down] Warning: could not obtain token for BQ CA cleanup: {exc}",
                file=sys.stderr,
            )
            return
        ok, agents = _list_bq_ca_agents(tok)
        if not ok:
            return
        base = (
            f"https://geminidataanalytics.googleapis.com/v1beta/projects/"
            f"{cfg.project_id}/locations/global"
        )
        for agent in agents:
            if _is_demo_ca_agent(agent, expected_ids):
                short = str(agent.get("name", "")).rsplit("/", 1)[-1]
                dcode, dresp = _gcp_rest_req(
                    tok, cfg.project_id, "POST", f"{base}/dataAgents/{short}:deleteSync", {}
                )
                if dcode not in (200, 404):
                    print(
                        f"[down] Warning: deleting BQ CA agent {short} failed (HTTP {dcode}): "
                        f"{dresp}",
                        file=sys.stderr,
                    )

    def _bq_ca_agents_exist() -> bool:
        expected_ids = _bq_ca_expected_ids()
        if not expected_ids:
            return False
        try:
            tok = _gcp_token()
        except Exception as exc:
            print(
                f"[verify] Warning: could not obtain token for BQ CA check (failing closed): {exc}",
                file=sys.stderr,
            )
            return True
        ok, agents = _list_bq_ca_agents(tok)
        if not ok:
            # Fail closed so verify --zero-cost never reports clean on transient API errors
            return True
        return any(_is_demo_ca_agent(a, expected_ids) for a in agents)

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
            ",".join(sorted(_bq_ca_expected_ids())) or f"{slug}-agents",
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
    digest = hashlib.sha1(f"{kind}:{target}".encode(), usedforsecurity=False).hexdigest()[:6]
    head = raw[: 63 - 7].rstrip("-")
    return f"{head}-{digest}"


def _gcp_token() -> str:
    creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    creds.refresh(AuthRequest())
    if not creds.token:
        raise RuntimeError("Failed to obtain Google Cloud access token")
    return str(creds.token)


def _gcp_rest_req(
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
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return 0, {"error": str(exc)}


def _wait_dataplex_lro(
    token: str, project_id: str, op_name: str, *, timeout_sec: int = 300
) -> bool:
    deadline = time.monotonic() + timeout_sec
    token_ts = time.monotonic()
    url = f"https://dataplex.googleapis.com/v1/{op_name}"
    transient_failures = 0
    while time.monotonic() < deadline:
        if time.monotonic() - token_ts > 2400:
            try:
                token = _gcp_token()
                token_ts = time.monotonic()
            except Exception:
                pass
        code, resp = _gcp_rest_req(token, project_id, "GET", url)
        if code in (0, 429) or code >= 500:
            transient_failures += 1
            if transient_failures > 5:
                return False
            time.sleep(min(3 * transient_failures, 15))
            continue
        transient_failures = 0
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
) -> bool:
    """Attach dataplex-*-published-* labels so BigQuery Studio UI tabs render scan outputs."""
    pub = {
        f"{label_prefix}-scan": scan_id,
        f"{label_prefix}-project": cfg.project_id,
        f"{label_prefix}-location": cfg.region,
    }
    try:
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
        return True
    except gexc.NotFound:
        target = table_id or cfg.dataset_id
        print(
            f"[run] Warning: skipping UI publish labels for missing BigQuery resource {target}",
            file=sys.stderr,
        )
        return False


def _discover_dataset_tables(
    bq: bigquery.Client, cfg: DemoConfig, fallback: list[str]
) -> list[str]:
    """List all standard BigQuery TABLEs in the demo dataset (Dataplex scans exclude VIEWs)."""
    try:
        items = list(bq.list_tables(f"{cfg.project_id}.{cfg.dataset_id}"))
        tables = sorted(
            str(t.table_id) for t in items if getattr(t, "table_type", None) == "TABLE"
        )
        return tables or list(fallback)
    except Exception:
        return list(fallback)


def _merge_schema_descriptions(
    schema: list[bigquery.SchemaField],
    doc_fields: list[dict[str, Any]],
) -> tuple[list[bigquery.SchemaField], int]:
    """Recursively apply Dataplex Data Documentation column descriptions onto BQ SchemaFields."""
    by_name = {
        str(f.get("name", "")).lower(): f
        for f in doc_fields
        if isinstance(f, dict) and f.get("name")
    }
    updated_count = 0

    def _walk(
        api_fields: list[dict[str, Any]], lookup: dict[str, dict[str, Any]]
    ) -> list[dict[str, Any]]:
        nonlocal updated_count
        out: list[dict[str, Any]] = []
        for f in api_fields:
            fcopy = dict(f)
            match = lookup.get(str(fcopy.get("name", "")).lower())
            if match:
                desc = str(match.get("description") or "").strip()
                if desc:
                    fcopy["description"] = desc[:1024]
                    updated_count += 1
                sub_docs = match.get("fields") or []
                if fcopy.get("fields") and sub_docs:
                    sub_lookup = {
                        str(sf.get("name", "")).lower(): sf
                        for sf in sub_docs
                        if isinstance(sf, dict) and sf.get("name")
                    }
                    fcopy["fields"] = _walk(list(fcopy["fields"]), sub_lookup)
            out.append(fcopy)
        return out

    merged_api = _walk([sf.to_api_repr() for sf in schema], by_name)
    return [bigquery.SchemaField.from_api_repr(f) for f in merged_api], updated_count


def _wait_dataplex_jobs(
    project_id: str,
    jobs: list[tuple[str, str | None, str]],
    *,
    timeout_sec: int = 420,
) -> dict[str, str]:
    """Poll triggered Dataplex DataScan jobs concurrently until terminal state."""
    pending = {job_name: (sid, tbl) for sid, tbl, job_name in jobs if job_name}
    states: dict[str, str] = {}
    if not pending:
        return states
    token = _gcp_token()
    token_ts = time.monotonic()
    deadline = time.monotonic() + timeout_sec
    while pending and time.monotonic() < deadline:
        if time.monotonic() - token_ts > 2400:
            token = _gcp_token()
            token_ts = time.monotonic()
        for job_name in list(pending):
            code, resp = _gcp_rest_req(
                token, project_id, "GET", f"https://dataplex.googleapis.com/v1/{job_name}"
            )
            if code != 200:
                continue
            state = str(resp.get("state") or "")
            if state in ("SUCCEEDED", "FAILED", "CANCELLED"):
                states[job_name] = state
                pending.pop(job_name, None)
        if pending:
            print(f"[run] Waiting on {len(pending)} Dataplex scan job(s)...")
            time.sleep(8)
    for job_name in pending:
        states[job_name] = "TIMEOUT"
    return states


def _apply_data_documentation(
    bq: bigquery.Client,
    cfg: DemoConfig,
    token: str,
    job_name: str,
    table_id: str | None,
) -> dict[str, Any] | None:
    """Copy Gemini Data Documentation overview + column descriptions into BigQuery metadata."""
    code, full = _gcp_rest_req(
        token, cfg.project_id, "GET", f"https://dataplex.googleapis.com/v1/{job_name}?view=FULL"
    )
    if code != 200:
        print(
            f"[run] Warning: failed to fetch FULL doc result for {job_name} (HTTP {code})",
            file=sys.stderr,
        )
        return None
    dd = full.get("dataDocumentationResult") or {}
    try:
        if table_id is None:
            overview = str((dd.get("datasetResult") or {}).get("overview") or "").strip()
            if not overview:
                return None
            ds = bq.get_dataset(f"{cfg.project_id}.{cfg.dataset_id}")
            ds.description = overview[:16384]
            bq.update_dataset(ds, ["description"])
            return {"target": cfg.dataset_id, "kind": "dataset", "columns_updated": 0}

        tr = dd.get("tableResult") or {}
        overview = str(tr.get("overview") or "").strip()
        doc_fields = list((tr.get("schema") or {}).get("fields") or [])
        if not overview and not doc_fields:
            return None
        tbl = bq.get_table(f"{cfg.project_id}.{cfg.dataset_id}.{table_id}")
        fields_to_update: list[str] = []
        if overview:
            tbl.description = overview[:16384]
            fields_to_update.append("description")
        col_count = 0
        if doc_fields and getattr(tbl, "schema", None):
            merged_schema, col_count = _merge_schema_descriptions(list(tbl.schema), doc_fields)
            if col_count > 0:
                tbl.schema = merged_schema
                fields_to_update.append("schema")
        if fields_to_update:
            bq.update_table(tbl, fields_to_update)
        return {"target": table_id, "kind": "table", "columns_updated": col_count}
    except Exception as exc:
        print(
            f"[run] Warning: applying descriptions to {table_id or cfg.dataset_id} failed: {exc}",
            file=sys.stderr,
        )
        return None


def _submit_and_run_scans(
    bq: bigquery.Client,
    cfg: DemoConfig,
    token: str,
    base: str,
    jobs: list[tuple[str, str, str, str | None, dict[str, Any]]],
) -> list[tuple[str, str | None, str]]:
    """Create/patch scans concurrently, wait LROs, attach Studio UI labels, and trigger :run."""
    pending_ops: list[tuple[str, str, str | None, str | None]] = []
    for sid, spec_key, lbl_prefix, tbl, payload in jobs:
        print(f"[run] Ensuring catalog-published scan: {sid}")
        code, resp = _gcp_rest_req(
            token, cfg.project_id, "POST", f"{base}/dataScans?dataScanId={sid}", payload
        )
        if code == 409:
            code, resp = _gcp_rest_req(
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

    triggered: list[tuple[str, str | None, str]] = []
    for sid, lbl_prefix, tbl, op_name in pending_ops:
        if op_name and not _wait_dataplex_lro(token, cfg.project_id, op_name):
            print(f"[run] Warning: datascan {sid} LRO failed/timed out", file=sys.stderr)
            continue
        if not _attach_bq_publish_labels(
            bq, cfg, label_prefix=lbl_prefix, scan_id=sid, table_id=tbl
        ):
            continue
        rcode, rresp = 0, {}
        for attempt in range(4):
            rcode, rresp = _gcp_rest_req(
                token, cfg.project_id, "POST", f"{base}/dataScans/{sid}:run", {}
            )
            if rcode != 429:
                break
            wait_s = 20 * (attempt + 1)
            print(f"[run] Dataplex :run quota (429) on {sid}; retrying in {wait_s}s...")
            time.sleep(wait_s)
        if rcode != 200:
            print(
                f"[run] Warning: datascan {sid}:run failed (HTTP {rcode}): {rresp}",
                file=sys.stderr,
            )
            continue
        job_name = str((rresp.get("job") or {}).get("name") or "")
        triggered.append((sid, tbl, job_name))
    return triggered


def _run_knowledge_catalog_scans(
    bq: bigquery.Client,
    cfg: DemoConfig,
    showcase_tables: list[str],
) -> list[str]:
    """Catalog-publish, label, run, and auto-apply Profile & Insights across all tables."""
    token = _gcp_token()
    scan_prefix = _resource_slug(cfg)[:48].rstrip("-")
    base = f"https://dataplex.googleapis.com/v1/projects/{cfg.project_id}/locations/{cfg.region}"
    ds_uri = f"//bigquery.googleapis.com/projects/{cfg.project_id}/datasets/{cfg.dataset_id}"
    target_tables = _discover_dataset_tables(bq, cfg, showcase_tables)

    created: list[str] = []
    if cfg.with_knowledge_catalog:
        dp_jobs = [
            (
                _make_scan_id(scan_prefix, "dp", tbl),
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
            for tbl in target_tables
        ]
        dp_triggered = _submit_and_run_scans(bq, cfg, token, base, dp_jobs)
        created.extend(sid for sid, _, _ in dp_triggered)
        # Wait for Data Profiles before Data Insights so Gemini grounds descriptions on profiles
        if cfg.with_data_insights and dp_triggered:
            _wait_dataplex_jobs(cfg.project_id, dp_triggered)

    if cfg.with_data_insights:
        # Note: BigQuery Data Insights uses global Gemini processing outside US/EU today
        di_jobs: list[tuple[str, str, str, str | None, dict[str, Any]]] = [
            (
                _make_scan_id(scan_prefix, "di", "dataset"),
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
        ]
        for tbl in target_tables:
            di_jobs.append(
                (
                    _make_scan_id(scan_prefix, "di", tbl),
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
        token = _gcp_token()
        di_triggered = _submit_and_run_scans(bq, cfg, token, base, di_jobs)
        created.extend(sid for sid, _, _ in di_triggered)
        states = _wait_dataplex_jobs(cfg.project_id, di_triggered)
        token = _gcp_token()
        applied = 0
        for _sid, tbl, job_name in di_triggered:
            if job_name and states.get(job_name) == "SUCCEEDED":
                if _apply_data_documentation(bq, cfg, token, job_name, tbl):
                    applied += 1
        if applied:
            print(f"[run] Applied Gemini descriptions to {applied} BigQuery dataset/table(s)")

    return created


def _bq_ca_agent_id(cfg: DemoConfig, suffix: str) -> str:
    """Build deterministic <=63-char DataAgent ID scoped by prefix and pack."""
    clean_suffix = suffix.replace("_", "-").lower().strip("-")
    if cfg.pack == "resort_campaigns":
        prefix = cfg.dataset_prefix.replace("_", "-").lower().strip("-")
    else:
        prefix = _resource_slug(cfg)[:36].rstrip("-")
    raw = f"{prefix}-{clean_suffix}"
    if len(raw) <= 63:
        return raw.rstrip("-")
    digest = hashlib.sha1(raw.encode(), usedforsecurity=False).hexdigest()[:6]
    return f"{raw[: 63 - 7].rstrip('-')}-{digest}"


def _load_pack_ca_agents(cfg: DemoConfig) -> list[dict[str, Any]]:
    spec_path = cfg.repo_root / "packs" / cfg.pack / "bq_ca_agents.yaml"
    if not spec_path.exists():
        return []
    raw = yaml.safe_load(spec_path.read_text(encoding="utf-8")) or {}
    return list(raw.get("agents") or [])


def _ensure_bq_ca_agents(cfg: DemoConfig) -> list[str]:
    """Create or update pack-defined BigQuery Conversational Analytics Data Agents (global).

    Note: `options.model` stays `MODEL_UNSPECIFIED` (default) because `LATEST_GA_MODEL`
    pinned to Gemini 2.5 Flash and rejected Thinking mode (observed 2026-12; re-check before
    switching).
    """
    agent_specs = _load_pack_ca_agents(cfg)
    if not agent_specs:
        print(f"[run] No bq_ca_agents.yaml found for pack '{cfg.pack}'; skipping BQ CA agents.")
        return []

    token = _gcp_token()
    base = (
        f"https://geminidataanalytics.googleapis.com/v1beta/projects/"
        f"{cfg.project_id}/locations/global"
    )
    variables = {
        "project_id": cfg.project_id,
        "dataset_id": cfg.dataset_id,
        "connection_ref": cfg.connection_ref,
        "gemini_endpoint": cfg.gemini_endpoint,
        "ai_row_limit": str(cfg.ai_row_limit),
    }
    common_opts = {
        "analysis": {"python": {"enabled": True}},
        "datasource": {"bigQueryMaxBilledBytes": "10737418240"},
        "model": "MODEL_UNSPECIFIED",
    }

    provisioned: list[str] = []
    for spec in agent_specs:
        aid = _bq_ca_agent_id(cfg, str(spec["suffix"]))
        tbl_refs = [
            {
                "projectId": cfg.project_id,
                "datasetId": cfg.dataset_id,
                "tableId": str(t["id"]),
                "schema": {"description": render_sql(str(t["description"]), variables)},
            }
            for t in (spec.get("tables") or [])
        ]
        ctx: dict[str, Any] = {
            "systemInstruction": render_sql(str(spec["system_instruction"]), variables).strip(),
            "options": common_opts,
            "datasourceReferences": {"bq": {"tableReferences": tbl_refs}},
        }
        if spec.get("example_queries"):
            ctx["exampleQueries"] = [
                {
                    "naturalLanguageQuestion": render_sql(str(eq["question"]), variables),
                    "sqlQuery": render_sql(str(eq["sql"]), variables),
                }
                for eq in spec["example_queries"]
            ]
        payload = {
            "displayName": str(spec["display_name"]),
            "description": str(spec["description"]),
            "labels": {**cfg.labels, "variant": str(spec.get("variant", "default"))},
            "dataAnalyticsAgent": {"stagingContext": ctx, "publishedContext": ctx},
        }
        print(f"[run] Ensuring BQ CA Data Agent: {aid}")
        code, resp = _gcp_rest_req(
            token,
            cfg.project_id,
            "POST",
            f"{base}/dataAgents:createSync?dataAgentId={aid}",
            payload,
        )
        if code == 409:
            code, resp = _gcp_rest_req(
                token,
                cfg.project_id,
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

    selected = {a.lower() for a in acts} if acts is not None else None
    skip_sql = selected == {"none"}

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
        if skip_sql or (selected is not None and aid.lower() not in selected):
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
