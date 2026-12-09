"""Project-owned models for the Scrapling MCP integration.

Upstream JSON (MCP JSON-RPC envelopes and the server's ``ResponseModel``) is
parsed into these types; unknown fields are ignored.  Application code never
sees a raw MCP payload.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

__all__ = ["ScraplingFetchResult", "ScraplingHealthStatus"]


class ScraplingFetchResult(BaseModel):
    """A rendered fetch result from the ``browser_fetch_once`` tool.

    Mirrors the upstream ``ResponseModel`` (``status`` / ``content`` /
    ``url``); the ``content`` list is joined into a single ``html`` document
    string.
    """

    model_config = ConfigDict(extra="ignore")

    status: int = Field(default=200, description="HTTP status code reported by the page.")
    html: str = Field(default="", description="Rendered HTML document.")
    url: str | None = Field(default=None, description="URL the response belongs to.")


class ScraplingHealthStatus(BaseModel):
    """Outcome of a cheap Scrapling reachability probe.

    Probes never raise: failures are returned as ``available=False`` with a
    non-secret ``reason``.
    """

    model_config = ConfigDict(extra="ignore")

    available: bool = Field(default=False)
    reason: str | None = Field(default=None)
    server_name: str | None = Field(default=None)
    server_version: str | None = Field(default=None)
