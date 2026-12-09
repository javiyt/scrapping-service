"""Health-check schemas."""

from typing import Any

from pydantic import BaseModel, Field


class HealthResponse(BaseModel):
    """Response for the ``/health`` endpoint."""

    status: str = Field(default="ok", pattern=r"^(ok|degraded|unavailable)$")
    version: str = "1.0.0"
    service: str = "scraper-api"
    cache_backend: str = Field(
        default="sqlite",
        description="Configured cache backend name (sqlite|memory|redis|tiered). "
        "Configuration only — the endpoint performs no I/O; live backend "
        "status is reported by /health/deep and /ready.",
    )


class ReadinessResponse(BaseModel):
    """Response for the ``/ready`` endpoint."""

    status: str = Field(default="ok", pattern=r"^(ok|degraded|unavailable|not_loaded)$")
    checks: dict[str, Any] = Field(default_factory=dict)
