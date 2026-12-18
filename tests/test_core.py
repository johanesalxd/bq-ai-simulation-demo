"""Offline unit & integrity tests for bqsim core, resort_campaigns generator, and hygiene."""

from __future__ import annotations

import csv
import importlib.util
import json
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import sqlglot
import yaml
from google.api_core import exceptions as gexc
from pypdf import PdfReader

from bqsim.config import DemoConfig, parse_gcloud_json, strip_mtls_noise
from bqsim.ops import (
    _ensure_bq_ca_agents,
    _merge_schema_descriptions,
    _run_knowledge_catalog_scans,
    build_inventory,
    cmd_down,
    cmd_up,
)
from bqsim.schema_map import (
    SchemaMap,
    generate_staging_view_sql,
    load_schema_map,
    render_sql,
    resolve_safe_data_path,
)
from packs.resort_campaigns.generator import TIER_INDEX, generate

REPO_ROOT = Path(__file__).resolve().parent.parent
PACK_DIR = REPO_ROOT / "packs" / "resort_campaigns"


def _solve_linear(a: list[list[float]], b: list[float]) -> list[float]:
    """Gaussian elimination with partial pivoting (stdlib-only)."""
    n = len(b)
    aug = [row[:] + [b[i]] for i, row in enumerate(a)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(aug[r][col]))
        aug[col], aug[piv] = aug[piv], aug[col]
        if abs(aug[col][col]) < 1e-12:
            raise ValueError("Singular matrix")
        div = aug[col][col]
        for j in range(col, n + 1):
            aug[col][j] /= div
        for r in range(n):
            if r != col and aug[r][col] != 0.0:
                factor = aug[r][col]
                for j in range(col, n + 1):
                    aug[r][j] -= factor * aug[col][j]
    return [aug[i][n] for i in range(n)]


def _compute_vif(cols: list[list[float]]) -> list[float]:
    """Compute OLS Variance Inflation Factor for each column in cols."""
    n_obs = len(cols[0])
    k = len(cols)
    vifs: list[float] = []
    for target_idx in range(k):
        y = cols[target_idx]
        x_cols = [[1.0] * n_obs] + [cols[j] for j in range(k) if j != target_idx]
        p = len(x_cols)
        xtx = [
            [sum(x_cols[a][i] * x_cols[b][i] for i in range(n_obs)) for b in range(p)]
            for a in range(p)
        ]
        xty = [sum(x_cols[a][i] * y[i] for i in range(n_obs)) for a in range(p)]
        beta = _solve_linear(xtx, xty)
        y_mean = sum(y) / n_obs
        sst = sum((yi - y_mean) ** 2 for yi in y)
        ssr = sum((y[i] - sum(beta[a] * x_cols[a][i] for a in range(p))) ** 2 for i in range(n_obs))
        r2 = max(0.0, 1.0 - (ssr / sst)) if sst > 0 else 0.0
        vifs.append(1.0 / max(1e-9, 1.0 - r2))
    return vifs


# ---------------------------------------------------------------------------
# DemoConfig & environment helpers
# ---------------------------------------------------------------------------


def test_demo_config_precedence_and_pinning(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text(
        "BQSIM_PROJECT=env-file-proj\nBQSIM_REGION=asia-southeast1\nBQSIM_AI_ROW_LIMIT=100\n",
        encoding="utf-8",
    )
    cfg_env = DemoConfig.resolve(
        repo_root=tmp_path,
        environ={"BQSIM_PROJECT": "os-env-proj", "BQSIM_AI_ROW_LIMIT": "150"},
    )
    assert cfg_env.project_id == "os-env-proj"
    assert cfg_env.ai_row_limit == 150

    cfg_cli = DemoConfig.resolve(
        repo_root=tmp_path,
        overrides={"project": "cli-proj", "ai_row_limit": 200},
        environ={"BQSIM_PROJECT": "os-env-proj"},
    )
    assert cfg_cli.project_id == "cli-proj"
    assert cfg_cli.ai_row_limit == 200
    assert cfg_cli.gemini_endpoint == (
        "https://asia-southeast1-aiplatform.googleapis.com/v1/projects/cli-proj/"
        "locations/asia-southeast1/publishers/google/models/gemini-3.5-flash"
    )
    assert cfg_cli.embedding_endpoint == (
        "https://asia-southeast1-aiplatform.googleapis.com/v1/projects/cli-proj/"
        "locations/asia-southeast1/publishers/google/models/gemini-embedding-001"
    )


def test_demo_config_single_region_and_url_pinning() -> None:
    for bad_region in ("US", "EU", "asia-southeast", "global"):
        with pytest.raises(ValueError, match="Single-region"):
            DemoConfig(project_id="valid-proj-123", region=bad_region)

    bad_url_cfg = DemoConfig(
        project_id="valid-proj-123",
        region="asia-southeast1",
        gemini_model=(
            "https://us-central1-aiplatform.googleapis.com/v1/projects/valid-proj-123/"
            "locations/us-central1/publishers/google/models/gemini-3.5-flash"
        ),
    )
    with pytest.raises(ValueError, match="pinned region"):
        _ = bad_url_cfg.gemini_endpoint

    ok_cfg = DemoConfig(
        project_id="valid-proj-123",
        region="asia-southeast1",
        gemini_model=(
            "https://asia-southeast1-aiplatform.googleapis.com/v1/projects/valid-proj-123/"
            "locations/asia-southeast1/publishers/google/models/gemini-3.5-flash"
        ),
    )
    assert ok_cfg.region == "asia-southeast1"


@pytest.mark.parametrize(
    "blocked",
    [
        "gemini-2.5-flash",
        "gemini-2.5-pro",
        "text-embedding-005",
        "TimesFM 3.0",
        "timesfm-3.0",
        "https://asia-southeast1-aiplatform.googleapis.com/v1/projects/valid-proj-123/"
        "locations/asia-southeast1/publishers/google/models/gemini-2.5-flash",
    ],
)
def test_demo_config_fail_closed_model_denylist(blocked: str) -> None:
    kwargs = {"embedding_model": blocked} if "embedding" in blocked else {"gemini_model": blocked}
    with pytest.raises(ValueError, match="blocked by policy"):
        DemoConfig(project_id="valid-proj-123", **kwargs)


def test_demo_config_allow_bare_bool_parsing_and_endpoint_validation(tmp_path: Path) -> None:
    for false_val in ("false", "0", "no"):
        cfg = DemoConfig.resolve(
            repo_root=tmp_path,
            environ={"BQSIM_PROJECT": "valid-proj-123", "BQSIM_ALLOW_BARE": false_val},
        )
        assert cfg.allow_bare_endpoint is False
        assert cfg.gemini_endpoint.startswith("https://asia-southeast1-aiplatform.googleapis.com/")

    with pytest.raises(ValueError, match="Invalid boolean"):
        DemoConfig.resolve(
            repo_root=tmp_path,
            environ={"BQSIM_PROJECT": "valid-proj-123", "BQSIM_ALLOW_BARE": "maybe"},
        )

    bad_bare = DemoConfig(
        project_id="valid-proj-123",
        gemini_model="gemini-3.5-flash'; DROP TABLE x--",
        allow_bare_endpoint=True,
    )
    with pytest.raises(ValueError, match="Invalid bare model"):
        _ = bad_bare.gemini_endpoint

    bad_pinned = DemoConfig(
        project_id="valid-proj-123",
        gemini_model="gemini-3.5-flash'",
    )
    with pytest.raises(ValueError, match="Invalid endpoint URL"):
        _ = bad_pinned.gemini_endpoint

    with pytest.raises(ValueError, match="blocked by policy"):
        render_sql("SELECT AI.FORECAST(model => 'timesfm-3.0')", {})


def test_mtls_noise_stripping_and_gcloud_json() -> None:
    raw = (
        "Created enterprise-certificate-proxy configuration file [/tmp/ecp.json].\n"
        '  {"projectNumber": "123456789", "ok": true}\n'
    )
    assert strip_mtls_noise(raw) == '  {"projectNumber": "123456789", "ok": true}'
    assert parse_gcloud_json(raw) == {"projectNumber": "123456789", "ok": True}

    raw_list = (
        "Created enterprise-certificate-proxy configuration file [/tmp/ecp.json].\n"
        '[{"name": "scan-1"}]\n'
    )
    assert parse_gcloud_json(raw_list) == [{"name": "scan-1"}]


# ---------------------------------------------------------------------------
# schema_map.py
# ---------------------------------------------------------------------------


def test_schema_map_compiles_valid_bigquery_views() -> None:
    manifest = yaml.safe_load((PACK_DIR / "pack.yaml").read_text(encoding="utf-8"))
    smap = load_schema_map(PACK_DIR / "schema_map.default.yaml")
    raw_cols_by_entity = {
        "precincts_geo": {
            "precinct_id",
            "precinct_name",
            "precinct_type",
            "centroid_lat",
            "centroid_lon",
            "entry_lat",
            "entry_lon",
            "boundary_wkt",
            "capacity_daily",
        },
        "campaigns": {
            "campaign_id",
            "campaign_name",
            "partner_name",
            "partner_tier",
            "campaign_type",
            "precinct_id",
            "origin_market",
            "channel",
            "start_date",
            "end_date",
            "marketing_budget_sgd",
            "partner_fee_sgd",
            "production_cost_sgd",
            "promo_discount_pct",
            "is_flagship_event",
            "target_visitors",
            "roi_actual",
            "status",
        },
        "daily_performance": {
            "date",
            "precinct_id",
            "origin_market",
            "channel",
            "campaign_id",
            "partner_tier",
            "visitors",
            "revenue_sgd",
            "marketing_spend_sgd",
            "promo_discount_pct",
            "is_flagship_event",
            "rain_index",
        },
        "customer_feedback": {
            "feedback_id",
            "source",
            "created_at",
            "precinct_id",
            "campaign_id",
            "origin_market",
            "language",
            "rating",
            "feedback_text",
            "lat",
            "lon",
        },
        "campaign_docs": {"doc_id", "campaign_id", "doc_type", "language", "file_name"},
    }
    ctx = {
        "bucket": "bqsim-123-resort-campaigns-asia-southeast1",
        "pack": "resort_campaigns",
        "connection_ref": "proj.asia-southeast1.conn",
    }
    for ent_name, ent_map in smap.entities.items():
        sql = generate_staging_view_sql(
            project_id="valid-proj-123",
            dataset_id="bqsim_resort_campaigns",
            entity_name=ent_name,
            entity_contract=manifest["contracts"][ent_name],
            entity_mapping=ent_map,
            raw_columns=raw_cols_by_entity[ent_name],
            context_vars=ctx,
        )
        parsed = sqlglot.parse(sql, read="bigquery")
        assert len(parsed) == 1
        assert isinstance(parsed[0], sqlglot.exp.Create)


def test_schema_map_rejects_traversal_and_sql_injection(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    outside = tmp_path / "secret.csv"
    outside.write_text("a\n1\n", encoding="utf-8")

    with pytest.raises(ValueError, match="escapes"):
        resolve_safe_data_path(data_dir, "../secret.csv")

    bad_smap = SchemaMap.model_validate(
        {
            "pack": "resort_campaigns",
            "entities": {
                "precincts_geo": {
                    "source": {"path": "p.csv"},
                    "columns": {
                        "precinct_id": {"from": "id`; DROP TABLE x--"},
                        "precinct_name": {"from": "name"},
                        "centroid": {"geo_from": {"lat": "lat", "lon": "lon"}},
                    },
                }
            },
        }
    )
    manifest = yaml.safe_load((PACK_DIR / "pack.yaml").read_text(encoding="utf-8"))
    with pytest.raises(ValueError, match="not found in source"):
        generate_staging_view_sql(
            project_id="valid-proj-123",
            dataset_id="bqsim_resort_campaigns",
            entity_name="precincts_geo",
            entity_contract=manifest["contracts"]["precincts_geo"],
            entity_mapping=bad_smap.entities["precincts_geo"],
            raw_columns={"id", "name", "lat", "lon"},
            context_vars={},
        )

    with pytest.raises(ValueError, match="Unsafe date_format"):
        SchemaMap.model_validate(
            {
                "pack": "resort_campaigns",
                "entities": {
                    "daily_performance": {
                        "source": {"path": "d.csv"},
                        "columns": {
                            "date": {"from": "dt", "parse": {"date_format": "%Y'; DROP TABLE x--"}},
                            "precinct_id": {"from": "pid"},
                            "visitors": {"from": "v"},
                            "revenue_sgd": {"from": "r"},
                        },
                    }
                },
            }
        )

    bad_default_smap = SchemaMap.model_validate(
        {
            "pack": "resort_campaigns",
            "entities": {
                "precincts_geo": {
                    "source": {"path": "p.csv"},
                    "columns": {
                        "precinct_id": {"default": "P1\x00'; DROP TABLE x--"},
                        "precinct_name": {"from": "name"},
                        "centroid": {"geo_from": {"lat": "lat", "lon": "lon"}},
                    },
                }
            },
        }
    )
    with pytest.raises(ValueError, match="control character"):
        generate_staging_view_sql(
            project_id="valid-proj-123",
            dataset_id="bqsim_resort_campaigns",
            entity_name="precincts_geo",
            entity_contract=manifest["contracts"]["precincts_geo"],
            entity_mapping=bad_default_smap.entities["precincts_geo"],
            raw_columns={"name", "lat", "lon"},
            context_vars={},
        )


def test_schema_map_custom_csv_with_extra_regressors() -> None:
    manifest = yaml.safe_load((PACK_DIR / "pack.yaml").read_text(encoding="utf-8"))
    custom_smap = SchemaMap.model_validate(
        {
            "pack": "resort_campaigns",
            "entities": {
                "daily_performance": {
                    "source": {"path": "customer_daily.csv"},
                    "columns": {
                        "date": {"from": "Event Date", "parse": {"date_format": "%d/%m/%Y"}},
                        "precinct_id": {"from": "Zone Code", "transform": ["trim", "upper"]},
                        "visitors": {"from": "Footfall"},
                        "revenue_sgd": {"from": "Gross Revenue"},
                    },
                    "extra_regressors": [
                        {
                            "name": "hotel_occ",
                            "from": "Hotel Occupancy %",
                            "type": "FLOAT64",
                            "agg": "avg",
                            "future_default": 0.78,
                        }
                    ],
                }
            },
        }
    )
    sql = generate_staging_view_sql(
        project_id="valid-proj-123",
        dataset_id="bqsim_resort_campaigns",
        entity_name="daily_performance",
        entity_contract=manifest["contracts"]["daily_performance"],
        entity_mapping=custom_smap.entities["daily_performance"],
        raw_columns={"event_date", "zone_code", "footfall", "gross_revenue", "hotel_occupancy"},
        context_vars={},
    )
    assert "`xreg_hotel_occ`" in sql
    assert "SAFE.PARSE_DATE('%d/%m/%Y'" in sql
    assert len(sqlglot.parse(sql, read="bigquery")) == 1


def test_schema_map_int64_scale_and_int64_extra_regressor() -> None:
    manifest = yaml.safe_load((PACK_DIR / "pack.yaml").read_text(encoding="utf-8"))
    smap = SchemaMap.model_validate(
        {
            "pack": "resort_campaigns",
            "entities": {
                "daily_performance": {
                    "source": {"path": "d.csv"},
                    "columns": {
                        "date": {"from": "dt"},
                        "precinct_id": {"from": "pid"},
                        "visitors": {"from": "visitors_k", "scale": "1000"},
                        "revenue_sgd": {"from": "rev"},
                    },
                    "extra_regressors": [
                        {
                            "name": "promo_days",
                            "from": "promo_days",
                            "type": "INT64",
                            "agg": "max",
                            "future_default": 2.0,
                        }
                    ],
                }
            },
        }
    )
    sql = generate_staging_view_sql(
        project_id="valid-proj-123",
        dataset_id="bqsim_resort_campaigns",
        entity_name="daily_performance",
        entity_contract=manifest["contracts"]["daily_performance"],
        entity_mapping=smap.entities["daily_performance"],
        raw_columns={"dt", "pid", "visitors_k", "rev", "promo_days"},
        context_vars={},
    )
    assert "CAST(ROUND(SAFE_CAST(" in sql
    assert "AS INT64) AS `visitors`" in sql
    assert "COALESCE(SAFE_CAST(`promo_days` AS INT64), 2) AS `xreg_promo_days`" in sql
    assert isinstance(sqlglot.parse_one(sql, read="bigquery"), sqlglot.exp.Create)


# ---------------------------------------------------------------------------
# generator.py
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def generated_dirs(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path, dict, dict]:
    d1 = tmp_path_factory.mktemp("gen1")
    d2 = tmp_path_factory.mktemp("gen2")
    r1 = generate(d1, seed=42, end_date="2026-11-30")
    r2 = generate(d2, seed=42, end_date="2026-11-30")
    return d1, d2, r1, r2


def test_generator_determinism_counts_and_pdfs(
    generated_dirs: tuple[Path, Path, dict, dict],
) -> None:
    d1, _d2, r1, r2 = generated_dirs
    assert r1["sha256"] == r2["sha256"]
    assert r1["counts"] == {
        "precincts_geo": 6,
        "campaigns": 226,
        "daily_performance": 87600,
        "customer_feedback": 220,
        "campaign_docs": 6,
        "pdfs": 6,
    }

    expected_risk_terms = {
        "PROP-02.pdf": ("exclusivity", "F&B"),
        "PROP-04.pdf": ("monsoon", "drone", "3,000"),
        "PROP-05.pdf": ("250,000", "80k"),
        "PROP-06.pdf": ("60%", "cancellation"),
    }
    for i in range(1, 7):
        pdf_path = d1 / "docs" / f"PROP-0{i}.pdf"
        reader = PdfReader(str(pdf_path))
        assert len(reader.pages) == 2
        full_text = "\n".join(page.extract_text() for page in reader.pages)
        if pdf_path.name in expected_risk_terms:
            for term in expected_risk_terms[pdf_path.name]:
                assert term.lower() in full_text.lower()


def test_generator_vif_and_scenario_roi_ordering(
    generated_dirs: tuple[Path, Path, dict, dict],
) -> None:
    d1, _d2, _r1, _r2 = generated_dirs
    # Aggregate daily_performance to precinct-day level (4,380 rows)
    pd_agg: dict[tuple[str, str], list[float]] = {}
    total_visitors = 0
    total_rev = 0.0
    with (d1 / "daily_performance.csv").open("r", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            key = (row["date"], row["precinct_id"])
            vis = int(row["visitors"])
            rev = float(row["revenue_sgd"])
            spend = float(row["marketing_spend_sgd"])
            tier_idx = float(TIER_INDEX[row["partner_tier"]])
            disc = float(row["promo_discount_pct"])
            flag = 1.0 if row["is_flagship_event"] == "true" else 0.0
            rain = float(row["rain_index"])
            total_visitors += vis
            total_rev += rev
            if key not in pd_agg:
                pd_agg[key] = [spend, tier_idx, disc, flag, rain, float(vis)]
            else:
                pd_agg[key][0] += spend
                pd_agg[key][5] += vis

    assert len(pd_agg) == 730 * 6
    cols = [[vals[idx] for vals in pd_agg.values()] for idx in range(5)]
    vifs = _compute_vif(cols)
    assert all(v < 2.5 for v in vifs), f"VIF exceeded 2.5: {vifs}"

    # Verify Scenario ROI ordering: S2 > S1 > 0 > S3 using 02_whatif_simulation.sql logic
    avg_base_pd_visitors = sum(vals[5] for vals in pd_agg.values()) / len(pd_agg)
    avg_rpv = total_rev / total_visitors
    scenarios = yaml.safe_load((PACK_DIR / "scenarios.yaml").read_text(encoding="utf-8"))[
        "scenarios"
    ]
    rois: dict[str, float] = {}
    for sc in scenarios:
        sid = sc["scenario_id"]
        if sid == "S0_BASELINE":
            continue
        n_precincts = (
            6 if sc["target_precincts"] == "ALL" else len(sc["target_precincts"].split(","))
        )
        dur = int(sc["duration_days"])
        p_days = n_precincts * dur
        spend_pd = float(sc["incremental_budget_sgd"]) / p_days
        tier_idx = float(sc["partner_tier_index"])
        disc = float(sc["promo_discount_pct"])
        flag = float(sc["is_flagship_event"])
        inc_vis = p_days * (0.042 * spend_pd + 180.0 * tier_idx + 35.0 * disc + 1800.0 * flag)
        base_vis = p_days * avg_base_pd_visitors
        incr_margin = inc_vis * avg_rpv * (1.0 - disc * 0.5 / 100.0) * 0.55
        disc_cost = base_vis * avg_rpv * (disc * 0.5 / 100.0)
        total_inv = (
            float(sc["incremental_budget_sgd"])
            + float(sc["partner_fee_sgd"])
            + float(sc["production_cost_sgd"])
            + disc_cost
        )
        rois[sid] = (incr_margin - total_inv) / total_inv

    assert (
        rois["S2_TARGETED_GOLD"] > rois["S1_FLAGSHIP_FESTIVAL"] > 0.0 > rois["S3_BLANKET_DISCOUNT"]
    )


# ---------------------------------------------------------------------------
# ops.py
# ---------------------------------------------------------------------------


def test_ops_inventory_parity_and_down_confirm() -> None:
    cfg = DemoConfig(
        project_id="valid-proj-123", with_reservation=True, with_knowledge_catalog=True
    )
    with (
        patch("bqsim.ops._bq_client", return_value=object()),
        patch("bqsim.ops._gcs_client", return_value=object()),
        patch("bqsim.ops._conn_client", return_value=object()),
    ):
        inv = build_inventory(cfg, project_number="123456789", dry_run=True)

    kinds = [spec.kind for spec in inv]
    assert kinds == [
        "gcs_bucket",
        "bq_dataset",
        "bq_connection",
        "conn_iam",
        "bq_reservation",
        "colab_runtime",
        "kc_datascans",
        "bq_ca_agents",
    ]
    for spec in inv:
        assert spec.name
        assert callable(spec.create)
        assert callable(spec.delete)
        assert callable(spec.exists)
    enabled_map = {spec.kind: spec.enabled for spec in inv}
    assert enabled_map["bq_reservation"] is True
    assert enabled_map["kc_datascans"] is True
    assert enabled_map["colab_runtime"] is False

    with pytest.raises(ValueError, match="Refusing teardown"):
        cmd_down(cfg, confirm="wrong-project-id", dry_run=False)


def test_ops_create_dataset_refuses_unlabeled_existing_dataset() -> None:
    cfg = DemoConfig(project_id="valid-proj-123")
    mock_bq = MagicMock()
    mock_bq.get_dataset.return_value = SimpleNamespace(
        labels={"owner": "other"}, location="asia-southeast1"
    )
    with (
        patch("bqsim.ops._bq_client", return_value=mock_bq),
        patch("bqsim.ops._gcs_client", return_value=object()),
        patch("bqsim.ops._conn_client", return_value=object()),
    ):
        inv = build_inventory(cfg, project_number="123456789", dry_run=False)
    ds_spec = next(s for s in inv if s.kind == "bq_dataset")
    with pytest.raises(RuntimeError, match="Refusing to adopt"):
        ds_spec.create()
    mock_bq.create_dataset.assert_not_called()
    mock_bq.update_dataset.assert_not_called()

    mock_bq.get_dataset.side_effect = gexc.NotFound("missing")
    ds_spec.create()
    mock_bq.create_dataset.assert_called_once()


def test_ops_prefix_scoping_and_cleanup_filters() -> None:
    cfg = DemoConfig(
        project_id="valid-proj-123",
        dataset_prefix="team_a",
        with_reservation=True,
        with_colab_runtime=True,
        with_knowledge_catalog=True,
        with_data_insights=True,
    )
    with (
        patch("bqsim.ops._bq_client", return_value=object()),
        patch("bqsim.ops._gcs_client", return_value=object()),
        patch("bqsim.ops._conn_client", return_value=object()),
    ):
        inv = build_inventory(cfg, project_number="123456789", dry_run=False)

    by_kind = {s.kind: s for s in inv}
    assert by_kind["bq_reservation"].name == "team-a-resort-campaigns-cap"
    assert by_kind["colab_runtime"].name == "team-a-resort-campaigns-runtime"
    assert by_kind["kc_datascans"].name == "team-a-resort-campaigns-*"

    # DataScans delete requires both prefix AND demo label
    scans_payload = json.dumps(
        [
            {
                "name": (
                    "projects/p/locations/asia-southeast1/dataScans/"
                    "team-a-resort-campaigns-profile-roi"
                ),
                "labels": {"demo": "bq-ai-simulation"},
            },
            {
                "name": (
                    "projects/p/locations/asia-southeast1/dataScans/"
                    "team-a-resort-campaigns-manual"
                ),
                "labels": {"owner": "someone"},
            },
        ]
    )
    deleted_cmds: list[list[str]] = []

    def fake_run_cmd(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if args[:3] == ["gcloud", "dataplex", "datascans"] and args[3] == "list":
            return subprocess.CompletedProcess(args, 0, stdout=scans_payload, stderr="")
        if args[:3] == ["gcloud", "colab", "runtime-templates"] and args[3] == "list":
            return subprocess.CompletedProcess(
                args,
                0,
                stdout="Created enterprise-certificate-proxy cfg.\nrt-1\nrt-2\n",
                stderr="",
            )
        deleted_cmds.append(list(args))
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    with patch("bqsim.ops.run_cmd", side_effect=fake_run_cmd):
        by_kind["kc_datascans"].delete()
        by_kind["colab_runtime"].delete()

    ds_deletes = [c for c in deleted_cmds if c[:4] == ["gcloud", "dataplex", "datascans", "delete"]]
    assert len(ds_deletes) == 1
    assert ds_deletes[0][4] == "team-a-resort-campaigns-profile-roi"

    rt_deletes = [
        c for c in deleted_cmds if c[:4] == ["gcloud", "colab", "runtime-templates", "delete"]
    ]
    assert [c[4] for c in rt_deletes] == ["rt-1", "rt-2"]


def test_ops_up_dry_run_validates_headers_and_views(
    generated_dirs: tuple[Path, Path, dict, dict],
) -> None:
    d1, _d2, _r1, _r2 = generated_dirs
    cfg = DemoConfig(project_id="valid-proj-123", repo_root=REPO_ROOT)
    with (
        patch("bqsim.ops._get_project_number", return_value="123456789"),
        patch("bqsim.ops._bq_client", return_value=MagicMock()),
        patch("bqsim.ops._gcs_client", return_value=MagicMock()),
        patch("bqsim.ops._conn_client", return_value=MagicMock()),
    ):
        res = cmd_up(cfg, data_dir=d1, dry_run=True)

    assert res["ok"] is True
    assert res["dry_run"] is True
    assert res["views"] == [
        "stg_precincts_geo",
        "stg_campaigns",
        "stg_daily_performance",
        "stg_customer_feedback",
        "stg_campaign_docs",
    ]

    # Missing required CSV header must fail even during --dry-run
    bad_dir = d1 / ".." / "bad_csv"
    bad_dir.mkdir(exist_ok=True)
    for fname in (
        "precincts_geo.csv",
        "campaigns.csv",
        "customer_feedback.csv",
        "campaign_docs.csv",
    ):
        (bad_dir / fname).write_bytes((d1 / fname).read_bytes())
    (bad_dir / "daily_performance.csv").write_text(
        "wrong_col,precinct_id\n1,P1\n", encoding="utf-8"
    )
    with (
        patch("bqsim.ops._get_project_number", return_value="123456789"),
        patch("bqsim.ops._bq_client", return_value=MagicMock()),
        patch("bqsim.ops._gcs_client", return_value=MagicMock()),
        patch("bqsim.ops._conn_client", return_value=MagicMock()),
        pytest.raises(ValueError, match="not found in source"),
    ):
        cmd_up(cfg, data_dir=bad_dir, dry_run=True)


# ---------------------------------------------------------------------------
# SQL & Hygiene lints
# ---------------------------------------------------------------------------


def test_pack_sql_no_raw_refs_or_denylisted_models() -> None:
    sql_files = sorted((PACK_DIR / "sql").glob("*.sql"))
    for sql_file in sql_files:
        raw_text = sql_file.read_text(encoding="utf-8")
        # Strip SQL comments before checking for table references
        no_comments = re.sub(r"--[^\n]*", "", raw_text)
        no_comments = re.sub(r"/\*.*?\*/", "", no_comments, flags=re.DOTALL)
        assert not re.search(r"\braw_", no_comments), f"Direct raw_ reference in {sql_file.name}"
        assert not re.search(r"gemini-2\.5|text-embedding-005|TimesFM\s+3\.0", raw_text, re.I)


def test_check_hygiene_zero_findings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("BQSIM_DENYLIST_FILE", raising=False)
    monkeypatch.delenv("PUBLIC_HYGIENE_DENYLIST_FILE", raising=False)
    mod = _load_hygiene_mod()
    # Ignore gitignored locally generated uv.lock if present
    findings = [f for f in mod.scan_repo(REPO_ROOT) if not f.startswith("uv.lock:")]
    assert findings == []


def test_check_hygiene_rejects_tracked_sensitive_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("BQSIM_DENYLIST_FILE", raising=False)
    monkeypatch.delenv("PUBLIC_HYGIENE_DENYLIST_FILE", raising=False)
    mod = _load_hygiene_mod()

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / ".env").write_text("BQSIM_PROJECT=demo\n", encoding="utf-8")
    (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (tmp_path / "data" / "generated").mkdir(parents=True)
    (tmp_path / "data" / "generated" / "out.csv").write_text("a\n1\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(tmp_path), "add", "-f", ".env", "uv.lock", "data/generated/out.csv"],
        check=True,
    )

    findings = mod.scan_repo(tmp_path)
    assert any(f.startswith(".env:") for f in findings)
    assert any(f.startswith("uv.lock:") for f in findings)
    assert any(f.startswith("data/generated/out.csv:") for f in findings)


def _load_hygiene_mod():
    spec = importlib.util.spec_from_file_location(
        "check_hygiene", REPO_ROOT / "scripts" / "check_hygiene.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _seed_clean_git_repo(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "config", "user.name", "Test User"], check=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "config", "user.email", "test@example.com"], check=True
    )
    (tmp_path / "AGENTS.md").write_text("# Demo\n\nClean repo.\n", encoding="utf-8")
    (tmp_path / "GEMINI.md").symlink_to("AGENTS.md")
    (tmp_path / "CLAUDE.md").symlink_to("AGENTS.md")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "llms.txt").write_text("# Index\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(tmp_path), "add", "AGENTS.md", "GEMINI.md", "CLAUDE.md", "docs/llms.txt"],
        check=True,
    )
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-qm", "init"], check=True)


def test_check_hygiene_control_plane_and_denylist(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("BQSIM_DENYLIST_FILE", raising=False)
    monkeypatch.delenv("PUBLIC_HYGIENE_DENYLIST_FILE", raising=False)
    mod = _load_hygiene_mod()
    repo = tmp_path / "repo"
    repo.mkdir()
    _seed_clean_git_repo(repo)

    # Clean repo passes with valid external denylist (outside repo) and .env.example
    (repo / ".env.example").write_text("BQSIM_PROJECT=example-project-id\n", encoding="utf-8")
    denylist = tmp_path / "external.regex"
    denylist.write_text(
        "# allow: secret_allowed\n# allow: code\nsecret_[a-z]+\ncodename\n", encoding="utf-8"
    )
    assert mod.scan_repo(repo, denylist_path=str(denylist), require_denylist=True) == []

    # Fail closed on missing or empty denylist (both required and explicit-non-required)
    assert mod.scan_repo(
        repo, denylist_path=str(tmp_path / "missing.regex"), require_denylist=True
    )
    empty_deny = tmp_path / "empty.regex"
    empty_deny.write_text("# comments only\n", encoding="utf-8")
    assert mod.scan_repo(repo, denylist_path=str(empty_deny), require_denylist=True)
    assert mod.scan_repo(repo, denylist_path=str(empty_deny), require_denylist=False)

    # Span-based allow: exact allowed span passes, partial prefix ('code' inside 'codename') fails
    (repo / "notes.md").write_text(
        "ok: secret_allowed\nbad: secret_token\nbad2: codename\n", encoding="utf-8"
    )
    findings = mod.scan_repo(repo, denylist_path=str(denylist), require_denylist=True)
    assert any("notes.md:2: matched denylist:line-3" in f for f in findings)
    assert any("notes.md:3: matched denylist:line-4" in f for f in findings)
    assert all("secret_token" not in f for f in findings)
    assert not any("notes.md:1:" in f for f in findings)

    # Built-in shortlinks (including http(s)://, short/mixed case) and bare airlock domain
    sample_lines = [
        "https://" + "go" + "/foo",
        "http://" + "go" + "/ab",
        "go" + "/Foo",
        "https://" + "cl" + "/1234567",
        "http://" + "b" + "/123456789",
        "uplink" + ".goog",
        "https://example.com/" + "go" + "/public",
    ]
    (repo / "links.md").write_text("\n".join(sample_lines) + "\n", encoding="utf-8")
    link_findings = mod.scan_repo(repo, denylist_path=str(denylist), require_denylist=True)
    for ln in (1, 2, 3, 4, 5):
        assert any(f"links.md:{ln}: matched internal_shortlink" in f for f in link_findings)
    assert any("links.md:6: matched airlock_url" in f for f in link_findings)
    assert not any("links.md:7:" in f for f in link_findings)

    # Control-plane violations: >80 line AGENTS.md and broken symlink
    (repo / "AGENTS.md").write_text("line\n" * 85, encoding="utf-8")
    (repo / "CLAUDE.md").unlink()
    (repo / "CLAUDE.md").write_text("not a symlink\n", encoding="utf-8")
    cp_findings = mod.check_control_plane_fs(repo)
    assert any("AGENTS.md: exceeds 80 lines" in f for f in cp_findings)
    assert any("CLAUDE.md: must be a symlink" in f for f in cp_findings)


def test_check_hygiene_ref_scans_history_metadata_and_notebooks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("BQSIM_DENYLIST_FILE", raising=False)
    monkeypatch.delenv("PUBLIC_HYGIENE_DENYLIST_FILE", raising=False)
    mod = _load_hygiene_mod()
    repo = tmp_path / "repo"
    repo.mkdir()
    _seed_clean_git_repo(repo)
    base_sha = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
    ).strip()
    denylist = tmp_path / "external.regex"
    denylist.write_text("forbidden_codename\n", encoding="utf-8")

    # Commit 1: secret on '++' line + forbidden .pem + dirty non-ASCII notebook + bad message
    (repo / "app.py").write_text("++forbidden_codename\n", encoding="utf-8")
    (repo / "cert.pem").write_text("dummy\n", encoding="utf-8")
    nb_dirty = {
        "cells": [{"cell_type": "code", "outputs": [{"text": ["hi"]}], "execution_count": 1}]
    }
    (repo / "café.ipynb").write_text(json.dumps(nb_dirty), encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repo), "add", "app.py", "cert.pem", "café.ipynb"], check=True
    )
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-qm", "wip: forbidden_codename"], check=True
    )

    # Commit 2: removes secret and .pem from HEAD, cleans notebook — history must still fail!
    (repo / "app.py").write_text("x = 'clean'\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "rm", "-q", "cert.pem"], check=True)
    nb_clean = {"cells": [{"cell_type": "code", "outputs": [], "execution_count": None}]}
    (repo / "café.ipynb").write_text(json.dumps(nb_clean), encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "app.py", "café.ipynb"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "cleanup"], check=True)

    findings = mod.scan_ref_and_commits(
        repo, "HEAD", base_sha, denylist_path=str(denylist), require_denylist=True
    )
    assert any("commit-range:cert.pem: forbidden file" in f for f in findings)
    assert any("commit-meta:" in f and "denylist:line-1" in f for f in findings)
    assert any(":app.py:1: matched denylist:line-1" in f for f in findings)
    assert any(":café.ipynb: cell 0 has non-empty outputs" in f for f in findings)

    # Scoped --remote scans commits even when another remote already tracks HEAD
    head_sha = subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
    ).strip()
    subprocess.run(
        ["git", "-C", str(repo), "update-ref", "refs/remotes/private/main", head_sha],
        check=True,
    )
    scoped_findings = mod.scan_ref_and_commits(
        repo,
        "HEAD",
        "0" * 40,
        remote_name="origin",
        denylist_path=str(denylist),
        require_denylist=True,
    )
    assert any(":app.py:1: matched denylist:line-1" in f for f in scoped_findings)


def test_ops_create_bucket_refuses_unlabeled_existing_bucket() -> None:
    cfg = DemoConfig(project_id="valid-proj-123")
    mock_gcs = MagicMock()
    mock_gcs.get_bucket.return_value = SimpleNamespace(
        project_number="123456789", location="asia-southeast1", labels={"owner": "other"}
    )
    with (
        patch("bqsim.ops._bq_client", return_value=object()),
        patch("bqsim.ops._gcs_client", return_value=mock_gcs),
        patch("bqsim.ops._conn_client", return_value=object()),
    ):
        inv = build_inventory(cfg, project_number="123456789", dry_run=False)
    b_spec = next(s for s in inv if s.kind == "gcs_bucket")
    with pytest.raises(RuntimeError, match="Refusing to adopt"):
        b_spec.create()
    mock_gcs.create_bucket.assert_not_called()


def test_extra_regressor_reaches_act00_and_act02(tmp_path: Path) -> None:
    import yaml

    from bqsim.ops import cmd_run

    smap_data = yaml.safe_load((PACK_DIR / "schema_map.default.yaml").read_text(encoding="utf-8"))
    smap_data["entities"]["daily_performance"]["extra_regressors"] = [
        {
            "name": "school_holiday",
            "from": "school_hol",
            "type": "INT64",
            "agg": "max",
            "future_default": 0,
        }
    ]
    custom_map = tmp_path / "custom_map.yaml"
    custom_map.write_text(yaml.safe_dump(smap_data), encoding="utf-8")

    cfg = DemoConfig(project_id="valid-proj-123")
    captured: dict[str, str] = {}

    def _fake_run(_bq: object, _cfg: DemoConfig, sql: str, *, act_id: str) -> SimpleNamespace:
        captured[act_id] = sql
        return SimpleNamespace(total_bytes_billed=0)

    with (
        patch("bqsim.ops._get_project_number", return_value="123456789"),
        patch("bqsim.ops._bq_client", return_value=object()),
        patch("bqsim.ops._run_bq_script", side_effect=_fake_run),
    ):
        cmd_run(cfg, acts=["00_setup", "02_whatif"], schema_map_path=custom_map, dry_run=False)

    act0 = captured["00_setup"]
    assert "MAX(xreg_school_holiday) AS xreg_school_holiday" in act0
    assert "COALESCE(a.xreg_school_holiday, CAST(0 AS INT64)) AS xreg_school_holiday" in act0

    act2 = captured["02_whatif"]
    # Must appear in training SELECT, future scenario SELECT, and EXPLAIN_FORECAST SELECT
    assert act2.count("xreg_school_holiday") >= 3
    train_part, rest = act2.split("ML.ARIMA_COEFFICIENTS", 1)
    assert "xreg_school_holiday" in train_part
    assert "CAST(0 AS INT64) AS xreg_school_holiday" in rest
    explain_part = rest.split("ML.EXPLAIN_FORECAST", 1)[1]
    assert "xreg_school_holiday" in explain_part


def test_knowledge_catalog_publishes_and_labels_ui() -> None:
    from google.cloud import bigquery

    cfg = DemoConfig(
        project_id="valid-proj-123",
        with_knowledge_catalog=True,
        with_data_insights=True,
    )
    mock_bq = MagicMock()
    mock_bq.list_tables.return_value = [
        SimpleNamespace(table_id="act2_scenario_roi", table_type="TABLE"),
        SimpleNamespace(table_id="raw_campaigns", table_type="TABLE"),
        SimpleNamespace(table_id="vw_daily_precinct", table_type="VIEW"),
    ]
    ds_obj = SimpleNamespace(labels={"demo": "bq-ai-simulation"}, description=None)
    tbl_obj = SimpleNamespace(
        labels={},
        description=None,
        schema=[
            bigquery.SchemaField("scenario_id", "STRING"),
            bigquery.SchemaField(
                "meta",
                "RECORD",
                fields=[bigquery.SchemaField("owner", "STRING")],
            ),
        ],
    )
    mock_bq.get_dataset.return_value = ds_obj
    mock_bq.get_table.return_value = tbl_obj

    calls: list[tuple[str, str, dict | None]] = []

    def _fake_req(_tok: str, _proj: str, method: str, url: str, body: dict | None = None):
        calls.append((method, url, body))
        # Simulate 409 on first profile POST to exercise idempotent PATCH
        if method == "POST" and "dataScanId=" in url and "-dp-act2" in url:
            return 409, {"error": "ALREADY_EXISTS"}
        if method in ("POST", "PATCH") and ":run" not in url:
            op_name = "projects/valid-proj-123/locations/asia-southeast1/operations/op1"
            return 200, {"name": op_name}
        if method == "POST" and ":run" in url:
            sid = url.split("/dataScans/")[1].split(":run")[0]
            jname = f"projects/valid-proj-123/locations/asia-southeast1/dataScans/{sid}/jobs/j1"
            return 200, {"job": {"name": jname}}
        if method == "GET" and "?view=FULL" in url:
            if "-di-dataset/" in url:
                return 200, {
                    "dataDocumentationResult": {"datasetResult": {"overview": "Dataset overview"}}
                }
            return 200, {
                "dataDocumentationResult": {
                    "tableResult": {
                        "overview": "Table overview",
                        "schema": {
                            "fields": [
                                {"name": "scenario_id", "description": "Scenario ID"},
                                {
                                    "name": "meta",
                                    "description": "Metadata struct",
                                    "fields": [{"name": "owner", "description": "Owner team"}],
                                },
                            ]
                        },
                    }
                }
            }
        return 200, {"state": "SUCCEEDED"}

    with (
        patch("bqsim.ops._gcp_token", return_value="fake-tok"),
        patch("bqsim.ops._gcp_rest_req", side_effect=_fake_req),
        patch("bqsim.ops._wait_dataplex_lro", return_value=True),
    ):
        created = _run_knowledge_catalog_scans(mock_bq, cfg, ["act2_scenario_roi"])

    # 2 TABLEs (VIEW skipped): 2 profiles + 1 dataset insights + 2 table insights = 5 scans
    assert len(created) == 5
    assert not any("vw-daily-precinct" in s for s in created)
    assert any("raw-campaigns" in s for s in created)
    assert any(m == "PATCH" and "-dp-act2-scenario-roi" in u for m, u, _ in calls)
    # Descriptions applied directly to BigQuery dataset + table + nested schema fields
    assert ds_obj.description == "Dataset overview"
    assert tbl_obj.description == "Table overview"
    assert tbl_obj.schema[0].description == "Scenario ID"
    assert tbl_obj.schema[1].description == "Metadata struct"
    assert tbl_obj.schema[1].fields[0].description == "Owner team"
    # Dataset & table carry BigQuery Studio UI publishing labels
    assert ds_obj.labels["dataplex-data-documentation-published-project"] == "valid-proj-123"
    assert tbl_obj.labels["dataplex-dp-published-location"] == "asia-southeast1"
    assert tbl_obj.labels["dataplex-data-documentation-published-location"] == "asia-southeast1"

    # Clamp check (>1024-char column description)
    clamped, cnt = _merge_schema_descriptions(
        [bigquery.SchemaField("col", "STRING")],
        [{"name": "col", "description": "x" * 1500}],
    )
    assert cnt == 1 and len(clamped[0].description or "") == 1024


def test_bq_ca_dual_agents_and_teardown() -> None:
    cfg = DemoConfig(
        project_id="valid-proj-123",
        dataset_prefix="team",
        with_bq_ca=True,
        repo_root=REPO_ROOT,
    )
    calls: list[tuple[str, str, dict | None]] = []

    def _fake_req(_tok: str, _proj: str, method: str, url: str, body: dict | None = None):
        calls.append((method, url, body))
        if method == "POST" and "dataAgentId=team-decision-simulator-agent" in url:
            return 409, {"error": "ALREADY_EXISTS"}
        if method == "GET" and url.endswith("/dataAgents"):
            return 200, {
                "dataAgents": [
                    {
                        "name": (
                            "projects/valid-proj-123/locations/global/dataAgents/"
                            "team-a-live-explorer-agent"
                        ),
                        "labels": {"demo": "bq-ai-simulation", "pack": "resort-campaigns"},
                    },
                    {
                        "name": (
                            "projects/valid-proj-123/locations/global/dataAgents/"
                            "team-live-explorer-agent"
                        ),
                        "labels": {"demo": "bq-ai-simulation", "pack": "other-pack"},
                    },
                ],
                "nextPageToken": "p2",
            }
        if method == "GET" and "pageToken=p2" in url:
            return 200, {
                "dataAgents": [
                    {
                        "name": (
                            "projects/valid-proj-123/locations/global/dataAgents/"
                            "team-live-explorer-agent"
                        ),
                        "labels": {"demo": "bq-ai-simulation", "pack": "resort-campaigns"},
                    },
                ]
            }
        return 200, {"name": "ok"}

    with (
        patch("bqsim.ops._gcp_token", return_value="tok"),
        patch("bqsim.ops._gcp_rest_req", side_effect=_fake_req),
    ):
        agents = _ensure_bq_ca_agents(cfg)
        inv = {s.kind: s for s in build_inventory(cfg, project_number="123456789")}
        assert inv["bq_ca_agents"].exists() is True
        inv["bq_ca_agents"].delete()

    assert agents == ["team-decision-simulator-agent", "team-live-explorer-agent"]
    assert any(
        m == "PATCH" and "team-decision-simulator-agent:updateSync" in u for m, u, _ in calls
    )
    # Live explorer agent attaches zero act* tables, avoids DP-1 jargon, keeps MODEL_UNSPECIFIED
    live_payload = next(
        b for m, u, b in calls if m == "POST" and "team-live-explorer-agent" in u and b
    )
    pub = live_payload["dataAnalyticsAgent"]["publishedContext"]
    tbl_ids = [t["tableId"] for t in pub["datasourceReferences"]["bq"]["tableReferences"]]
    assert not any(tid.startswith("act") for tid in tbl_ids)
    assert "DP-1" not in pub["systemInstruction"]
    assert pub["options"]["model"] == "MODEL_UNSPECIFIED"
    assert pub["options"]["analysis"]["python"]["enabled"] is True
    assert len(pub["exampleQueries"]) >= 3
    # Scoped exact-ID + pack-label teardown skips team-a-* and other-pack across pages
    deletes = [u for m, u, _ in calls if m == "POST" and ":deleteSync" in u]
    assert len(deletes) == 1 and "team-live-explorer-agent:deleteSync" in deletes[0]


def test_bq_ca_fail_closed_and_missing_pack_agents() -> None:
    cfg = DemoConfig(project_id="valid-proj-123", with_bq_ca=True, repo_root=REPO_ROOT)
    # Fail closed on HTTP 500
    with (
        patch("bqsim.ops._gcp_token", return_value="tok"),
        patch("bqsim.ops._gcp_rest_req", return_value=(500, {"error": "INTERNAL"})),
    ):
        inv = {s.kind: s for s in build_inventory(cfg, project_number="123456789")}
        assert inv["bq_ca_agents"].exists() is True

    # Disabled API cleanly reports False so SG-only projects pass verify --zero-cost
    with (
        patch("bqsim.ops._gcp_token", return_value="tok"),
        patch("bqsim.ops._gcp_rest_req", return_value=(403, {"error": "SERVICE_DISABLED"})),
    ):
        inv = {s.kind: s for s in build_inventory(cfg, project_number="123456789")}
        assert inv["bq_ca_agents"].exists() is False

    # Pack without bq_ca_agents.yaml skips cleanly
    other_cfg = DemoConfig(
        project_id="valid-proj-123", pack="urban_geospatial", with_bq_ca=True, repo_root=REPO_ROOT
    )
    assert _ensure_bq_ca_agents(other_cfg) == []
