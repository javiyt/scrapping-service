"""Tests for the IPv4 connect fallback in :class:`HttpFetcher` (ticket #294).

On hosts with broken IPv6 egress, httpx dies on the AAAA connect attempt
without happy-eyeballing.  The fetcher must retry once pinned to an IPv4
address (with the original ``Host`` header and ``sni_hostname`` extension)
before surfacing the original error.

All tests run **without** external network access — ``httpx.AsyncClient``
and ``socket.getaddrinfo`` are mocked.
"""

from __future__ import annotations

import socket
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.core.errors import HttpError, TimeoutError
from app.scraper.http_fetcher import HttpFetcher

# ====================================================================== helpers


def _mock_response(url: str = "https://example.com") -> MagicMock:
    response = MagicMock(spec=httpx.Response)
    response.text = "<html>ok</html>"
    response.status_code = 200
    response.url = httpx.URL(url)
    response.headers = {"content-type": "text/html"}
    response.content = b"<html>ok</html>"
    return response


def _mock_client() -> AsyncMock:
    client = AsyncMock()
    client.__aenter__.return_value = client
    client.get = AsyncMock()
    client.build_request = MagicMock()
    client.build_request.return_value = MagicMock(spec=httpx.Request)
    client.send = AsyncMock()
    return client


_IPV4_INFOS = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]


# ====================================================================== fallback


class TestIpv4ConnectFallback:
    @pytest.mark.asyncio
    async def test_connect_timeout_retries_over_ipv4(self) -> None:
        """A ConnectTimeout must trigger one IPv4-pinned retry that succeeds."""
        fetcher = HttpFetcher(timeout_seconds=10, max_concurrency=1)
        client = _mock_client()
        client.get = AsyncMock(side_effect=httpx.ConnectTimeout("connect timed out"))
        client.send = AsyncMock(return_value=_mock_response())

        with (
            patch("httpx.AsyncClient", return_value=client),
            patch("socket.getaddrinfo", return_value=_IPV4_INFOS) as mock_gai,
        ):
            result = await fetcher.fetch("https://example.com")

        assert result.html == "<html>ok</html>"
        assert result.status_code == 200

        # Resolution was pinned to AF_INET for the original host.
        mock_gai.assert_called_once()
        args = mock_gai.call_args.args
        assert args[0] == "example.com"
        assert args[2] == socket.AF_INET

        # The fallback request targets the IPv4 literal and preserves the
        # original hostname for the Host header and TLS SNI/verification.
        method, fallback_url = client.build_request.call_args.args
        assert method == "GET"
        assert fallback_url.host == "93.184.216.34"
        assert fallback_url.scheme == "https"
        build_kwargs = client.build_request.call_args.kwargs
        assert build_kwargs["headers"]["Host"] == "example.com"
        assert build_kwargs["extensions"] == {"sni_hostname": "example.com"}
        client.send.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_connect_error_retries_over_ipv4(self) -> None:
        """A ConnectError (e.g. IPv6 network unreachable) also falls back."""
        fetcher = HttpFetcher(timeout_seconds=10, max_concurrency=1)
        client = _mock_client()
        client.get = AsyncMock(side_effect=httpx.ConnectError("network unreachable"))
        client.send = AsyncMock(return_value=_mock_response())

        with (
            patch("httpx.AsyncClient", return_value=client),
            patch("socket.getaddrinfo", return_value=_IPV4_INFOS),
        ):
            result = await fetcher.fetch("https://example.com")

        assert result.html == "<html>ok</html>"
        client.send.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_no_a_record_raises_original_timeout(self) -> None:
        """Without an A record the original TimeoutError must surface."""
        fetcher = HttpFetcher(timeout_seconds=10, max_concurrency=1)
        client = _mock_client()
        client.get = AsyncMock(side_effect=httpx.ConnectTimeout("connect timed out"))

        with (
            patch("httpx.AsyncClient", return_value=client),
            patch("socket.getaddrinfo", return_value=[]),
        ):
            with pytest.raises(TimeoutError) as exc_info:
                await fetcher.fetch("https://example.com")

        assert "example.com" in str(exc_info.value)
        client.build_request.assert_not_called()
        client.send.assert_not_called()

    @pytest.mark.asyncio
    async def test_resolution_error_raises_original_timeout(self) -> None:
        """A getaddrinfo failure must not mask the original TimeoutError."""
        fetcher = HttpFetcher(timeout_seconds=10, max_concurrency=1)
        client = _mock_client()
        client.get = AsyncMock(side_effect=httpx.ConnectTimeout("connect timed out"))

        with (
            patch("httpx.AsyncClient", return_value=client),
            patch("socket.getaddrinfo", side_effect=socket.gaierror("dns failed")),
        ):
            with pytest.raises(TimeoutError):
                await fetcher.fetch("https://example.com")

        client.send.assert_not_called()

    @pytest.mark.asyncio
    async def test_fallback_failure_raises_original_timeout(self) -> None:
        """If the IPv4 retry also fails, the original TimeoutError surfaces."""
        fetcher = HttpFetcher(timeout_seconds=10, max_concurrency=1)
        client = _mock_client()
        client.get = AsyncMock(side_effect=httpx.ConnectTimeout("connect timed out"))
        client.send = AsyncMock(side_effect=httpx.ConnectTimeout("connect timed out"))

        with (
            patch("httpx.AsyncClient", return_value=client),
            patch("socket.getaddrinfo", return_value=_IPV4_INFOS),
        ):
            with pytest.raises(TimeoutError):
                await fetcher.fetch("https://example.com")

        client.send.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_fallback_connect_error_raises_original_http_error(self) -> None:
        """A failing ConnectError fallback surfaces the original HttpError."""
        fetcher = HttpFetcher(timeout_seconds=10, max_concurrency=1)
        client = _mock_client()
        client.get = AsyncMock(side_effect=httpx.ConnectError("network unreachable"))
        client.send = AsyncMock(side_effect=httpx.ConnectError("connection refused"))

        with (
            patch("httpx.AsyncClient", return_value=client),
            patch("socket.getaddrinfo", return_value=_IPV4_INFOS),
        ):
            with pytest.raises(HttpError):
                await fetcher.fetch("https://example.com")

        client.send.assert_awaited_once()


class TestNoFallbackForNonConnectFailures:
    @pytest.mark.asyncio
    async def test_read_timeout_does_not_fallback(self) -> None:
        """Read/write/pool timeouts happen post-connect — no IPv4 retry."""
        fetcher = HttpFetcher(timeout_seconds=10, max_concurrency=1)
        client = _mock_client()
        client.get = AsyncMock(side_effect=httpx.ReadTimeout("read timed out"))

        with (
            patch("httpx.AsyncClient", return_value=client),
            patch("socket.getaddrinfo", return_value=_IPV4_INFOS) as mock_gai,
        ):
            with pytest.raises(TimeoutError):
                await fetcher.fetch("https://example.com")

        mock_gai.assert_not_called()
        client.send.assert_not_called()

    @pytest.mark.asyncio
    async def test_successful_fetch_does_not_fallback(self) -> None:
        """A successful first attempt must not touch the resolver at all."""
        fetcher = HttpFetcher(timeout_seconds=10, max_concurrency=1)
        client = _mock_client()
        client.get = AsyncMock(return_value=_mock_response())

        with (
            patch("httpx.AsyncClient", return_value=client),
            patch("socket.getaddrinfo", return_value=_IPV4_INFOS) as mock_gai,
        ):
            result = await fetcher.fetch("https://example.com")

        assert result.html == "<html>ok</html>"
        mock_gai.assert_not_called()
        client.build_request.assert_not_called()
