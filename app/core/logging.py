"""Application logging configuration."""

import logging
import sys


class _ExpectedWebsocketDisconnectFilter(logging.Filter):
    """Drop the websocket-client library's routine disconnect notices.

    ``websocket-client`` (used by botasaurus) logs
    ``Connection to remote host was lost. - goodbye`` at ERROR level every
    time the browser websocket closes — including the routine idle-timeout
    close, which is expected behaviour.  On 2026-12-20 those records
    produced 90 journal ERROR lines that looked like connection failures
    but were benign (each coincided exactly with "Closed browser driver:
    browser idle timeout reached").  Every other websocket record passes
    through untouched — the logger is not blanket-suppressed.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        return not record.getMessage().endswith(" - goodbye")


def setup_logging(level: str = "INFO") -> None:
    """Configure the root logger with structured output.

    Args:
        level: One of ``DEBUG``, ``INFO``, ``WARNING``, ``ERROR``, ``CRITICAL``.
    """
    fmt = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
    )

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(fmt)

    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    # Avoid duplicate handlers when reloading.
    if not root.handlers:
        root.addHandler(handler)
    else:
        root.handlers = [handler]

    # Keep third-party loggers at a reasonable level.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("botasaurus").setLevel(logging.WARNING)

    # Drop the websocket-client library's routine disconnect notices
    # (see _ExpectedWebsocketDisconnectFilter).  Idempotent: replace any
    # previously installed instance of the filter.
    ws_logger = logging.getLogger("websocket")
    ws_logger.filters = [
        f for f in ws_logger.filters if not isinstance(f, _ExpectedWebsocketDisconnectFilter)
    ]
    ws_logger.addFilter(_ExpectedWebsocketDisconnectFilter())


def get_logger(name: str) -> logging.Logger:
    """Return a child logger under the *scraper-api* namespace."""
    return logging.getLogger(f"scraper-api.{name}")
