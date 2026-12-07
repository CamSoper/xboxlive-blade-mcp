"""XboxClient auth lifecycle: reload tokens.json and retry once after an auth failure."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from xbox.webapi.authentication.models import OAuth2TokenResponse
from xbox.webapi.common.exceptions import AuthenticationException as XboxAuthenticationException
from xbox.webapi.common.exceptions import NotFoundException as XboxNotFoundException

from xboxlive_blade_mcp import client as client_mod
from xboxlive_blade_mcp.client import (
    AuthError,
    NotFoundError,
    RateLimitError,
    XboxClient,
    XboxError,
    _classify,
)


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
        self._auth_mgr = auth_mgr
        self.profile = SimpleNamespace(get_profile_by_xuid=self._profile)
        self.sent: list[str] = []
        self.send_errors: dict[str, BaseException] = {}
        self.message = SimpleNamespace(send_message=self._send)
        self.commands: list[str] = []
        self.command_error: BaseException | None = None
        self.smartglass = SimpleNamespace(turn_off=self._turn_off)
        FakeXbl.instances.append(self)

    async def _send(self, xuid: str, text: str) -> None:
        await asyncio.sleep(0)
        if xuid in self.send_errors:
            raise self.send_errors[xuid]
        self.sent.append(xuid)

    async def _turn_off(self, console_id: str) -> None:
        if self.command_error is not None:
            raise self.command_error
        self.commands.append(console_id)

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
    # refresh_errors: one-shot errors for the next refreshes, before refresh_error applies.
    state = SimpleNamespace(loads=0, refreshes=0, refresh_error=None, refresh_errors=[], tokens=_tokens())

    def load() -> OAuth2TokenResponse | None:
        state.loads += 1
        return state.tokens

    async def refresh_tokens(self: Any) -> None:
        state.refreshes += 1
        await asyncio.sleep(0)
        if state.refresh_errors:
            raise state.refresh_errors.pop(0)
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

    def test_plain_exception_is_not_classified_by_message(self) -> None:
        # Classification is by type and status code, never by message text.
        assert type(_classify(RuntimeError("401 unauthorized, token expired"))) is XboxError
        assert type(_classify(RuntimeError("boom"))) is XboxError

    def test_404_whose_url_contains_401_is_not_found(self) -> None:
        err = _classify(_http_error(404, "https://profile.xboxlive.com/users/xuid(2535401234567890)/profile"))
        assert type(err) is NotFoundError

    def test_status_codes(self) -> None:
        assert type(_classify(_http_error(429, "https://social.xboxlive.com/x"))) is RateLimitError
        assert type(_classify(_http_error(403, "https://social.xboxlive.com/expired"))) is XboxError

    def test_xbox_webapi_exception_types(self) -> None:
        assert isinstance(_classify(XboxAuthenticationException()), AuthError)
        assert type(_classify(XboxNotFoundException("gone"))) is NotFoundError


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
        assert not first_session.is_closed, "old session stays open for in-flight calls"
        assert first_session in c._retired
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
        c.retired_session_grace_s = 0
        session = c._session
        await c.reset_auth()
        assert c._xbl is None
        await asyncio.gather(*c._retired.values())
        assert session.is_closed
        assert not c._retired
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


class TestDeferredClose:
    async def test_drop_does_not_close_session_under_an_in_flight_call(self, fake: SimpleNamespace) -> None:
        c = XboxClient()
        await c.get_profile()
        old = c._xbl
        old_session = c._session
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_profile(xuid: str) -> Any:
            started.set()
            await release.wait()
            assert not old_session.is_closed, "session closed under an in-flight call"
            return SimpleNamespace(profile_users=[SimpleNamespace(id=xuid, settings=[])])

        old.profile = SimpleNamespace(get_profile_by_xuid=slow_profile)
        in_flight = asyncio.create_task(c.get_profile())
        await started.wait()
        await c._drop_client(old)  # e.g. another call hit an auth error
        release.set()
        await in_flight
        assert not old_session.is_closed

    async def test_retired_session_closes_after_grace(self, fake: SimpleNamespace) -> None:
        c = XboxClient()
        c.retired_session_grace_s = 0.01
        await c.get_profile()
        session = c._session
        await c._drop_client()
        assert not session.is_closed
        await asyncio.sleep(0.05)
        assert session.is_closed
        assert not c._retired

    async def test_close_closes_retired_sessions_now(self, fake: SimpleNamespace) -> None:
        c = XboxClient()
        await c.get_profile()
        old_session = c._session
        await c._drop_client()
        await c.get_profile()
        await c.close()
        assert old_session.is_closed and c._session.is_closed
        assert not c._retired


class TestWritesAreNotRepeated:
    async def test_auth_error_mid_send_is_not_retried(self, fake: SimpleNamespace) -> None:
        c = XboxClient()
        await c.get_profile()
        xbl = c._xbl
        # The third recipient's request is refused after two already went out.
        xbl.send_errors["3"] = _http_error(401, "https://xblmessaging.xboxlive.com/network/xbox/users/me/conversations")
        with pytest.raises(AuthError, match=r"sent to 2 of 4 recipients.*1, 2"):
            await c.send_message(["1", "2", "3", "4"], "hi")
        assert xbl.sent == ["1", "2"], "nobody may get the message twice"
        assert len(FakeXbl.instances) == 1, "no rebuild-and-resend"
        assert c._xbl is None, "broken client dropped so the next call reloads"

    async def test_token_refresh_mid_send_is_not_retried(self, fake: SimpleNamespace) -> None:
        c = XboxClient()
        await c.get_profile()
        xbl = c._xbl
        xbl.send_errors["2"] = DEAD_REFRESH  # tokens expired between recipients
        with pytest.raises(AuthError):
            await c.send_message(["1", "2", "3"], "hi")
        assert xbl.sent == ["1"]
        assert len(FakeXbl.instances) == 1

    async def test_dead_cached_token_before_send_reloads_then_sends_once(self, fake: SimpleNamespace) -> None:
        c = XboxClient()
        await c.get_profile()
        first = c._xbl
        fake.refresh_errors = [DEAD_REFRESH]  # the pre-write refresh on the cached client
        result = await c.send_message(["1", "2"], "hi")
        assert result == {"status": "sent", "recipients": 2}
        assert first.sent == []
        assert c._xbl is not first and c._xbl.sent == ["1", "2"]
        assert fake.loads == 2

    async def test_dead_token_after_fresh_build_is_final(self, fake: SimpleNamespace) -> None:
        c = XboxClient()
        await c.get_profile()
        fake.refresh_error = DEAD_REFRESH
        with pytest.raises(AuthError, match="Token refresh failed"):
            await c.send_message(["1"], "hi")
        assert all(x.sent == [] for x in FakeXbl.instances)

    async def test_non_auth_failure_before_send_is_not_retried(self, fake: SimpleNamespace) -> None:
        c = XboxClient()
        await c.get_profile()
        fake.refresh_errors = [_http_error(500, "https://profile.xboxlive.com/x")]
        with pytest.raises(XboxError) as ei:
            await c.send_message(["1"], "hi")
        assert not isinstance(ei.value, AuthError)
        assert fake.loads == 1

    async def test_console_command_401_is_not_retried(self, fake: SimpleNamespace) -> None:
        c = XboxClient()
        await c.get_profile()
        xbl = c._xbl
        xbl.command_error = _http_error(401, "https://xccs.xboxlive.com/commands")
        with pytest.raises(AuthError):
            await c.console_command("F4000", "power_off")
        assert len(FakeXbl.instances) == 1
        assert c._xbl is None

    async def test_console_command_reloads_dead_token_before_sending(self, fake: SimpleNamespace) -> None:
        c = XboxClient()
        await c.get_profile()
        fake.refresh_errors = [DEAD_REFRESH]
        result = await c.console_command("F4000", "power_off")
        assert result["status"] == "sent"
        assert [x.commands for x in FakeXbl.instances] == [[], ["F4000"]]

    async def test_unknown_console_command(self, fake: SimpleNamespace) -> None:
        c = XboxClient()
        with pytest.raises(XboxError, match="Unknown command"):
            await c.console_command("F4000", "self_destruct")
