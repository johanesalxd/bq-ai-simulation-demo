"""Declarative schema_map.yaml validator, injection-safe stg_* view codegen, and SQL renderer."""

from __future__ import annotations

import re
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import sqlglot
import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from bqsim.config import check_model_allowed, sanitize_header, sql_literal, validate_ident

DATE_FMT_RE = re.compile(r"^(%[A-Za-z]|[ \-/:.,T])+$")
EXTRA_XREG_RE = re.compile(r"^[a-z][a-z0-9_]{0,40}$")
PLACEHOLDER_RE = re.compile(r"\{\{([a-zA-Z0-9_]+)\}\}")


class CsvOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    delimiter: str = ","
    skip_leading_rows: int = 1
    encoding: str = "UTF-8"
    allow_quoted_newlines: bool = False


class SourceSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    path: str
    format: Literal["csv", "parquet"] = "csv"
    csv: CsvOptions = Field(default_factory=CsvOptions)


class ParseSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    date_format: str | None = None
    true_values: list[str] | None = None
    false_values: list[str] | None = None

    @field_validator("date_format")
    @classmethod
    def _check_date_format(cls, v: str | None) -> str | None:
        if v is not None and not DATE_FMT_RE.match(v):
            raise ValueError(f"Unsafe date_format: {v!r}")
        return v


class GeoFromSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lat: str | None = None
    lon: str | None = None
    wkt: str | None = None

    @model_validator(mode="after")
    def _check_geo(self) -> GeoFromSpec:
        has_ll = self.lat is not None and self.lon is not None
        has_wkt = self.wkt is not None
        if has_ll == has_wkt:
            raise ValueError("geo_from must specify either (lat and lon) or wkt")
        return self


class ColumnMapping(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    source_col: str | None = Field(default=None, alias="from")
    default: Any = None
    has_default: bool = Field(default=False, exclude=True)
    transform: list[Literal["trim", "upper", "lower"]] = Field(default_factory=list)
    parse: ParseSpec | None = None
    value_map: dict[str, str] | None = None
    unmapped: str | None = None
    scale: Decimal | None = None
    geo_from: GeoFromSpec | None = None

    @model_validator(mode="before")
    @classmethod
    def _track_default(cls, data: Any) -> Any:
        if isinstance(data, dict) and "default" in data:
            data = {**data, "has_default": True}
        return data

    @model_validator(mode="after")
    def _check_exclusive(self) -> ColumnMapping:
        modes = sum([self.source_col is not None, self.has_default, self.geo_from is not None])
        if modes != 1:
            raise ValueError("ColumnMapping must specify exactly one of: from, default, geo_from")
        if self.scale is not None and not self.scale.is_finite():
            raise ValueError("scale must be a finite Decimal")
        return self


class ExtraRegressor(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    name: str
    source_col: str = Field(alias="from")
    type: Literal["FLOAT64", "INT64"] = "FLOAT64"
    agg: Literal["max", "sum", "avg"] = "max"
    future_default: float = 0.0

    @field_validator("name")
    @classmethod
    def _check_name(cls, v: str) -> str:
        if not EXTRA_XREG_RE.match(v):
            raise ValueError(f"Invalid extra_regressor name: {v!r}")
        return v


class EntityMapping(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: SourceSpec
    columns: dict[str, ColumnMapping]
    extra_regressors: list[ExtraRegressor] = Field(default_factory=list)


class SchemaMap(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_map_version: Literal[1] = 1
    pack: str
    entities: dict[str, EntityMapping]


def load_schema_map(path: Path) -> SchemaMap:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    return SchemaMap.model_validate(raw)


def resolve_safe_data_path(data_dir: Path, rel_path: str) -> Path:
    """Resolve source file path and prevent path traversal or symlink escape."""
    root = data_dir.resolve()
    candidate = (root / rel_path).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"Source path {rel_path!r} escapes --data-dir {root}") from exc
    if not candidate.is_file():
        raise FileNotFoundError(f"Mapped source file not found: {candidate}")
    return candidate


def _col_expr(
    col_name: str,
    bq_type: str,
    mapping: ColumnMapping,
    allowed_raw_cols: set[str],
) -> str:
    if mapping.has_default:
        return f"{sql_literal(mapping.default, bq_type)} AS `{validate_ident(col_name)}`"

    if mapping.geo_from is not None:
        if mapping.geo_from.wkt is not None:
            raw_c = sanitize_header(mapping.geo_from.wkt)
            if raw_c not in allowed_raw_cols:
                raise ValueError(f"Mapped WKT column {mapping.geo_from.wkt!r} missing in source")
            expr = f"SAFE.ST_GEOGFROMTEXT(CAST(`{raw_c}` AS STRING), make_valid => TRUE)"
        else:
            lat_c = sanitize_header(mapping.geo_from.lat or "")
            lon_c = sanitize_header(mapping.geo_from.lon or "")
            if lat_c not in allowed_raw_cols or lon_c not in allowed_raw_cols:
                raise ValueError(f"Mapped lat/lon columns ({lat_c}, {lon_c}) missing in source")
            expr = (
                f"SAFE.ST_GEOGPOINT(SAFE_CAST(`{lon_c}` AS FLOAT64), "
                f"SAFE_CAST(`{lat_c}` AS FLOAT64))"
            )
        return f"{expr} AS `{validate_ident(col_name)}`"

    raw_c = sanitize_header(mapping.source_col or "")
    if raw_c not in allowed_raw_cols:
        raise ValueError(
            f"Mapped column {mapping.source_col!r} (sanitized {raw_c!r}) not found in source"
        )
    expr = f"NULLIF(TRIM(CAST(`{raw_c}` AS STRING)), '')"
    for step in mapping.transform:
        if step == "trim":
            expr = f"TRIM({expr})"
        elif step == "upper":
            expr = f"UPPER({expr})"
        elif step == "lower":
            expr = f"LOWER({expr})"

    if mapping.value_map:
        whens = " ".join(
            f"WHEN {sql_literal(k, 'STRING')} THEN {sql_literal(v, 'STRING')}"
            for k, v in mapping.value_map.items()
        )
        else_expr = (
            sql_literal(mapping.unmapped, "STRING") if mapping.unmapped is not None else expr
        )
        expr = f"CASE {expr} {whens} ELSE {else_expr} END"

    t = bq_type.upper()
    if t == "STRING":
        typed = expr
    elif t == "DATE":
        if mapping.parse and mapping.parse.date_format:
            fmt = sql_literal(mapping.parse.date_format, "STRING")
            typed = f"SAFE.PARSE_DATE({fmt}, {expr})"
        else:
            typed = f"SAFE_CAST({expr} AS DATE)"
    elif t == "TIMESTAMP":
        typed = f"SAFE_CAST({expr} AS TIMESTAMP)"
    elif t == "BOOL":
        if mapping.parse and mapping.parse.true_values is not None:
            trues = ", ".join(sql_literal(v.upper(), "STRING") for v in mapping.parse.true_values)
            typed = f"(UPPER(COALESCE({expr}, '')) IN ({trues}))"
        else:
            typed = f"COALESCE(SAFE_CAST({expr} AS BOOL), FALSE)"
    elif t in ("INT64", "FLOAT64", "NUMERIC"):
        if mapping.scale is not None and t == "INT64":
            typed = (
                f"CAST(ROUND(SAFE_CAST({expr} AS FLOAT64) * "
                f"{sql_literal(mapping.scale, 'FLOAT64')}) AS INT64)"
            )
        else:
            typed = f"SAFE_CAST({expr} AS {t})"
            if mapping.scale is not None:
                typed = f"({typed} * {sql_literal(mapping.scale, t)})"
    elif t == "GEOGRAPHY":
        typed = f"SAFE.ST_GEOGFROMTEXT({expr}, make_valid => TRUE)"
    else:
        raise ValueError(f"Unsupported contract type {bq_type!r} for {col_name!r}")

    return f"{typed} AS `{validate_ident(col_name)}`"


def generate_staging_view_sql(
    *,
    project_id: str,
    dataset_id: str,
    entity_name: str,
    entity_contract: dict[str, Any],
    entity_mapping: EntityMapping,
    raw_columns: set[str],
    context_vars: dict[str, str],
) -> str:
    """Compile a validated schema_map entry + pack contract into a safe CREATE OR REPLACE VIEW."""
    validate_ident(entity_name, kind="entity")
    required: dict[str, str] = entity_contract.get("required", {})
    optional: dict[str, dict[str, Any]] = entity_contract.get("optional", {})
    derived: dict[str, str] = entity_contract.get("derived", {})
    canonical_names = set(required) | set(optional) | set(derived)

    missing = [col for col in required if col not in entity_mapping.columns]
    if missing:
        raise ValueError(f"Entity {entity_name!r} missing required mapped columns: {missing}")

    select_parts: list[str] = []
    for col, bq_type in required.items():
        select_parts.append(_col_expr(col, bq_type, entity_mapping.columns[col], raw_columns))

    for col, spec in optional.items():
        bq_type = spec["type"]
        if col in entity_mapping.columns:
            select_parts.append(_col_expr(col, bq_type, entity_mapping.columns[col], raw_columns))
        elif "default_sql" in spec:
            sql_expr = render_sql(spec["default_sql"], context_vars)
            select_parts.append(f"({sql_expr}) AS `{validate_ident(col)}`")
        else:
            default_lit = sql_literal(spec.get("default"), bq_type)
            select_parts.append(f"{default_lit} AS `{validate_ident(col)}`")

    for xreg in entity_mapping.extra_regressors:
        out_col = f"xreg_{xreg.name}"
        if out_col in canonical_names:
            raise ValueError(f"extra_regressor {out_col!r} collides with canonical column")
        raw_c = sanitize_header(xreg.source_col)
        if raw_c not in raw_columns:
            raise ValueError(f"extra_regressor source column {xreg.source_col!r} missing in source")
        default_val: int | float = (
            int(xreg.future_default) if xreg.type == "INT64" else xreg.future_default
        )
        default_lit = sql_literal(default_val, xreg.type)
        select_parts.append(
            f"COALESCE(SAFE_CAST(`{raw_c}` AS {xreg.type}), {default_lit}) AS `{out_col}`"
        )

    base_cte = ",\n    ".join(select_parts)
    if derived:
        derived_cols = ",\n  ".join(
            f"({render_sql(expr, context_vars)}) AS `{validate_ident(col)}`"
            for col, expr in derived.items()
        )
        outer = f"SELECT\n  base.*,\n  {derived_cols}\nFROM base"
    else:
        outer = "SELECT * FROM base"

    sql = (
        f"CREATE OR REPLACE VIEW `{project_id}.{dataset_id}.stg_{entity_name}` AS\n"
        f"WITH base AS (\n"
        f"  SELECT\n    {base_cte}\n"
        f"  FROM `{project_id}.{dataset_id}.raw_{entity_name}`\n"
        f")\n"
        f"{outer};"
    )
    sqlglot.parse_one(sql, read="bigquery")
    return sql


def render_sql(template: str, variables: dict[str, str]) -> str:
    """Substitute {{key}} placeholders and fail closed on any unresolved placeholder."""

    def _sub(match: re.Match[str]) -> str:
        key = match.group(1)
        if key not in variables:
            raise KeyError(f"Unresolved SQL placeholder: {{{{{key}}}}}")
        return str(variables[key])

    rendered = PLACEHOLDER_RE.sub(_sub, template)
    leftover = PLACEHOLDER_RE.findall(rendered)
    if leftover:
        raise ValueError(f"Unresolved nested SQL placeholders: {leftover}")
    check_model_allowed(rendered)
    return rendered
