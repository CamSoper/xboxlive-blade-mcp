"""XboxClient auth lifecycle: reload tokens.json and retry once after an auth failure."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from xbox.webapi.authentication.models import OAuth2TokenResponse

from xboxlive_blade_mcp import client as client_mod
from xboxlive_blade_mcp.client import AuthError, XboxClient, XboxError, _classify


def _tokens(rt: str = "rt") -> OAuth2TokenResponse:
    return OAuth2TokenResponse(
        token_type="bearer",
        expires_in=3600,
        scope="Xboxlive.signin Xboxlive.offline_access",
        access_token="at",
        refresh_token=rt,
        user_id="u1",
    )


def _http_error(status: int, url: str) -> httpx.HTTPStatusError:
    req = httpx.Request("POST", url)
    resp = httpx.Response(status, request=req)
    return httpx.HTTPStatusError(f"Client error '{status}' for url '{url}'", request=req, response=resp)


DEAD_REFRESH = _http_error(400, "https://login.live.com/oauth20_token.srf")


class FakeXbl:
    """Stands in for xbox-webapi's XboxLiveClient. Each instance pops one behavior."""

    instances: list[FakeXbl] = []
    behaviors: list[Any] = []

    def __init__(self, auth_mgr: Any) -> None:
        self.auth_mgr = auth_mgr
        self.xuid = 2535428504476914
        self.behavior = FakeXbl.behaviors.pop(0) if FakeXbl.behaviors else "ok"
        self.calls = 0
        self.profile = SimpleNamespace(get_profile_by_xuid=self._profile)
        FakeXbl.instances.append(self)

    async def _profile(self, xuid: str) -> Any:
        self.calls += 1
        b = self.behavior
        if isinstance(b, list):
            b = b.pop(0) if b else "ok"
        if isinstance(b, BaseException):
            raise b
        return SimpleNamespace(
            profile_users=[
                SimpleNamespace(id=xuid, settings=[SimpleNamespace(id="Gamertag", value=f"gt-{len(FakeXbl.instances)}")])
            ]
        )


@pytest.fixture()
def fake(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    FakeXbl.instances = []
    FakeXbl.behaviors = []
    state = SimpleNamespace(loads=0, refreshes=0, refresh_error=None, tokens=_tokens())

    def load() -> OAuth2TokenResponse | None:
        state.loads += 1
        return state.tokens

    async def refresh_tokens(self: Any) -> None:
        state.refreshes += 1
        await asyncio.sleep(0)
        if state.refresh_error is not None:
            raise state.refresh_error

    monkeypatch.setattr(client_mod, "XboxLiveClient", FakeXbl)
    monkeypatch.setattr(client_mod, "_load_tokens", load)
    monkeypatch.setattr(client_mod, "_save_tokens", lambda t: None)
    monkeypatch.setattr(client_mod.PersistingAuthManager, "refresh_tokens", refresh_tokens)
    monkeypatch.setenv("XBOX_CLIENT_ID", "cid")
    return state


class TestClassify:
    def test_dead_refresh_token_is_auth_error(self) -> None:
        # Microsoft answers a dead refresh token with 400, which the message
        # patterns alone don't recognize.
        assert isinstance(_classify(DEAD_REFRESH), AuthError)

    def test_xsts_failure_is_auth_error(self) -> None:
        assert isinstance(_classify(_http_error(403, "https://xsts.auth.xboxlive.com/xsts/authorize")), AuthError)

    def test_api_401_is_auth_error(self) -> None:
        assert isinstance(_classify(_http_error(401, "https://profile.xboxlive.com/users")), AuthError)

    def test_api_500_is_not_auth_error(self) -> None:
        err = _classify(_http_error(500, "https://profile.xboxlive.com/users"))
        assert type(err) is XboxError

    def test_plain_exception_uses_message_patterns(self) -> None:
        assert isinstance(_classify(RuntimeError("invalid_grant")), AuthError)
        assert type(_classify(RuntimeError("boom"))) is XboxError


class TestReloadAndRetry:
    async def test_cached_client_auth_failure_reloads_and_retries(self, fake: SimpleNamespace) -> None:
        c = XboxClient()
        assert (await c.get_profile())["gamertag"] == "gt-1"
        first = c._xbl
        first_session = c._session
        assert fake.loads == 1

        # The in-memory refresh token dies; the keep-alive has a fresh one on disk.
        first.behavior = DEAD_REFRESH
        result = await c.get_profile()

        assert result["gamertag"] == "gt-2"
        assert fake.loads == 2, "should reload tokens.json once"
        assert c._xbl is not first
        assert first_session.is_closed, "old HTTP session must be closed on reset"
        assert first.calls == 2 and c._xbl.calls == 1

    async def test_retries_only_once(self, fake: SimpleNamespace) -> None:
        c = XboxClient()
        await c.get_profile()
        c._xbl.behavior = DEAD_REFRESH
        FakeXbl.behaviors = [DEAD_REFRESH]
        with pytest.raises(AuthError):
            await c.get_profile()
        assert fake.loads == 2
        assert len(FakeXbl.instances) == 2

    async def test_fresh_load_failure_is_not_retried(self, fake: SimpleNamespace) -> None:
        fake.refresh_error = DEAD_REFRESH
        c = XboxClient()
        with pytest.raises(AuthError, match="Token refresh failed"):
            await c.get_profile()
        assert fake.loads == 1
        assert fake.refreshes == 1
        assert c._xbl is None and c._session is None

    async def test_recovers_on_next_call_after_fresh_failure(self, fake: SimpleNamespace) -> None:
        fake.refresh_error = DEAD_REFRESH
        c = XboxClient()
        with pytest.raises(AuthError):
            await c.get_profile()
        fake.refresh_error = None  # someone signed in again
        assert (await c.get_profile())["gamertag"] == "gt-1"

    async def test_no_tokens_is_auth_error(self, fake: SimpleNamespace) -> None:
        fake.tokens = None
        with pytest.raises(AuthError, match="No cached Xbox Live tokens"):
            await XboxClient().get_profile()

    async def test_non_auth_error_is_not_retried(self, fake: SimpleNamespace) -> None:
        c = XboxClient()
        await c.get_profile()
        c._xbl.behavior = _http_error(500, "https://profile.xboxlive.com/users")
        with pytest.raises(XboxError) as ei:
            await c.get_profile()
        assert not isinstance(ei.value, AuthError)
        assert fake.loads == 1

    async def test_info_retries_too(self, fake: SimpleNamespace) -> None:
        c = XboxClient()
        await c.info()
        c._xbl.behavior = DEAD_REFRESH
        assert (await c.info())["authenticated"] is True
        assert fake.loads == 2


class TestLifecycle:
    async def test_concurrent_first_calls_sign_in_once(self, fake: SimpleNamespace) -> None:
        c = XboxClient()
        await asyncio.gather(*(c.get_profile() for _ in range(5)))
        assert fake.refreshes == 1
        assert len(FakeXbl.instances) == 1

    async def test_reset_auth_closes_session_and_reloads(self, fake: SimpleNamespace) -> None:
        c = XboxClient()
        await c.get_profile()
        session = c._session
        await c.reset_auth()
        assert session.is_closed
        assert c._xbl is None
        await c.get_profile()
        assert fake.loads == 2

    async def test_reset_auth_without_client_is_noop(self) -> None:
        await XboxClient().reset_auth()

    async def test_close(self, fake: SimpleNamespace) -> None:
        c = XboxClient()
        await c.get_profile()
        session = c._session
        await c.close()
        assert session.is_closed
