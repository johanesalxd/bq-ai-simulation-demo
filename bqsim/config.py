"""Configuration, enterprise-certificate gcloud helpers, residency pinning, and SQL validation."""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

MTLS_PREFIX = "Created enterprise-certificate-proxy"
DEMO_LABEL_KEY = "demo"
DEMO_LABEL_VAL = "bq-ai-simulation"

# Fail-closed retired / non-regional-Singapore model denylist
DENYLISTED_MODEL_PATTERNS = (
    re.compile(r"gemini-2\.5", re.IGNORECASE),
    re.compile(r"text-embedding-005", re.IGNORECASE),
    re.compile(r"gemini-embedding-2", re.IGNORECASE),
    re.compile(r"timesfm[-\s_]*3", re.IGNORECASE),
)

IDENT_RE = re.compile(r"^[a-z_][a-z0-9_]{0,127}$")
REGION_RE = re.compile(r"^[a-z]+-[a-z]+[0-9]+$")
PACK_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
PROJECT_RE = re.compile(r"^[a-z][a-z0-9-]{4,29}$")
ENDPOINT_URL_RE = re.compile(
    r"^https://[a-z0-9-]+-aiplatform\.googleapis\.com/v1/projects/[a-z0-9-]+/"
    r"locations/[a-z0-9-]+/publishers/google/models/[A-Za-z0-9.\-]+$"
)
BARE_MODEL_RE = re.compile(r"^[a-z0-9.\-]+$")


def strip_mtls_noise(text: str) -> str:
    """Remove gcloud enterprise-certificate notice lines emitted on stdout by gcloud/bq."""
    if not text:
        return ""
    return "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith(MTLS_PREFIX)
    )


def parse_gcloud_value(stdout: str) -> str:
    """Extract the clean scalar value from gcloud/bq stdout."""
    lines = [line.strip() for line in strip_mtls_noise(stdout).splitlines() if line.strip()]
    return lines[-1] if lines else ""


def parse_gcloud_json(stdout: str) -> Any:
    """Parse JSON from gcloud/bq stdout while tolerating leading mTLS notices."""
    cleaned = strip_mtls_noise(stdout).strip()
    if not cleaned:
        return {}
    starts = [idx for idx in (cleaned.find("{"), cleaned.find("[")) if idx != -1]
    if not starts:
        raise ValueError(f"Expected JSON in command output, got: {cleaned[:160]!r}")
    return json.loads(cleaned[min(starts) :])


def run_cmd(
    args: Sequence[str],
    *,
    check: bool = True,
    input_text: str | None = None,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Execute a subprocess safely without shell interpolation."""
    proc_env = {**os.environ, **env} if env is not None else None
    proc = subprocess.run(
        list(args),
        check=False,
        capture_output=True,
        text=True,
        input=input_text,
        env=proc_env,
    )
    if check and proc.returncode != 0:
        msg = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"Command failed (rc={proc.returncode}): {' '.join(args)}\n{msg}")
    return proc


def validate_ident(name: str, *, kind: str = "identifier") -> str:
    if not IDENT_RE.match(name):
        raise ValueError(f"Invalid {kind} {name!r}: must match {IDENT_RE.pattern}")
    return name


def sanitize_header(raw_header: str) -> str:
    """Convert arbitrary CSV/Parquet header into a safe lowercase BigQuery column name."""
    cleaned = re.sub(r"[^A-Za-z0-9_]", "_", raw_header.strip()).lower()
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    if not cleaned:
        raise ValueError(f"Empty column name after sanitizing {raw_header!r}")
    if cleaned[0].isdigit():
        cleaned = f"c_{cleaned}"
    return validate_ident(cleaned[:128], kind="sanitized column")


def sql_literal(value: Any, bq_type: str = "STRING") -> str:
    """Encode an untrusted Python value into a safe BigQuery SQL literal."""
    if value is None:
        return f"CAST(NULL AS {bq_type})"
    t = bq_type.upper()
    if t == "BOOL":
        if isinstance(value, bool):
            return "TRUE" if value else "FALSE"
        raise ValueError(f"Expected bool for BOOL literal, got {value!r}")
    if t in ("INT64", "INTEGER"):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"Expected int for INT64 literal, got {value!r}")
        return str(value)
    if t in ("FLOAT64", "NUMERIC"):
        if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
            raise ValueError(f"Expected number for {t} literal, got {value!r}")
        fval = float(value)
        if not math.isfinite(fval):
            raise ValueError(f"Non-finite number not allowed: {value!r}")
        return f"NUMERIC '{Decimal(str(value))}'" if t == "NUMERIC" else repr(fval)
    if t == "DATE":
        s = value.isoformat() if isinstance(value, date) else str(value)
        date.fromisoformat(s)
        return f"DATE '{s}'"
    if t == "TIMESTAMP":
        s = value.isoformat() if isinstance(value, datetime) else str(value)
        datetime.fromisoformat(s.replace("Z", "+00:00"))
        return f"TIMESTAMP '{s}'"
    if t == "STRING":
        s = str(value)
        if len(s) > 1024:
            raise ValueError(f"String literal exceeds 1024 chars ({len(s)})")
        for ch in s:
            if ord(ch) < 32 and ch not in ("\n", "\r", "\t"):
                raise ValueError(f"Disallowed control character U+{ord(ch):04X} in string literal")
        esc = (
            s.replace("\\", "\\\\")
            .replace("'", "\\'")
            .replace("\n", "\\n")
            .replace("\r", "\\r")
            .replace("\t", "\\t")
        )
        return f"'{esc}'"
    raise ValueError(f"Unsupported SQL literal type: {bq_type!r}")


def check_model_allowed(model_or_url: str) -> str:
    """Reject retired or non-regional-Singapore models fail-closed."""
    for pat in DENYLISTED_MODEL_PATTERNS:
        if pat.search(model_or_url):
            raise ValueError(
                f"Model {model_or_url!r} is blocked by policy "
                f"(retired or non-regional-Singapore: {pat.pattern})"
            )
    return model_or_url


def _parse_bool(val: Any, name: str) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        norm = val.strip().lower()
        if norm in ("1", "true", "yes"):
            return True
        if norm in ("0", "false", "no", ""):
            return False
    raise ValueError(f"Invalid boolean for {name}: {val!r}")


def load_dotenv(path: Path) -> dict[str, str]:
    """Minimal .env parser (no extra dependency)."""
    if not path.is_file():
        return {}
    out: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


@dataclass(frozen=True)
class DemoConfig:
    project_id: str
    region: str = "asia-southeast1"
    pack: str = "resort_campaigns"
    dataset_prefix: str = "bqsim"
    gemini_model: str = "gemini-3.5-flash"
    embedding_model: str = "gemini-embedding-001"
    allow_bare_endpoint: bool = False
    ai_row_limit: int = 250
    max_bytes_billed: int = 50 * 1024**3
    embed_timeout_sec: int = 180
    with_reservation: bool = False
    with_colab_runtime: bool = False
    with_knowledge_catalog: bool = False
    with_bq_ca: bool = False
    with_data_insights: bool = False
    repo_root: Path = Path(".")

    def __post_init__(self) -> None:
        if not PROJECT_RE.match(self.project_id):
            raise ValueError(f"Invalid GCP project_id: {self.project_id!r}")
        if not REGION_RE.match(self.region):
            raise ValueError(
                f"Single-region location required (e.g. asia-southeast1), got {self.region!r}"
            )
        if not PACK_RE.match(self.pack):
            raise ValueError(f"Invalid pack name: {self.pack!r}")
        validate_ident(self.dataset_prefix, kind="dataset_prefix")
        check_model_allowed(self.gemini_model)
        check_model_allowed(self.embedding_model)
        if self.ai_row_limit < 1 or self.ai_row_limit > 5000:
            raise ValueError(f"ai_row_limit must be 1..5000, got {self.ai_row_limit}")
        if self.max_bytes_billed < 1024**2:
            raise ValueError("max_bytes_billed must be >= 1 MiB")

    @property
    def dataset_id(self) -> str:
        return f"{self.dataset_prefix}_{self.pack}"

    @property
    def connection_id(self) -> str:
        return f"{self.dataset_prefix}-{self.pack.replace('_', '-')}-conn"

    @property
    def connection_ref(self) -> str:
        return f"{self.project_id}.{self.region}.{self.connection_id}"

    @property
    def labels(self) -> dict[str, str]:
        return {DEMO_LABEL_KEY: DEMO_LABEL_VAL, "pack": self.pack.replace("_", "-")}

    def bucket_name(self, project_number: str) -> str:
        slug = self.pack.replace("_", "-")
        return f"{self.dataset_prefix}-{project_number}-{slug}-{self.region}"[:63].rstrip("-")

    def _pin_endpoint(self, model: str) -> str:
        check_model_allowed(model)
        if model.startswith("https://"):
            if not ENDPOINT_URL_RE.match(model):
                raise ValueError(f"Invalid endpoint URL format: {model!r}")
            expected_host = f"https://{self.region}-aiplatform.googleapis.com/"
            expected_loc = f"/locations/{self.region}/"
            if not model.startswith(expected_host) or expected_loc not in model:
                raise ValueError(
                    f"Endpoint URL {model!r} does not match pinned region {self.region!r}"
                )
            return model
        if self.allow_bare_endpoint:
            if not BARE_MODEL_RE.match(model):
                raise ValueError(f"Invalid bare model name: {model!r}")
            return model
        endpoint = (
            f"https://{self.region}-aiplatform.googleapis.com/v1/projects/"
            f"{self.project_id}/locations/{self.region}/publishers/google/models/{model}"
        )
        if not ENDPOINT_URL_RE.match(endpoint):
            raise ValueError(f"Invalid endpoint URL format: {endpoint!r}")
        return endpoint

    @property
    def gemini_endpoint(self) -> str:
        return self._pin_endpoint(self.gemini_model)

    @property
    def embedding_endpoint(self) -> str:
        return self._pin_endpoint(self.embedding_model)

    @classmethod
    def resolve(
        cls,
        *,
        repo_root: Path,
        overrides: Mapping[str, Any] | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> DemoConfig:
        """Merge .env < os.environ < CLI overrides."""
        dotenv = load_dotenv(repo_root / ".env")
        env = dict(os.environ if environ is None else environ)
        ov = {k: v for k, v in (overrides or {}).items() if v is not None}

        def pick(cli_key: str, env_key: str, default: Any = None) -> Any:
            if cli_key in ov:
                return ov[cli_key]
            if env_key in env and env[env_key] != "":
                return env[env_key]
            if env_key in dotenv and dotenv[env_key] != "":
                return dotenv[env_key]
            return default

        project_id = pick("project", "BQSIM_PROJECT")
        if not project_id:
            raise ValueError("Missing project ID: pass --project or set BQSIM_PROJECT in .env")

        return cls(
            project_id=str(project_id),
            region=str(pick("region", "BQSIM_REGION", "asia-southeast1")),
            pack=str(pick("pack", "BQSIM_PACK", "resort_campaigns")),
            dataset_prefix=str(pick("dataset_prefix", "BQSIM_DATASET_PREFIX", "bqsim")),
            gemini_model=str(pick("gemini_model", "BQSIM_GEMINI_MODEL", "gemini-3.5-flash")),
            embedding_model=str(
                pick("embedding_model", "BQSIM_EMBEDDING_MODEL", "gemini-embedding-001")
            ),
            allow_bare_endpoint=_parse_bool(
                pick("allow_bare_endpoint", "BQSIM_ALLOW_BARE", False), "BQSIM_ALLOW_BARE"
            ),
            ai_row_limit=int(pick("ai_row_limit", "BQSIM_AI_ROW_LIMIT", 250)),
            max_bytes_billed=int(pick("max_bytes_billed", "BQSIM_MAX_BYTES_BILLED", 50 * 1024**3)),
            embed_timeout_sec=int(pick("embed_timeout", "BQSIM_EMBED_TIMEOUT", 180)),
            with_reservation=bool(ov.get("with_reservation", False)),
            with_colab_runtime=bool(ov.get("with_colab_runtime", False)),
            with_knowledge_catalog=bool(ov.get("with_knowledge_catalog", False)),
            with_bq_ca=bool(ov.get("with_bq_ca", False)),
            with_data_insights=bool(ov.get("with_data_insights", False)),
            repo_root=repo_root.resolve(),
        )
