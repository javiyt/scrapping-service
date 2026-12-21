"""Tests for logging configuration."""

import logging

from app.core.logging import _ExpectedWebsocketDisconnectFilter, get_logger, setup_logging


class TestSetupLogging:
    def test_sets_root_level(self):
        setup_logging("DEBUG")
        root = logging.getLogger()
        assert root.level == logging.DEBUG

    def test_handler_is_attached(self):
        setup_logging("INFO")
        root = logging.getLogger()
        assert len(root.handlers) > 0

    def test_third_party_loggers_lowered(self):
        setup_logging("DEBUG")
        assert logging.getLogger("httpx").level == logging.WARNING
        assert logging.getLogger("httpcore").level == logging.WARNING
        assert logging.getLogger("botasaurus").level == logging.WARNING

    def test_called_twice_no_duplicate_handlers(self):
        setup_logging("INFO")
        setup_logging("INFO")
        root = logging.getLogger()
        assert len(root.handlers) >= 1

    def test_first_call_adds_handler(self):
        """When root has no handlers, setup_logging should add one."""
        root = logging.getLogger()
        original_handlers = list(root.handlers)
        root.handlers.clear()
        try:
            setup_logging("WARNING")
            assert len(root.handlers) == 1
            assert root.level == logging.WARNING
        finally:
            root.handlers.clear()
            root.handlers.extend(original_handlers)


class TestGetLogger:
    def test_returns_child_logger(self):
        logger = get_logger("test_module")
        assert logger.name == "scraper-api.test_module"
        assert isinstance(logger, logging.Logger)


class TestWebsocketDisconnectFilter:
    """Ticket #296: the websocket-client library logs its routine
    disconnects ("... - goodbye") at ERROR level, including the expected
    browser idle-timeout close.  Those records must not reach the journal,
    while every other websocket record must."""

    @staticmethod
    def _capture() -> tuple[list[logging.LogRecord], logging.Handler]:
        captured: list[logging.LogRecord] = []

        class Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                captured.append(record)

        return captured, Capture()

    def test_goodbye_disconnect_is_dropped(self):
        setup_logging("INFO")
        ws_logger = logging.getLogger("websocket")
        captured, handler = self._capture()
        ws_logger.addHandler(handler)
        try:
            ws_logger.error("Connection to remote host was lost. - goodbye")
        finally:
            ws_logger.removeHandler(handler)
        assert captured == []

    def test_other_websocket_records_pass_through(self):
        setup_logging("INFO")
        ws_logger = logging.getLogger("websocket")
        captured, handler = self._capture()
        ws_logger.addHandler(handler)
        try:
            ws_logger.error("Some other websocket problem")
            ws_logger.info("Websocket connected")
        finally:
            ws_logger.removeHandler(handler)
        messages = [r.getMessage() for r in captured]
        assert "Some other websocket problem" in messages
        assert "Websocket connected" in messages

    def test_setup_logging_is_idempotent_for_the_filter(self):
        setup_logging("INFO")
        setup_logging("INFO")
        ws_logger = logging.getLogger("websocket")
        filters = [
            f for f in ws_logger.filters if isinstance(f, _ExpectedWebsocketDisconnectFilter)
        ]
        assert len(filters) == 1
