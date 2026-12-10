"""Background keep-alive for the Camofox browser.

Camofox starts its browser **lazily** (on first tab creation) and lets it go
cold when idle: the first camofox search/scrape then pays a multi-second
cold start, and the deep health probe reports the provider unavailable.

:class:`CamofoxKeepaliveService` keeps one dedicated tab alive in its own
session and pings it periodically (a navigate is a real browser operation,
which resets Camofox's idle timer).  The tab is created without a URL (Camofox
opens ``about:blank`` itself — an explicit ``about:blank`` is rejected) and
each ping navigates to the Camofox service's own ``/health`` endpoint, so the
warm-up traffic never leaves the machine.  If the tab vanished upstream it is
recreated on the next tick.  Ping failures are logged and retried — they
never crash the application.

Enabled when ``camofox.keepalive_interval_seconds`` is greater than ``0``
(``0`` — the default — disables it).  Started during FastAPI startup, stopped
on shutdown.
"""

from __future__ import annotations

import asyncio
import logging

from app.camofox.client import CamofoxClient
from app.camofox.session import CamofoxSession
from app.camofox.types import CamofoxTab

logger = logging.getLogger("scraper-api.camofox.keepalive")

_KEEPALIVE_SESSION_NAME = "keepalive"
_KEEPALIVE_PING_PATH = "/health"


class CamofoxKeepaliveService:
    """Periodic ping loop that keeps the Camofox browser warm.

    Usage::

        service = CamofoxKeepaliveService(client, interval_seconds=300)
        await service.start()   # starts the asyncio task (no HTTP yet)
        ...
        await service.stop()    # cancels the loop, closes the tab/session
    """

    def __init__(self, client: CamofoxClient, interval_seconds: float) -> None:
        self._client = client
        self._interval_seconds = interval_seconds
        self._task: asyncio.Task | None = None
        self._stopped = asyncio.Event()
        self._session: CamofoxSession | None = None
        self._tab: CamofoxTab | None = None

    # ------------------------------------------------------------------ public

    @property
    def is_running(self) -> bool:
        """Return ``True`` if the keep-alive loop is currently active."""
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        """Start the keep-alive loop.

        No HTTP request is made here — the session and tab are created lazily
        on the first tick so a Camofox outage at startup is never fatal.
        Logs a warning (and ignores) a duplicate start.
        """
        if self.is_running:
            logger.warning("Camofox keep-alive is already running — ignoring duplicate start")
            return
        self._stopped.clear()
        self._task = asyncio.create_task(self._run_loop())
        logger.info(
            "Camofox keep-alive started (interval=%ss)",
            self._interval_seconds,
        )

    async def stop(self) -> None:
        """Stop the loop gracefully and release the keep-alive tab/session."""
        if self._task is not None:
            self._stopped.set()
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        await self._release_tab_and_session()
        logger.info("Camofox keep-alive stopped")

    # --------------------------------------------------------------- internal

    async def _run_loop(self) -> None:
        """Ping immediately, then every ``interval_seconds`` until stopped."""
        while not self._stopped.is_set():
            await self._ensure_tab_and_ping()
            try:
                await asyncio.wait_for(
                    self._stopped.wait(),
                    timeout=self._interval_seconds,
                )
                break  # Stop signal received.
            except TimeoutError:
                continue  # Interval elapsed, ping again.

    async def _ensure_tab_and_ping(self) -> None:
        """Create the session/tab if needed, then navigate the tab as a ping.

        A navigate is a real browser operation and resets Camofox's idle
        timer.  Camofox rejects an explicit ``about:blank`` (both on tab
        creation and navigation), so the ping targets the service's own
        ``/health`` endpoint.  Any failure (tab gone upstream, service
        restarting, network blip) is logged and retried on the next tick.
        """
        try:
            ping_url = f"{self._client.base_url.rstrip('/')}{_KEEPALIVE_PING_PATH}"
            if self._session is None:
                self._session = self._client.create_session(name=_KEEPALIVE_SESSION_NAME)
            if self._tab is not None and self._session is not None:
                await self._client.navigate(self._session, self._tab, url=ping_url)
                return
            if self._session is not None:
                # url=None: Camofox opens about:blank by default.
                self._tab = await self._client.create_tab(self._session, url=None)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - keep-alive must never crash the app
            logger.warning("Camofox keep-alive ping failed (will retry): %s", exc)
            self._tab = None  # Drop a stale tab; recreate on the next tick.

    async def _release_tab_and_session(self) -> None:
        """Close the keep-alive tab and session upstream (best effort)."""
        if self._session is None:
            return
        if self._tab is not None:
            try:
                await self._client.close_tab(self._session, self._tab)
            except Exception:  # noqa: BLE001 - shutdown must never raise
                logger.warning("Camofox keep-alive: failed to close tab", exc_info=True)
        try:
            await self._client.close_session(self._session)
        except Exception:  # noqa: BLE001 - shutdown must never raise
            logger.warning("Camofox keep-alive: failed to close session", exc_info=True)
        self._session = None
        self._tab = None
