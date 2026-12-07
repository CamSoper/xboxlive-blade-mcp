"""Keep-alive: interval parsing (XB-3), each refresh outcome, and the loop."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from xboxlive_blade_mcp import token_store
from xboxlive_blade_mcp.token_store import (
    DEFAULT_KEEPALIVE_SECONDS,
    MIN_KEEPALIVE_SECONDS,
    keepalive_interval,
    keepalive_once,
)


def _tok(rt: str = "rt-old") -> dict:
    return {
        "token_type": "bearer",
        "expires_in": 3600,
        "scope": "Xboxlive.signin Xboxlive.offline_access",
        "access_token": "at",
        "refresh_token": rt,
        "user_id": "u1",
    }


@pytest.fixture()
def store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    path = tmp_path / "tokens.json"
    monkeypatch.setenv("XBOX_CLIENT_ID", "cid")
    monkeypatch.setenv("XBOX_TOKEN_PATH", str(path))
    return path


def _no_network(*a: object, **k: object) -> httpx.Response:
    raise AssertionError("no HTTP call expected")


class TestInterval:
    def test_default_when_unset(self) -> None:
        assert keepalive_interval() == DEFAULT_KEEPALIVE_SECONDS

    def test_env_value(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("XBOX_KEEPALIVE_SECONDS", "3600")
        assert keepalive_interval() == 3600

    @pytest.mark.parametrize("raw", ["0", "-1", "-86400", "0.0"])
    def test_zero_or_negative_turns_it_off(self, raw: str) -> None:
        assert keepalive_interval(raw) is None

    @pytest.mark.parametrize("raw", ["1", "0.001", "299"])
    def test_tiny_values_are_clamped(self, raw: str) -> None:
        assert keepalive_interval(raw) == MIN_KEEPALIVE_SECONDS

    @pytest.mark.parametrize("raw", ["soon", "nan", "inf", " "])
    def test_garbage_falls_back_to_default(self, raw: str) -> None:
        assert keepalive_interval(raw) == DEFAULT_KEEPALIVE_SECONDS


class TestStart:
    def test_disabled_starts_no_thread(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("XBOX_KEEPALIVE_SECONDS", "0")
        monkeypatch.setattr(token_store.threading, "Thread", _no_network)
        assert token_store.start_keepalive() is None
        assert token_store.start_keepalive(-5) is None

    def test_starts_daemon_with_clamped_interval(self, monkeypatch: pytest.MonkeyPatch) -> None:
        seen: dict = {}

        class FakeThread:
            def __init__(self, target, args, name, daemon):  # noqa: ANN001
                seen.update(target=target, args=args, name=name, daemon=daemon)

            def start(self) -> None:
                seen["started"] = True

        monkeypatch.setattr(token_store.threading, "Thread", FakeThread)
        assert token_store.start_keepalive(1) is not None
        assert seen["args"] == (MIN_KEEPALIVE_SECONDS,)
        assert seen["daemon"] is True and seen["started"] is True


class TestOnce:
    def test_no_token_does_nothing(self, store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(token_store.httpx, "post", _no_network)
        assert keepalive_once(3600) == 3600

    def test_success_rotates_token(self, store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        store.write_text(json.dumps(_tok()))
        monkeypatch.setattr(token_store.httpx, "post", lambda *a, **k: httpx.Response(200, json=_tok("rt-new")))
        assert keepalive_once(3600) == 3600
        assert json.loads(store.read_text())["refresh_token"] == "rt-new"

    def test_keeps_refresh_token_when_not_rotated(self, store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        store.write_text(json.dumps(_tok()))
        body = _tok()
        body.pop("refresh_token")
        monkeypatch.setattr(token_store.httpx, "post", lambda *a, **k: httpx.Response(200, json=body))
        keepalive_once(3600)
        assert json.loads(store.read_text())["refresh_token"] == "rt-old"

    def test_refused_token_waits_full_interval(
        self, store: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        store.write_text(json.dumps(_tok()))
        monkeypatch.setattr(
            token_store.httpx, "post", lambda *a, **k: httpx.Response(400, json={"error": "invalid_grant"})
        )
        assert keepalive_once(3600) == 3600
        assert "xbox_auth_start" in caplog.text
        assert json.loads(store.read_text())["refresh_token"] == "rt-old"

    def test_network_blip_retries_sooner(self, store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        store.write_text(json.dumps(_tok()))

        def boom(*a: object, **k: object) -> httpx.Response:
            raise httpx.ConnectError("dns down")

        monkeypatch.setattr(token_store.httpx, "post", boom)
        assert keepalive_once(12 * 3600) == token_store.RETRY_KEEPALIVE_SECONDS
        # ...but never sooner than the floor, and never later than the interval.
        assert keepalive_once(MIN_KEEPALIVE_SECONDS) == MIN_KEEPALIVE_SECONDS

    def test_client_secret_sent_when_set(self, store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        store.write_text(json.dumps(_tok()))
        monkeypatch.setenv("XBOX_CLIENT_SECRET", "shh")
        sent: dict = {}

        def fake_post(url: str, data: dict, timeout: int) -> httpx.Response:
            sent.update(data, url=url)
            return httpx.Response(200, json=_tok("rt-new"))

        monkeypatch.setattr(token_store.httpx, "post", fake_post)
        keepalive_once(3600)
        assert sent["client_secret"] == "shh"
        assert sent["grant_type"] == "refresh_token"
        assert sent["url"] == token_store.TOKEN_URL


class _Stop(Exception):
    pass


def test_loop_first_pass_after_a_minute_then_every_interval(store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store.write_text(json.dumps(_tok()))
    posts: list[str] = []

    def fake_post(url: str, data: dict, timeout: int) -> httpx.Response:
        posts.append(data["refresh_token"])
        return httpx.Response(200, json=_tok(f"rt-{len(posts)}"))

    sleeps: list[float] = []

    def fake_sleep(s: float) -> None:
        sleeps.append(s)
        if len(sleeps) > 3:
            raise _Stop

    monkeypatch.setattr(token_store.httpx, "post", fake_post)
    with pytest.raises(_Stop):
        token_store._keepalive_loop(3600, sleep=fake_sleep)
    assert sleeps == [60.0, 3600, 3600, 3600]
    # Each pass uses the token the previous pass saved.
    assert posts == ["rt-old", "rt-1", "rt-2"]


def test_token_age(store: Path) -> None:
    assert token_store.token_age() is None
    store.write_text(json.dumps(_tok()))
    age = token_store.token_age()
    assert age is not None and age.total_seconds() < 60


def test_unreadable_token_file_loads_as_none(store: Path) -> None:
    store.write_text("{not json")
    assert token_store.load_tokens() is None
