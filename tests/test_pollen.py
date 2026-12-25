from __future__ import annotations

from datetime import UTC, datetime, timedelta
from json import dumps
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from aiohttp import ClientError
from freezegun import freeze_time
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.sensorbridge_partheland import (
    async_remove_config_entry_device,
)
from custom_components.sensorbridge_partheland.const import (
    CONF_INCLUDE_DWD_POLLEN,
    DOMAIN,
    DWD_POLLEN_DEVICE_ID,
    DWD_POLLEN_SOURCE,
    DWD_POLLEN_URL,
)
from custom_components.sensorbridge_partheland.coordinator import DwdPollenCoordinator
from custom_components.sensorbridge_partheland.pollen import (
    PollenDataError,
    create_pollen_entities,
    parse_dwd_pollen,
)


def _json_response(payload):
    response = MagicMock()
    response.__aenter__.return_value = response
    response.headers = {}
    response.status = 200
    response.content_length = None
    response.content.iter_chunked.return_value.__aiter__.return_value = [
        dumps(payload).encode()
    ]
    return response


def _payload() -> dict:
    pollen = {
        "Hasel": {"today": "0", "tomorrow": "0-1", "dayafter_to": "1"},
        "Erle": {"today": "1-2", "tomorrow": "2", "dayafter_to": "2-3"},
        "Esche": {"today": "3", "tomorrow": "-1", "dayafter_to": "0"},
        "Birke": {"today": "0", "tomorrow": "1", "dayafter_to": "2"},
        "Graeser": {"today": "1", "tomorrow": "1-2", "dayafter_to": "2"},
        "Roggen": {"today": "2", "tomorrow": "2-3", "dayafter_to": "3"},
        "Beifuss": {"today": "0-1", "tomorrow": "1", "dayafter_to": "1-2"},
        "Ambrosia": {"today": "-1", "tomorrow": "0", "dayafter_to": "0"},
    }
    return {
        "last_update": "2026-07-23 11:00 Uhr",
        "next_update": "2026-07-24 11:00 Uhr",
        "content": [
            {
                "region_id": 80,
                "partregion_id": 81,
                "region_name": "Tiefland Sachsen",
                "Pollen": pollen,
            }
        ],
    }


def test_parse_dwd_pollen_maps_all_levels_and_forecast_periods():
    parsed = parse_dwd_pollen(
        _payload(),
        now=datetime(2026, 7, 23, 12, tzinfo=UTC),
    )

    assert parsed["last_update"] == "2026-07-23T11:00:00+02:00"
    assert parsed["next_update"] == "2026-07-24T11:00:00+02:00"
    assert parsed["species"]["hazel"] == {
        "today": "none",
        "today_raw": "0",
        "tomorrow": "none_to_low",
        "tomorrow_raw": "0-1",
        "dayafter_to": "low",
        "dayafter_to_raw": "1",
    }
    assert parsed["species"]["alder"]["today"] == "low_to_medium"
    assert parsed["species"]["alder"]["tomorrow"] == "medium"
    assert parsed["species"]["alder"]["dayafter_to"] == "medium_to_high"
    assert parsed["species"]["ash"]["today"] == "high"
    assert parsed["species"]["ash"]["tomorrow"] is None
    assert parsed["species"]["ash"]["tomorrow_raw"] == "-1"
    assert parsed["species"]["ragweed"]["today"] is None
    assert len(parsed["species"]) == 8


def test_parse_dwd_pollen_rejects_missing_region_and_stale_data():
    missing = _payload()
    missing["content"][0]["partregion_id"] = 82
    with pytest.raises(PollenDataError, match="Teilregion"):
        parse_dwd_pollen(
            missing,
            now=datetime(2026, 7, 23, 12, tzinfo=UTC),
        )

    unknown = _payload()
    unknown["content"][0]["Pollen"]["Birke"]["today"] = []
    unknown["content"][0]["Pollen"]["Birke"]["dayafter_to"] = "unbekannter Wert " * 20
    unknown["content"][0]["Pollen"].pop("Ambrosia")
    parsed = parse_dwd_pollen(
        unknown,
        now=datetime(2026, 7, 23, 12, tzinfo=UTC),
    )
    assert parsed["species"]["birch"]["today"] is None
    assert parsed["species"]["birch"]["tomorrow"] == "low"
    assert parsed["species"]["birch"]["dayafter_to_raw"] is None
    assert parsed["species"]["ragweed"] == {
        "today": None,
        "today_raw": None,
        "tomorrow": None,
        "tomorrow_raw": None,
        "dayafter_to": None,
        "dayafter_to_raw": None,
    }

    with pytest.raises(PollenDataError, match="veraltet"):
        parse_dwd_pollen(
            _payload(),
            now=datetime(2026, 7, 24, 16, 1, tzinfo=UTC),
        )


@pytest.mark.parametrize("field", ["last_update", "next_update"])
@pytest.mark.parametrize(
    ("value", "message"),
    [
        (None, "DWD-Aktualisierungszeit fehlt"),
        ("23.07.2026 11:00", "Ungültige DWD-Aktualisierungszeit"),
    ],
)
def test_pollen_rejects_missing_or_malformed_update_times(field, value, message):
    payload = _payload()
    if value is None:
        del payload[field]
    else:
        payload[field] = value

    with pytest.raises(PollenDataError, match=message):
        parse_dwd_pollen(payload, now=datetime(2026, 7, 23, 12, tzinfo=UTC))


def test_pollen_requires_reference_time_with_timezone():
    with pytest.raises(PollenDataError, match="Aktuelle Zeit benötigt eine Zeitzone"):
        parse_dwd_pollen(_payload(), now=datetime(2026, 7, 23, 12))


@pytest.mark.parametrize(
    "species",
    [[], {}, {"hazel": "ungültig"}],
    ids=["invalid-species", "missing-forecast", "invalid-forecast"],
)
async def test_pollen_sensor_clears_previous_value_and_attributes_for_invalid_forecast(hass, species):
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    coordinator = DwdPollenCoordinator(hass, entry)
    hazel = create_pollen_entities(coordinator)[0]
    forecast = parse_dwd_pollen(_payload(), now=datetime(2026, 7, 23, 12, tzinfo=UTC))
    coordinator.async_set_updated_data(forecast)
    assert hazel.native_value == "none"
    assert hazel.extra_state_attributes["level_raw"] == "0"

    coordinator.async_set_updated_data({**forecast, "species": species})

    assert hazel.available
    assert hazel.native_value is None
    assert hazel.extra_state_attributes == {}


async def test_pollen_entities_have_stable_identity_and_forecast_attributes(hass, mocker):
    response = _json_response(_payload())
    session = Mock()
    session.get.side_effect = [response, _json_response({"content": None}), response]
    mocker.patch(
        "custom_components.sensorbridge_partheland.coordinator.async_get_clientsession",
        return_value=session,
    )
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    coordinator = DwdPollenCoordinator(hass, entry)
    entities = create_pollen_entities(coordinator)
    hazel = entities[0]
    assert coordinator.update_interval == timedelta(hours=1)
    assert hazel.native_value is None
    assert hazel.extra_state_attributes == {}

    with freeze_time("2026-07-23T12:00:00+00:00", real_asyncio=True):
        await coordinator.async_refresh()
        assert hazel.available is True
        assert hazel.native_value == "none"

        await coordinator.async_refresh()
        assert hazel.available is False

        await coordinator.async_refresh()
        assert hazel.available is True

    assert session.get.call_args.args == (DWD_POLLEN_URL,)
    assert session.get.call_args.kwargs["headers"] == {"Accept-Encoding": "identity"}
    assert session.get.call_args.kwargs["allow_redirects"] is False
    assert session.get.call_args.kwargs["auto_decompress"] is False

    assert [entity.unique_id for entity in entities] == [
        "dwd_pollen:81:hazel",
        "dwd_pollen:81:alder",
        "dwd_pollen:81:ash",
        "dwd_pollen:81:birch",
        "dwd_pollen:81:grasses",
        "dwd_pollen:81:rye",
        "dwd_pollen:81:mugwort",
        "dwd_pollen:81:ragweed",
    ]
    assert hazel.native_value == "none"
    assert hazel.device_info.identifiers == {(DOMAIN, DWD_POLLEN_DEVICE_ID)}
    assert hazel.device_info.manufacturer == "Deutscher Wetterdienst"
    assert hazel.extra_state_attributes == {
        "level_raw": "0",
        "tomorrow": "0-1",
        "day_after_tomorrow": "1",
        "last_update": "2026-07-23T11:00:00+02:00",
        "next_update": "2026-07-24T11:00:00+02:00",
    }


async def test_pollen_logs_one_unreachable_transition_and_recovery(hass, mocker, caplog):
    response = _json_response(_payload())
    session = Mock()
    session.get.side_effect = [
        response,
        ClientError("DWD nicht erreichbar"),
        ClientError("DWD nicht erreichbar"),
        response,
        response,
    ]
    mocker.patch(
        "custom_components.sensorbridge_partheland.coordinator."
        "async_get_clientsession",
        return_value=session,
    )
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    coordinator = DwdPollenCoordinator(hass, entry)
    listener = Mock()
    unsubscribe = coordinator.async_add_listener(listener)

    with freeze_time("2026-07-23T12:00:00+00:00", real_asyncio=True), caplog.at_level(
        logging.INFO, logger=coordinator.logger.name
    ):
        await coordinator.async_refresh()
        initial_data = coordinator.data
        listener.reset_mock()
        for _ in range(2):
            await coordinator.async_refresh()
            assert coordinator.last_update_success is False
        for _ in range(2):
            await coordinator.async_refresh()
            assert coordinator.last_update_success is True
    unsubscribe()

    records = [
        record
        for record in caplog.records
        if record.name == coordinator.logger.name and record.levelno >= logging.INFO
    ]
    assert [record.getMessage() for record in records] == [
        "DWD Pollenflug Tiefland Sachsen ist nicht erreichbar: DWD nicht erreichbar",
        "DWD Pollenflug Tiefland Sachsen ist wieder erreichbar",
    ]
    assert coordinator.data == initial_data
    assert listener.call_count == 2


async def test_pollen_data_error_is_not_logged_as_unreachable(hass, mocker, caplog):
    response = _json_response({"content": None})

    mocker.patch(
        "custom_components.sensorbridge_partheland.coordinator."
        "async_get_clientsession",
        return_value=SimpleNamespace(get=lambda *args, **kwargs: response),
    )
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    coordinator = DwdPollenCoordinator(hass, entry)

    with caplog.at_level(logging.INFO, logger=coordinator.logger.name):
        await coordinator.async_refresh()

    assert coordinator.last_update_success is False
    assert any(
        "DWD-Pollenflug enthält ungültige Daten" in record.getMessage()
        for record in caplog.records
        if record.name == coordinator.logger.name
    )
    assert not any("nicht erreichbar" in record.getMessage() for record in caplog.records)


async def test_removing_pollen_device_disables_and_stops_source(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_INCLUDE_DWD_POLLEN: True},
    )
    entry.add_to_hass(hass)
    coordinator = AsyncMock()
    entry.runtime_data = SimpleNamespace(
        supplemental_coordinators={DWD_POLLEN_SOURCE: coordinator}
    )

    device_registry = dr.async_get(hass)
    device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, DWD_POLLEN_DEVICE_ID)},
        name="DWD Pollenflug Tiefland Sachsen",
    )
    entity_registry = er.async_get(hass)
    entity = entity_registry.async_get_or_create(
        "sensor",
        DOMAIN,
        "dwd_pollen:81:hazel",
        config_entry=entry,
        device_id=device.id,
        suggested_object_id="dwd_pollen_hasel",
    )

    assert await async_remove_config_entry_device(hass, entry, device) is True

    assert entry.options[CONF_INCLUDE_DWD_POLLEN] is False
    coordinator.async_shutdown.assert_awaited_once_with()
    assert (
        DWD_POLLEN_SOURCE not in entry.runtime_data.supplemental_coordinators
    )
    assert entity_registry.async_get(entity.entity_id) is None


async def test_failed_pollen_shutdown_keeps_runtime_reference(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_INCLUDE_DWD_POLLEN: True},
    )
    entry.add_to_hass(hass)
    coordinator = AsyncMock()
    coordinator.async_shutdown.side_effect = [
        RuntimeError("shutdown failed"),
        None,
    ]
    entry.runtime_data = SimpleNamespace(
        supplemental_coordinators={DWD_POLLEN_SOURCE: coordinator}
    )

    device_registry = dr.async_get(hass)
    device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, DWD_POLLEN_DEVICE_ID)},
        name="DWD Pollenflug Tiefland Sachsen",
    )

    assert await async_remove_config_entry_device(hass, entry, device) is False

    assert entry.options[CONF_INCLUDE_DWD_POLLEN] is False
    assert (
        entry.runtime_data.supplemental_coordinators[DWD_POLLEN_SOURCE]
        is coordinator
    )

    assert await async_remove_config_entry_device(hass, entry, device) is True

    assert coordinator.async_shutdown.await_count == 2
    assert (
        DWD_POLLEN_SOURCE
        not in entry.runtime_data.supplemental_coordinators
    )
