import json
import os
from importlib.metadata import distribution
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit
from urllib.request import url2pathname

from pydantic import Field, SecretStr, StringConstraints, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from mgar_v3.domain import DomainError


def _release_root() -> Path:
    package = Path(__file__).resolve().parent
    if package.parent.name == "src":
        return package.parent.parent
    # A local uv/pip installation keeps the operator's .env and state in the release directory.
    origin = distribution("magr-harness").read_text("direct_url.json")
    if origin:
        direct = json.loads(origin)
        url = urlsplit(direct["url"])
        if "dir_info" in direct and url.scheme == "file" and not url.netloc:
            root = Path(url2pathname(url.path))
            if (root / "src/mgar_v3/settings.py").is_file() and (root / "migrations").is_dir():
                return root
    return package / "_release"


ROOT = _release_root()
LegacyWorkflow = Literal["issues", "proactive", "commerce", "workbench_fixture_repair"]
COMPATIBLE_WORKFLOWS: frozenset[LegacyWorkflow] = frozenset(
    {"issues", "proactive", "commerce", "workbench_fixture_repair"}
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="MGAR_V3_", env_file=ROOT / ".env", extra="ignore")

    database_url: SecretStr
    redis_url: SecretStr = SecretStr("redis://127.0.0.1:56379/0")
    local_token: SecretStr = Field(min_length=24)
    watchdog_token: SecretStr | None = Field(default=None, min_length=24)
    github_webhook_secret: SecretStr = SecretStr("")
    artifact_root: Path = ROOT / ".local/artifacts"
    project_id: str = "orders-demo"
    repository: str = "loz888/magr-v3"
    local_actor: str = "loz888"
    allowed_actors: list[str] = ["loz888"]
    policy_version: str = "r1-explicit-command-v1"
    graph_version: Literal["r1-quotes-v1", "r2-mailbox-v1", "r4-experts-v1", "r5-repair-v1"] = (
        "r4-experts-v1"
    )
    memory_intelligence_enabled: bool = False
    memory_maintenance_interval: float = Field(default=30.0, gt=0, le=3600)
    memory_extraction_mode: Literal["host", "model"] = "host"
    memory_model_profile_path: Path | None = None
    memory_model_authorization_path: Path | None = None
    memory_retrieval_mode: Literal["bm25", "dense", "hybrid", "hybrid_rerank"] = "bm25"
    memory_candidate_k: int = Field(default=64, ge=1, le=512)
    memory_context_tokens: int = Field(default=2048, ge=0, le=16384)
    memory_allow_unknown_sources: bool = False
    memory_reranker_min_logit: float = Field(default=-2.0, ge=-20, le=20, allow_inf_nan=False)
    min_independent_successes: int = Field(default=3, ge=3)
    min_verified_reuse_successes: int = Field(default=2, ge=2)
    repair_profile_path: Path | None = None
    repair_authorization_path: Path | None = None
    repair_snapshot_path: Path | None = None
    max_body_bytes: int = Field(default=65536, ge=1024, le=1048576)
    approval_ttl_seconds: int = Field(default=3600, ge=60, le=86400)
    allow_paid: bool = False
    allow_external_write: bool = False
    # Configurations created before the intake split retain their enabled workflows.
    legacy_workflows: frozenset[LegacyWorkflow] = COMPATIBLE_WORKFLOWS
    deepseek_api_key: SecretStr | None = None
    github_read_token: SecretStr | None = None
    github_write_token: SecretStr | None = None
    github_mcp_binary: Path | None = None
    github_use_gh_token: bool = False
    live_profile_path: Path | None = None
    live_authorization_path: Path | None = None
    repo_analysis_authorization_path: Path | None = None
    router_mode: Literal["disabled", "fixture", "live"] = "fixture"
    router_batch_max: int = Field(default=16, ge=1, le=16)
    router_context_bytes: int = Field(default=65536, ge=4096, le=65536)
    router_decision_ttl_seconds: int = Field(default=120, ge=1, le=300)
    router_profile_path: Path | None = None
    router_authorization_path: Path | None = None
    max_concurrent_runs: int = Field(default=2, ge=1, le=4)
    rag_mode: Literal["fixture", "local"] = "local"
    memory_reranker_path: Path = ROOT / ".local/models/reranker"
    bge_model_path: Path = ROOT / ".local/models/bge-m3"
    bge_python: Path = ROOT / ".local/bge-runtime/bin/python"
    knowledge_gateway_projects: tuple[
        Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_.:-]{1,100}$")], ...
    ] = Field(default=(), max_length=63)
    data_profile_path: Path = ROOT / ".local/data-reader.json"
    r4_tool_base_url: str | None = None
    commerce_directory: Path = ROOT / ".local/commerce"
    r4_sql_ttl_seconds: int = Field(default=300, ge=1, le=3600)
    harness_root: Path = ROOT / ".local/harness-v4"
    harness_image_lock: Path = ROOT / ".local/r03/sandbox-lock.json"
    harness_plugin_lock: Path | None = None
    harness_experts_enabled: bool = False
    harness_expert_token_limit: int = Field(default=200_000, ge=4096, le=10_000_000)
    harness_queue_limit: int = Field(default=32, ge=1, le=256)
    web_allowed_hosts: tuple[str, ...] = ("127.0.0.1", "localhost", "[::1]")
    web_allowed_origins: tuple[str, ...] = (
        "http://127.0.0.1:18080", "http://localhost:18080",
        "http://127.0.0.1:18081", "http://localhost:18081",
    )

    def require_legacy_workflow(self, workflow: LegacyWorkflow) -> None:
        if workflow not in self.legacy_workflows:
            raise DomainError("LEGACY_INTAKE_CLOSED", f"New {workflow} requests are disabled", 409)

    @field_validator("r4_tool_base_url")
    @classmethod
    def local_tool_server(cls, value: str | None) -> str | None:
        if value is not None:
            parsed = urlsplit(value)
            if (
                parsed.scheme != "http"
                or parsed.hostname not in {"localhost", "127.0.0.1"}
                or parsed.username
                or parsed.password
                or parsed.query
                or parsed.fragment
                or parsed.path not in {"", "/"}
            ):
                raise ValueError("R4 task tokens may only be sent to the local MCP authority")
        return value

    @field_validator("allow_paid", "allow_external_write", mode="before")
    @classmethod
    def explicit_enable_only(cls, value: Any) -> bool:
        # Deployment flags only enable on the documented literal 1; unknown values fail closed.
        return value is True or value == "1"

    @model_validator(mode="after")
    def configured_github_reference(self) -> "Settings":
        if self.watchdog_token and self.watchdog_token == self.local_token:
            raise ValueError("Watchdog requires a separate limited token")
        if self.github_use_gh_token:
            token = os.environ.get("GH_TOKEN")
            if token:
                if self.github_read_token is None:
                    self.github_read_token = SecretStr(token)
                if self.github_write_token is None:
                    self.github_write_token = SecretStr(token)
        return self
