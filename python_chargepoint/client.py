from __future__ import annotations

import asyncio
from time import time
from typing import List, Optional
from functools import wraps
from importlib.metadata import version, PackageNotFoundError
from urllib.parse import unquote
from http.cookies import SimpleCookie

import aiohttp
from yarl import URL

from .types import (
    Account,
    ElectricVehicle,
    HomeChargerConfiguration,
    HomeChargerSchedule,
    HomeChargerStatus,
    HomeChargerTechnicalInfo,
    MapFilter,
    MapStation,
    StationInfo,
    UserChargingStatus,
)
from .global_config import GlobalConfiguration, ZoomBounds
from .exceptions import (
    LoginError,
    CommunicationError,
    InvalidSession,
    DatadomeCaptcha,
)
from .session import ChargingSession
from .web_auth import (
    KEEPALIVE_INTERVAL,
    RETRY_INTERVAL,
    RenewalError,
    RenewalRequired,
    RenewalUnavailable,
    WebRenewalConfig,
    WebSessionState,
    _refresh_web_session,
    _valid_endpoint,
)
from .constants import _LOGGER, DISCOVERY_API
from . import __name__ as MODULE_NAME

try:
    MODULE_VERSION = version(MODULE_NAME)
except PackageNotFoundError:
    MODULE_VERSION = "unknown"

USER_AGENT = f"{MODULE_NAME}/{MODULE_VERSION}"
COULOMB_SESSION = "coulomb_sess"
SSO_SESSION = "auth-session"
COOKIE_DOMAIN = ".chargepoint.com"
_COULOMB_SESSION_MAX_AGE = 10 * 365 * 24 * 3600


def _require_login(func):
    @wraps(func)
    async def check_login(*args, **kwargs):
        self: ChargePoint = args[0]
        if self.coulomb_token is None:
            raise RuntimeError("Must login to use ChargePoint API")
        return await func(*args, **kwargs)

    return check_login


class ChargePoint:
    def __init__(
        self,
        username: str,
        coulomb_token: str = "",
        session: Optional[aiohttp.ClientSession] = None,
        user_agent: Optional[str] = None,
    ):
        self._username = username
        self._user_id: Optional[int] = None
        self._global_config: GlobalConfiguration
        self._user_agent = user_agent or USER_AGENT
        self._request_headers = {"user-agent": self._user_agent}
        self._owns_session = session is None
        self._web: WebRenewalConfig | None = None
        self._keepalive: asyncio.Task[None] | None = None
        self._renewal: asyncio.Task[None] | None = None
        self._web_gate = asyncio.Condition()
        self._active_requests = 0
        self._web_generation = 0
        self._web_error: RenewalRequired | None = None
        self._web_save_failed_at: float | None = None
        self._closed = False

        if session is not None:
            self._session = session
        else:
            self._session = aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar())

        if coulomb_token:
            self._set_coulomb_token(coulomb_token)

    @classmethod
    async def create(
        cls,
        username: str,
        coulomb_token: str = "",
        session: Optional[aiohttp.ClientSession] = None,
        user_agent: Optional[str] = None,
        *,
        web_renewal: WebRenewalConfig | None = None,
    ) -> ChargePoint:
        client = cls(
            username, coulomb_token if web_renewal is None else "", session, user_agent
        )
        try:
            client._global_config = await client._get_configuration(username)
            if web_renewal is not None:
                client._web = web_renewal
                client._set_coulomb_token(web_renewal.state.coulomb_token)
                await client._init_account_parameters()
                if client.user_id != web_renewal.state.account_id:
                    error = RenewalRequired(
                        "ChargePoint Web session belongs to a different account"
                    )
                    await client._report_web_failure(error)
                    raise error
                client._keepalive = asyncio.create_task(client._keep_web_session())
            elif coulomb_token:
                await client._init_account_parameters()
        except BaseException:
            await client.close()
            raise
        return client

    async def close(self) -> None:
        self._closed = True
        try:
            await self._cancel_web_tasks()
        finally:
            if self._owns_session:
                await self._session.close()

    async def _cancel_web_tasks(self) -> None:
        tasks = tuple(
            task for task in (self._keepalive, self._renewal) if task is not None
        )
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    @property
    def user_id(self) -> Optional[int]:
        return self._user_id

    @property
    def session(self) -> aiohttp.ClientSession:
        return self._session

    @property
    def coulomb_token(self) -> Optional[str]:
        if self._web is not None:
            return self._web.state.coulomb_token
        cookies = self._session.cookie_jar.filter_cookies(
            URL(f"https://account{COOKIE_DOMAIN}/")
        )
        morsel = cookies.get(COULOMB_SESSION)
        return morsel.value if morsel else None

    def _set_coulomb_token(self, token: str):
        if token:
            parsed = unquote(token)
            cookie: SimpleCookie = SimpleCookie()
            cookie[COULOMB_SESSION] = parsed
            cookie[COULOMB_SESSION]["domain"] = COOKIE_DOMAIN
            cookie[COULOMB_SESSION]["path"] = "/"
            cookie[COULOMB_SESSION]["max-age"] = str(_COULOMB_SESSION_MAX_AGE)
            self._session.cookie_jar.update_cookies(
                cookie, response_url=URL(f"https://account{COOKIE_DOMAIN}/")
            )
            if "cp-session-token" in self._request_headers:
                self._request_headers["cp-session-token"] = parsed
        else:
            raise ValueError("empty session token provided")

    @property
    def global_config(self) -> GlobalConfiguration:
        return self._global_config

    async def _request(self, method: str, url: URL, **kwargs) -> aiohttp.ClientResponse:
        if self._web is None:
            return await self._request_once(method, url, **kwargs)

        return await self._web_request(method, url, retry=True, **kwargs)

    async def _web_request(
        self, method: str, url: URL, *, retry: bool, **kwargs
    ) -> aiohttp.ClientResponse:
        async with self._web_gate:
            await self._web_gate.wait_for(lambda: self._renewal is None or self._closed)
            if self._closed:
                raise RenewalUnavailable("ChargePoint client has closed")
            if self._web_error is not None:
                raise self._web_error
            generation = self._web_generation
            rejected = self.coulomb_token or ""
            self._active_requests += 1
        try:
            return await self._request_once(method, url, **kwargs)
        except InvalidSession:
            if not retry:
                # Renewal succeeded, so the Web sign-in is still valid. Report
                # this request's 401 without disabling the client: the next
                # rejected request mints again, and a lapsed sign-in surfaces
                # from getSession as RenewalRequired.
                raise
        finally:
            async with self._web_gate:
                self._active_requests -= 1
                self._web_gate.notify_all()

        await self._renew_web(generation, rejected)
        return await self._web_request(method, url, retry=False, **kwargs)

    async def _renew_web(self, generation: int, rejected_token: str = "") -> None:
        while True:
            if self._closed:
                raise RenewalUnavailable("ChargePoint client has closed")
            if self._web_error is not None:
                raise self._web_error
            if rejected_token and generation != self._web_generation:
                if self.coulomb_token != rejected_token:
                    return
            if self._renewal is None:
                self._renewal = asyncio.create_task(self._refresh_web(rejected_token))
                self._renewal.add_done_callback(
                    lambda task: None if task.cancelled() else task.exception()
                )
            renewal = self._renewal
            try:
                await asyncio.shield(renewal)
            except asyncio.CancelledError:
                # close() cancelled the shared renewal; the caller was not.
                if self._closed and renewal.cancelled():
                    raise RenewalUnavailable("ChargePoint client has closed") from None
                raise
            # A concurrent keepalive may only replace auth-session.
            if not rejected_token or self.coulomb_token != rejected_token:
                return

    async def _refresh_web(self, rejected_token: str) -> None:
        assert self._web is not None
        try:
            async with self._web_gate:
                await self._web_gate.wait_for(lambda: self._active_requests == 0)
            await self._web.before_attempt()
            try:
                state = await _refresh_web_session(
                    self,
                    self._web.state,
                    mint=bool(rejected_token),
                    rejected_token=rejected_token,
                )
            except RenewalError as error:
                await self._report_web_failure(error)
                raise
            # Persist before use so a crash cannot strand a rotated session. If
            # the save fails, ChargePoint may already have rotated the old
            # credentials, so use the new state anyway; the keepalive retries.
            try:
                await self._save_web_state(state)
            except RenewalUnavailable as error:
                save_error: RenewalUnavailable | None = error
            else:
                save_error = None
            self._set_coulomb_token(state.coulomb_token)
            if state.coulomb_token != self._web.state.coulomb_token:
                self._web_generation += 1
            self._web = WebRenewalConfig(
                state,
                self._web.before_attempt,
                self._web.save_state,
                self._web.on_failure,
            )
            if save_error is None:
                self._web_save_failed_at = None
            else:
                self._web_save_failed_at = time()
                await self._report_web_failure(save_error)
        finally:
            async with self._web_gate:
                self._renewal = None
                self._web_gate.notify_all()

    async def _save_web_state(self, state: WebSessionState) -> None:
        assert self._web is not None
        saving = asyncio.ensure_future(self._web.save_state(state))
        try:
            await asyncio.shield(saving)
        except asyncio.CancelledError:
            await asyncio.gather(saving, return_exceptions=True)
            raise
        except Exception as error:
            _LOGGER.warning(
                "Could not save the ChargePoint Web session (%s)",
                type(error).__name__,
            )
            raise RenewalUnavailable(
                "Could not save the ChargePoint Web session"
            ) from None

    async def _report_web_failure(self, error: RenewalError) -> None:
        assert self._web is not None
        if isinstance(error, RenewalRequired):
            if self._web_error is not None:
                return
            self._web_error = error
        try:
            await self._web.on_failure(error)
        except Exception:
            _LOGGER.exception("ChargePoint Web on_failure callback raised")

    def _next_web_check(self) -> float:
        assert self._web is not None
        due = self._web.state.checked_at + KEEPALIVE_INTERVAL
        if self._web_save_failed_at is not None:
            due = min(due, self._web_save_failed_at + RETRY_INTERVAL)
        return due

    async def _keep_web_session(self) -> None:
        assert self._web is not None
        retry_at = 0.0
        while self._web_error is None:
            # Sleep in short steps so a save failure during a request-triggered
            # renewal is retried without waiting for the next keepalive.
            wait = max(self._next_web_check(), retry_at) - time()
            if wait > 0:
                await asyncio.sleep(min(wait, RETRY_INTERVAL))
                continue
            try:
                await self._renew_web(self._web_generation)
            except RenewalRequired:
                return
            except RenewalUnavailable:
                retry_at = time() + RETRY_INTERVAL
            except Exception:
                _LOGGER.exception("Unexpected error renewing ChargePoint Web session")
                retry_at = time() + RETRY_INTERVAL

    async def _request_once(
        self, method: str, url: URL, **kwargs
    ) -> aiohttp.ClientResponse:
        _LOGGER.debug("ChargePoint request method=%s host=%s", method, url.host)
        headers = {**self._request_headers, **kwargs.pop("headers", {})}
        if self._web is not None:
            _valid_endpoint(url.with_query(None))
            token = self._web.state.coulomb_token
            if self._user_id is not None:
                headers["cp-session-token"] = token
            kwargs["cookies"] = {COULOMB_SESSION: token}
            kwargs["allow_redirects"] = False
        response = await self._session.request(method, url, headers=headers, **kwargs)

        # ChargePoint servers return coulomb_sess with Max-Age=7200 on every response.
        # Re-set it without expiry so the cookie jar never evicts it.
        refreshed = response.cookies.get(COULOMB_SESSION)
        if self._web is None and refreshed and refreshed.value:
            self._set_coulomb_token(refreshed.value)

        _LOGGER.debug("Status: %d", response.status)

        if response.status == 401:
            await response.release()
            raise InvalidSession(
                response, "Session token has expired. Please login again!"
            )
        if response.status == 403:
            try:
                body = await response.json(content_type=None)
            except Exception:
                body = None
            if isinstance(body, dict) and "url" in body:
                raise DatadomeCaptcha(body["url"], "Request blocked by Datadome.")
            raise CommunicationError(response, "ChargePoint request forbidden")

        return response

    async def _raise_for_status(
        self, response: aiohttp.ClientResponse, message: str
    ) -> None:
        if response.status != 200:
            _LOGGER.error("%s (HTTP %s)", message, response.status)
            raise CommunicationError(response=response, message=message)

    async def _init_account_parameters(self):
        account: Account = await self.get_account()
        self._user_id = account.user.user_id
        if account.user.username != self._username:
            _LOGGER.warning(
                "ChargePoint discovery username differs from the account username",
            )
            self._username = account.user.username

        self._request_headers.update(
            {
                "cp-session-type": "CP_SESSION_TOKEN",
                "cp-session-token": self.coulomb_token or "",
                "cp-region": self._global_config.region,
            }
        )

    async def login_with_password(self, password: str) -> None:
        """
        Login to ChargePoint with a username and password.
        :param password: Account password
        """
        login_url = self._global_config.endpoints.sso_endpoint / "v1/user/login"
        request = {
            "username": self._username,
            "password": password,
        }
        _LOGGER.debug("Attempting ChargePoint password login")
        async with self._session.post(
            login_url, json=request, headers={"user-agent": self._user_agent}
        ) as login:
            cookie_morsel = login.cookies.get(COULOMB_SESSION)
            if login.status == 200 and cookie_morsel:
                self._set_coulomb_token(cookie_morsel.value)
                await self._init_account_parameters()
                return

            if login.status == 403:
                try:
                    body = await login.json(content_type=None)
                    if "url" in body:
                        raise DatadomeCaptcha(
                            body["url"], "Login blocked by Datadome captcha."
                        )
                except DatadomeCaptcha:
                    raise
                except Exception:
                    pass

            _LOGGER.error("ChargePoint password login failed (HTTP %s)", login.status)
            raise LoginError(login, "Failed to authenticate to ChargePoint!")

    async def login_with_sso_session(self, sso_jwt: str) -> None:
        _LOGGER.debug("Requesting coulomb session token")
        url = (
            self._global_config.endpoints.portal_domain_endpoint
            / "index.php/nghelper/getSession"
        )
        async with self._session.get(
            url,
            cookies={SSO_SESSION: sso_jwt},
            headers={"user-agent": self._user_agent},
        ) as response:
            cookie_morsel = response.cookies.get(COULOMB_SESSION)
            if response.status == 200 and cookie_morsel:
                self._set_coulomb_token(cookie_morsel.value)
                await self._init_account_parameters()
                return

            raise InvalidSession(
                response, "Failed to exchange sso auth token for coulomb session."
            )

    async def logout(self) -> None:
        response = await self._request(
            "POST",
            self._global_config.endpoints.sso_endpoint / "v1/user/logout",
        )

        await self._raise_for_status(response, "Failed to log out!")
        await response.release()
        if self._web is not None:
            await self._cancel_web_tasks()
            self._web = None
            self._request_headers.pop("cp-session-token", None)
        self._session.cookie_jar.clear()
        self._user_id = None

    async def _get_configuration(self, username: str) -> GlobalConfiguration:
        _LOGGER.debug("Discovering ChargePoint account region")
        request = {"username": username}
        response = await self._request("POST", DISCOVERY_API, json=request)
        await self._raise_for_status(
            response, "Failed to discover region for provided username!"
        )
        config = GlobalConfiguration.model_validate(await response.json())
        _LOGGER.debug(
            "Discovered account region: %s / %s (%s)",
            config.region,
            config.default_country.name,
            config.default_country.code,
        )
        return config

    @_require_login
    async def get_account(self) -> Account:
        _LOGGER.debug("Getting ChargePoint Account Details")
        response = await self._request(
            "GET",
            self._global_config.endpoints.accounts_endpoint / "v1/driver/profile/user",
        )

        await self._raise_for_status(response, "Failed to get user information.")
        return Account.model_validate(await response.json())

    @_require_login
    async def get_vehicles(self) -> List[ElectricVehicle]:
        _LOGGER.debug("Listing vehicles")
        accounts = self._global_config.endpoints.accounts_endpoint
        # v2 returns everything v1 does, plus the live state (charge level,
        # range, odometer) of vehicles linked in the ChargePoint app.
        response = await self._request("GET", accounts / "v2/driver/vehicle")
        if response.status == 404:
            await response.release()
            response = await self._request("GET", accounts / "v1/driver/vehicle")

        await self._raise_for_status(response, "Failed to retrieve EVs.")
        evs = await response.json()
        return [ElectricVehicle.model_validate(ev) for ev in evs]

    @_require_login
    async def get_home_chargers(self) -> List[int]:
        _LOGGER.debug("Searching for registered home chargers")
        response = await self._request(
            "GET",
            self._global_config.endpoints.hcpo_hcm_endpoint
            / f"api/v1/configuration/users/{self.user_id}/chargers",
        )

        await self._raise_for_status(response, "Failed to retrieve Home Flex chargers.")
        data = (await response.json())["data"]
        chargers = [int(item["id"]) for item in data]
        _LOGGER.debug(
            "Discovered %d home charger(s): %s",
            len(chargers),
            ",".join([str(c) for c in chargers]),
        )
        return chargers

    @_require_login
    async def get_home_charger_status(self, charger_id: int) -> HomeChargerStatus:
        _LOGGER.debug("Getting status for panda: %s", charger_id)
        response = await self._request(
            "GET",
            self._global_config.endpoints.hcpo_hcm_endpoint
            / f"api/v1/configuration/users/{self.user_id}/chargers/{charger_id}/status",
        )

        await self._raise_for_status(response, "Failed to get home charger status.")
        status = await response.json()
        _LOGGER.debug(status)
        return HomeChargerStatus.model_validate({"charger_id": charger_id, **status})

    @_require_login
    async def get_home_charger_technical_info(
        self, charger_id: int
    ) -> HomeChargerTechnicalInfo:
        _LOGGER.debug("Getting tech info for charger: %s", charger_id)
        response = await self._request(
            "GET",
            self._global_config.endpoints.hcpo_hcm_endpoint
            / f"api/v1/configuration/users/{self.user_id}/chargers/{charger_id}/technical-info",
        )

        await self._raise_for_status(response, "Failed to get home charger tech info.")
        return HomeChargerTechnicalInfo.model_validate(await response.json())

    @_require_login
    async def get_user_charging_status(self) -> Optional[UserChargingStatus]:
        _LOGGER.debug("Checking account charging status")
        request: dict = {"user_status": {"mfhs": {}}}
        response = await self._request(
            "POST", self._global_config.endpoints.mapcache_endpoint / "v2", json=request
        )

        await self._raise_for_status(response, "Failed to get user charging status.")
        status = await response.json()
        if not status["user_status"]:
            _LOGGER.debug("No user status returned, assuming not charging.")
            return None

        _LOGGER.debug("Raw status: %s", status)
        return UserChargingStatus.model_validate(status["user_status"])

    @_require_login
    async def set_amperage_limit(self, charger_id: int, amperage_limit: int) -> None:
        _LOGGER.debug("Setting amperage limit for %s to %s", charger_id, amperage_limit)
        response = await self._request(
            "PUT",
            self._global_config.endpoints.hcpo_hcm_endpoint
            / f"api/v1/configuration/chargers/{charger_id}/charge-amperage-limit",
            json={"chargeAmperageLimit": amperage_limit},
        )

        await self._raise_for_status(response, "Failed to set amperage limit.")
        await response.release()

    @_require_login
    async def set_led_brightness(self, charger_id: int, level: int) -> None:
        """
        Set the LED brightness level for a home charger.
        :param charger_id: The charger device ID
        :param level: Brightness level (0=off, 1=20%, 2=40%, 3=60%, 4=80%, 5=100%).
                      Available levels are returned by get_home_charger_config().
        """
        _LOGGER.debug("Setting LED brightness for %s to %s", charger_id, level)
        response = await self._request(
            "PUT",
            self._global_config.endpoints.hcpo_hcm_endpoint
            / f"api/v1/configuration/chargers/{charger_id}/led-brightness",
            json={"ledBrightnessLevel": level},
        )

        await self._raise_for_status(response, "Failed to set LED brightness.")
        await response.release()

    @_require_login
    async def restart_home_charger(self, charger_id: int) -> None:
        _LOGGER.debug("Sending restart command for charger: %s", charger_id)
        response = await self._request(
            "POST",
            self._global_config.endpoints.hcpo_hcm_endpoint
            / f"api/v1/configuration/users/{self.user_id}/chargers/{charger_id}/restart",
        )

        await self._raise_for_status(response, "Failed to restart charger.")
        await response.release()

    @_require_login
    async def get_home_charger_config(
        self, charger_id: int
    ) -> HomeChargerConfiguration:
        _LOGGER.debug("Getting configuration for charger: %s", charger_id)
        response = await self._request(
            "GET",
            self._global_config.endpoints.hcpo_hcm_endpoint
            / f"api/v1/configuration/users/{self.user_id}/chargers/{charger_id}/configurations",
        )

        await self._raise_for_status(response, "Failed to get charger configuration.")
        return HomeChargerConfiguration.model_validate(await response.json())

    @_require_login
    async def get_home_charger_schedule(self, charger_id: int) -> HomeChargerSchedule:
        _LOGGER.debug("Getting schedule for charger: %s", charger_id)
        response = await self._request(
            "GET",
            self._global_config.endpoints.hcpo_hcm_endpoint
            / f"api/v1/schedule/charger/{charger_id}/schedule",
        )

        await self._raise_for_status(response, "Failed to get charger schedule.")
        return HomeChargerSchedule.model_validate(await response.json())

    @_require_login
    async def set_home_charger_schedule(
        self,
        charger_id: int,
        weekday_start: str,
        weekday_end: str,
        weekend_start: str,
        weekend_end: str,
    ) -> HomeChargerSchedule:
        _LOGGER.debug("Setting schedule for charger: %s", charger_id)
        response = await self._request(
            "PUT",
            self._global_config.endpoints.hcpo_hcm_endpoint
            / f"api/v1/schedule/charger/{charger_id}/schedule",
            json={
                "schedule": {
                    "weekdays": {"startTime": weekday_start, "endTime": weekday_end},
                    "weekends": {"startTime": weekend_start, "endTime": weekend_end},
                }
            },
        )

        await self._raise_for_status(response, "Failed to set charger schedule.")
        return HomeChargerSchedule.model_validate(await response.json())

    @_require_login
    async def disable_home_charger_schedule(
        self, charger_id: int
    ) -> HomeChargerSchedule:
        _LOGGER.debug("Disabling schedule for charger: %s", charger_id)
        response = await self._request(
            "PUT",
            self._global_config.endpoints.hcpo_hcm_endpoint
            / f"api/v1/schedule/charger/{charger_id}/schedule",
            json={},
        )

        await self._raise_for_status(response, "Failed to disable charger schedule.")
        return HomeChargerSchedule.model_validate(await response.json())

    @_require_login
    async def get_charging_session(self, session_id: int) -> ChargingSession:
        session = ChargingSession(session_id=session_id)
        session._client = self
        await session.async_refresh()
        return session

    @_require_login
    async def start_charging_session(self, device_id: int) -> ChargingSession:
        return await ChargingSession.start(device_id=device_id, client=self)

    @_require_login
    async def get_station(self, device_id: int) -> StationInfo:
        """Return detailed information about a charging station by device ID."""
        url = (
            self._global_config.endpoints.mapcache_endpoint / "v3/station/info"
        ).update_query({"deviceId": str(device_id), "use_cache": "false"})
        response = await self._request("GET", url)

        await self._raise_for_status(response, "Failed to get station info.")
        data = await response.json()
        return StationInfo.model_validate(data)

    @_require_login
    async def get_nearby_stations(
        self,
        bounds: ZoomBounds,
        station_filter: Optional[MapFilter] = None,
    ) -> List[MapStation]:
        """Return charging stations within the given bounding box.

        The API clusters stations into aggregate blobs when the bounding box
        covers too large an area; those blobs are not individual stations and
        are omitted from the result. If an unexpectedly empty list is returned,
        try narrowing the bounding box.
        """
        _LOGGER.debug("Fetching nearby stations within %s", bounds)
        request = {
            "user_id": self._user_id,
            "map_data": {
                "sw_lon": bounds.sw_lon,
                "ne_lat": bounds.ne_lat,
                "ne_lon": bounds.ne_lon,
                "sw_lat": bounds.sw_lat,
                "screen_width": 2048,
                "screen_height": 2048,
                "waitlist": True,
                "filter": station_filter.model_dump() if station_filter else {},
                "mfhs": {},
            },
        }
        response = await self._request(
            "POST", self._global_config.endpoints.mapcache_endpoint / "v2", json=request
        )

        await self._raise_for_status(response, "Failed to get nearby stations.")
        data = await response.json()
        stations = data["map_data"].get("stations", [])
        return [MapStation.model_validate(s) for s in stations]
