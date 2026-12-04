import logging
import time
from http.cookies import SimpleCookie

import aiohttp
import pytest
from yarl import URL

from python_chargepoint import ChargePoint
from python_chargepoint.client import (
    COOKIE_DOMAIN,
    COULOMB_SESSION,
    USER_AGENT,
    _COULOMB_SESSION_MAX_AGE,
)
from python_chargepoint.global_config import GlobalConfiguration
from python_chargepoint.constants import DISCOVERY_API
from python_chargepoint.exceptions import (
    LoginError,
    CommunicationError,
    DatadomeCaptcha,
    InvalidSession,
)

from .test_session import _add_start_function_responses

_COOKIE_URL = URL(f"https://account{COOKIE_DOMAIN}/")


def _coulomb_expiry(jar: aiohttp.CookieJar) -> float:
    """Return the expiry timestamp aiohttp recorded for the coulomb_sess cookie."""
    key = next(k for k in jar._expirations if k[2] == COULOMB_SESSION)
    return jar._expirations[key]


def _make_coulomb_cookie(value: str, max_age: str | None = None) -> SimpleCookie:
    cookie: SimpleCookie = SimpleCookie()
    cookie[COULOMB_SESSION] = value
    cookie[COULOMB_SESSION]["domain"] = COOKIE_DOMAIN
    cookie[COULOMB_SESSION]["path"] = "/"
    if max_age is not None:
        cookie[COULOMB_SESSION]["max-age"] = max_age
    return cookie


async def test_client_auth_wrapper(aioresponses, authenticated_client: ChargePoint):
    aioresponses.post(
        f"{authenticated_client.global_config.endpoints.sso_endpoint}v1/user/logout",
        payload={},
    )

    await authenticated_client.logout()
    with pytest.raises(RuntimeError):
        await authenticated_client.get_home_chargers()


async def test_client_login_with_password_failure(
    aioresponses, global_config_json: dict, global_config: GlobalConfiguration
):
    aioresponses.post(DISCOVERY_API, status=200, payload=global_config_json)
    aioresponses.post(
        f"{global_config.endpoints.sso_endpoint}v1/user/login",
        status=500,
    )

    with pytest.raises(LoginError) as exc:
        client = await ChargePoint.create("test")
        await client.login_with_password("demo")

    assert exc.value.response.status == 500


async def test_client_login_with_password(
    aioresponses,
    global_config_json: dict,
    global_config: GlobalConfiguration,
    account_json: dict,
):
    coulomb_token = "rAnDomBaSe64EnCodEdDaTaToKeNrAnDomBaSe64EnCodEdD#D???????#RNA-US"
    aioresponses.post(DISCOVERY_API, status=200, payload=global_config_json)
    aioresponses.post(
        f"{global_config.endpoints.sso_endpoint}v1/user/login",
        status=200,
        headers={
            "Set-Cookie": f"coulomb_sess={coulomb_token}; Domain=.chargepoint.com; Path=/"
        },
    )
    aioresponses.get(
        f"{global_config.endpoints.accounts_endpoint}v1/driver/profile/user",
        status=200,
        payload=account_json,
    )

    client = await ChargePoint.create("test")
    await client.login_with_password("demo")

    assert client.coulomb_token == coulomb_token
    assert client.user_id == account_json["user"]["userId"]


async def test_client_unable_to_discover(aioresponses):
    aioresponses.post(DISCOVERY_API, status=500)
    with pytest.raises(CommunicationError) as exc:
        await ChargePoint.create("foo", "bar")

    assert exc.value.response.status == 500


async def test_client_expired_session(
    aioresponses,
    global_config_json: dict,
    global_config: GlobalConfiguration,
    account_json: dict,
):
    aioresponses.post(DISCOVERY_API, status=200, payload=global_config_json)
    aioresponses.get(
        f"{global_config.endpoints.accounts_endpoint}v1/driver/profile/user",
        status=200,
        payload=account_json,
    )
    aioresponses.get(
        f"{global_config.endpoints.accounts_endpoint}v1/driver/profile/user",
        status=401,
    )

    client = await ChargePoint.create(
        username="test",
        coulomb_token="rAnDomBaSe64EnCodEdDaTaToKeNrAnDomBaSe64EnCodEdD#D???????#RNA-US",
    )
    with pytest.raises(InvalidSession) as exc:
        await client.get_account()

    assert exc.value.response.status == 401


async def test_client_with_coulomb_token(
    aioresponses,
    global_config_json: dict,
    global_config: GlobalConfiguration,
    account_json: dict,
):
    aioresponses.post(DISCOVERY_API, status=200, payload=global_config_json)
    aioresponses.get(
        f"{global_config.endpoints.accounts_endpoint}v1/driver/profile/user",
        status=200,
        payload=account_json,
    )

    coulomb_token = "rAnDomBaSe64EnCodEdDaTaToKeNrAnDomBaSe64EnCodEdD#D???????#RNA-US"

    client = await ChargePoint.create(username="test", coulomb_token=coulomb_token)

    assert client.coulomb_token == coulomb_token
    assert client.user_id == account_json["user"]["userId"]


async def test_set_coulomb_token_raises_on_empty():
    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar()) as session:
        client = ChargePoint("test", session=session)
        with pytest.raises(ValueError):
            client._set_coulomb_token("")


async def test_set_coulomb_token_stores_cookie():
    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar()) as session:
        client = ChargePoint("test", session=session)
        client._set_coulomb_token("test-token")
        assert client.coulomb_token == "test-token"


async def test_update_cookies_without_max_age_does_not_reset_expiry():
    """
    Root cause: calling update_cookies() without max-age leaves an existing
    expiry timestamp untouched. This demonstrates the bug that the fix addresses.
    """
    jar = aiohttp.CookieJar()

    jar.update_cookies(
        _make_coulomb_cookie("tok", max_age="1"), response_url=_COOKIE_URL
    )

    # Update value only — no max-age (this is the old broken behaviour)
    jar.update_cookies(_make_coulomb_cookie("tok"), response_url=_COOKIE_URL)

    # The short expiry set by the first call is still in the jar, not cleared.
    assert _coulomb_expiry(jar) < time.time() + 5


async def test_set_coulomb_token_survives_original_server_expiry():
    """
    ChargePoint's server sets coulomb_sess with Max-Age=7200. The fix sets
    an explicit long max-age in _set_coulomb_token so that the subsequent
    update_cookies() call overwrites the expiry timestamp in the jar.
    """
    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar()) as session:
        client = ChargePoint("test", session=session)

        # Simulate what the server sends: short-lived cookie
        session.cookie_jar.update_cookies(
            _make_coulomb_cookie("tok", max_age="1"), response_url=_COOKIE_URL
        )

        assert client.coulomb_token == "tok"

        # Our fix: re-set with a long max-age, overwriting the expiry timestamp
        client._set_coulomb_token("tok")

        assert _coulomb_expiry(session.cookie_jar) > time.time() + (
            _COULOMB_SESSION_MAX_AGE - 60
        )


async def test_request_refreshes_coulomb_token(
    aioresponses,
    authenticated_client: ChargePoint,
    account_json: dict,
    global_config: GlobalConfiguration,
):
    """A server cookie rotation updates the next authenticated request header."""
    old_token = authenticated_client.coulomb_token
    new_token = "refreshed-session#D?RNA-US"
    url = global_config.endpoints.accounts_endpoint / "v1/driver/profile/user"
    aioresponses.get(
        url,
        status=200,
        payload=account_json,
        headers={"Set-Cookie": "coulomb_sess=refreshed-session%23D%3FRNA-US; Path=/"},
    )
    aioresponses.get(url, status=200, payload=account_json)

    await authenticated_client.get_account()
    assert authenticated_client.coulomb_token == new_token
    await authenticated_client.get_account()

    rotating_request, next_request = aioresponses.requests[("GET", url)][-2:]
    assert rotating_request.kwargs["headers"]["cp-session-token"] == old_token
    assert next_request.kwargs["headers"]["cp-session-token"] == new_token


async def test_client_login_with_password_datadome(
    aioresponses, global_config_json: dict, global_config: GlobalConfiguration
):
    aioresponses.post(DISCOVERY_API, status=200, payload=global_config_json)
    aioresponses.post(
        f"{global_config.endpoints.sso_endpoint}v1/user/login",
        status=403,
        payload={"url": "https://geo.captcha-delivery.com/captcha/?initialCid=123"},
        content_type="application/json",
    )

    with pytest.raises(DatadomeCaptcha) as exc:
        client = await ChargePoint.create("test")
        await client.login_with_password("demo")

    assert "captcha-delivery.com" in exc.value.captcha


@pytest.mark.parametrize(
    "payload,error",
    [
        ({"url": "https://geo.captcha-delivery.com/captcha/"}, DatadomeCaptcha),
        ({"error": "forbidden"}, CommunicationError),
        (["not", "a", "dict"], CommunicationError),
    ],
)
async def test_request_403_datadome(
    aioresponses, authenticated_client: ChargePoint, global_config, payload, error
):
    url = global_config.endpoints.accounts_endpoint / "v1/driver/profile/user"
    aioresponses.get(url, status=403, payload=payload)

    with pytest.raises(error) as exc:
        await authenticated_client.get_account()

    assert type(exc.value) is error


async def test_client_login_with_sso(
    aioresponses,
    global_config_json: dict,
    global_config: GlobalConfiguration,
    account_json: dict,
):
    coulomb_token = "rAnDomBaSe64EnCodEdDaTaToKeNrAnDomBaSe64EnCodEdD#D???????#RNA-US"
    aioresponses.post(DISCOVERY_API, status=200, payload=global_config_json)
    aioresponses.get(
        f"{global_config.endpoints.portal_domain_endpoint}index.php/nghelper/getSession",
        status=200,
        headers={
            "Set-Cookie": f"coulomb_sess={coulomb_token}; Domain=.chargepoint.com; Path=/"
        },
    )
    aioresponses.get(
        f"{global_config.endpoints.accounts_endpoint}v1/driver/profile/user",
        status=200,
        payload=account_json,
    )

    client = await ChargePoint.create("test")
    await client.login_with_sso_session("some-sso-jwt")

    assert client.coulomb_token == coulomb_token
    assert client.user_id == account_json["user"]["userId"]


async def test_client_login_with_sso_failure(
    aioresponses,
    global_config_json: dict,
    global_config: GlobalConfiguration,
):
    aioresponses.post(DISCOVERY_API, status=200, payload=global_config_json)
    aioresponses.get(
        f"{global_config.endpoints.portal_domain_endpoint}index.php/nghelper/getSession",
        status=401,
    )

    with pytest.raises(InvalidSession):
        client = await ChargePoint.create("test")
        await client.login_with_sso_session("bad-jwt")


async def test_client_logout_failed(aioresponses, authenticated_client: ChargePoint):
    aioresponses.post(
        f"{authenticated_client.global_config.endpoints.sso_endpoint}v1/user/logout",
        status=500,
    )

    with pytest.raises(CommunicationError) as exc:
        await authenticated_client.logout()

    assert exc.value.response.status == 500


async def test_client_get_account(
    aioresponses, authenticated_client: ChargePoint, account_json: dict
):
    aioresponses.get(
        f"{authenticated_client.global_config.endpoints.accounts_endpoint}v1/driver/profile/user",
        status=200,
        payload=account_json,
    )

    acct = await authenticated_client.get_account()
    assert acct.user.user_id == 1234567890


async def test_client_get_account_failure(
    aioresponses, authenticated_client: ChargePoint
):
    aioresponses.get(
        f"{authenticated_client.global_config.endpoints.accounts_endpoint}v1/driver/profile/user",
        status=500,
    )

    with pytest.raises(CommunicationError) as exc:
        await authenticated_client.get_account()

    assert exc.value.response.status == 500


async def test_client_get_vehicles(
    aioresponses, authenticated_client: ChargePoint, electric_vehicle_json: dict
):
    aioresponses.get(
        f"{authenticated_client.global_config.endpoints.accounts_endpoint}v2/driver/vehicle",
        status=200,
        payload=[electric_vehicle_json],
    )

    evs = await authenticated_client.get_vehicles()
    assert len(evs) == 1
    assert evs[0].color == "Green"
    assert evs[0].vehicle_state is None


async def test_client_get_vehicles_with_state(
    aioresponses, authenticated_client: ChargePoint, connected_vehicle_json: dict
):
    aioresponses.get(
        f"{authenticated_client.global_config.endpoints.accounts_endpoint}v2/driver/vehicle",
        status=200,
        payload=[connected_vehicle_json],
    )

    evs = await authenticated_client.get_vehicles()
    assert len(evs) == 1
    assert evs[0].integration_source == "SMART_CAR"
    assert evs[0].vehicle_state is not None
    assert evs[0].vehicle_state.state_of_charge == 57.0
    assert evs[0].vehicle_state.odometer_km == 129634.0


async def test_client_get_vehicles_falls_back_to_v1(
    aioresponses, authenticated_client: ChargePoint, electric_vehicle_json: dict
):
    accounts = authenticated_client.global_config.endpoints.accounts_endpoint
    aioresponses.get(f"{accounts}v2/driver/vehicle", status=404)
    aioresponses.get(
        f"{accounts}v1/driver/vehicle",
        status=200,
        payload=[electric_vehicle_json],
    )

    evs = await authenticated_client.get_vehicles()
    assert len(evs) == 1
    assert evs[0].color == "Green"


async def test_client_get_vehicles_failure(
    aioresponses, authenticated_client: ChargePoint
):
    aioresponses.get(
        f"{authenticated_client.global_config.endpoints.accounts_endpoint}v2/driver/vehicle",
        status=500,
    )

    with pytest.raises(CommunicationError) as exc:
        await authenticated_client.get_vehicles()

    assert exc.value.response.status == 500


async def test_client_get_home_chargers(
    aioresponses, authenticated_client: ChargePoint
):
    aioresponses.get(
        authenticated_client.global_config.endpoints.hcpo_hcm_endpoint
        / "api/v1/configuration/users/1/chargers",
        status=200,
        payload={
            "data": [
                {
                    "id": "1234567890",
                    "label": None,
                    "protocolIdentifier": None,
                    "coordinates": None,
                    "location": None,
                }
            ],
            "pagination": {"nextCursor": "none"},
        },
    )

    chargers = await authenticated_client.get_home_chargers()

    assert len(chargers) == 1
    assert chargers[0] == 1234567890


async def test_client_get_home_chargers_failure(
    aioresponses, authenticated_client: ChargePoint
):
    aioresponses.get(
        authenticated_client.global_config.endpoints.hcpo_hcm_endpoint
        / "api/v1/configuration/users/1/chargers",
        status=500,
    )

    with pytest.raises(CommunicationError) as exc:
        await authenticated_client.get_home_chargers()

    assert exc.value.response.status == 500


async def test_client_get_home_charger_status(
    aioresponses, authenticated_client: ChargePoint, home_charger_json: dict
):
    aioresponses.get(
        f"{authenticated_client.global_config.endpoints.hcpo_hcm_endpoint}api/v1/configuration/users/1/chargers/1234567890/status",
        status=200,
        payload=home_charger_json,
    )

    charger = await authenticated_client.get_home_charger_status(1234567890)

    assert charger.charger_id == 1234567890
    assert charger.amperage_limit == 28
    assert charger.is_plugged_in is True


async def test_client_get_home_charger_status_failure(
    aioresponses, authenticated_client: ChargePoint
):
    aioresponses.get(
        f"{authenticated_client.global_config.endpoints.hcpo_hcm_endpoint}api/v1/configuration/users/1/chargers/1234567890/status",
        status=500,
    )

    with pytest.raises(CommunicationError) as exc:
        await authenticated_client.get_home_charger_status(1234567890)

    assert exc.value.response.status == 500


async def test_client_get_home_charger_technical_info(
    aioresponses,
    authenticated_client: ChargePoint,
    home_charger_tech_info_json: dict,
):
    aioresponses.get(
        authenticated_client.global_config.endpoints.hcpo_hcm_endpoint
        / "api/v1/configuration/users/1/chargers/1234567890/technical-info",
        status=200,
        payload=home_charger_tech_info_json,
    )

    tech = await authenticated_client.get_home_charger_technical_info(1234567890)

    assert tech.software_version == "1.2.3.4"
    assert tech.model_number == "CPH50-NEMA6-50-L23"
    assert tech.stop_charge_supported is True


async def test_client_get_home_charger_technical_info_failure(
    aioresponses,
    authenticated_client: ChargePoint,
):
    aioresponses.get(
        authenticated_client.global_config.endpoints.hcpo_hcm_endpoint
        / "api/v1/configuration/users/1/chargers/1234567890/technical-info",
        status=500,
    )

    with pytest.raises(CommunicationError) as exc:
        await authenticated_client.get_home_charger_technical_info(1234567890)

    assert exc.value.response.status == 500


async def test_client_get_user_charging_status(
    aioresponses,
    authenticated_client: ChargePoint,
    user_charging_status_json: dict,
):
    aioresponses.post(
        f"{authenticated_client.global_config.endpoints.mapcache_endpoint}v2",
        status=200,
        payload={"user_status": user_charging_status_json},
    )

    status = await authenticated_client.get_user_charging_status()

    assert status is not None
    assert status.session_id == 1


async def test_client_set_amperage_limit(
    aioresponses, authenticated_client: ChargePoint
):
    aioresponses.put(
        authenticated_client.global_config.endpoints.hcpo_hcm_endpoint
        / "api/v1/configuration/chargers/1234567890/charge-amperage-limit",
        status=200,
        payload={
            "name": "Charge Amperage Limit",
            "desiredValue": "28",
            "status": "APPLYING",
        },
    )

    assert await authenticated_client.set_amperage_limit(1234567890, 28) is None

    aioresponses.put(
        authenticated_client.global_config.endpoints.hcpo_hcm_endpoint
        / "api/v1/configuration/chargers/1234567890/charge-amperage-limit",
        status=500,
    )

    with pytest.raises(CommunicationError) as exc:
        await authenticated_client.set_amperage_limit(1234567890, 0)

    assert exc.value.response.status == 500


async def test_client_set_led_brightness(
    aioresponses, authenticated_client: ChargePoint
):
    aioresponses.put(
        authenticated_client.global_config.endpoints.hcpo_hcm_endpoint
        / "api/v1/configuration/chargers/1234567890/led-brightness",
        status=200,
        payload={"name": "LED Brightness", "desiredValue": "4", "status": "APPLYING"},
    )

    assert await authenticated_client.set_led_brightness(1234567890, 4) is None

    aioresponses.put(
        authenticated_client.global_config.endpoints.hcpo_hcm_endpoint
        / "api/v1/configuration/chargers/1234567890/led-brightness",
        status=500,
    )

    with pytest.raises(CommunicationError) as exc:
        await authenticated_client.set_led_brightness(1234567890, 4)

    assert exc.value.response.status == 500


async def test_client_get_user_charging_status_not_charging(
    aioresponses,
    authenticated_client: ChargePoint,
):
    aioresponses.post(
        f"{authenticated_client.global_config.endpoints.mapcache_endpoint}v2",
        status=200,
        payload={"user_status": {}},
    )

    status = await authenticated_client.get_user_charging_status()

    assert status is None


async def test_client_get_get_user_charging_status_failure(
    aioresponses, authenticated_client: ChargePoint
):
    aioresponses.post(
        f"{authenticated_client.global_config.endpoints.mapcache_endpoint}v2",
        status=500,
    )

    with pytest.raises(CommunicationError) as exc:
        await authenticated_client.get_user_charging_status()

    assert exc.value.response.status == 500


async def test_client_restart_home_charger(
    aioresponses, authenticated_client: ChargePoint
):
    aioresponses.post(
        authenticated_client.global_config.endpoints.hcpo_hcm_endpoint
        / "api/v1/configuration/users/1/chargers/1234567890/restart",
        status=200,
    )

    assert await authenticated_client.restart_home_charger(1234567890) is None


async def test_client_restart_home_charger_failure(
    aioresponses, authenticated_client: ChargePoint
):
    aioresponses.post(
        authenticated_client.global_config.endpoints.hcpo_hcm_endpoint
        / "api/v1/configuration/users/1/chargers/1234567890/restart",
        status=500,
    )

    with pytest.raises(CommunicationError) as exc:
        await authenticated_client.restart_home_charger(1234567890)

    assert exc.value.response.status == 500


async def test_client_get_home_charger_config(
    aioresponses, authenticated_client: ChargePoint
):
    aioresponses.get(
        authenticated_client.global_config.endpoints.hcpo_hcm_endpoint
        / "api/v1/configuration/users/1/chargers/1234567890/configurations",
        status=200,
        payload={
            "settings": {
                "serialNumber": "214841066755",
                "macAddress": "0024B100000698BA",
                "stationNickname": "ChargePoint Home",
                "streetAddress": "123 Main St",
                "hasUtilityInfo": True,
                "utility": {
                    "id": 22,
                    "name": "Austin Energy",
                    "plans": [
                        {
                            "id": 80693,
                            "name": "Residential",
                            "code": "R",
                            "isEvPlan": False,
                        }
                    ],
                },
                "indicatorLightEcoMode": "OFF",
                "flashlightReset": False,
                "worksWithNest": False,
                "isPairedWithNest": False,
                "isInstalledByInstaller": False,
                "led": {
                    "brightness": {
                        "level": "5",
                        "inProgress": False,
                        "supportedLevels": ["0", "1", "2", "3", "4", "5"],
                        "isEnabled": True,
                    }
                },
            }
        },
    )

    config = await authenticated_client.get_home_charger_config(1234567890)

    assert config.serial_number == "214841066755"
    assert config.station_nickname == "ChargePoint Home"
    assert config.utility.name == "Austin Energy"
    assert config.led_brightness.level == 5
    assert config.led_brightness.supported_levels == [0, 1, 2, 3, 4, 5]


async def test_client_get_home_charger_config_failure(
    aioresponses, authenticated_client: ChargePoint
):
    aioresponses.get(
        authenticated_client.global_config.endpoints.hcpo_hcm_endpoint
        / "api/v1/configuration/users/1/chargers/1234567890/configurations",
        status=500,
    )

    with pytest.raises(CommunicationError) as exc:
        await authenticated_client.get_home_charger_config(1234567890)

    assert exc.value.response.status == 500


async def test_client_get_home_charger_schedule(
    aioresponses, authenticated_client: ChargePoint, home_charger_schedule_json: dict
):
    aioresponses.get(
        authenticated_client.global_config.endpoints.hcpo_hcm_endpoint
        / "api/v1/schedule/charger/1234567890/schedule",
        status=200,
        payload=home_charger_schedule_json,
    )

    schedule = await authenticated_client.get_home_charger_schedule(1234567890)

    assert schedule.schedule_enabled is False
    assert schedule.has_utility_info is True
    assert schedule.default_schedule is not None
    assert schedule.default_schedule.weekdays.start_time == "23:00"
    assert schedule.default_schedule.weekdays.end_time == "07:00"
    assert schedule.default_schedule.weekends.start_time == "19:00"
    assert schedule.default_schedule.weekends.end_time == "15:00"


async def test_client_get_home_charger_schedule_failure(
    aioresponses, authenticated_client: ChargePoint
):
    aioresponses.get(
        authenticated_client.global_config.endpoints.hcpo_hcm_endpoint
        / "api/v1/schedule/charger/1234567890/schedule",
        status=500,
    )

    with pytest.raises(CommunicationError) as exc:
        await authenticated_client.get_home_charger_schedule(1234567890)

    assert exc.value.response.status == 500


async def test_client_set_home_charger_schedule(
    aioresponses,
    authenticated_client: ChargePoint,
    home_charger_schedule_set_json: dict,
):
    aioresponses.put(
        authenticated_client.global_config.endpoints.hcpo_hcm_endpoint
        / "api/v1/schedule/charger/1234567890/schedule",
        status=200,
        payload=home_charger_schedule_set_json,
    )

    schedule = await authenticated_client.set_home_charger_schedule(
        1234567890, "23:00", "07:00", "19:00", "15:00"
    )

    assert schedule.schedule_enabled is True
    assert schedule.user_schedule is not None
    assert schedule.user_schedule.weekdays.start_time == "23:00"
    assert schedule.user_schedule.weekdays.end_time == "07:00"
    assert schedule.user_schedule.weekends.start_time == "19:00"
    assert schedule.user_schedule.weekends.end_time == "15:00"


async def test_client_set_home_charger_schedule_failure(
    aioresponses, authenticated_client: ChargePoint
):
    aioresponses.put(
        authenticated_client.global_config.endpoints.hcpo_hcm_endpoint
        / "api/v1/schedule/charger/1234567890/schedule",
        status=500,
    )

    with pytest.raises(CommunicationError) as exc:
        await authenticated_client.set_home_charger_schedule(
            1234567890, "23:00", "07:00", "19:00", "15:00"
        )

    assert exc.value.response.status == 500


async def test_client_disable_home_charger_schedule(
    aioresponses, authenticated_client: ChargePoint, home_charger_schedule_json: dict
):
    aioresponses.put(
        authenticated_client.global_config.endpoints.hcpo_hcm_endpoint
        / "api/v1/schedule/charger/1234567890/schedule",
        status=200,
        payload={**home_charger_schedule_json, "scheduleEnabled": False},
    )

    schedule = await authenticated_client.disable_home_charger_schedule(1234567890)

    assert schedule.schedule_enabled is False


async def test_client_get_station(
    aioresponses, authenticated_client: ChargePoint, station_info_json: dict
):
    aioresponses.get(
        authenticated_client.global_config.endpoints.mapcache_endpoint
        / "v3/station/info"
        % {"deviceId": "99991111", "use_cache": "false"},
        status=200,
        payload=station_info_json,
    )

    info = await authenticated_client.get_station(99991111)

    assert info.device_id == 99991111
    assert info.name == ["TEST STATION", "PORT A"]
    assert info.address.city == "Testville"
    assert info.station_status_v2 == "available"
    assert info.ports_info.port_count == 1
    assert info.ports_info.ports[0].status_v2 == "available"
    assert info.ports_info.ports[0].power_range.max == 7.2
    assert info.ports_info.ports[0].connector_list[0].plug_type == "J1772"
    assert info.station_price.tou_fees[0].fee.amount == 0.10
    assert info.station_price.guest_fee.amount == 0.99
    assert info.station_price.taxes[0].name == "State Tax"
    assert info.last_charged_date == "2026-01-01"


async def test_client_get_station_failure(
    aioresponses, authenticated_client: ChargePoint
):
    aioresponses.get(
        authenticated_client.global_config.endpoints.mapcache_endpoint
        / "v3/station/info"
        % {"deviceId": "99991111", "use_cache": "false"},
        status=500,
    )

    with pytest.raises(CommunicationError) as exc:
        await authenticated_client.get_station(99991111)

    assert exc.value.response.status == 500


async def test_client_get_nearby_stations(
    aioresponses, authenticated_client: ChargePoint, nearby_stations_json: dict
):
    from python_chargepoint.global_config import ZoomBounds

    aioresponses.post(
        authenticated_client.global_config.endpoints.mapcache_endpoint / "v2",
        status=200,
        payload=nearby_stations_json,
    )
    bounds = ZoomBounds(sw_lat=0.0, sw_lon=0.0, ne_lat=1.0, ne_lon=1.0)
    stations = await authenticated_client.get_nearby_stations(bounds)

    assert len(stations) == 2
    public = stations[0]
    assert public.device_id == 99991111
    assert public.station_status == "available"
    assert public.is_home is False
    assert len(public.ports) == 1
    assert public.ports[0].available_power == 7.2
    home = stations[1]
    assert home.is_home is True
    assert home.charging_status == "fully_charged"
    assert home.charging_info.session_id == 1000000001
    assert home.charging_info.vehicle_info.make == "TestMake"


async def test_client_get_nearby_stations_with_filter(
    aioresponses, authenticated_client: ChargePoint, nearby_stations_json: dict
):
    from python_chargepoint.global_config import ZoomBounds
    from python_chargepoint.types import MapFilter

    aioresponses.post(
        authenticated_client.global_config.endpoints.mapcache_endpoint / "v2",
        status=200,
        payload=nearby_stations_json,
    )
    bounds = ZoomBounds(sw_lat=0.0, sw_lon=0.0, ne_lat=1.0, ne_lon=1.0)
    f = MapFilter(connector_l2=True, connector_combo=True)
    stations = await authenticated_client.get_nearby_stations(bounds, station_filter=f)

    assert len(stations) == 2


async def test_client_get_nearby_stations_failure(
    aioresponses, authenticated_client: ChargePoint
):
    from python_chargepoint.global_config import ZoomBounds

    aioresponses.post(
        authenticated_client.global_config.endpoints.mapcache_endpoint / "v2",
        status=500,
    )
    bounds = ZoomBounds(sw_lat=0.0, sw_lon=0.0, ne_lat=1.0, ne_lon=1.0)

    with pytest.raises(CommunicationError) as exc:
        await authenticated_client.get_nearby_stations(bounds)

    assert exc.value.response.status == 500


async def test_start_session(
    aioresponses,
    authenticated_client: ChargePoint,
    user_charging_status_json: dict,
    charging_status_json: dict,
    caplog,
):
    caplog.set_level(logging.INFO)
    _add_start_function_responses(
        aioresponses=aioresponses,
        global_config=authenticated_client.global_config,
    )

    aioresponses.post(
        f"{authenticated_client.global_config.endpoints.mapcache_endpoint}v2",
        status=200,
        payload={"user_status": user_charging_status_json},
    )
    aioresponses.post(
        authenticated_client.global_config.endpoints.internal_api_gateway_endpoint
        / "driver-bff/v1/sessions/1",
        status=200,
        payload={"charging_status": charging_status_json},
    )

    new = await authenticated_client.start_charging_session(device_id=1)
    assert new.session_id == 1
    assert "Successfully confirmed start command." in caplog.text


def _sent_user_agents(aioresponses) -> list[str]:
    return [
        call.kwargs["headers"]["user-agent"]
        for calls in aioresponses.requests.values()
        for call in calls
    ]


@pytest.mark.parametrize(
    "user_agent,expected",
    [(None, USER_AGENT), ("custom-agent/1.0", "custom-agent/1.0")],
)
async def test_user_agent_used_on_all_requests(
    aioresponses,
    global_config_json: dict,
    global_config: GlobalConfiguration,
    account_json: dict,
    user_agent,
    expected,
):
    coulomb_token = "rAnDomBaSe64EnCodEdDaTaToKeNrAnDomBaSe64EnCodEdD#D???????#RNA-US"
    aioresponses.post(DISCOVERY_API, status=200, payload=global_config_json)
    aioresponses.post(
        f"{global_config.endpoints.sso_endpoint}v1/user/login",
        status=200,
        headers={
            "Set-Cookie": f"coulomb_sess={coulomb_token}; Domain=.chargepoint.com; Path=/"
        },
    )
    aioresponses.get(
        f"{global_config.endpoints.accounts_endpoint}v1/driver/profile/user",
        status=200,
        payload=account_json,
    )

    client = await ChargePoint.create("test", user_agent=user_agent)
    await client.login_with_password("demo")

    agents = _sent_user_agents(aioresponses)
    assert len(agents) == 3  # discovery, login, account profile
    assert set(agents) == {expected}
    await client.close()
