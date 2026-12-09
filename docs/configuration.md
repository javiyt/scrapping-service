# Configuration

Configuration is loaded from `configs/config.yaml` by default, with environment
variable overrides applied on top. Request fields and authenticated profile
overrides can further specialize scrape behavior.

## Priority

1. Request fields.
2. Profile overrides.
3. Environment variables.
4. YAML config file.
5. Application defaults.

## Common Environment Variables

| Variable | Purpose |
| --- | --- |
| `SCRAPER_API_KEY` | Legacy single API key. |
| `SCRAPER_API_KEYS` | Comma-separated global API keys. |
| `SCRAPER_SERVER_HOST` | Bind address. |
| `SCRAPER_SERVER_PORT` | HTTP port. |
| `SCRAPER_CACHE_BACKEND` | Cache backend (`sqlite` default, `redis` shared, `memory` in-process; unknown values fail at startup). |
| `SCRAPER_CACHE_REDIS_URL` | Redis/Valkey URL (only when `SCRAPER_CACHE_BACKEND=redis`). |
| `SCRAPER_CACHE_REDIS_KEY_PREFIX` | Redis key prefix (default `scraper:`). |
| `SCRAPER_CACHE_SQLITE_PATH` | SQLite cache path. |
| `SCRAPER_CACHE_DEFAULT_TTL_SECONDS` | Default cache TTL. |
| `SCRAPER_SCRAPER_MAX_CONCURRENCY` | Server-side scrape concurrency cap. |
| `SCRAPER_BROWSER_IDLE_TIMEOUT_SECONDS` | Browser idle release timeout. |
| `SCRAPER_BROWSER_AD_BLOCKLIST_PATH` | Custom ad/tracker blocklist file (one domain per line; replaces the bundled list — see [Browser Blocking & Capture](browser-blocking.md)). |
| `SCRAPER_HTTP_IMPERSONATE` | Default impersonation profile for HTTP mode (e.g. 'chrome', 'firefox', 'safari'). |
| `SCRAPER_AUTO_IMPERSONATE_ESCALATION` | When true, 'auto' mode tries http -> impersonate -> browser. |
| `LOG_LEVEL` | Application log level. |
| `CONFIG_PATH` | Alternative YAML config path. |
| `SCRAPER_SEARCH_SEARXNG_ENABLED` | Enable the SearXNG search provider. |
| `SCRAPER_SEARCH_SEARXNG_BASE_URL` | Base URL of the SearXNG instance. |
| `SCRAPER_SEARCH_SEARXNG_TIMEOUT_SECONDS` | SearXNG HTTP timeout. |
| `SCRAPER_SEARCH_SEARXNG_DEFAULT_LANGUAGE` | Default BCP-47 language. |
| `SCRAPER_SEARCH_SEARXNG_CONFIG_CACHE_TTL_SECONDS` | SearXNG `/config` discovery cache TTL. |
| `SCRAPER_SEARCH_4GET_ENABLED` | Enable the 4get search provider. |
| `SCRAPER_SEARCH_4GET_BASE_URL` | Base URL of the self-hosted 4get instance. |
| `SCRAPER_SEARCH_4GET_TIMEOUT_SECONDS` | 4get HTTP timeout. |
| `SCRAPER_SEARCH_4GET_PASS_TOKEN` | 4get pass cookie (**secret — env only**). |
| `SCRAPER_SEARCH_4GET_SCRAPER` | Default 4get engine (instance-defined). |
| `SCRAPER_SEARCH_4GET_DEFAULT_LANGUAGE` | Default BCP-47 language sent as `lang`. |
| `SCRAPER_SEARCH_4GET_DEFAULT_REGION` | Default country hint sent as `country`. |
| `SCRAPER_SEARCH_4GET_DEFAULT_NSFW` | Safe-search default (`false` = moderate off). |
| `SCRAPER_SEARCH_4GET_HEALTH_CACHE_TTL_SECONDS` | `/ami4get` probe cache TTL. |
| `SCRAPER_SEARCH_DDGS_ENABLED` | Enable the DDGS search provider. |
| `SCRAPER_SEARCH_DDGS_TIMEOUT_SECONDS` | DDGS scraping timeout. |
| `SCRAPER_SEARCH_DDGS_PROXY` | DDGS proxy URL (may embed credentials — **secret — env only**). |
| `SCRAPER_SEARCH_DDGS_DEFAULT_REGION` | DDGS region (e.g. `us-en`, `wt-wt` for no region). |
| `SCRAPER_SEARCH_DDGS_DEFAULT_BACKEND` | DDGS backend/engine (`auto` or e.g. `duckduckgo`, `brave`). |
| `SCRAPER_SEARCH_DDGS_MAX_RESULTS` | Default result cap per search (1-100). |
| `SCRAPER_SEARCH_DDGS_VERIFY` | TLS verification for DDGS scraping. |
| `SCRAPER_SEARCH_DDGS_MAX_CONCURRENT_SEARCHES` | In-process DDGS concurrency cap. |
| `SCRAPER_SEARCH_CACHE_ENABLED` | Enable the search result cache. |
| `SCRAPER_SEARCH_CACHE_DEFAULT_TTL_SECONDS` | Default search result TTL (`0` = never expires). |
| `SCRAPER_SEARCH_CACHE_STALE_IF_ERROR` | Serve an expired search entry when the live search fails. |

See
[`configs/config.example.yaml`](https://github.com/javiyt/scrapping-service/blob/main/configs/config.example.yaml)
for the full reference.

## Proxy

Global proxy settings can be configured in YAML or environment variables.
Per-request proxy overrides require `proxy.allow_request_override: true`.

```yaml
proxy:
  enabled: false
  url: null
  country: null
  allow_request_override: false
  block_private_proxy_hosts: true
```

## Cache Backends

```yaml
cache:
  backend: sqlite    # 'redis' (shared), 'memory' (in-process) or 'tiered' (L1+L2)
```

The backend is selected by the factory (`app/cache/factory.py`); everything
above the cache layer depends only on the `CacheBackend` contract
(`app/cache/contract.py`, see [ADR 0002](adr/0002-cache-backends.md)).
An unknown value fails fast at startup with an error that names the env var.

Environment override: `SCRAPER_CACHE_BACKEND`.

The full guide — every `SCRAPER_CACHE_*` setting, how to choose a backend,
migrating from SQLite, failure semantics, observability and admin-endpoint
differences — lives in [Cache Backends](cache.md).

### Redis/Valkey backend

```yaml
cache:
  backend: redis
  redis_url: redis://localhost:6379/0   # redis://, rediss:// or unix socket
  redis_key_prefix: "scraper:"
  redis_socket_timeout_seconds: 5
  redis_max_connections: 50
  redis_ssl_cert_reqs: required         # required | none (rediss:// only)
```

- The client is **redis-py**; Valkey servers are wire-compatible and work
  with the same client.
- Entries use a **native TTL** of `soft_ttl + cache_delete_expired_after_seconds`,
  so expired entries stay readable during the grace window (stale-if-error).
- `purge(domain)` uses a per-domain index set — `KEYS` is never used.
- Redis outages are **best effort**: errors are logged (credentials
  redacted), counted in `cache_backend_errors_total{backend="redis"}`, and
  treated as cache misses; a circuit breaker skips Redis entirely for 15 s
  after repeated failures so a dead server adds no latency. The service
  stays ready while the cache is degraded.
- Row/size caps are delegated to Redis' `maxmemory-policy` — set
  `allkeys-lru` (or `volatile-ttl`) on the server; see the deployment guide.
- The client ships as an optional dependency: `pip install ".[redis]"`,
  or build the image with `--build-arg INSTALL_REDIS=1`.

Environment overrides: `SCRAPER_CACHE_REDIS_URL`,
`SCRAPER_CACHE_REDIS_KEY_PREFIX`, `SCRAPER_CACHE_REDIS_SOCKET_TIMEOUT_SECONDS`,
`SCRAPER_CACHE_REDIS_MAX_CONNECTIONS`, `SCRAPER_CACHE_REDIS_SSL_CERT_REQS`.

### Tiered backend (memory L1 + shared L2)

```yaml
cache:
  backend: tiered
  tiered_l1: memory             # only 'memory' is implemented for L1
  tiered_l2: redis              # 'redis'/Valkey; 'postgres' is deferred (fails fast)
  l1_ttl_seconds: 30            # L1 retention window (latency/consistency dial)
```

Composes an in-process L1 in front of the shared Redis L2 to cut round
trips on hot keys: reads are read-through (L2 hits backfill L1 with a
retention capped by `l1_ttl_seconds` and the entry TTL), writes are
write-through, deletes/purges invalidate both layers, and an L2 outage
degrades to L1-only. **Consistency trade-off:** across replicas, L1 may
serve data up to `l1_ttl_seconds` stale after a purge on another replica.
All the Redis settings above also apply to the L2 layer.

Environment overrides: `SCRAPER_CACHE_TIERED_L1`, `SCRAPER_CACHE_TIERED_L2`,
`SCRAPER_CACHE_L1_TTL_SECONDS`.

### Memory backend (dev/tests)

```yaml
cache:
  backend: memory
```

Dependency-free, in-process cache with soft TTL, LRU eviction bounded by
`cache_max_entries` and `cache_max_size_mb`, and thread-safe access — for
local development, tests and ephemeral deployments that want neither a
SQLite file nor Redis. It logs a startup warning: the cache is **per-process**
(not shared across workers/replicas, lost on restart). No extra settings;
it reuses `cache_max_entries` / `cache_max_size_mb` /
`cache_delete_expired_after_seconds`.

## Cache Maintenance

The cache maintenance loop can delete expired rows, enforce row limits, enforce
approximate size limits, and optionally run `VACUUM`.

```yaml
cache:
  cleanup_enabled: true
  cleanup_interval_seconds: 3600
  delete_expired_after_seconds: 86400
  max_entries: 10000
  max_size_mb: 512
  vacuum_after_cleanup: false
```

## Search

The `search` section configures the provider-agnostic search API (see
[Search Providers](search-providers.md)).

```yaml
search:
  default_provider: auto        # or an explicit provider name (no fallback)
  provider_order: [searxng, ddgs, 4get, camofox]   # routing priority for auto mode
  probe_timeout_seconds: 10     # bound for the capabilities/health probe
  cache:
    enabled: true
    default_ttl_seconds: 900
    stale_if_error: true
  providers:
    searxng:
      enabled: false            # disabled by default
      base_url: null            # e.g. http://searxng:8080
      timeout_seconds: 15
      default_language: null
      config_cache_ttl_seconds: 3600
    camofox:
      enabled: false            # browser-backed Google/Reddit/YouTube search
      max_results: null
    4get:
      enabled: false            # requires a self-hosted instance (never 4get.ca)
      base_url: null            # e.g. http://4get:8080
      timeout_seconds: 15
      pass_token: null          # secret — env only (SCRAPER_SEARCH_4GET_PASS_TOKEN)
      scraper: null             # optional default engine (instance-defined)
      default_language: null
      default_region: null
      default_nsfw: false
      health_cache_ttl_seconds: 300
    ddgs:
      enabled: false            # requires the optional extra (pip install '.[search-ddgs]')
      timeout_seconds: 10
      proxy: null               # secret — env only (SCRAPER_SEARCH_DDGS_PROXY)
      default_region: us-en
      default_backend: auto
      max_results: 25
      verify: true
      max_concurrent_searches: 4
```

Routing priority (`provider_order`) is the recommended starting point for
auto mode: `searxng` first (self-hosted, no third-party rate limits), then
`ddgs` and `4get` (both rate-limit-prone — keep the result cache on and let
the router fall back on transient failures), then `camofox` last
(browser-backed, most expensive).  Unknown names are ignored with a warning.

Requests override the cache TTL per request (`cache_ttl_seconds`) and bypass
it (`force_refresh`). Stale-if-error serves an expired entry — flagged via
`metadata.stale` and a warning — when the live search fails, so search
availability degrades gracefully. Down search backends are reported by
`GET /health/deep` but never fail it: container restart policy stays
decoupled from search availability.

## Transcript

The `transcript` section configures the provider-agnostic YouTube transcript
API (see [Transcripts](transcripts.md)).  It follows the `search:` conventions
(routing policy + result cache + provider blocks).

```yaml
transcript:
  default_provider: auto        # or an explicit provider name (no fallback)
  provider_order: [camofox]     # routing priority for the auto fallback chain
  probe_timeout_seconds: 10     # bound for the provider health probe
  cache:
    enabled: true
    default_ttl_seconds: 3600
    stale_if_error: true
  providers:
    camofox:
      enabled: false            # disabled by default
      timeout_seconds: null     # override camofox.timeout_seconds for transcripts
      health_probe: true
    youtube-transcript-api:
      enabled: false            # first non-Camofox fallback; disabled by default
      timeout_seconds: 30       # bound for transcript list + caption retrieval
      proxy: null               # e.g. http://proxy.example:8080 (off by default)
    yt-dlp:
      enabled: false            # last fallback in the chain
      timeout_seconds: 60
      proxy: null
      cookies: null             # optional Netscape cookies file (off by default)
```

The `provider_order` chain is the fallback order for `provider: auto`
requests: the configured order (registered providers only), then the
remaining registered providers in registration order.  Names of providers
that are not registered are skipped with a startup warning, so the order
can be declared in advance.

Environment overrides follow the `search` convention:
`SCRAPER_TRANSCRIPT_DEFAULT_PROVIDER`,
`SCRAPER_TRANSCRIPT_PROVIDER_ORDER` (comma-separated),
`SCRAPER_TRANSCRIPT_PROBE_TIMEOUT_SECONDS`,
`SCRAPER_TRANSCRIPT_CACHE_ENABLED`,
`SCRAPER_TRANSCRIPT_CACHE_DEFAULT_TTL_SECONDS`,
`SCRAPER_TRANSCRIPT_CACHE_STALE_IF_ERROR`, and per provider
`SCRAPER_TRANSCRIPT_CAMOFOX_ENABLED` / `SCRAPER_TRANSCRIPT_CAMOFOX_TIMEOUT_SECONDS`
/ `SCRAPER_TRANSCRIPT_CAMOFOX_HEALTH_PROBE`,
`SCRAPER_TRANSCRIPT_YT_TRANS_API_ENABLED` / `SCRAPER_TRANSCRIPT_YT_TRANS_API_TIMEOUT_SECONDS`
/ `SCRAPER_TRANSCRIPT_YT_TRANS_API_PROXY`,
`SCRAPER_TRANSCRIPT_YT_DLP_ENABLED` / `SCRAPER_TRANSCRIPT_YT_DLP_TIMEOUT_SECONDS`
/ `SCRAPER_TRANSCRIPT_YT_DLP_PROXY` / `SCRAPER_TRANSCRIPT_YT_DLP_COOKIES`.

**Camofox provider** — connection settings (base URL, keys, the client
request timeout) live in the shared top-level `camofox:` section, never
here; the provider reads only its own policy options from
`transcript.providers.camofox`.  When the shared Camofox client is absent
(camofox section disabled) the provider registers as
*unavailable* rather than failing startup.

**youtube-transcript-api provider** (ticket #146) — the in-process
`youtube-transcript-api` library: plain HTTP, no browser, run in worker
threads.  Optional `proxy` (a `GenericProxyConfig` URL, off by default).
Cookie authentication for age-restricted videos is broken upstream and is
therefore unsupported by this provider; such videos surface as `404
video_unavailable` and the router falls back.

Per-request controls: `cache_ttl_seconds` overrides the TTL, `force_refresh`
bypasses the cache, `lang` is the priority-ordered caption language list,
and `provider` targets one provider explicitly (never falling back).

Requests override the cache TTL per request (`cache_ttl_seconds`) and bypass
it (`force_refresh`). Stale-if-error serves an expired entry — flagged via
`metadata.stale` and a warning — when the live transcript fails with a
*retryable* provider error; definitive video errors (no captions, language,
private video) propagate instead. Down transcript providers are reported by
`GET /health/deep` (under `checks.transcript`) but never fail it: container
restart policy stays decoupled from transcript availability.

## Browser

The scraper service renders pages through a pluggable **browser backend**
abstraction.  **Botasaurus** is the *primary* backend (the engine that has
always been used).  **Camofox** is an *optional fallback* backend backed by
the external [camofox-browser](https://github.com/jo-inc/camofox-browser)
REST service.  **Scrapling** is a second *optional fallback* backend backed
by the external [Scrapling](https://github.com/D4Vinci/Scrapling) MCP
service — its niche is Cloudflare-protected pages (see
[Scrapling backend](scrapling.md)).

### Backend selection

```yaml
browser:
  primary_backend: botasaurus        # always the primary engine
  fallback_backends: []              # bounded, operator-configured set
  # To enable the optional fallbacks:
  #   fallback_backends: ["camofox", "scrapling"]   # tried in this order
```

When the primary backend fails with an **appropriate** error — a driver
crash, a navigation timeout, a blocked/challenge page, or a missing import —
the orchestrator tries each fallback backend **exactly once** (no retry
loop).  Failures that are *not* a browser problem (security/invalid-input
errors) are raised immediately and never trigger a fallback.  When every
backend fails, the **primary** backend's error is raised, preserving the
historical "browser failed" semantics and the original root cause.

The Camofox fallback only participates when it is listed in
`fallback_backends` **and** the top-level `camofox:` section is enabled;
the Scrapling fallback participates when it is listed **and** the
`SCRAPER_SCRAPLING_*` settings are enabled (see
[Scrapling backend](scrapling.md)).  When no fallback is configured, the
service behaves exactly as before (Botasaurus only).  The Camofox *service*
runs as a separate container (see
[Deployment](deployment.md#external-search-backends-searxng-camofox-4get-and-ddgs));
its client is configured in the top-level `camofox` section (see
[Camofox client](#camofox-client)).

### Observability

* Every scrape response's `metadata` carries `fetch_backend` — the name of
  the backend that actually produced the HTML (`botasaurus`, `camofox`, or
  `null` for HTTP-only fetches).  The same value is recorded in the cache
  entry so a cached hit reports the backend that fetched it.
* Bounded Prometheus counters are emitted with a `backend` label:
  `browser_backend_attempt_total{backend}`,
  `browser_backend_success_total{backend}`,
  `browser_backend_error_total{backend}`, and
  `browser_backend_fallback_total{backend}`.  The label set is limited to the
  operator-configured backend names — it never grows from user input.

### Request modes (unchanged)

`mode` remains `http`, `browser`, or `auto` and is the primary
user-facing control, exactly as before.  `auto` still prefers HTTP and
escalates to the browser backend(s) only when the HTTP result looks blocked
or the HTTP fetch fails.  Backend selection is otherwise *server*
configuration — with one exception: browser-mode requests may name a
configured backend explicitly via `browser_backend`
(`botasaurus` | `camofox` | `scrapling`, ticket #184).  An unconfigured
backend is a validation error, never a silent downgrade, and the choice is
folded into the cache key.

## Camofox client

The top-level `camofox` section configures the reusable HTTP client for the
**external** Camofox browser service.  It is shared by three consumers: the
Camofox search provider, the optional browser fallback, and the interactive
`/v1/browser` API.  Nothing browser-related is ever launched inside this
process — the client only talks to the external service over HTTP.

```yaml
camofox:
  enabled: false          # master switch (client built only when true)
  base_url: null          # e.g. http://camofox:9377
  timeout_seconds: 60     # per-request timeout (1-3600 s)
  access_key: null        # e.g. ${CAMOFOX_ACCESS_KEY}  — never a literal
  api_key: null           # e.g. ${CAMOFOX_API_KEY}    — never a literal
  user_id_prefix: scrapping-service
```

Environment overrides: `SCRAPER_CAMOFOX_ENABLED`, `SCRAPER_CAMOFOX_BASE_URL`,
`SCRAPER_CAMOFOX_TIMEOUT_SECONDS`, `SCRAPER_CAMOFOX_ACCESS_KEY`,
`SCRAPER_CAMOFOX_API_KEY`, `SCRAPER_CAMOFOX_USER_ID_PREFIX`.

**Secrets** — `access_key` / `api_key` must come from the environment (the
`${VAR}` form or the direct `SCRAPER_CAMOFOX_*` overrides).  Never put
literal key values in the config file.  An unexpanded `${VAR}` placeholder
(variable not set) is treated as *unset* with a startup warning and is never
sent on the wire.  Keys are excluded from all serialization and masked in
`repr()`.

**Session limits** are set by the consumers, not the client: the
interactive API (`agent_browser.max_sessions` / `max_tabs_per_session`)
and the scraper's own concurrency/pool settings bound fallback usage.

Deployment of the external Camofox service (networking, health, degraded
behavior, secrets handling) is documented in
[Deployment](deployment.md#external-search-backends-searxng-camofox-4get-and-ddgs).

## Scrapling client

The optional **Scrapling** backend (external MCP service, Cloudflare-capable
fallback) is configured through flat environment-backed settings with the
`SCRAPER_SCRAPLING_` prefix — there is no YAML section:

| Setting | Env var | Default | Purpose |
| --- | --- | --- | --- |
| `scrapling_enabled` | `SCRAPER_SCRAPLING_ENABLED` | `false` | Master switch |
| `scrapling_base_url` | `SCRAPER_SCRAPLING_BASE_URL` | — | e.g. `http://scrapling:8000` |
| `scrapling_auth_token` | `SCRAPER_SCRAPLING_AUTH_TOKEN` | — | Bearer token (**secret — env only**) |
| `scrapling_timeout_seconds` | `SCRAPER_SCRAPLING_TIMEOUT_SECONDS` | `120` | Client request timeout (1–3600 s) |
| `scrapling_page_timeout_ms` | `SCRAPER_SCRAPLING_PAGE_TIMEOUT_MS` | `30000` | Default page timeout (1000–300000 ms) |
| `scrapling_solve_cloudflare` | `SCRAPER_SCRAPLING_SOLVE_CLOUDFLARE` | `false` | Enable Cloudflare solving by default |
| `scrapling_max_concurrency` | `SCRAPER_SCRAPLING_MAX_CONCURRENCY` | `5` | Client connection pool size (1–100) |

`base_url` is required when enabled.  Like the Camofox keys, the auth token
must come from the environment (never a literal config value); an
unexpanded `${VAR}` placeholder is treated as *unset* with a warning, and
the token is excluded from serialization and masked in `repr()`.  The full
integration (protocol, option mapping, deployment, health) is documented in
[Scrapling backend](scrapling.md).

## MCP adapter

The standalone MCP adapter (`app/mcp`) is configured **only through
environment variables** — it has no YAML section and never writes config.
It runs as a separate process (or container target) in front of a
deployed service.

| Variable | Alias | Required | Default | Purpose |
| --- | --- | --- | --- | --- |
| `MCP_SCRAPPER_BASE_URL` | `MCP_SCRAPER_BASE_URL` | **yes** | — | Service root, e.g. `http://localhost:8080` (no trailing slash). |
| `MCP_SCRAPPER_API_KEY` | `MCP_SCRAPER_API_KEY` | if the service needs one | — | Bearer key for the service. `SCRAPER_API_KEY` is honored as a pass-through. Never serialized. |
| `MCP_SCRAPPER_TIMEOUT_SECONDS` | `MCP_SCRAPER_TIMEOUT_SECONDS` | no | `180` | Outbound request timeout; must exceed the service's browser-mode timeout. |
| `MCP_SCRAPPER_MAX_OUTPUT_CHARS` | `MCP_SCRAPER_MAX_OUTPUT_CHARS` | no | `200000` | Per-result truncation cap. |

Streamable-HTTP mode (`scrapping-service-mcp-http`) additionally accepts:

| Variable | Required | Purpose |
| --- | --- | --- |
| `MCP_AUTH_TOKEN` | no | Bearer token guarding the adapter's own `/mcp` endpoint. |
| `MCP_HTTP_PORT` | no | Bind port (default `8090`). |

The adapter fails at startup (exit 2, actionable message on stderr) when
`MCP_SCRAPPER_BASE_URL` is missing or invalid — it never starts pointing at
nothing.
