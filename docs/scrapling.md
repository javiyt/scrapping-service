# Scrapling Backend (Cloudflare-capable fallback)

Scrapling is an **optional browser fallback backend** backed by the
external [Scrapling](https://github.com/D4Vinci/Scrapling) service.  Its
niche is Cloudflare Turnstile/interstitial pages that the primary Botasaurus
backend (and, when enabled, the Camofox backend) cannot pass — Scrapling's
one-shot fetch tool can solve them when Cloudflare solving is enabled.

Nothing browser-related is ever launched inside the scraper process: the
integration is a typed HTTP client
(`app/scrapling/client.py`) against the official Scrapling MCP server,
exactly like the Camofox integration (`app/camofox/client.py`).

## Integration surface (decision)

Ticket #184 required determining how the external service is integrated.
The recorded decision (see the ticket) is:

**Consume the official Scrapling MCP server over the Streamable HTTP
transport — no REST sidecar.**

* The upstream project ships an official MCP server in its Python package
  (`scrapling mcp --http`) and an OCI image (`ghcr.io/d4vinci/scrapling`).
* Its `browser_fetch_once` tool already covers the whole option surface this
  service needs for a browser fetch: URL, wait selector, wait/network-idle,
  timeout, proxy, cookies, extra headers, resource disabling, and
  Cloudflare solving.
* A dedicated REST sidecar would duplicate that surface and add a second
  deployment artifact to maintain, so none was added.

## Wire protocol

The client speaks MCP **Streamable HTTP** (JSON-RPC 2.0) against
`{base_url}/mcp/`:

1. `initialize` — the handshake; the response carries the negotiated
   protocol version and an `Mcp-Session-Id` response header.
2. `notifications/initialized` — acknowledgement (empty `202`).
3. `tools/call` with `browser_fetch_once` — the one-shot stealth-browser
   fetch returning `{status, content[], url}`.

Responses may be `application/json` or `text/event-stream` (SSE); both are
parsed.  If the server rejects the cached session (HTTP 400/404) the client
re-initialises and retries the call exactly once.  The MCP server **refuses
to start over HTTP without authentication**, so every request carries
`Authorization: Bearer <token>`; the token is never logged and never appears
in raised errors.

The client always requests `extraction_type=html` with
`main_content_only=false` (the browser contract is the *rendered document*,
never a sanitized extraction) and `google_search=false` (neutral referer),
mirroring the Camofox backend.

## Configuration

The `scrapling` settings are flat environment-backed fields (no YAML
section); all use the `SCRAPER_SCRAPLING_` prefix:

| Setting | Env var | Default | Purpose |
| --- | --- | --- | --- |
| `scrapling_enabled` | `SCRAPER_SCRAPLING_ENABLED` | `false` | Master switch |
| `scrapling_base_url` | `SCRAPER_SCRAPLING_BASE_URL` | — | e.g. `http://scrapling:8000` |
| `scrapling_auth_token` | `SCRAPER_SCRAPLING_AUTH_TOKEN` | — | Bearer token (**secret — env only**) |
| `scrapling_timeout_seconds` | `SCRAPER_SCRAPLING_TIMEOUT_SECONDS` | `120` | Client request timeout (1–3600 s) |
| `scrapling_page_timeout_ms` | `SCRAPER_SCRAPLING_PAGE_TIMEOUT_MS` | `30000` | Default page timeout passed to the tool |
| `scrapling_solve_cloudflare` | `SCRAPER_SCRAPLING_SOLVE_CLOUDFLARE` | `false` | Enable Cloudflare solving by default |
| `scrapling_max_concurrency` | `SCRAPER_SCRAPLING_MAX_CONCURRENCY` | `5` | Client connection pool size |

`base_url` is required when enabled.  An unexpanded `${VAR}` placeholder in
the auth token is treated as *unset* with a warning and never sent on the
wire; the token is excluded from serialization and masked in `repr()`.

## Backend chain

Scrapling participates in the browser chain exactly like Camofox:

```yaml
browser:
  primary_backend: botasaurus          # always the primary engine
  fallback_backends: ["camofox", "scrapling"]
```

The fallback chain is tried **in order**; each backend runs exactly once.
A Scrapling failure is always *appropriate* to fall through from (the
backend raises `BrowserError`), so ordering `scrapling` last gives the
"everything else failed, try Cloudflare solving" behaviour.

### Explicit per-request selection

Browser-mode requests may name a backend explicitly:

```json
{ "url": "https://example.com", "mode": "browser", "browser_backend": "scrapling" }
```

An unknown or unconfigured backend is a **validation error** (never a
silent downgrade).  The choice is folded into the cache key, so results
produced by different backends never share a cache entry.  When the field
is omitted, the configured primary/fallback chain is used, exactly as
before.

## Option mapping (ticket #183 features)

| Request option | Scrapling behaviour |
| --- | --- |
| `wait_selector` / `wait_until` | Passed through (`wait_selector`, `network_idle`) |
| `timeout_seconds` | Passed through as the tool's `timeout` (ms) |
| `proxy` | Passed through (`proxy`) |
| `cookies` | Passed through, host-scoped |
| `extra_headers` | Passed through (`extra_headers`) |
| `block_resources` | The coarser `disable_resources` flag — **warned** |
| `block_patterns` (ad/domain blocking) | No equivalent (the browser auto-blocks ~3,500 known ad/tracker domains) — **warned** |
| `capture_options` (network capture) | No equivalent in a one-shot fetch — **warned** |
| `scroll` / `screenshot` | Contract no-ops |

Backends that cannot honour an option **warn, never fail** — the response
carries the warnings in `result.warnings`.

## Deployment

Run the official MCP server as a sibling container on the private bridge
network (`http://scrapling:8000`).  The upstream image serves the MCP
server on port 8000 via Streamable HTTP:

```yaml
services:
  scrapling:
    image: ghcr.io/d4vinci/scrapling:latest
    command: ["mcp", "--http", "--host", "0.0.0.0", "--port", "8000"]
    environment:
      SCRAPER_API__SCRAPLING_AUTH_TOKEN: ${SCRAPLING_MCP_AUTH_TOKEN}
      # The MCP HTTP transport reads its own auth token from the server side:
      SCRAPLING_MCP_AUTH_TOKEN: ${SCRAPLING_MCP_AUTH_TOKEN}
    # no published ports — the private bridge network is enough
```

The same token must be configured on the scraper side:

```bash
SCRAPER_SCRAPLING_ENABLED=true
SCRAPER_SCRAPLING_BASE_URL=http://scrapling:8000
SCRAPER_SCRAPLING_AUTH_TOKEN=${SCRAPLING_MCP_AUTH_TOKEN}
SCRAPER_BROWSER_FALLBACK_BACKENDS='["camofox","scrapling"]'
```

A Podman Quadlet equivalent follows the pattern of the other external
services in [Deployment](deployment.md) (private network, no host port,
token via `EnvironmentFile`).

## Health & observability

* `/health/deep` reports `checks.scrapling` — a single MCP `initialize`
  handshake (no URL fetched, no browser page loaded): `ok`,
  `unreachable` (with a non-secret `reason`), or `disabled`.  A Scrapling
  outage is **degraded, not unready**: it is an optional fallback, so the
  restart policy never depends on it.
* `/ready` mirrors the same check: `degraded (unreachable)` instead of a
  readiness failure.
* Scrape responses carry `metadata.fetch_backend: "scrapling"` when this
  backend produced the HTML, and the standard bounded
  `browser_backend_*` metrics carry the `backend="scrapling"` label.

## Error mapping

| Upstream situation | Error type | HTTP |
| --- | --- | --- |
| connection failure / 5xx | `ScraplingUnavailableError` | 503 |
| client-side timeout | `ScraplingTimeoutError` | 504 |
| HTTP 401 / 403 | `ScraplingAuthError` | 502 |
| malformed payload / JSON-RPC error / tool error | `ScraplingInvalidResponseError` | 502 |
| anything else | `ScraplingError` | 502 |

Public error messages carry only the endpoint and (where known) the HTTP
status; upstream response bodies are logged server-side, never rendered.