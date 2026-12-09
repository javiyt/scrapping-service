"""Tests for the Scrapling MCP client (fully offline via ``httpx.MockTransport``).

The fake server emulates the MCP Streamable HTTP contract closely enough for
the client to exercise: the initialize handshake (session id header),
``tools/call browser_fetch_once`` (JSON and SSE response bodies), auth
gating (Bearer token, 401 rejection), session-loss re-initialise + retry,
and the mapped error family (timeout / unavailable / auth / invalid
response).  Also asserts the auth token never leaks into public messages.
"""

import json

import httpx
import pytest

from app.core.errors import (
    ScraplingAuthError,
    ScraplingInvalidResponseError,
    ScraplingTimeoutError,
    ScraplingUnavailableError,
)
from app.scrapling import ScraplingClient
from app.scrapling.client import build_scrapling_client
from app.scrapling.config import ScraplingConfig

BASE_URL = "http://scrapling:8000"
AUTH_TOKEN = "scrapling-secret-token-1"

FETCH_PAYLOAD = {
    "status": 200,
    "content": ["<html><body>", "hello scrapling</body></html>"],
    "url": "https://example.com/final",
}


def _config(**overrides) -> ScraplingConfig:
    values = dict(
        enabled=True,
        base_url=BASE_URL,
        auth_token=AUTH_TOKEN,
        timeout_seconds=10.0,
        page_timeout_ms=30000,
        solve_cloudflare=False,
        max_concurrency=3,
    )
    values.update(overrides)
    return ScraplingConfig(**values)


def _jsonrpc_result(result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": 1, "result": result}


class MockScrapling:
    """A fake Scrapling MCP server backing an injected ``httpx.AsyncClient``.

    Enforces the Bearer token (401 without it), serves the initialize
    handshake with an ``Mcp-Session-Id`` header, and answers
    ``tools/call`` with a configurable body shape (JSON or SSE).
    """

    def __init__(
        self,
        *,
        token: str | None = AUTH_TOKEN,
        fetch_payload: dict | None = None,
        fetch_status: int = 200,
        sse: bool = False,
        rpc_error: dict | None = None,
        tool_error: bool = False,
        invalid_body: str | None = None,
        effects: list[Exception] | None = None,
        session_loss_times: int = 0,
    ) -> None:
        self.token = token
        self.fetch_payload = fetch_payload if fetch_payload is not None else FETCH_PAYLOAD
        self.fetch_status = fetch_status
        self.sse = sse
        self.rpc_error = rpc_error
        self.tool_error = tool_error
        self.invalid_body = invalid_body
        self.effects = list(effects or [])
        self.session_loss_times = session_loss_times
        self.requests: list[httpx.Request] = []
        self.methods: list[str] = []
        self.tool_calls: list[dict] = []
        self.initialize_count = 0
        self.epoch = 0
        self._loss_delivered = False

    async def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.effects:
            raise self.effects.pop(0)
        return await self._dispatch(request)

    async def _dispatch(self, request: httpx.Request) -> httpx.Response:

        if self.token is not None:
            auth = request.headers.get("authorization")
            if auth != f"Bearer {self.token}":
                return httpx.Response(401, json={"error": "unauthorized"})

        body = json.loads(request.content)
        method = body.get("method")
        self.methods.append(method)

        if method == "initialize":
            self.initialize_count += 1
            self.epoch += 1
            return httpx.Response(
                200,
                json=_jsonrpc_result(
                    {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "serverInfo": {"name": "Scrapling MCP", "version": "0.5.3"},
                    }
                ),
                headers={"Mcp-Session-Id": f"sess-{self.epoch}"},
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/call":
            # Session-loss simulation: the *first* tools/call after the client
            # established a session is rejected once ("session not found"),
            # invalidating the session the client holds so it must re-initialise.
            if self.session_loss_times > 0 and not self._loss_delivered:
                self._loss_delivered = True
                self.session_loss_times -= 1
                self.epoch += 1
                return httpx.Response(404, json={"error": "session not found"})
            params = body.get("params", {})
            self.tool_calls.append(params)
            if self.rpc_error is not None:
                return httpx.Response(
                    200, json={"jsonrpc": "2.0", "id": 1, "error": self.rpc_error}
                )
            if self.invalid_body is not None:
                return httpx.Response(200, text=self.invalid_body)
            if self.sse:
                event = _jsonrpc_result(self._tool_payload())
                return httpx.Response(
                    200,
                    text=f"event: message\ndata: {json.dumps(event)}\n\n",
                    headers={"content-type": "text/event-stream"},
                )
            return httpx.Response(200, json=_jsonrpc_result(self._tool_payload()))
        return httpx.Response(400, json={"error": f"unknown method {method}"})

    def _tool_payload(self) -> dict:
        if self.tool_error:
            return {
                "content": [{"type": "text", "text": "boom"}],
                "isError": True,
            }
        return {
            "content": [{"type": "text", "text": json.dumps(self.fetch_payload)}],
            "structuredContent": self.fetch_payload,
        }

    def client(self, config: ScraplingConfig | None = None) -> ScraplingClient:
        cfg = config or _config()
        http = httpx.AsyncClient(
            base_url=BASE_URL,
            transport=httpx.MockTransport(self.handler),
            timeout=httpx.Timeout(cfg.timeout_seconds),
        )
        return ScraplingClient(cfg, client=http)


# --------------------------------------------------------------------------- config


def test_config_requires_base_url_when_enabled():
    with pytest.raises(ValueError):
        ScraplingConfig(enabled=True, base_url=None)


def test_config_rejects_relative_base_url():
    with pytest.raises(ValueError):
        ScraplingConfig(base_url="not-a-url")


def test_config_masks_secret_in_repr():
    cfg = _config()
    assert AUTH_TOKEN not in repr(cfg)
    assert AUTH_TOKEN not in json.dumps(cfg.model_dump())


def test_config_treats_unexpanded_placeholder_as_unset():
    cfg = ScraplingConfig(base_url=BASE_URL, auth_token="${SCRAPLING_TOKEN}")
    assert cfg.auth_token is None


def test_build_client_disabled_returns_none():
    from app.core.config import Settings

    settings = Settings(scrapling_enabled=False)
    assert build_scrapling_client(settings) is None


def test_build_client_enabled():
    from app.core.config import Settings

    settings = Settings(scrapling_enabled=True, scrapling_base_url=BASE_URL)
    client = build_scrapling_client(settings)
    assert client is not None
    assert client.config.auth_token is None  # no token configured


# --------------------------------------------------------------------------- happy path


async def test_fetch_once_initialize_handshake_and_tool_call():
    server = MockScrapling()
    client = server.client()
    result = await client.fetch_once("https://example.com", timeout_ms=15000)
    assert result.status == 200
    assert result.html == "<html><body>\nhello scrapling</body></html>"
    assert result.url == "https://example.com/final"
    # Handshake happened exactly once and the session id is reused.
    assert server.methods.count("initialize") == 1
    assert "notifications/initialized" in server.methods
    assert server.requests[-1].headers.get("mcp-session-id") == "sess-1"
    assert server.requests[-1].headers.get("authorization") == f"Bearer {AUTH_TOKEN}"


async def test_fetch_once_maps_arguments_onto_tool():
    server = MockScrapling()
    client = server.client()
    await client.fetch_once(
        "https://example.com",
        timeout_ms=12345,
        wait_selector=".loaded",
        network_idle=True,
        solve_cloudflare=True,
        proxy_url="http://proxy:8080",
        cookies=[{"name": "a", "value": "b", "domain": "example.com", "path": "/"}],
        extra_headers={"x-test": "1"},
        disable_resources=True,
    )
    args = server.tool_calls[0]["arguments"]
    assert args["url"] == "https://example.com"
    assert args["extraction_type"] == "html"
    assert args["main_content_only"] is False
    assert args["google_search"] is False
    assert args["timeout"] == 12345
    assert args["wait_selector"] == ".loaded"
    assert args["network_idle"] is True
    assert args["solve_cloudflare"] is True
    assert args["proxy"] == "http://proxy:8080"
    assert args["cookies"][0]["name"] == "a"
    assert args["extra_headers"] == {"x-test": "1"}
    assert args["disable_resources"] is True


async def test_fetch_once_defaults_do_not_enable_solve_cloudflare():
    server = MockScrapling()
    client = server.client(_config(solve_cloudflare=False))
    await client.fetch_once("https://example.com")
    args = server.tool_calls[0]["arguments"]
    assert "solve_cloudflare" not in args


async def test_fetch_once_config_solve_cloudflare_default():
    server = MockScrapling()
    client = server.client(_config(solve_cloudflare=True))
    await client.fetch_once("https://example.com")
    assert server.tool_calls[0]["arguments"]["solve_cloudflare"] is True


async def test_fetch_once_parses_sse_response():
    server = MockScrapling(sse=True)
    client = server.client()
    result = await client.fetch_once("https://example.com")
    assert result.html.startswith("<html>")


async def test_fetch_once_falls_back_to_text_content_block():
    """Older servers return only the JSON text block (no structuredContent)."""
    server = MockScrapling()
    original = server._tool_payload

    def text_only() -> dict:
        payload = original()
        payload.pop("structuredContent")
        return payload

    server._tool_payload = text_only
    client = server.client()
    result = await client.fetch_once("https://example.com")
    assert result.status == 200
    assert "hello scrapling" in result.html


# --------------------------------------------------------------------------- health


async def test_probe_health_available():
    server = MockScrapling()
    client = server.client()
    status = await client.probe_health()
    assert status.available is True
    assert status.server_name == "Scrapling MCP"
    assert status.server_version == "0.5.3"


async def test_probe_health_unreachable_never_raises():
    server = MockScrapling(effects=[httpx.ConnectError("refused")])
    client = server.client()
    status = await client.probe_health()
    assert status.available is False
    assert status.reason


async def test_probe_health_auth_rejection():
    server = MockScrapling(token="other-token")
    client = server.client()
    status = await client.probe_health()
    assert status.available is False


# --------------------------------------------------------------------------- errors


async def test_timeout_maps_to_scrapling_timeout():
    server = MockScrapling(effects=[httpx.ReadTimeout("slow")])
    client = server.client()
    with pytest.raises(ScraplingTimeoutError):
        await client.fetch_once("https://example.com")


async def test_connection_error_maps_to_unavailable():
    server = MockScrapling(effects=[httpx.ConnectError("refused")])
    client = server.client()
    with pytest.raises(ScraplingUnavailableError):
        await client.fetch_once("https://example.com")


async def test_5xx_maps_to_unavailable():
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="bad gateway upstream body")

    cfg = _config()
    http = httpx.AsyncClient(base_url=BASE_URL, transport=httpx.MockTransport(handler))
    client = ScraplingClient(cfg, client=http)
    with pytest.raises(ScraplingUnavailableError):
        await client.fetch_once("https://example.com")
    await client.close()


async def test_401_maps_to_auth_error():
    server = MockScrapling(token="wrong")
    client = server.client()
    with pytest.raises(ScraplingAuthError):
        await client.fetch_once("https://example.com")


async def test_rpc_error_maps_to_invalid_response():
    server = MockScrapling(rpc_error={"code": -32601, "message": "method not found"})
    client = server.client()
    with pytest.raises(ScraplingInvalidResponseError):
        await client.fetch_once("https://example.com")


async def test_tool_error_maps_to_invalid_response():
    server = MockScrapling(tool_error=True)
    client = server.client()
    with pytest.raises(ScraplingInvalidResponseError):
        await client.fetch_once("https://example.com")


async def test_invalid_json_maps_to_invalid_response():
    server = MockScrapling(invalid_body="<html>not json</html>")
    client = server.client()
    with pytest.raises(ScraplingInvalidResponseError):
        await client.fetch_once("https://example.com")


async def test_session_loss_reinitializes_and_retries_once():
    server = MockScrapling(session_loss_times=1)
    client = server.client()
    result = await client.fetch_once("https://example.com")
    assert result.status == 200
    # initialize ran twice (initial + after the session loss) …
    assert server.methods.count("initialize") == 2
    # … the rejected call never reached the server handler, and the retried
    # call (with the fresh session id) succeeded.
    assert len(server.tool_calls) == 1
    assert server.requests[-1].headers.get("mcp-session-id") == f"sess-{server.epoch}"


async def test_token_never_appears_in_error_messages(caplog):
    import logging

    caplog.set_level(logging.WARNING, logger="scraper-api.scrapling")
    server = MockScrapling(token="wrong")
    client = server.client()
    with pytest.raises(ScraplingAuthError) as exc_info:
        await client.fetch_once("https://example.com")
    assert AUTH_TOKEN not in str(exc_info.value.message)
    assert AUTH_TOKEN not in caplog.text
