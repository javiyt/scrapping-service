# ADR 0002: Cache Backends

## Context

The service caches three kinds of data in a single SQLite file (`data/scraper-cache.db`,
`SqliteCache` in `app/cache/sqlite_cache.py`):

- **Scrape entries** (`/v1/scrape` HTML/JSON/Markdown, capped by
  `cache_max_html_size_mb`, default 10 MB)
- **Search entries** (`/v1/search` results, per-provider JSON)
- **Transcript entries** (`/v1/transcript` subtitle/transcript payloads)

plus a separate, *non-TTL* concern: `CrawlStore`, which persists crawler job
state (save/load/list) in the same SQLite file.

The current `SqliteCache` surface that any backend must reproduce:

| Area | Methods |
|------|---------|
| Scrape cache | `get`, `set`, `exists`, `is_expired`, `delete`, `delete_by_url`, `purge(domain)`, `stats` |
| Search cache | `get_search_entry`, `set_search_entry`, `delete_search_entry`, `purge_search`, `search_stats` |
| Transcript cache | `get_transcript_entry`, `set_transcript_entry`, `delete_transcript_entry`, `purge_transcript`, `transcript_stats` |
| Maintenance | `cleanup_expired`, `cleanup_by_max_entries`, `cleanup_by_max_size` (× 3 domains), `cleanup`, `vacuum` |

Constraints that shape the evaluation:

1. **Large values.** Cached HTML can reach 10 MB (`cache_max_html_size_mb`).
2. **Selective purge.** `purge(domain)` and per-domain stats require some way to
   find the keys belonging to a domain (today: SQL `LIKE` on the stored URL).
3. **Synchronous today, async tomorrow.** `SqliteCache` is fully synchronous and
   is called directly from `async def` FastAPI handlers, so every cache access
   already blocks the event loop for the duration of a local file-DB query
   (typically sub-millisecond). The background `CacheMaintenanceService` is an
   asyncio task.
4. **Single-replica deployments are the norm** (quadlet on one host), but the
   roadmap contemplates running replicas behind a load balancer.

## Candidates considered

| Backend | Shared across replicas | Persistence | Native TTL | Atomic ops | `purge(domain)` support | Max value size | Operational cost | Python client (sync/async) |
|---------|------------------------|-------------|------------|------------|-------------------------|----------------|------------------|----------------------------|
| **SQLite (current)** | No (single file) | Yes | Manual (`expires_at` column + cleanup) | Single-writer transactions | SQL `LIKE` on URL | None practical (file size) | Zero (embedded) | stdlib `sqlite3` (sync) |
| **Redis / Valkey** | Yes (server) | Optional (RDB/AOF; eviction can drop entries) | Yes (`SET EX`, automatic eviction) | Yes (`SET NX`, `INCR`, `MULTI`, Lua) | `SCAN` + domain index (SET) or key-prefix convention | 512 MB per value (protocol limit) | One extra container/daemon | `redis-py` and `valkey-py`, both MIT, both with asyncio clients |
| **PostgreSQL** | Yes (server) | Yes | No (needs `expires_at` + cleanup job) | Yes | SQL `LIKE`/index | No hard limit (TOAST) | Only worth it if a DB already exists | `psycopg`/`asyncpg` (sync/async) |
| **In-memory (TTL + LRU)** | No (per-process) | No (lost on restart) | Manual check on read + eviction | Process-local locks | Iterate dict (fine at this scale) | RAM-bound | Zero (stdlib) | stdlib (`dict`, `OrderedDict`, `asyncio`) |
| **Memcached** | Yes (server) | No | Yes (`set ex`) | CAS only | **No key scanning** — cannot find a domain's keys | **1 MB per value** (fits neither the 10 MB HTML cap nor large search payloads) | One extra daemon | `aiomcache`/`pymemcache` (sync/async) |
| **Disk/filesystem (`diskcache`)** | No (local dir) | Yes | Yes | File locks | Directory scan by key convention | Disk-bound | Zero (embedded) | stdlib-based (sync) |
| **Object storage (S3/MinIO)** | Yes (server) | Yes | Manual (metadata + lifecycle) | Conditional writes | List + prefix | Up to 5 TB | One extra service | boto3/aioboto3 (sync/async) |
| **Tiered (L1 memory + L2 Redis)** | L2 yes | Via L2 | Via L2 | Via L2 | Via L2 | Via L2 | Redis + client-side coherence logic | composite |

Client facts verified upstream (December 2026):

- [`redis-py`](https://github.com/redis/redis-py) — latest 8.2.0, MIT, supports
  Redis 7.2 and later, RESP3 by default with automatic RESP2 fallback, asyncio
  client in `redis.asyncio`.
- [`valkey-py`](https://github.com/valkey-io/valkey-py) — latest 6.2.0, MIT, a
  fork of redis-py targeting Valkey servers (Redis-protocol compatible), with
  the same asyncio ergonomics.
- Valkey is wire-compatible with the Redis protocol, so **one client library is
  sufficient for both servers**; see the Decision.

## Evaluation against the current cache surface

- **Memcached is disqualified on two hard limits**: the 1 MB per-value cap is
  below the default 10 MB HTML ceiling, and the lack of any key-scanning
  primitive makes `purge(domain)` and per-domain `stats` impossible without
  maintaining a secondary domain→keys index that is itself unscalable and
  lossy (no persistence).
- **Object storage** adds latency (tens of ms per object) and cost for
  payloads that are at most 10 MB; the write latency would dominate the very
  fetches it is supposed to save. Only interesting for pathological payloads,
  which the service rejects instead.
- **Disk/filesystem (`diskcache`)** duplicates exactly what SQLite already does
  well: embedded, persistent, transactional, single-file. It would add a
  dependency and a second storage format without removing any capability
  (its TTL/eviction features mirror the existing cleanup logic).
- **PostgreSQL** only pays off when a deployment *already* runs a managed
  PostgreSQL. This service does not depend on any database today, and taking on
  "must run a database" would reverse the project's zero-infrastructure default.
  No native TTL means every backend feature would still have to be implemented
  manually (cleanup jobs, expiry checks) — the same work as every other backend
  minus the benefits.
- **Redis/Valkey** is the only candidate that is simultaneously: shared across
  replicas, natively expiring (so `cleanup_expired*` degenerates to a no-op),
  able to store 10 MB values comfortably, and provideable as a single extra
  quadlet container on the same host network. `purge(domain)` maps to a
  domain→key index maintained with `SADD`/`SREM` plus `SCAN` as a safety net.
- **In-memory (TTL + LRU)** needs no server at all and is a natural fit for
  dev, tests, CI and single-replica ephemeral containers where losing the cache
  on restart is acceptable and zero dependencies are valued.

## Decision

1. **Introduce a `CacheBackend` contract and a factory driven by the
   `cache_backend` setting** (issue #163). The setting already exists in
   `Settings` (`cache_backend: str = "sqlite"`); the factory maps
   `sqlite | memory | redis` to concrete backends and fails fast on unknown
   values.
2. **Implement Redis/Valkey first** (issue #164), as the production-oriented
   shared backend. Implementation detail: use **`redis-py`** (MIT,
   `redis.asyncio`) against *both* Redis and Valkey servers — Valkey is
   wire-compatible and redis-py's automatic RESP2 fallback covers Valkey < 8.
   A `valkey-py` swap is a dependency change, not a code change, if a
   deployment prefers the Valkey-branded client.
3. **Implement in-memory (TTL + LRU) second** (issue #165), as the
   zero-dependency backend for dev/tests/ephemeral deployments.
4. **Defer PostgreSQL** (issue #166 stays open, out of the immediate
   milestone): revisit only when a deployment actually runs PostgreSQL and
   asks for it. It is strictly more manual work than Redis with no
   TTL advantage.
5. **Defer tiered L1+L2** (issue #167 stays open): only worth it if measured
   Redis round-trip latency (sub-millisecond on a host network) becomes a
   bottleneck. The in-memory backend (#165) is the manual approximation of L1
   until then.
6. **Do not pursue** Memcached, disk/filesystem and object-storage backends;
   they were evaluated above and rejected.

Implementation order for the milestone: **#163 (contract) → #164 (Redis/Valkey)
→ #165 (memory) → #168 (metrics, health, docs, e2e)**. #166/#167 remain open
but deferred.

### Sync vs async contract (revised during #163 implementation)

> **Revision (issue #163, implemented):** the contract shipped as a
> **synchronous** `typing.Protocol` (`app/cache/contract.py`). Its scope is
> exactly the `SqliteCache` surface the ticket lists (TTL expiry,
> stale-if-error, overwrite, namespace isolation, purge-by-domain, stats,
> max entry size); making `SqliteCache` itself async would rewrite every
> existing call site and test without changing behavior, which the ticket
> explicitly rules out ("No behavior change"). The async target state below
> is preserved as the *reference end state*: if the sync `redis-py` client
> proves insufficient in #164 (event-loop blocking on large values), the
> migration is an additive seam — a thin async facade — decided at that
> point, not a rewrite of all call sites.

The reference end state would be an **async** contract (`async def get/set/purge/...`):

- The call sites (FastAPI handlers, the asyncio `CacheMaintenanceService`) are
  already async, so an async contract costs nothing at the boundaries.
- A **sync** contract would force every network-based backend to be wrapped in
  `asyncio.to_thread`, paying a thread-pool hop per cache access and adding
  subtle pool-saturation failure modes (the default executor is shared and
  bounded; a slow Redis would stall unrelated `to_thread` work such as
  transcript extraction).
- With an async contract, the Redis backend uses `redis.asyncio` natively —
  no blocking, no threads — while the SQLite and memory backends keep their
  in-process implementations and simply become awaitables (local SQLite I/O
  remains a few hundred microseconds and is *not* moved to a thread pool; if
  event-loop latency from large-value SQLite writes ever matters, that is a
  focused, backend-local change).

Consequences for event-loop blocking, stated explicitly:

- Today's sync `SqliteCache` calls already block the loop briefly; the async
  contract preserves that behavior for the default backend while making it
  impossible for network backends to introduce the same problem.
- `CrawlStore` (crawler job state) is **not** part of the cache contract and
  stays on SQLite regardless of `cache_backend`; it is durable application
  state, not a TTL cache, and mixing the two would force every cache backend to
  grow a durable key-value tier.

## Alternatives considered

- **A sync contract with `to_thread` wrapping** — rejected above (shared
  executor saturation, per-call overhead).
- **Multiple Redis clients (redis-py + valkey-py) behind a protocol switch** —
  rejected as unnecessary duplication; the wire protocol is identical.
- **RedisJSON / RediSearch modules** for domain indexing — rejected; the
  deployment targets plain `valkey/valkey` / `redis` images without modules,
  and a plain SET index covers `purge(domain)`.
- **Honoring `cache_backend` for `CrawlStore` too** — rejected; see above.

## References

- Issue #162 (this ADR), #163 (contract + factory — shipped as a sync
  protocol, see revision above) and the Cache Backends milestone (#163–#168).
- `app/cache/contract.py` (the shipped contract), `app/cache/factory.py`
  (backend selection), `app/cache/sqlite_cache.py` (reference implementation),
  `app/cache/crawl_store.py` (out of scope), `app/cache/maintenance.py`
  (background cleanup).
- [redis-py](https://github.com/redis/redis-py) (v8.2.0, MIT),
  [valkey-py](https://github.com/valkey-io/valkey-py) (v6.2.0, MIT).
- ADR 0001: Plugin Model (same decision-recording process).