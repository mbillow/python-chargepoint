"""Web enrollment, durable rotation, and managed client lifecycle."""

import asyncio
import gc
import json
import logging
from contextlib import asynccontextmanager
from dataclasses import replace
from time import time
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
from multidict import CIMultiDict
from yarl import URL

from python_chargepoint import ChargePoint
from python_chargepoint.constants import DISCOVERY_API
from python_chargepoint.exceptions import InvalidSession, LoginError
from python_chargepoint.web_auth import (
    KEEPALIVE_INTERVAL,
    RETRY_INTERVAL,
    RenewalRateLimited,
    RenewalRequired,
    RenewalUnavailable,
    WebRenewalConfig,
    WebSessionState,
    _cookie_updates,
    _merge_cookies,
    _refresh_web_session,
    begin_web_email_otp,
    enroll_web_with_password,
    finish_web_email_otp,
)

AUTH = URL("https://auth.chargepoint.com")
COOKIES = [
    (
        "Set-Cookie",
        "auth-session=web-secret; Domain=.chargepoint.com; Path=/; Max-Age=7200; Secure; HttpOnly",
    ),
    (
        "Set-Cookie",
        "IDENTITYSID=identity-secret; Domain=chargepoint.com; Path=/; Secure",
    ),
    ("Set-Cookie", "IDENTITYSID=auth-host-only; Path=/; Secure"),
]
OLD_TOKEN = "previous-session"
NEW_TOKEN = "replacement-session"


@pytest.fixture
def portal(global_config):
    return (
        global_config.endpoints.portal_domain_endpoint / "index.php/nghelper/getSession"
    )


@pytest.fixture
def state(portal):
    return WebSessionState(
        1,
        OLD_TOKEN,
        _cookie_updates(AUTH, (value for _, value in COOKIES))
        + _cookie_updates(
            portal,
            (
                "coulomb_sess=previous-session; Domain=chargepoint.com; Path=/",
                "ci_ui_session=ui-secret; Path=/",
            ),
        ),
        time(),
    )


def portal_reply(aioresponses, portal, token=NEW_TOKEN, account_id=1, auth=None):
    headers = CIMultiDict([("Set-Cookie", f"coulomb_sess={token}; Path=/")])
    if auth:
        headers.add(
            "Set-Cookie",
            f"auth-session={auth}; Domain=.chargepoint.com; Path=/; Max-Age=7200",
        )
    aioresponses.get(
        portal, payload={"userID": account_id} if account_id else {}, headers=headers
    )


def portal_cookies(aioresponses, portal):
    return aioresponses.requests[("GET", portal)][-1].kwargs["headers"]["Cookie"]


@pytest.mark.parametrize("method", ["email", "password"])
async def test_enrollment_isolated_and_verified(
    method, aioresponses, authenticated_client, portal, caplog
):
    caplog.set_level(logging.DEBUG, "chargepoint")
    if method == "email":
        send = (AUTH / "api/v1/auth/signin/otp/send").with_query(tenant="nos")
        verify = (AUTH / "api/v1/auth/signin/otp/verify").with_query(tenant="nos")
        aioresponses.post(send, status=202, payload={"sessionId": "challenge-secret"})
        challenge = await begin_web_email_otp(
            authenticated_client, "test@example.invalid"
        )
        assert "challenge-secret" not in repr(challenge)
        aioresponses.post(verify, headers=CIMultiDict(COOKIES), body="")
        portal_reply(aioresponses, portal)
        enrolled = await finish_web_email_otp(
            authenticated_client, challenge, "012345", expected_account_id=1
        )
        sent = aioresponses.requests[("POST", verify)][0].kwargs
        assert sent["json"]["code"] == "012345"
    else:
        login = (AUTH / "api/v1/login").with_query(tenant="NOS")
        aioresponses.post(login, headers=CIMultiDict(COOKIES), body="")
        portal_reply(aioresponses, portal)
        enrolled = await enroll_web_with_password(
            authenticated_client, "test", "owner-password"
        )
        sent = aioresponses.requests[("POST", login)][0].kwargs
        assert sent["json"]["password"] == "owner-password"
    assert sent["json"]["deviceData"]["type"] == "WEB"
    assert sent["allow_redirects"] is False
    assert "Cookie" not in sent["headers"]
    assert portal_cookies(aioresponses, portal) == "auth-session=web-secret"
    assert enrolled.coulomb_token == NEW_TOKEN
    assert enrolled.account_id == 1
    serialized = json.dumps(enrolled.to_dict())
    assert WebSessionState.from_dict(json.loads(serialized)) == enrolled
    for secret in (
        "owner-password",
        "web-secret",
        "012345",
        "challenge-secret",
        NEW_TOKEN,
    ):
        assert secret not in caplog.text
        assert secret not in repr(enrolled)
    assert "owner-password" not in serialized


async def test_keepalive_preserves_session_with_full_scoped_jar(
    aioresponses, authenticated_client, portal, state
):
    aioresponses.get(
        portal,
        payload={"userID": "1"},
        headers={
            "Set-Cookie": "auth-session=rotated-web; Domain=chargepoint.com; Path=/; Max-Age=7200"
        },
    )
    refreshed = await _refresh_web_session(authenticated_client, state, mint=False)
    sent = portal_cookies(aioresponses, portal)
    for cookie in (
        "auth-session=web-secret",
        "IDENTITYSID=identity-secret",
        "coulomb_sess=previous-session",
        "ci_ui_session=ui-secret",
    ):
        assert cookie in sent
    assert "auth-host-only" not in sent
    assert refreshed.coulomb_token == OLD_TOKEN
    assert (
        aioresponses.requests[("GET", portal)][0].kwargs["headers"]["User-Agent"]
        == authenticated_client._user_agent
    )
    assert '"' not in sent
    portal_reply(aioresponses, portal)
    reminted = await _refresh_web_session(
        authenticated_client, refreshed, mint=True, rejected_token=OLD_TOKEN
    )
    assert portal_cookies(aioresponses, portal) == "auth-session=rotated-web"
    assert reminted.coulomb_token == NEW_TOKEN


async def test_cookie_header_rejects_separator_in_cookie_value(
    authenticated_client, portal, state
):
    bad = replace(
        state,
        cookies=tuple(
            (
                replace(cookie, value="bad; injected=value")
                if cookie.name == "auth-session"
                else cookie
            )
            for cookie in state.cookies
        ),
    )
    with pytest.raises(RenewalUnavailable, match="Invalid ChargePoint Web cookie"):
        await _refresh_web_session(authenticated_client, bad, mint=True)


@pytest.mark.parametrize(
    "uid,token", [(None, NEW_TOKEN), (2, NEW_TOKEN), (1, OLD_TOKEN)]
)
async def test_reject_unverified_or_stale_replacement(
    uid, token, aioresponses, authenticated_client, portal, state
):
    portal_reply(aioresponses, portal, account_id=uid, token=token)
    with pytest.raises(RenewalRequired):
        await _refresh_web_session(
            authenticated_client, state, mint=True, rejected_token=OLD_TOKEN
        )


async def test_expired_auth_cookie_requires_repair(authenticated_client, state):
    expired = replace(state, cookies=())
    with pytest.raises(RenewalRequired, match="expired"):
        await _refresh_web_session(authenticated_client, expired, mint=True)


@pytest.mark.parametrize(
    "status,error",
    [(429, RenewalRateLimited), (503, RenewalUnavailable), (200, RenewalUnavailable)],
)
async def test_otp_send_failure(status, error, aioresponses, authenticated_client):
    send = (AUTH / "api/v1/auth/signin/otp/send").with_query(tenant="nos")
    aioresponses.post(send, status=status, headers={"Retry-After": "180"}, payload={})
    with pytest.raises(error) as raised:
        await begin_web_email_otp(authenticated_client, "test@example.invalid")
    if isinstance(raised.value, RenewalRateLimited):
        assert raised.value.retry_after == "180"


@pytest.mark.parametrize(
    "status,error", [(400, LoginError), (403, LoginError), (200, RenewalRequired)]
)
async def test_password_enrollment_failure(
    status, error, aioresponses, authenticated_client
):
    login = (AUTH / "api/v1/login").with_query(tenant="NOS")
    aioresponses.post(login, status=status, body="sensitive response text")
    with pytest.raises(error) as raised:
        await enroll_web_with_password(authenticated_client, "test", "owner-password")
    assert "sensitive response text" not in str(raised.value)


def test_cookie_scoping_expiry_and_serialization(portal, state):
    changes = _cookie_updates(
        portal,
        [
            "unknown=value",
            "IDENTITYSID=bad; Domain=unrelated.invalid; Path=/",
            "auth-session=; Domain=chargepoint.com; Path=/; Max-Age=0",
            "ci_ui_session=path-test; Path=/wrong",
            "ci_ui_session=expiry-test; Expires=Wed, 01 Jan 2020 00:00:00 GMT",
        ],
    )
    merged = _merge_cookies(state.cookies, changes)
    assert not any(c.name == "auth-session" for c in merged)
    assert not any(c.value in {"bad", "expiry-test"} for c in merged)
    assert not next(c for c in merged if c.value == "path-test").matches(portal)
    with pytest.raises(RenewalRequired):
        WebSessionState.from_dict({"version": 2})


async def managed_client(
    aioresponses, global_config_json, global_config, account_json, session, config
):
    aioresponses.post(DISCOVERY_API, payload=global_config_json)
    account = global_config.endpoints.accounts_endpoint / "v1/driver/profile/user"
    aioresponses.get(
        account,
        payload={
            **account_json,
            "user": {**account_json["user"], "userId": config.state.account_id},
        },
    )
    return await ChargePoint.create("test", session=session, web_renewal=config)


async def test_concurrent_401_recovers_once_and_persists_before_replay(
    aioresponses, global_config_json, global_config, account_json, state, portal
):
    release = asyncio.Event()
    saving = asyncio.Event()

    async def save(updated):
        assert updated.coulomb_token == NEW_TOKEN
        saving.set()
        await release.wait()

    config = WebRenewalConfig(
        state, AsyncMock(), AsyncMock(side_effect=save), AsyncMock()
    )
    async with aiohttp.ClientSession() as session:
        client = await managed_client(
            aioresponses,
            global_config_json,
            global_config,
            account_json,
            session,
            config,
        )
        async with _running(client):
            url = global_config.endpoints.accounts_endpoint / "test"
            aioresponses.get(url, status=401)
            aioresponses.post(url, status=401)
            aioresponses.get(url, payload={})
            aioresponses.post(url, payload={})
            portal_reply(aioresponses, portal)
            poll = asyncio.create_task(client._request("GET", url))
            command = asyncio.create_task(
                client._request("POST", url, json={"deviceId": 1})
            )
            try:
                await asyncio.wait_for(saving.wait(), 2)
                assert client.coulomb_token == OLD_TOKEN
                assert len(aioresponses.requests[("POST", url)]) == 1
                release.set()
                await asyncio.wait_for(asyncio.gather(poll, command), 2)
                assert client.coulomb_token == NEW_TOKEN
                assert (
                    aioresponses.requests[("POST", url)][1].kwargs["headers"][
                        "cp-session-token"
                    ]
                    == NEW_TOKEN
                )
                assert aioresponses.requests[("POST", url)][1].kwargs["json"] == {
                    "deviceId": 1
                }
                config.save_state.assert_awaited_once()
                config.before_attempt.assert_awaited_once()
            finally:
                release.set()
                await asyncio.gather(poll, command, return_exceptions=True)
        assert not session.closed


@asynccontextmanager
async def _running(client):
    try:
        yield client
    finally:
        await client.close()


async def test_replayed_401_raises_without_disabling_client(
    aioresponses, global_config_json, global_config, account_json, state, portal
):
    config = WebRenewalConfig(state, AsyncMock(), AsyncMock(), AsyncMock())
    client = await managed_client(
        aioresponses, global_config_json, global_config, account_json, None, config
    )
    async with _running(client):
        url = global_config.endpoints.accounts_endpoint / "test"
        aioresponses.post(url, status=401)
        aioresponses.post(url, status=401)
        aioresponses.post(url, payload={})
        portal_reply(aioresponses, portal)
        with pytest.raises(InvalidSession):
            await client._request("POST", url)
        assert len(aioresponses.requests[("POST", url)]) == 2
        assert client.coulomb_token == NEW_TOKEN
        config.on_failure.assert_not_awaited()
        assert client._web_error is None
        await client._request("POST", url)


async def test_failed_save_keeps_renewed_session_and_retries(
    aioresponses, global_config_json, global_config, account_json, state, portal
):
    save = AsyncMock(side_effect=ValueError("not serializable"))
    config = WebRenewalConfig(state, AsyncMock(), save, AsyncMock())
    client = await managed_client(
        aioresponses, global_config_json, global_config, account_json, None, config
    )
    async with _running(client):
        url = global_config.endpoints.accounts_endpoint / "test"
        aioresponses.post(url, status=401)
        aioresponses.post(url, payload={})
        portal_reply(aioresponses, portal)
        await client._request("POST", url)
        sent = aioresponses.requests[("POST", url)][1].kwargs["headers"]
        assert sent["cp-session-token"] == NEW_TOKEN
        assert client.coulomb_token == NEW_TOKEN
        (error,), _ = config.on_failure.await_args
        assert isinstance(error, RenewalUnavailable)
        assert client._web_error is None
        failed_at = client._web_save_failed_at
        assert failed_at is not None
        assert client._next_web_check() == failed_at + RETRY_INTERVAL

        save.side_effect = None
        portal_reply(aioresponses, portal, token=NEW_TOKEN)
        await client._renew_web(client._web_generation)
        save.assert_awaited_with(client._web.state)
        assert client._web_save_failed_at is None
        assert (
            client._next_web_check()
            == client._web.state.checked_at + KEEPALIVE_INTERVAL
        )


async def test_failure_callback_error_is_contained(
    aioresponses, global_config_json, global_config, account_json, state, caplog
):
    on_failure = AsyncMock(side_effect=RuntimeError("callback broke"))
    config = WebRenewalConfig(state, AsyncMock(), AsyncMock(), on_failure)
    client = await managed_client(
        aioresponses, global_config_json, global_config, account_json, None, config
    )
    async with _running(client):
        error = RenewalRequired("sign in again")
        await client._report_web_failure(error)
        assert client._web_error is error
    assert "on_failure callback raised" in caplog.text


async def test_keepalive_survives_unexpected_errors(
    aioresponses, global_config_json, global_config, account_json, state, caplog
):
    config = WebRenewalConfig(
        replace(state, checked_at=0), AsyncMock(), AsyncMock(), AsyncMock()
    )
    attempts = 0
    retried = asyncio.Event()

    async def renew(_generation, _rejected=""):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("save_state bug")
        if attempts == 2:
            raise RenewalUnavailable("offline")
        retried.set()
        raise RenewalRequired("done")

    with (
        patch("python_chargepoint.client.RETRY_INTERVAL", 0.01),
        patch.object(ChargePoint, "_renew_web", side_effect=renew),
    ):
        client = await managed_client(
            aioresponses, global_config_json, global_config, account_json, None, config
        )
        async with _running(client):
            await asyncio.wait_for(retried.wait(), 2)
            await asyncio.wait_for(client._keepalive, 2)
    assert attempts == 3
    assert "Unexpected error renewing ChargePoint Web session" in caplog.text


async def test_close_during_renewal_raises_renewal_unavailable(
    aioresponses, global_config_json, global_config, account_json, state
):
    config = WebRenewalConfig(state, AsyncMock(), AsyncMock(), AsyncMock())
    client = await managed_client(
        aioresponses, global_config_json, global_config, account_json, None, config
    )
    url = global_config.endpoints.accounts_endpoint / "test"
    aioresponses.get(url, status=401)
    entered = asyncio.Event()

    async def hang(*_args, **_kwargs):
        entered.set()
        await asyncio.Future()

    with patch("python_chargepoint.client._refresh_web_session", side_effect=hang):
        request = asyncio.create_task(client._request("GET", url))
        await asyncio.wait_for(entered.wait(), 2)
        waiter = asyncio.create_task(client._request("GET", url))
        await asyncio.sleep(0)
        await client.close()
        for task in (request, waiter):
            with pytest.raises(RenewalUnavailable):
                await asyncio.wait_for(task, 2)


async def test_cancelled_waiter_does_not_leave_renewal_exception_unretrieved(
    aioresponses, global_config_json, global_config, account_json, state
):
    config = WebRenewalConfig(state, AsyncMock(), AsyncMock(), AsyncMock())
    client = await managed_client(
        aioresponses, global_config_json, global_config, account_json, None, config
    )
    entered = asyncio.Event()
    release = asyncio.Event()
    completed = asyncio.Event()
    loop = asyncio.get_running_loop()
    previous_handler = loop.get_exception_handler()
    loop_errors = []
    loop.set_exception_handler(lambda _loop, context: loop_errors.append(context))

    async def fail_renewal(_rejected_token):
        entered.set()
        try:
            await release.wait()
            raise RuntimeError("renewal failed after waiter cancellation")
        finally:
            completed.set()

    try:
        with patch.object(client, "_refresh_web", side_effect=fail_renewal):
            waiter = asyncio.create_task(client._renew_web(0, OLD_TOKEN))
            await entered.wait()
            renewal = client._renewal
            waiter.cancel()
            await asyncio.gather(waiter, return_exceptions=True)
            release.set()
            await completed.wait()
            for _ in range(5):
                await asyncio.sleep(0)
            client._renewal = None
            del renewal
            gc.collect()
            await asyncio.sleep(0)
        assert loop_errors == []
    finally:
        loop.set_exception_handler(previous_handler)
        await client.close()


async def test_close_cancels_and_awaits_keepalive_with_external_session(
    aioresponses, global_config_json, global_config, account_json, state
):
    entered = asyncio.Event()
    exited = asyncio.Event()

    async def keepalive():
        entered.set()
        try:
            await asyncio.Future()
        finally:
            await asyncio.sleep(0)
            exited.set()

    config = WebRenewalConfig(state, AsyncMock(), AsyncMock(), AsyncMock())
    with patch.object(ChargePoint, "_keep_web_session", side_effect=keepalive):
        async with aiohttp.ClientSession() as session:
            client = await managed_client(
                aioresponses,
                global_config_json,
                global_config,
                account_json,
                session,
                config,
            )
            await asyncio.wait_for(entered.wait(), 2)
            await client.close()
            assert exited.is_set()
            assert not session.closed


async def test_overdue_keepalive_runs_from_saved_timestamp(
    aioresponses, global_config_json, global_config, account_json, state, portal
):
    saved = asyncio.Event()

    async def save(updated):
        assert updated.coulomb_token == OLD_TOKEN
        assert updated.checked_at > state.checked_at
        saved.set()

    config = WebRenewalConfig(
        replace(state, checked_at=time() - 2701), AsyncMock(), save, AsyncMock()
    )
    portal_reply(aioresponses, portal, token=OLD_TOKEN, auth="updated-identity")
    client = await managed_client(
        aioresponses, global_config_json, global_config, account_json, None, config
    )
    async with _running(client):
        await asyncio.wait_for(saved.wait(), 2)
    assert "IDENTITYSID=identity-secret" in portal_cookies(aioresponses, portal)
    assert client.session.closed
