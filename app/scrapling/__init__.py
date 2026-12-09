"""External Scrapling MCP integration (ticket #184).

Scrapling is consumed as an **external** service — the official
``pyd4vinci/scrapling`` image running its MCP server over the Streamable HTTP
transport.  Nothing from Scrapling is embedded in or launched by this
application; :class:`~app.scrapling.client.ScraplingClient` is the single
place that knows the wire contract.

* :mod:`.config` — :class:`ScraplingConfig` built from ``SCRAPER_SCRAPLING_*``.
* :mod:`.types` — project-owned response/health models.
* :mod:`.client` — the typed MCP client and :func:`build_scrapling_client`.
"""

from app.scrapling.client import ScraplingClient, build_scrapling_client
from app.scrapling.config import ScraplingConfig
from app.scrapling.types import ScraplingFetchResult, ScraplingHealthStatus

__all__ = [
    "ScraplingClient",
    "ScraplingConfig",
    "ScraplingFetchResult",
    "ScraplingHealthStatus",
    "build_scrapling_client",
]
