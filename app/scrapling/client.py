"""Typed async client for the external Scrapling MCP service.

Scrapling (``pyd4vinci/scrapling``) is a long-running external service whose
official image ships an MCP server.  This module is the *single* place in the
codebase that knows its MCP/JSON-RPC contract; the service is never embedded
in or launched here — everything goes through plain HTTP using the MCP
**Streamable HTTP** transport.

Wire protocol (MCP streamable-http, JSON-RPC 2.0):

1. ``POST {base_url}/mcp/`` with ``initialize`` → the response carries the
   negotiated ``protocolVersion`` and an ``Mcp-Session-Id`` header.
2. ``notifications/initialized`` (an empty ``202`` acknowledgement).
3. ``tools/call`` with ``browser_fetch_once`` — the one-shot stealth-browser
   tool (URL fetch, wait selector, timeout, proxy, cookies, headers,
   Cloudflare solving) returning ``{status, content[], url}``.

Responses may be ``application/json`` or ``text/event-stream`` (SSE); both
are parsed.  If the server rejects the cached session (HTTP 400/404) the
client re-initialises and retries the call exactly once.

Design (mirrors :mod:`app.camofox.client`):

* **Auth**: every request carries ``Authorization: Bearer <token>`` when a
  token is configured.  The MCP HTTP transport enforces it (``401`` without).
  The token is never logged and never appears in raised errors.
* **Error mapping**: upstream failures are translated into the project-owned
  Scrapling error types from :mod:`app.core.errors`:

  =========================  =============================================
  Upstream situation        Error type
  =========================  =============================================
  connection failure / 5xx  :class:`ScraplingUnavailableError` (503)
  client-side timeout       :class:`ScraplingTimeoutError` (504)
  HTTP 401 / 403            :class:`ScraplingAuthError` (502)
  unparseable payload /
  JSON-RPC error / tool
  error result              :class:`ScraplingInvalidResponseError` (502)
  anything else             :class:`ScraplingError` (502)
  =========================  =============================================

  Public error messages carry only the endpoint and (where known) the HTTP
  status; upstream response bodies are logged (server-side) instead, so the
  exceptions are safe to render into HTTP responses.
* **Health**: :meth:`ScraplingClient.probe_health` performs a single MCP
  ``initialize`` handshake — cheap, and it never fetches a URL.  Failures are
  returned as ``available=False`` with a reason, never raised.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx

from app.core.errors import (
    ScraplingAuthError,
    ScraplingError,
    ScraplingInvalidResponseError,
    ScraplingTimeoutError,
    ScraplingUnavailableError,
)
from app.scrapling.config import ScraplingConfig
from app.scrapling.types import ScraplingFetchResult, ScraplingHealthStatus

__all__ = ["ScraplingClient", "MCP_ENDPOINT_PATH", "PROTOCOL_VERSION"]

logger = logging.getLogger("scraper-api.scrapling")

# MCP Streamable HTTP endpoint (FastMCP default) and protocol version used in
# the initialize handshake.  The server replies with its own (negotiated)
# protocol version, which the client echoes back afterwards.
MCP_ENDPOINT_PATH = "/mcp/"
PROTOCOL_VERSION = "2025-03-26"

_CLIENT_NAME = "scrapping-service"
_CLIENT_VERSION = "1.0.0"

_SESSION_HEADER = "mcp-session-id"  # response header carrying the session id


def _parse_sse_payload(text: str) -> dict[str, Any] | None:
    """Extract the first JSON-RPC message from an SSE body.

    Streamable HTTP servers answer POSTs with ``text/event-stream`` whose
    ``data:`` lines carry the JSON-RPC messages.  Returns the first payload
    that looks like a JSON object; ``None`` when there is none.
    """
    for line in text.splitlines():
        if not line.startswith("data:"):
            continue
        raw = line[len("data:") :].strip()
        if not raw or raw == "[DONE]":
            continue
        try:
            payload = json.loads(raw)
        except ValueError:
            continue
        if isinstance(payload, dict):
            return payload
    return None


def _first_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _parse_fetch_result(payload: Any) -> ScraplingFetchResult:
    """Parse the ``browser_fetch_once`` ``ResponseModel`` payload."""
    if not isinstance(payload, dict):
        raise ScraplingInvalidResponseError(
            "Scrapling fetch returned a non-object payload",
            details={"tool": "browser_fetch_once"},
        )
    status = payload.get("status")
    if not isinstance(status, int) or isinstance(status, bool):
        status = 200
    content = payload.get("content")
    if isinstance(content, str):
        html = content
    elif isinstance(content, list):
        html = "\n".join(part for part in content if isinstance(part, str))
    else:
        raise ScraplingInvalidResponseError(
            "Scrapling fetch response is missing the content list",
            details={"tool": "browser_fetch_once"},
        )
    return ScraplingFetchResult(status=status, html=html, url=_first_str(payload.get("url")))


class ScraplingClient:
    """Typed async client for the external Scrapling MCP service.

    The client owns its ``httpx.AsyncClient`` (when constructed without an
    injected one) and must be closed on application shutdown.  The MCP
    session (``initialize`` handshake) is established lazily on the first
    call and reused afterwards; a server-side session loss triggers exactly
    one re-initialise + retry.
    """

    def __init__(self, config: ScraplingConfig, client: httpx.AsyncClient | None = None) -> None:
        if not config.base_url:
            raise ValueError("Scrapling base_url must be configured")
        self._config = config
        self._owns_client = client is None
        if client is None:
            client = httpx.AsyncClient(
                base_url=config.base_url,
                timeout=httpx.Timeout(config.timeout_seconds),
                limits=httpx.Limits(
                    max_connections=config.max_concurrency,
                    max_keepalive_connections=config.max_concurrency,
                ),
                follow_redirects=False,
            )
        self._client = client
        self._session_id: str | None = None
        self._protocol_version: str = PROTOCOL_VERSION
        self._initialized = False

    # ------------------------------------------------------------------ lifecycle

    @property
    def config(self) -> ScraplingConfig:
        return self._config

    @property
    def base_url(self) -> str:
        return self._config.base_url or ""

    async def close(self) -> None:
        """Close the owned HTTP client.  Safe to call multiple times."""
        if self._owns_client:
            await self._client.aclose()
            self._owns_client = False

    async def __aenter__(self) -> ScraplingClient:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()

    # ------------------------------------------------------------------ health

    async def probe_health(self) -> ScraplingHealthStatus:
        """Cheap reachability probe: a single MCP ``initialize`` handshake.

        No URL is fetched and no browser page is loaded, so this is safe for
        readiness/deep-health integration.  Failures (connection refused,
        timeouts, auth rejection, malformed payloads) are returned as
        ``available=False`` with a non-secret ``reason`` — never raised.
        """
        try:
            result = await self._rpc("initialize", self._initialize_params())
        except ScraplingError as exc:
            return ScraplingHealthStatus(available=False, reason=exc.message)
        if not isinstance(result, dict):
            return ScraplingHealthStatus(available=False, reason="invalid initialize payload")
        server_info = result.get("serverInfo")
        server_name = _first_str(server_info.get("name")) if isinstance(server_info, dict) else None
        server_version = (
            _first_str(server_info.get("version")) if isinstance(server_info, dict) else None
        )
        return ScraplingHealthStatus(
            available=True,
            reason=None,
            server_name=server_name,
            server_version=server_version,
        )

    # ------------------------------------------------------------------ fetching

    async def fetch_once(
        self,
        url: str,
        *,
        timeout_ms: int | None = None,
        wait_selector: str | None = None,
        network_idle: bool = False,
        solve_cloudflare: bool | None = None,
        proxy_url: str | None = None,
        cookies: list[dict[str, Any]] | None = None,
        extra_headers: dict[str, str] | None = None,
        disable_resources: bool = False,
    ) -> ScraplingFetchResult:
        """Fetch *url* with the one-shot ``browser_fetch_once`` tool.

        Returns the rendered HTML document and the page status.  All options
        map 1:1 onto the tool's arguments (see the Scrapling MCP server
        docs); unknown/unsupported caller options simply are not passed.
        """
        arguments: dict[str, Any] = {
            "url": url,
            "extraction_type": "html",
            # The browser contract is the *rendered HTML document*, never a
            # sanitized main-content extraction (mirrors the Camofox backend).
            "main_content_only": False,
            "headless": True,
            # Neutral referer behaviour: the MCP default sets a Google
            # referer, which is not what a general-purpose scraper wants.
            "google_search": False,
        }
        if timeout_ms is not None:
            arguments["timeout"] = int(timeout_ms)
        if wait_selector:
            arguments["wait_selector"] = wait_selector
        if network_idle:
            arguments["network_idle"] = True
        solve = self._config.solve_cloudflare if solve_cloudflare is None else solve_cloudflare
        if solve:
            arguments["solve_cloudflare"] = True
        if proxy_url:
            arguments["proxy"] = proxy_url
        if cookies:
            arguments["cookies"] = cookies
        if extra_headers:
            arguments["extra_headers"] = extra_headers
        if disable_resources:
            arguments["disable_resources"] = True

        await self._ensure_initialized()
        result = await self._rpc(
            "tools/call", {"name": "browser_fetch_once", "arguments": arguments}
        )
        return self._parse_tool_result(result)

    # ------------------------------------------------------------------ internals

    def _initialize_params(self) -> dict[str, Any]:
        return {
            "protocolVersion": self._protocol_version,
            "capabilities": {},
            "clientInfo": {"name": _CLIENT_NAME, "version": _CLIENT_VERSION},
        }

    def _headers(self, *, include_accept: bool = True) -> dict[str, str]:
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if include_accept:
            headers["Accept"] = "application/json, text/event-stream"
        if self._config.auth_token:
            # The token is used only to build the header; it is never logged
            # and cannot reach an exception message from here.
            headers["Authorization"] = f"Bearer {self._config.auth_token}"
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        return headers

    async def _ensure_initialized(self) -> None:
        """Perform the MCP handshake once per client/session generation."""
        if self._initialized:
            return
        result = await self._rpc("initialize", self._initialize_params(), retry=False)
        if isinstance(result, dict):
            negotiated = _first_str(result.get("protocolVersion"))
            if negotiated:
                self._protocol_version = negotiated
        # Acknowledge the initialization (notifications; 202, empty body).
        await self._rpc("notifications/initialized", None, expect_response=False, retry=False)
        self._initialized = True

    def _reset_session(self) -> None:
        self._session_id = None
        self._initialized = False
        self._protocol_version = PROTOCOL_VERSION

    async def _rpc(
        self,
        method: str,
        params: dict[str, Any] | None,
        *,
        expect_response: bool = True,
        retry: bool = True,
    ) -> Any:
        """Send one JSON-RPC request and return the ``result`` payload.

        Handles both JSON and SSE response bodies, the auth/session headers,
        the mapped error family, and (for requests carrying a session id)
        exactly one re-initialise + retry when the server reports the session
        as gone (HTTP 400/404).
        """
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        if expect_response:
            payload["id"] = 1

        had_session = self._session_id is not None
        for attempt in (0, 1):
            try:
                response = await self._client.post(
                    MCP_ENDPOINT_PATH, json=payload, headers=self._headers()
                )
            except httpx.TimeoutException as exc:
                logger.warning(
                    "Scrapling %s timed out after %.1fs", method, self._config.timeout_seconds
                )
                raise ScraplingTimeoutError(
                    f"Scrapling {method} request timed out after {self._config.timeout_seconds}s",
                    details={"method": method},
                ) from exc
            except httpx.HTTPError as exc:
                logger.warning(
                    "Scrapling service is unreachable (%s): %s", method, type(exc).__name__
                )
                raise ScraplingUnavailableError(
                    "Scrapling service is unreachable", details={"method": method}
                ) from exc

            status = response.status_code
            if status in (400, 404) and had_session and retry and attempt == 0:
                # The MCP session died server-side: re-initialise and retry once.
                logger.info("Scrapling rejected the MCP session on %s — re-initializing", method)
                self._reset_session()
                had_session = False
                await self._ensure_initialized()
                continue
            if status in (401, 403):
                logger.warning("Scrapling rejected the configured auth token (HTTP %d)", status)
                raise ScraplingAuthError(
                    "Scrapling rejected the configured auth token",
                    details={"status_code": status, "method": method},
                )
            if status >= 400:
                logger.warning(
                    "Scrapling %s returned HTTP %d: %.300s", method, status, response.text
                )
                raise ScraplingUnavailableError(
                    f"Scrapling service error on {method}",
                    details={"status_code": status, "method": method},
                )
            if not expect_response or status == 202 or not response.content:
                return None

            # Capture the MCP session id from the initialize handshake.
            if method == "initialize":
                session_id = response.headers.get(_SESSION_HEADER)
                if session_id:
                    self._session_id = session_id

            message = self._parse_message(method, status, response)
            if message is None:
                continue  # SSE body without a usable message — retry once
            error = message.get("error")
            if isinstance(error, dict):
                code = error.get("code")
                logger.warning(
                    "Scrapling %s returned a JSON-RPC error (code=%s): %.300s",
                    method,
                    code,
                    response.text,
                )
                raise ScraplingInvalidResponseError(
                    f"Scrapling reported an error for {method}",
                    details={"method": method, "rpc_error_code": code},
                )
            if "result" not in message:
                logger.warning(
                    "Scrapling %s (HTTP %d) returned a JSON-RPC message without a result",
                    method,
                    status,
                )
                raise ScraplingInvalidResponseError(
                    f"Scrapling {method} returned a malformed JSON-RPC response",
                    details={"method": method},
                )
            return message.get("result")

        raise ScraplingInvalidResponseError(
            f"Scrapling {method} returned an empty or unparsable response",
            details={"method": method},
        )

    def _parse_message(
        self, method: str, status: int, response: httpx.Response
    ) -> dict[str, Any] | None:
        content_type = response.headers.get("content-type", "")
        if "text/event-stream" in content_type:
            message = _parse_sse_payload(response.text)
            if message is None:
                logger.warning(
                    "Scrapling %s (HTTP %d) returned an SSE stream without a JSON-RPC message",
                    method,
                    status,
                )
            return message
        try:
            message = response.json()
        except ValueError:
            logger.warning(
                "Scrapling %s (HTTP %d) returned invalid JSON: %.300s",
                method,
                status,
                response.text,
            )
            raise ScraplingInvalidResponseError(
                f"Scrapling {method} returned invalid JSON", details={"method": method}
            ) from None
        if not isinstance(message, dict):
            raise ScraplingInvalidResponseError(
                f"Scrapling {method} returned a non-object JSON payload",
                details={"method": method},
            )
        return message

    def _parse_tool_result(self, result: Any) -> ScraplingFetchResult:
        """Turn a ``tools/call`` result into a :class:`ScraplingFetchResult`."""
        if not isinstance(result, dict):
            raise ScraplingInvalidResponseError(
                "Scrapling browser_fetch_once returned a non-object result",
                details={"tool": "browser_fetch_once"},
            )
        if result.get("isError"):
            logger.warning("Scrapling browser_fetch_once reported a tool error: %.300s", result)
            raise ScraplingInvalidResponseError(
                "Scrapling reported a failed browser fetch",
                details={"tool": "browser_fetch_once"},
            )
        # FastMCP returns the typed model in ``structuredContent``; fall back
        # to the JSON text content block for older servers.
        payload = result.get("structuredContent")
        if payload is None:
            content = result.get("content")
            text: str | None = None
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and isinstance(block.get("text"), str):
                        text = block["text"]
                        break
            if text is None:
                raise ScraplingInvalidResponseError(
                    "Scrapling browser_fetch_once returned no content",
                    details={"tool": "browser_fetch_once"},
                )
            try:
                payload = json.loads(text)
            except ValueError:
                raise ScraplingInvalidResponseError(
                    "Scrapling browser_fetch_once returned non-JSON content",
                    details={"tool": "browser_fetch_once"},
                ) from None
        return _parse_fetch_result(payload)


def build_scrapling_client(settings) -> ScraplingClient | None:
    """Build the Scrapling client from settings, or ``None`` when disabled.

    Mirrors :func:`app.camofox.build_camofox_client`: the client is optional;
    when the ``scrapling`` section is disabled (or the base URL is missing)
    ``None`` is returned and every consumer treats Scrapling as absent.
    """
    config = ScraplingConfig.from_settings(settings)
    if not config.enabled:
        return None
    if not config.base_url:
        logger.warning("Scrapling enabled but base_url missing; disabling the client")
        return None
    return ScraplingClient(config)
