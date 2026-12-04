from datetime import datetime
from python_chargepoint.types import (
    ElectricVehicle,
    Account,
    HomeChargerStatus,
    HomeChargerTechnicalInfo,
    UserChargingStatus,
)


def test_electric_vehicle_from_json(electric_vehicle_json: dict):
    ev = ElectricVehicle.model_validate(electric_vehicle_json)

    assert ev.year == 2021
    assert ev.color == "Green"
    assert ev.make == "Pytest"
    assert ev.model == "Test"
    assert ev.charging_speed == 11.0
    assert ev.dc_charging_speed == 150.0
    assert ev.image_url == "https://pytest.com"
    assert ev.primary_vehicle is True
    assert ev.nickname == ""
    assert ev.integration_source == ""
    assert ev.vehicle_state is None


def test_electric_vehicle_with_state_from_json(connected_vehicle_json: dict):
    ev = ElectricVehicle.model_validate(connected_vehicle_json)

    assert ev.id == 4242
    assert ev.nickname == "Testmobile"
    assert ev.integration_source == "SMART_CAR"
    assert ev.make == "Pytest"

    state = ev.vehicle_state
    assert state is not None
    assert state.vehicle_id == "00000000-0000-4000-8000-000000000000"
    assert state.state_of_charge == 57.0
    assert state.range_km == 185.0
    assert state.battery_capacity == 82.0
    assert state.odometer_km == 129634.0
    assert state.charge_limit == 100.0
    assert state.location is not None
    assert state.location.latitude == 12.5
    assert state.location.longitude == -45.25
    assert state.location.location_type == "LAST_PARKED"


def test_electric_vehicle_with_partial_state(connected_vehicle_json: dict):
    connected_vehicle_json["nickname"] = None
    connected_vehicle_json["vehicleState"] = {
        "vehicleId": "abc",
        "battery": {"stateOfCharge": 40.0, "nominalCapacity": None},
        "odometer": None,
    }
    ev = ElectricVehicle.model_validate(connected_vehicle_json)

    assert ev.nickname == ""
    state = ev.vehicle_state
    assert state is not None
    assert state.state_of_charge == 40.0
    assert state.range_km is None
    assert state.battery_capacity is None
    assert state.odometer_km is None
    assert state.charge_limit is None
    assert state.location is None


def test_account_from_json(account_json: dict):
    acct = Account.model_validate(account_json)

    assert acct.user.email == "test@pytest.com"
    assert acct.user.evatar_url == "https://pytest.com"
    assert acct.user.family_name == "Test"
    assert acct.user.full_name == "Pytest Test"
    assert acct.user.given_name == "Pytest"
    assert acct.user.phone == "1234567890"
    assert acct.user.phone_country_id == 1
    assert acct.user.user_id == 1234567890
    assert acct.user.username == "pytest"

    assert acct.account_balance.account_number == "1234567890"
    assert acct.account_balance.account_state == "test"
    assert acct.account_balance.amount == "0.0"
    assert acct.account_balance.currency == "USD"


def test_account_from_json_no_phone_country(account_json: dict):
    del account_json["user"]["phoneCountryId"]
    del account_json["user"]["phone"]

    acct = Account.model_validate(account_json)
    assert acct.user.phone_country_id is None
    assert acct.user.phone is None


def test_home_charger_status_from_json(timestamp: datetime, home_charger_json: dict):
    home = HomeChargerStatus.model_validate({"charger_id": 1, **home_charger_json})

    assert home.charger_id == 1
    assert home.brand == "CP"
    assert home.is_plugged_in is True
    assert home.is_connected is True
    assert home.charging_status == "AVAILABLE"
    assert home.is_reminder_enabled is False
    assert home.plug_in_reminder_time == "0:00"
    assert home.model == "HOME FLEX"
    assert home.mac_address == "00:00:00:00:00:00"
    assert home.amperage_limit == 28
    assert home.possible_amperage_limits == [
        20,
        21,
        22,
        23,
        24,
        25,
        26,
        27,
        28,
        29,
        30,
        31,
        32,
    ]


def test_home_charger_technical_info_from_json(
    timestamp: datetime, home_charger_tech_info_json: dict
):
    tech = HomeChargerTechnicalInfo.model_validate(home_charger_tech_info_json)

    assert tech.model_number == "CPH50-NEMA6-50-L23"
    assert tech.serial_number == "1234567890"
    assert tech.wifi_mac == "00:00:00:00:00:00"
    assert tech.software_version == "1.2.3.4"
    assert tech.last_ota_update == timestamp
    assert tech.device_ip == "10.0.0.1"
    assert tech.last_connected_at == timestamp
    assert tech.stop_charge_supported


def test_home_charger_technical_info_without_ip(home_charger_tech_info_json):
    del home_charger_tech_info_json["deviceIp"]
    tech = HomeChargerTechnicalInfo.model_validate(home_charger_tech_info_json)

    assert tech.device_ip is None


def test_user_charging_status_from_json(timestamp, user_charging_status_json: dict):
    status = UserChargingStatus.model_validate(user_charging_status_json)

    assert status.session_id == 1
    assert status.start_time == timestamp
    assert status.state == "in_use"
    assert len(status.stations) == 1
    assert status.stations[0].name == "CP HOME"
    assert status.stations[0].id == 1
    assert status.stations[0].latitude == 30.0
    assert status.stations[0].longitude == 70.0


def test_user_charging_status_unknown_state_from_json(caplog, timestamp):
    json = {
        "charging": {
            "sessionId": 1,
            "startTimeUTC": timestamp.timestamp(),
            "stations": [],
        }
    }

    UserChargingStatus.model_validate(json)
    assert "Charging status returned without a state." in caplog.text
