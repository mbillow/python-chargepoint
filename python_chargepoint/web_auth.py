"""Interactive ChargePoint Web enrollment and renewable session credentials."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from dataclasses import asdict, dataclass, field, replace
from email.utils import parsedate_to_datetime
from http.cookies import CookieError, SimpleCookie
from math import isfinite
from time import time
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote
from uuid import uuid4

from aiohttp import ClientError, ClientSession, ClientTimeout, DummyCookieJar
from yarl import URL

from .constants import _LOGGER
from .exceptions import APIError, LoginError

if TYPE_CHECKING:
    from .client import ChargePoint

_WEB_CLIENT_ID = "U-3oVjGqAbJyJV2Ubd8JlDcqr2jTi1D6uMtkdoTwl_E"
_AUTH_HOSTS = {
    "US": "auth.chargepoint.com",
    "CA": "auth-ca.chargepoint.com",
    "EU": "auth-eu.chargepoint.com",
}
_AUTH_COOKIE = "auth-session"
_CHARGER_COOKIE = "coulomb_sess"
_WEB_COOKIES = {_AUTH_COOKIE, _CHARGER_COOKIE, "IDENTITYSID", "ci_ui_session"}
_WEB_HEADERS = {
    "Accept": "application/json",
    "Origin": "https://driver.chargepoint.com",
    "Referer": "https://driver.chargepoint.com/",
}
KEEPALIVE_INTERVAL = 45 * 60
RETRY_INTERVAL = 5 * 60


class RenewalError(APIError):
    """A Web enrollment or session renewal failed."""


class RenewalRequired(RenewalError):
    """ChargePoint needs an interactive sign-in."""


class RenewalUnavailable(RenewalError):
    """A Web sign-in or renewal could not complete temporarily."""


class RenewalRateLimited(RenewalUnavailable):
    """ChargePoint sent HTTP 429 during Web authentication."""

    def __init__(self, retry_after: str | None):
        self.retry_after = retry_after
        super().__init__("ChargePoint rate limited Web authentication")


def _chargepoint_host(host: str) -> bool:
    return host == "chargepoint.com" or host.endswith(".chargepoint.com")


def _domain_matches(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def _valid_endpoint(url: URL) -> URL:
    if (
        url.scheme != "https"
        or url.port != 443
        or not url.host
        or not _chargepoint_host(url.host)
        or url.user is not None
        or url.password is not None
        or url.query_string
        or url.fragment
    ):
        raise RenewalUnavailable("Unexpected ChargePoint authentication endpoint")
    return url


@dataclass(frozen=True)
class _WebCookie:
    name: str
    value: str = field(repr=False)
    domain: str
    path: str
    host_only: bool
    expires_at: float | None

    def matches(self, url: URL) -> bool:
        host = url.host or ""
        path_matches = url.path == self.path or url.path.startswith(
            self.path.rstrip("/") + "/"
        )
        return (
            path_matches
            and (
                host == self.domain
                if self.host_only
                else _domain_matches(host, self.domain)
            )
            and (self.expires_at is None or self.expires_at > time())
        )


@dataclass(frozen=True)
class WebSessionState:
    """Verified account and scoped Web credentials for private durable storage."""

    account_id: int
    coulomb_token: str = field(repr=False)
    cookies: tuple[_WebCookie, ...] = field(repr=False)
    checked_at: float

    def to_dict(self) -> dict[str, Any]:
        """Serialize credentials for the caller's private store."""
        return {
            "version": 1,
            "account_id": self.account_id,
            "coulomb_token": self.coulomb_token,
            "cookies": [asdict(cookie) for cookie in self.cookies],
            "checked_at": self.checked_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WebSessionState:
        """Load the versioned state without extending any cookie lifetime."""
        try:
            if data["version"] != 1 or type(data["account_id"]) is not int:
                raise ValueError
            account_id = data["account_id"]
            token = data["coulomb_token"]
            checked_at = float(data["checked_at"])
            cookies = tuple(_WebCookie(**cookie) for cookie in data["cookies"])
            if (
                account_id <= 0
                or not isinstance(token, str)
                or not token
                or not isfinite(checked_at)
                or not all(
                    cookie.name in _WEB_COOKIES
                    and _chargepoint_host(cookie.domain)
                    and cookie.path.startswith("/")
                    and isinstance(cookie.value, str)
                    and type(cookie.host_only) is bool
                    and (cookie.expires_at is None or isfinite(cookie.expires_at))
                    for cookie in cookies
                )
            ):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise RenewalRequired("Stored ChargePoint Web session is invalid") from None
        return cls(account_id, token, cookies, checked_at)


@dataclass(frozen=True)
class WebRenewalConfig:
    """Connect Web renewal to the caller's persistence and failure policy."""

    state: WebSessionState
    before_attempt: Callable[[], Awaitable[None]]
    save_state: Callable[[WebSessionState], Awaitable[None]]
    on_failure: Callable[[RenewalError], Awaitable[None]]


@dataclass(frozen=True)
class WebOtpChallenge:
    """In-memory handle for a code requested from ChargePoint."""

    session_id: str = field(repr=False)
    auth_host: str
    device_id: str = field(repr=False)


def _auth_origin(client: ChargePoint, region: str | None) -> URL:
    region = (region or client.global_config.region).upper()
    host = _AUTH_HOSTS.get("EU" if region.startswith("EU") else region.split("-")[-1])
    if host is None:
        raise RenewalUnavailable("Unsupported ChargePoint Web region")
    return URL.build(scheme="https", host=host)


def _cookie_updates(url: URL, headers: Iterable[str]) -> tuple[_WebCookie, ...]:
    result = []
    source = url.host or ""
    now = time()
    for line in headers:
        parsed: SimpleCookie = SimpleCookie()
        try:
            parsed.load(line)
        except CookieError:
            continue
        for name, morsel in parsed.items():
            if name not in _WEB_COOKIES:
                continue
            domain = morsel["domain"].lower().lstrip(".") or source
            if not _chargepoint_host(domain) or not _domain_matches(source, domain):
                continue
            path = morsel["path"]
            if not path.startswith("/"):
                path = url.path.rsplit("/", 1)[0] or "/"
            expires_at = None
            try:
                if morsel["max-age"]:
                    expires_at = now + int(morsel["max-age"])
                elif morsel["expires"]:
                    expires_at = parsedate_to_datetime(morsel["expires"]).timestamp()
            except (ValueError, TypeError, OverflowError):
                continue
            result.append(
                _WebCookie(
                    name, morsel.value, domain, path, not morsel["domain"], expires_at
                )
            )
    return tuple(result)


def _merge_cookies(
    old: tuple[_WebCookie, ...], updates: tuple[_WebCookie, ...]
) -> tuple[_WebCookie, ...]:
    cookies = {(c.name, c.domain, c.path): c for c in (*old, *updates)}
    now = time()
    return tuple(
        c
        for c in cookies.values()
        if c.value and (c.expires_at is None or c.expires_at > now)
    )


async def _request(
    method: str,
    url: URL,
    operation: str,
    *,
    user_agent: str,
    body: dict[str, Any] | None = None,
    cookie_header: str = "",
) -> tuple[dict[str, Any], tuple[_WebCookie, ...]]:
    _valid_endpoint(url.with_query(None))
    headers = dict(_WEB_HEADERS)
    headers["User-Agent"] = user_agent
    if cookie_header:
        headers["Cookie"] = cookie_header
    if method == "POST":
        headers["request-trace-id"] = str(uuid4())
    try:
        async with ClientSession(
            cookie_jar=DummyCookieJar(), timeout=ClientTimeout(total=30)
        ) as transport:
            async with transport.request(
                method, url, headers=headers, json=body, allow_redirects=False
            ) as response:
                status = response.status
                _LOGGER.debug(
                    "ChargePoint Web operation=%s status=%d", operation, status
                )
                if status == 429:
                    raise RenewalRateLimited(response.headers.get("Retry-After"))
                if method == "POST" and status in (400, 401, 403):
                    raise LoginError(response, "ChargePoint rejected Web enrollment")
                if status in (401, 403):
                    raise RenewalRequired("ChargePoint rejected the Web session")
                if status != 200 and (operation != "otp_send" or status != 202):
                    raise RenewalUnavailable(
                        f"ChargePoint Web {operation} failed (HTTP {status})"
                    )
                payload = (
                    await response.json(content_type=None)
                    if operation in ("otp_send", "get_session")
                    else {}
                )
                if not isinstance(payload, dict):
                    raise RenewalUnavailable(
                        "ChargePoint returned an invalid Web response"
                    )
                return payload, _cookie_updates(
                    url, response.headers.getall("Set-Cookie", [])
                )
    except (ClientError, TimeoutError, ValueError):
        raise RenewalUnavailable("ChargePoint Web request could not complete") from None


async def begin_web_email_otp(
    client: ChargePoint, email: str, *, region: str | None = None
) -> WebOtpChallenge:
    """Request a code for the ChargePoint account email."""
    origin = _auth_origin(client, region)
    payload, _ = await _request(
        "POST",
        (origin / "api/v1/auth/signin/otp/send").with_query(tenant="nos"),
        "otp_send",
        user_agent=client._user_agent,
        body={"channel": "EMAIL", "destination": email, "role": "driver"},
    )
    session_id = payload.get("sessionId")
    if not isinstance(session_id, str) or not session_id:
        raise RenewalUnavailable("ChargePoint returned no email challenge")
    return WebOtpChallenge(session_id, str(origin), str(uuid4()))


def _web_device(device_id: str) -> dict[str, Any]:
    return {
        "clientId": _WEB_CLIENT_ID,
        "deviceData": {"type": "WEB", "udid": device_id},
    }


async def finish_web_email_otp(
    client: ChargePoint,
    challenge: WebOtpChallenge,
    code: str,
    *,
    expected_account_id: int | None = None,
) -> WebSessionState:
    """Verify the emailed code and the resulting Web session."""
    origin = _valid_endpoint(URL(challenge.auth_host))
    if origin.host not in _AUTH_HOSTS.values():
        raise RenewalUnavailable("Unexpected ChargePoint enrollment endpoint")
    _, cookies = await _request(
        "POST",
        (origin / "api/v1/auth/signin/otp/verify").with_query(tenant="nos"),
        "otp_verify",
        user_agent=client._user_agent,
        body={
            "sessionId": challenge.session_id,
            "code": code,
            **_web_device(challenge.device_id),
        },
    )
    return await _enroll(client, cookies, expected_account_id)


async def enroll_web_with_password(
    client: ChargePoint,
    username: str,
    password: str,
    *,
    region: str | None = None,
    expected_account_id: int | None = None,
) -> WebSessionState:
    """Enroll once with credentials supplied by the account owner."""
    device_id = str(uuid4())
    _, cookies = await _request(
        "POST",
        (_auth_origin(client, region) / "api/v1/login").with_query(tenant="NOS"),
        "password_enrollment",
        user_agent=client._user_agent,
        body={
            "username": username,
            "password": password,
            "role": "driver",
            "deviceId": device_id,
            **_web_device(device_id),
        },
    )
    return await _enroll(client, cookies, expected_account_id)


async def _enroll(
    client: ChargePoint, cookies: tuple[_WebCookie, ...], expected: int | None
) -> WebSessionState:
    state = WebSessionState(expected or 0, "", _merge_cookies((), cookies), 0)
    return await _refresh_web_session(client, state, mint=True)


async def _refresh_web_session(
    client: ChargePoint, state: WebSessionState, *, mint: bool, rejected_token: str = ""
) -> WebSessionState:
    portal = _valid_endpoint(client.global_config.endpoints.portal_domain_endpoint)
    url = portal / "index.php/nghelper/getSession"
    scoped = sorted(
        (cookie for cookie in state.cookies if cookie.matches(url)),
        key=lambda cookie: (len(cookie.path), cookie.host_only),
    )
    selected = {cookie.name: cookie.value for cookie in scoped}
    if not selected.get(_AUTH_COOKIE):
        raise RenewalRequired("ChargePoint Web sign-in has expired")
    if mint:
        selected = {_AUTH_COOKIE: selected[_AUTH_COOKIE]}
    for name, value in selected.items():
        if any(char in name + value for char in "\r\n;"):
            raise RenewalUnavailable("Invalid ChargePoint Web cookie")
    cookie_header = "; ".join(f"{name}={value}" for name, value in selected.items())
    payload, changes = await _request(
        "GET",
        url,
        "get_session",
        user_agent=client._user_agent,
        cookie_header=cookie_header,
    )

    try:
        account_id = int(str(payload.get("userID")))
    except (ValueError, TypeError):
        account_id = 0
    if account_id <= 0:
        raise RenewalRequired("ChargePoint returned a guest Web session")
    if state.account_id and account_id != state.account_id:
        raise RenewalRequired("ChargePoint Web session belongs to a different account")

    token = next(
        (
            unquote(cookie.value)
            for cookie in reversed(changes)
            if cookie.name == _CHARGER_COOKIE and cookie.matches(url) and cookie.value
        ),
        "",
    )
    if mint and (not token or token == rejected_token):
        raise RenewalRequired(
            "ChargePoint did not replace the rejected charger session"
        )
    return replace(
        state,
        account_id=account_id,
        coulomb_token=token or state.coulomb_token,
        cookies=_merge_cookies(state.cookies, changes),
        checked_at=time(),
    )
