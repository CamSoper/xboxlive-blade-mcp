"""Origin bearer-auth middleware (XBOX_MCP_API_TOKEN)."""

from __future__ import annotations

import pytest
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from xboxlive_blade_mcp import auth


@pytest.fixture(autouse=True)
def _reset_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth, "_BEARER_CHECKED", False)
    monkeypatch.setattr(auth, "_BEARER_TOKEN", None)


def _client() -> TestClient:
    app = Starlette(routes=[Route("/mcp", lambda r: PlainTextResponse("ok"))])
    app.add_middleware(auth.BearerAuthMiddleware)
    return TestClient(app)


def test_no_token_configured_lets_requests_through() -> None:
    assert _client().get("/mcp").status_code == 200


def test_token_required_when_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XBOX_MCP_API_TOKEN", "s3cret")
    c = _client()
    assert c.get("/mcp").status_code == 401
    assert c.get("/mcp", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert c.get("/mcp", headers={"Authorization": "Basic s3cret"}).status_code == 401
    r = c.get("/mcp", headers={"Authorization": "Bearer s3cret"})
    assert r.status_code == 200 and r.text == "ok"


def test_blank_token_means_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XBOX_MCP_API_TOKEN", "   ")
    assert _client().get("/mcp").status_code == 200
