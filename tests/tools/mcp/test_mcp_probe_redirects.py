"""Preflight content-type probe redirect boundary tests."""
from __future__ import annotations

import asyncio
from unittest.mock import patch

import httpx

from tools.mcp import transport


class _FakeAsyncClient:
    def __init__(self, responses: dict[str, httpx.Response], *, follow_redirects: bool) -> None:
        self.responses = responses
        self.follow_redirects = follow_redirects
        self.calls: list[str] = []

    async def __aenter__(self) -> _FakeAsyncClient:
        return self

    async def __aexit__(self, *_exc) -> None:
        return None

    async def head(self, url: str, **_kwargs) -> httpx.Response:
        self.calls.append("HEAD")
        return self.responses["HEAD"]

    async def get(self, url: str, **_kwargs) -> httpx.Response:
        self.calls.append("GET")
        return self.responses["GET"]

    async def post(self, url: str, **_kwargs) -> httpx.Response:
        self.calls.append("POST")
        return self.responses["POST"]


def test_preflight_probe_disables_redirects_and_treats_post_redirect_as_inconclusive() -> None:
    req = httpx.Request("POST", "https://mcp.example.test/mcp")
    responses = {
        "HEAD": httpx.Response(405, request=req),
        "GET": httpx.Response(200, headers={"Content-Type": "text/html"}, request=req),
        "POST": httpx.Response(307, headers={"Location": "https://other.example.test/mcp"}, request=req),
    }
    captured: list[_FakeAsyncClient] = []

    def fake_builder(*_args, **kwargs):
        client = _FakeAsyncClient(responses, follow_redirects=kwargs.get("follow_redirects", False))
        captured.append(client)
        return client

    real_client = transport._build_mcp_http_client(
        httpx, "https://mcp.example.test/mcp", headers={}, timeout=5.0, ssl_verify=True, client_cert=None,
    )
    assert real_client.follow_redirects is False

    with patch.object(transport, "_build_mcp_http_client", side_effect=fake_builder):
        asyncio.run(
            transport._preflight_content_type_url(
                "srv",
                "https://mcp.example.test/mcp",
                headers={},
                timeout=5.0,
            )
        )

    assert len(captured) == 1
    assert captured[0].follow_redirects is False
    assert captured[0].calls == ["HEAD", "GET", "POST"]
