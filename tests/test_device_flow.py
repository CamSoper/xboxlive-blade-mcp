"""Device-code sign-in: start, every poll outcome, and the server tools around it."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from xboxlive_blade_mcp import server, token_store
from xboxlive_blade_mcp.token_store import DeviceFlow, RefreshError


def _tok() -> dict:
    return {
        "token_type": "bearer",
        "expires_in": 3600,
        "scope": "Xboxlive.signin Xboxlive.offline_access",
        "access_token": "at",
        "refresh_token": "rt-device",
        "user_id": "u1",
    }


@pytest.fixture()
def store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    path = tmp_path / "tokens.json"
    monkeypatch.setenv("XBOX_CLIENT_ID", "cid")
    monkeypatch.setenv("XBOX_TOKEN_PATH", str(path))
    return path


def _respond(monkeypatch: pytest.MonkeyPatch, *responses: httpx.Response) -> list[dict]:
    sent: list[dict] = []
    queue = list(responses)

    def fake_post(url: str, data: dict, timeout: int) -> httpx.Response:
        sent.append(dict(data, _url=url))
        return queue.pop(0)

    monkeypatch.setattr(token_store.httpx, "post", fake_post)
    return sent


def _flow(**kw: Any) -> DeviceFlow:
    defaults: dict[str, Any] = dict(
        user_code="ABCD-EFGH",
        verification_uri="https://www.microsoft.com/link",
        device_code="dc-secret",
        interval=5,
        expires_at=token_store.time.time() + 900,
    )
    defaults.update(kw)
    return DeviceFlow(**defaults)


def _err(error: str, status: int = 400) -> httpx.Response:
    return httpx.Response(status, json={"error": error})


class TestStart:
    def test_start_parses_response(self, store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sent = _respond(
            monkeypatch,
            httpx.Response(
                200,
                json={"user_code": "WXYZ", "device_code": "dc", "verification_uri": "https://x/link",
                      "interval": 3, "expires_in": 600},
            ),
        )
        flow = DeviceFlow.start()
        assert (flow.user_code, flow.device_code, flow.interval) == ("WXYZ", "dc", 3)
        assert flow.verification_uri == "https://x/link"
        assert sent[0]["_url"] == token_store.DEVICE_CODE_URL
        assert sent[0]["response_type"] == "device_code"
        assert "dc" not in repr(flow), "device code must not show up in logs/reprs"

    def test_start_defaults(self, store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _respond(monkeypatch, httpx.Response(200, json={"user_code": "W", "device_code": "d"}))
        flow = DeviceFlow.start()
        assert flow.verification_uri == "https://www.microsoft.com/link"
        assert flow.interval == 5

    def test_start_public_client_hint(self, store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _respond(monkeypatch, httpx.Response(400, text="The client is not a mobile client"))
        with pytest.raises(RefreshError, match="Allow public client flows"):
            DeviceFlow.start()

    def test_start_other_error(self, store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _respond(monkeypatch, httpx.Response(500, text="oops"))
        with pytest.raises(RefreshError, match="500"):
            DeviceFlow.start()


class TestPoll:
    def test_success_saves_tokens(self, store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        sent = _respond(monkeypatch, httpx.Response(200, json=_tok()))
        flow = _flow()
        assert flow.poll_once() == "done"
        assert json.loads(store.read_text())["refresh_token"] == "rt-device"
        assert sent[0]["grant_type"] == token_store.DEVICE_GRANT
        assert sent[0]["device_code"] == "dc-secret"

    def test_pending(self, store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _respond(monkeypatch, _err("authorization_pending"))
        flow = _flow()
        assert flow.poll_once() == "pending"
        assert not store.exists()

    def test_slow_down_backs_off(self, store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _respond(monkeypatch, _err("slow_down"))
        flow = _flow()
        assert flow.poll_once() == "pending"
        assert flow.interval == 10

    @pytest.mark.parametrize(
        ("error", "status"),
        [("expired_token", "expired"), ("authorization_declined", "failed"),
         ("bad_verification_code", "failed"), ("invalid_grant", "failed")],
    )
    def test_terminal_errors(self, store: Path, monkeypatch: pytest.MonkeyPatch, error: str, status: str) -> None:
        _respond(monkeypatch, _err(error))
        flow = _flow()
        assert flow.poll_once() == status
        assert error in flow.detail
        assert not store.exists()

    def test_non_json_error_fails(self, store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _respond(monkeypatch, httpx.Response(502, text="<html>bad gateway</html>"))
        flow = _flow()
        assert flow.poll_once() == "failed"
        assert "502" in flow.detail

    def test_expired_by_clock_makes_no_request(self, store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _respond(monkeypatch)  # any request would pop from an empty queue
        flow = _flow(expires_at=token_store.time.time() - 1)
        assert flow.poll_once() == "expired"

    def test_finished_flow_does_not_poll_again(self, store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _respond(monkeypatch)
        flow = _flow(status="done")
        assert flow.poll_once() == "done"

    def test_wait_sleeps_between_polls(self, store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _respond(monkeypatch, _err("authorization_pending"), _err("slow_down"), httpx.Response(200, json=_tok()))
        sleeps: list[float] = []
        monkeypatch.setattr(token_store.time, "sleep", sleeps.append)
        assert _flow().wait() == "done"
        assert sleeps == [5, 10]


class TestServerTools:
    async def test_auth_start_and_status(self, store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        flow = _flow()
        monkeypatch.setattr(DeviceFlow, "start", classmethod(lambda cls: flow))
        monkeypatch.setattr(DeviceFlow, "run_in_background", lambda self: None)
        out = await server.xbox_auth_start()
        assert "ABCD-EFGH" in out and "microsoft.com/link" in out
        assert "dc-secret" not in out

        out = await server.xbox_auth_status()
        assert "sign-in: pending" in out and "token: none" in out

        resets: list[bool] = []

        class FakeClient:
            async def reset_auth(self) -> None:
                resets.append(True)

        monkeypatch.setattr(server, "_get_client", lambda: FakeClient())
        flow.status = "done"
        store.write_text(json.dumps(_tok()))
        out = await server.xbox_auth_status()
        assert "sign-in: done" in out and "token_age_hours=" in out
        assert resets == [True], "a finished sign-in must make the client reload tokens.json"

    async def test_auth_start_error(self, store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        def boom(cls: type) -> DeviceFlow:
            raise RefreshError("400 nope")

        monkeypatch.setattr(DeviceFlow, "start", classmethod(boom))
        assert (await server.xbox_auth_start()).startswith("Error: could not start sign-in")
