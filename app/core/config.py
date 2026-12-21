"""Application configuration management.

Settings are loaded from environment variables with YAML config file as base.
Priority (highest to lowest):
  1. Environment variables (SCRAPER_* prefix)
  2. YAML config file (configs/config.yaml)
  3. Default values
"""

import os
import re
from pathlib import Path
from typing import Annotated, Any

import yaml
from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

ENV_VAR_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _expand_env_vars_in_value(value: Any) -> Any:
    """Recursively expand ``${VAR_NAME}`` references in strings found in
    the given value tree (dict, list, str, or scalar).

    If an env var is referenced but not set, it is left as-is (the
    raw ``${VAR_NAME}`` string).
    """
    if isinstance(value, str):

        def _replace(m: re.Match[str]) -> str:
            var_name = m.group(1)
            return os.environ.get(var_name, m.group(0))

        return ENV_VAR_PATTERN.sub(_replace, value)
    if isinstance(value, dict):
        return {k: _expand_env_vars_in_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand_env_vars_in_value(item) for item in value]
    return value


class Settings(BaseSettings):
    """Application settings.

    Environment variables take priority over YAML config values.
    Use the ``SCRAPER_`` prefix, e.g.:
    - ``SCRAPER_SERVER_HOST=0.0.0.0``
    - ``SCRAPER_SERVER_PORT=8080``
    - ``SCRAPER_CACHE_SQLITE_PATH=/custom/path/cache.db``
    """

    model_config = SettingsConfigDict(
        env_prefix="SCRAPER_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # ------------------------------------------------------------------ Server
    server_host: str = "0.0.0.0"
    server_port: int = 8080
    server_api_key_required: bool = True
    server_cors_origins: list[str] = Field(default_factory=lambda: ["*"])

    # ------------------------------------------------------------- Auth / Keys
    api_key: str = "change-me"
    api_keys: Annotated[list[str], NoDecode] = Field(default_factory=list)

    # ---------------------------------------------------------------- Cache DB
    cache_backend: str = "sqlite"
    cache_sqlite_path: str = "data/scraper-cache.db"
    cache_default_ttl_seconds: int = 21600  # 6 hours
    cache_max_html_size_mb: int = 10
    cache_stale_if_error: bool = True

    # ------------------------------------------------------------ Cache Redis
    cache_redis_url: str = "redis://localhost:6379/0"
    cache_redis_key_prefix: str = "scraper:"
    cache_redis_socket_timeout_seconds: int = Field(default=5, ge=1, le=300)
    cache_redis_max_connections: int = Field(default=50, ge=1, le=1000)
    cache_redis_ssl_cert_reqs: str = "required"  # "required" | "none" (rediss:// only)

    # ---------------------------------------------------------- Cache Tiered
    cache_tiered_l1: str = "memory"  # L1 layer of the 'tiered' backend
    cache_tiered_l2: str = "redis"  # L2 layer of the 'tiered' backend
    cache_l1_ttl_seconds: int = Field(
        default=30, ge=1, le=3600
    )  # L1 retention window (latency/consistency dial)

    # ------------------------------------------------------------- Cache cleanup
    cache_cleanup_enabled: bool = True
    cache_cleanup_interval_seconds: int = 3600
    cache_delete_expired_after_seconds: int = 86400  # 24 hours
    cache_max_entries: int = 10000
    cache_max_size_mb: int = 512
    cache_vacuum_after_cleanup: bool = False

    # ------------------------------------------------------------- Scraper
    scraper_default_mode: str = "auto"
    scraper_headless: bool = True
    scraper_timeout_seconds: int = 90
    scraper_max_concurrency: int = Field(default=1, ge=1)
    scraper_user_agent_profile: str = "desktop_es"
    scraper_http_impersonate: str | None = Field(
        default=None,
        description=(
            "Default impersonation profile for HTTP mode "
            "(e.g. 'chrome', 'firefox', 'safari'). "
            "When unset, plain httpx is used (no impersonation). "
            "Use 'SCRAPER_HTTP_IMPERSONATE' environment variable to set."
        ),
    )
    scraper_auto_impersonate_escalation: bool = Field(
        default=False,
        description="When true, 'auto' mode tries http -> impersonate -> browser. "
        "Default is false (http -> browser only). "
        "Use 'SCRAPER_AUTO_IMPERSONATE_ESCALATION' environment variable to set.",
    )

    # ------------------------------------------------------------- Browser
    browser_arguments: list[str] = Field(
        default_factory=lambda: [
            "--headless=new",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--disable-gpu",
            "--disable-background-networking",
            "--disable-extensions",
            "--disable-sync",
            "--disable-default-apps",
            "--disable-component-update",
            "--metrics-recording-only",
            "--mute-audio",
            "--no-first-run",
            "--no-default-browser-check",
            "--window-size=1366,768",
        ]
    )
    browser_idle_timeout_seconds: int = Field(default=300, ge=0)
    browser_max_uses: int | None = Field(default=None, ge=1)
    # Browser backend selection.  Botasaurus is the *primary* backend; the
    # fallback list is a bounded, operator-configured set (Camofox is the
    # shipped option).  When no fallback is configured the orchestrator is
    # not created and the service uses the primary backend directly.
    browser_primary_backend: str = Field(default="botasaurus")
    browser_fallback_backends: list[str] = Field(default_factory=list)
    browser_max_pool_size: int = Field(default=1, ge=1)

    # ------------------------------------------------------------- Scrapling
    # External Scrapling MCP service (ticket #184) — an optional browser
    # fallback backend with Cloudflare-bypass capability.  Scrapling is an
    # *external* service (official ``pyd4vinci/scrapling`` image, MCP server
    # over Streamable HTTP); nothing is launched here, only an HTTP client.
    # Env overrides: SCRAPER_SCRAPLING_ENABLED, SCRAPER_SCRAPLING_BASE_URL,
    # SCRAPER_SCRAPLING_AUTH_TOKEN, SCRAPER_SCRAPLING_TIMEOUT_SECONDS,
    # SCRAPER_SCRAPLING_PAGE_TIMEOUT_MS, SCRAPER_SCRAPLING_SOLVE_CLOUDFLARE,
    # SCRAPER_SCRAPLING_MAX_CONCURRENCY.
    scrapling_enabled: bool = False
    scrapling_base_url: str | None = Field(
        default=None,
        description="Scrapling MCP base URL, e.g. http://scrapling:8000.",
    )
    scrapling_auth_token: str | None = Field(
        default=None,
        description=(
            "Bearer token for the Scrapling MCP HTTP transport "
            "(SCRAPLING_MCP_AUTH_TOKEN on the server). Never logged."
        ),
    )
    scrapling_timeout_seconds: float = Field(
        default=120.0, gt=0, le=3600, description="Per-request client timeout for Scrapling."
    )
    scrapling_page_timeout_ms: int = Field(
        default=30000,
        ge=1000,
        le=300000,
        description="Default browser navigation/operation timeout (ms) handed to Scrapling.",
    )
    scrapling_solve_cloudflare: bool = Field(
        default=False,
        description="Attempt Scrapling's Cloudflare Turnstile/interstitial solving by default.",
    )
    scrapling_max_concurrency: int = Field(
        default=5, ge=1, le=100, description="Max concurrent Scrapling requests (connection cap)."
    )
    # Optional replacement for the bundled ad/tracker blocklist used by
    # `block_ads` (ticket #183).  One domain per line; subdomains included.
    # The env override SCRAPER_BROWSER_AD_BLOCKLIST_PATH wins.
    browser_ad_blocklist_path: str | None = Field(
        default=None,
        description=(
            "Path to a custom ad/tracker domain blocklist file (one domain per "
            "line). When unset the bundled list is used."
        ),
    )

    # ------------------------------------------------------------- Security
    security_block_private_ips: bool = True
    security_block_localhost: bool = True
    security_allowed_domains: list[str] = Field(default_factory=list)

    # ------------------------------------------- Interactive agent browser
    # Agent browser master switch.  When disabled (or when no provider is
    # ready) the /v1/browser endpoints refuse all sessions and the background
    # maintenance loop is not started.
    agent_browser_enabled: bool = False
    # JavaScript evaluation (POST .../evaluate) is a sensitive capability and
    # is off by default; enable globally or per profile (`browser:` overrides).
    agent_browser_allow_evaluate: bool = False
    # Maximum interactive browser sessions per authenticated profile.
    agent_browser_max_sessions: int = Field(default=5, ge=1)
    # Maximum open tabs per session.
    agent_browser_max_tabs_per_session: int = Field(default=3, ge=1)
    # Idle TTL: sessions with no operation for this long are released.
    agent_browser_session_ttl_seconds: int = Field(default=1800, ge=60)
    # How often the background maintenance loop sweeps expired sessions.
    agent_browser_cleanup_interval_seconds: int = Field(default=60, ge=5)
    # Per-operation timeout (seconds) passed to the browser provider.
    agent_browser_operation_timeout_seconds: int = Field(default=30, ge=1, le=300)

    # ---------------------------------------------------------------- Proxy
    proxy_enabled: bool = False
    proxy_url: str | None = None
    proxy_country: str | None = None
    proxy_allow_request_override: bool = False
    proxy_block_private_proxy_hosts: bool = True

    # Domain-specific overrides loaded from YAML.
    domains: dict[str, dict[str, Any]] = Field(default_factory=dict)

    # ------------------------------------------------------------- Debug
    debug_screenshots: bool = False
    debug_html_dumps: bool = False
    debug_dir: str = "debug"

    # ------------------------------------------------------------- Jobs
    jobs_enabled: bool = True
    jobs_max_retained: int = 500
    jobs_max_concurrency: int = 2
    jobs_result_ttl_seconds: int = 86400  # 24 hours

    # ------------------------------------------------------------- Crawl
    crawler_max_pages: int = Field(default=1000, ge=1, description="Maximum pages per crawl")
    crawler_max_depth: int = Field(default=5, ge=0, description="Maximum crawl depth")
    crawler_max_duration_seconds: int = Field(
        default=1800, ge=60, description="Maximum crawl duration"
    )
    crawler_global_concurrency: int = Field(
        default=10, ge=1, description="Global crawl concurrency"
    )
    crawler_per_domain_concurrency: int = Field(
        default=2, ge=1, description="Per-domain crawl concurrency"
    )
    crawler_robots_cache_ttl_seconds: int = Field(
        default=86400, ge=0, description="Robots.txt cache TTL"
    )

    # ------------------------------------------------------------- Health
    health_max_consecutive_scrape_errors: int = Field(default=5, ge=1)
    # Browser-backend-only threshold for /health/deep. Reported as degraded
    # (never fatal): the restart policy must not depend on external browser
    # backends, but the degradation must be visible.
    health_max_consecutive_browser_errors: int = Field(default=5, ge=1)

    # ------------------------------------------------------------- Runtime
    config_path: str = Field(default="", alias="CONFIG_PATH")
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")

    # Raw auth YAML block — parsed by ProfileResolver.  Not meant to be
    # serialised.  Starts without underscore so pydantic accepts it from
    # the merged dict, but excluded from serialisation.
    raw_yaml_auth: dict[str, Any] | None = Field(default=None, exclude=True, alias="_raw_yaml_auth")

    # Raw search YAML block — parsed by app.search.providers.  Same
    # convention as ``raw_yaml_auth`` above.
    raw_yaml_search: dict[str, Any] | None = Field(
        default=None,
        exclude=True,
        alias="_raw_yaml_search",
    )

    # Raw camofox YAML block — parsed by app.camofox.  Same convention as
    # ``raw_yaml_auth`` / ``raw_yaml_search`` above.
    raw_yaml_camofox: dict[str, Any] | None = Field(
        default=None,
        exclude=True,
        alias="_raw_yaml_camofox",
    )

    # Raw transcript YAML block — parsed by app.transcript.  Same
    # convention as ``raw_yaml_auth`` / ``raw_yaml_search`` above.
    raw_yaml_transcript: dict[str, Any] | None = Field(
        default=None,
        exclude=True,
        alias="_raw_yaml_transcript",
    )

    # Raw browser YAML block — parsed by app.scraper.browser_backends. Same
    # convention. Carries backend selection (``primary_backend`` /
    # ``fallback_backends``) alongside the existing botasaurus driver options.
    raw_yaml_browser: dict[str, Any] | None = Field(
        default=None,
        exclude=True,
        alias="_raw_yaml_browser",
    )

    # Raw agent browser YAML block — parsed by app.browser.  Same convention.
    raw_yaml_agent_browser: dict[str, Any] | None = Field(
        default=None,
        exclude=True,
        alias="_raw_yaml_agent_browser",
    )

    # Raw plugin YAML block — parsed by app.plugins.  Same convention.
    raw_yaml_plugin: dict[str, Any] | None = Field(
        default=None,
        exclude=True,
        alias="_raw_yaml_plugin",
    )

    # ------------------------------------------------------------------ validators

    @field_validator("server_port")
    @classmethod
    def _validate_port(cls, v: int) -> int:
        if not 1 <= v <= 65535:
            raise ValueError(f"Port must be in range 1-65535, got {v}")
        return v

    @field_validator("cache_max_html_size_mb")
    @classmethod
    def _validate_max_html_size(cls, v: int) -> int:
        if v < 1:
            raise ValueError(f"max_html_size_mb must be >= 1, got {v}")
        return v

    @field_validator("scraper_default_mode")
    @classmethod
    def _validate_mode(cls, v: str) -> str:
        if v not in ("http", "browser", "auto"):
            raise ValueError(f"Invalid scraper mode '{v}'; must be one of: http, browser, auto")
        return v

    @field_validator("api_keys", mode="before")
    @classmethod
    def _parse_api_keys(cls, v: Any) -> list[str]:
        if v is None or v == "":
            return []
        if isinstance(v, str):
            return [item.strip() for item in v.split(",") if item.strip()]
        if isinstance(v, list):
            return [str(item).strip() for item in v if str(item).strip()]
        return v

    @model_validator(mode="after")
    def _validate_api_key_config(self) -> "Settings":
        has_legacy_key = self.api_key != "change-me"
        has_shared_keys = bool(self.api_keys)
        has_auth_block = bool(self.raw_yaml_auth)
        if (
            self.server_api_key_required
            and not has_legacy_key
            and not has_shared_keys
            and not has_auth_block
        ):
            raise ValueError(
                "API key must be changed from the default 'change-me'. "
                "Set SCRAPER_API_KEY, SCRAPER_API_KEYS, or configure auth.api_keys."
            )
        return self

    @field_validator("log_level")
    @classmethod
    def _validate_log_level(cls, v: str) -> str:
        # Normalize to lowercase for uvicorn compatibility
        v = v.lower()
        valid_levels = {"critical", "error", "warning", "info", "debug", "trace"}
        if v not in valid_levels:
            raise ValueError(
                f"Invalid log level '{v}'; must be one of: {', '.join(sorted(valid_levels))}"
            )
        return v

    # ------------------------------------------------------------------ loading

    @classmethod
    def load(cls, config_path: str = "") -> "Settings":
        """Load settings from YAML config file with environment-variable overrides.

        Args:
            config_path: Path to YAML config file.  If empty, the env var
                ``CONFIG_PATH`` (or ``SCRAPER_CONFIG_PATH``) is used.

        Priority (highest to lowest):
          1. Environment variables (SCRAPER_*)
          2. YAML config file
          3. Hard-coded defaults

        Returns a validated :class:`Settings` instance.
        """
        if not config_path:
            config_path = os.getenv("CONFIG_PATH", "")

        merged: dict[str, Any] = {}

        # 1. YAML values (base) — expand env vars in the raw YAML first.
        if config_path:
            config_file = Path(config_path)
            if config_file.exists():
                with open(config_file, encoding="utf-8") as f:
                    data = yaml.safe_load(f) or {}
                data = _expand_env_vars_in_value(data)
                merged.update(cls._map_yaml_to_fields(data))

        # 2. Env overrides (highest priority) — pydantic coerces types.
        for field_name in cls.model_fields:
            env_key = f"SCRAPER_{field_name.upper()}"
            if env_key in os.environ:
                merged[field_name] = os.environ[env_key]

        # Non-prefixed env vars.
        for env_key, field_name in [("CONFIG_PATH", "config_path"), ("LOG_LEVEL", "log_level")]:
            if env_key in os.environ and field_name in cls.model_fields:
                merged[field_name] = os.environ[env_key]

        return cls(**merged)

    # ------------------------------------------------------------------ helpers

    @staticmethod
    def _map_yaml_to_fields(data: dict) -> dict[str, Any]:
        """Map nested YAML structure to flat field names expected by this model."""
        section_mapping = {
            "server": "server",
            "cache": "cache",
            "scraper": "scraper",
            "browser": "browser",
            "proxy": "proxy",
            "security": "security",
            "debug": "debug",
            "jobs": "jobs",
            "health": "health",
        }
        result: dict[str, Any] = {}

        for yaml_key, field_prefix in section_mapping.items():
            if yaml_key in data and isinstance(data[yaml_key], dict):
                for k, v in data[yaml_key].items():
                    result[f"{field_prefix}_{k}"] = v

        # Domains stay as a dictionary.
        if "domains" in data and isinstance(data["domains"], dict):
            result["domains"] = data["domains"]

        # Top-level aliases
        if "log_level" in data:
            result["log_level"] = data["log_level"]

        # Auth block — stored raw for the ProfileResolver to parse.
        if "auth" in data and isinstance(data["auth"], dict):
            result["_raw_yaml_auth"] = data["auth"]

        # Search block — stored raw for the search provider factory to parse.
        if "search" in data and isinstance(data["search"], dict):
            result["_raw_yaml_search"] = data["search"]

        # Camofox block — stored raw for app.camofox to parse.
        if "camofox" in data and isinstance(data["camofox"], dict):
            result["_raw_yaml_camofox"] = data["camofox"]

        # Transcript block — stored raw for app.transcript to parse.
        if "transcript" in data and isinstance(data["transcript"], dict):
            result["_raw_yaml_transcript"] = data["transcript"]

        # Browser block — stored raw for app.scraper.browser_backends to parse.
        # (Also mapped to flat fields above via section_mapping; the raw block
        # carries the nested backend selection keys.)
        if "browser" in data and isinstance(data["browser"], dict):
            result["_raw_yaml_browser"] = data["browser"]

        # Agent browser block — stored raw for app.browser to parse.  Its
        # keys are also mapped to the flat ``agent_browser_*`` fields so the
        # settings object (and per-profile overrides) reflect the YAML values.
        if "agent_browser" in data and isinstance(data["agent_browser"], dict):
            result["_raw_yaml_agent_browser"] = data["agent_browser"]
            for key, value in data["agent_browser"].items():
                result[f"agent_browser_{key}"] = value

        # Plugin block — stored raw for app.plugins to parse.
        if "plugin" in data and isinstance(data["plugin"], dict):
            result["_raw_yaml_plugin"] = data["plugin"]

        return result

    def get_domain_config(self, domain: str) -> dict[str, Any]:
        """Return domain-specific overrides for *domain*."""
        return self.domains.get(domain, {})

    def get_domain_ttl(self, domain: str) -> int:
        """Return the default TTL configured for *domain*, or the global default."""
        cfg = self.domains.get(domain, {})
        return cfg.get("default_ttl_seconds", self.cache_default_ttl_seconds)

    def is_domain_allowed(self, domain: str) -> bool:
        """Check whether *domain* is explicitly allowed."""
        if not self.security_allowed_domains:
            return True
        return domain in self.security_allowed_domains

    def all_domain_names(self) -> list[str]:
        """Return list of allowed domain names from config and policies."""
        if self.security_allowed_domains:
            return self.security_allowed_domains
        return list(self.domains.keys())
