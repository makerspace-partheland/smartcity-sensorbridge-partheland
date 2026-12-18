from __future__ import annotations

import asyncio
import time
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import PropertyMock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.sensorbridge_partheland.api_client import DeviceCatalogClient
from custom_components.sensorbridge_partheland.const import (
    CONF_DEVICE_METADATA,
    CONF_INCLUDE_DWD_POLLEN,
    CONF_SELECTED_DEVICES,
    CONF_SELECTED_MEDIAN_ENTITIES,
    CONFIG_ENTRY_VERSION,
    DOMAIN,
    DWD_POLLEN_SOURCE,
)
from custom_components.sensorbridge_partheland.coordinator import DwdPollenCoordinator
from custom_components.sensorbridge_partheland.mqtt_service import (
    MQTTConnectionError,
    MQTTService,
    MQTTSubscriptionError,
)
from custom_components.sensorbridge_partheland.pollen import POLLEN_SPECIES


_STATION_ID = "hourly-station"
_TOPIC = f"sensoren/{_STATION_ID}"
_TEMPERATURE_UNIQUE_ID = f"{_STATION_ID}_air_temperature"
_POLLEN_UNIQUE_ID = "dwd_pollen:81:hazel"


@pytest.fixture
def mqtt_startup(mocker):
    status = SimpleNamespace(connected=True, subscribed=True, checked=asyncio.Event())

    async def verify(service, expected_topics, *, require_all=True):
        assert set(expected_topics) == {_TOPIC}
        assert _TOPIC in service._callbacks
        status.checked.set()
        if not status.connected:
            raise MQTTConnectionError("MQTT CONNACK not received")
        if not status.subscribed:
            raise MQTTSubscriptionError("MQTT SUBACK not received")
        service._active_subscriptions.add(_TOPIC)
        service._topic_confirmed_at[_TOPIC] = time.monotonic()

    verification = mocker.patch.object(
        MQTTService, "async_verify_subscriptions", autospec=True, side_effect=verify
    )
    mocker.patch.object(MQTTService, "connect", return_value=True)
    mocker.patch.object(
        MQTTService,
        "is_connected",
        new_callable=PropertyMock,
        side_effect=lambda: status.connected,
    )
    mocker.patch.object(
        MQTTService,
        "subscriptions_ready",
        new_callable=PropertyMock,
        side_effect=lambda: status.connected and status.subscribed,
    )
    mocker.patch.object(
        MQTTService,
        "restore_subscriptions",
        side_effect=lambda: status.connected and status.subscribed,
    )
    return status, verification


@pytest.fixture
def station_catalog(mocker):
    station = {
        "id": _STATION_ID,
        "name": "Stündliche Messstelle",
        "type": "Temperature",
        "topic_pattern": _TOPIC,
        "sensors": ["air_temperature"],
        "sensor_metadata": {"air_temperature": {"unit": "°C"}},
    }
    fetch = mocker.patch.object(
        DeviceCatalogClient, "async_get_devices", return_value=[station]
    )
    return station, fetch


@pytest.fixture
async def config_entry(hass, station_catalog):
    station, _ = station_catalog
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=CONFIG_ENTRY_VERSION,
        data={CONF_DEVICE_METADATA: {_STATION_ID: station}},
        options={CONF_SELECTED_DEVICES: [_STATION_ID]},
    )
    entry.add_to_hass(hass)
    yield entry
    if entry.state in (ConfigEntryState.LOADED, ConfigEntryState.SETUP_RETRY):
        await hass.config_entries.async_unload(entry.entry_id)


def _entity_id(hass, unique_id):
    return er.async_get(hass).async_get_entity_id("sensor", DOMAIN, unique_id)


async def test_hourly_mqtt_station_loads_after_subscription_ack_without_measurement(
    hass, config_entry, mqtt_startup
):
    _, verification = mqtt_startup

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.LOADED
    coordinator = config_entry.runtime_data.coordinator
    assert coordinator.last_update_success
    assert coordinator.data == {}
    verification.assert_awaited_once()
    entity_id = _entity_id(hass, _TEMPERATURE_UNIQUE_ID)
    assert entity_id is not None
    assert hass.states.get(entity_id).state == STATE_UNKNOWN


@pytest.mark.parametrize("connected", [False, True], ids=["no-connack", "no-suback"])
async def test_mqtt_only_setup_is_retried_until_connection_and_topic_are_confirmed(
    hass, freezer, config_entry, mqtt_startup, connected
):
    status, verification = mqtt_startup
    status.connected = connected
    status.subscribed = False

    assert not await hass.config_entries.async_setup(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert config_entry.runtime_data is None
    assert _entity_id(hass, _TEMPERATURE_UNIQUE_ID) is None
    verification.assert_awaited_once()

    status.connected = status.subscribed = True
    loaded = asyncio.Event()

    def notify_when_loaded():
        if config_entry.state is ConfigEntryState.LOADED:
            loaded.set()

    unsubscribe = config_entry.async_on_state_change(notify_when_loaded)
    try:
        freezer.tick(timedelta(seconds=60))
        async_fire_time_changed(hass)
        await asyncio.wait_for(loaded.wait(), timeout=10)
    finally:
        unsubscribe()
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.LOADED
    assert verification.await_count == 2
    assert _entity_id(hass, _TEMPERATURE_UNIQUE_ID) is not None


async def test_selected_station_without_topic_is_retried(
    hass, config_entry, mqtt_startup, station_catalog
):
    _, verification = mqtt_startup
    _, fetch = station_catalog
    fetch.return_value = []
    hass.config_entries.async_update_entry(
        config_entry,
        data={CONF_DEVICE_METADATA: {_STATION_ID: {"id": _STATION_ID, "type": "Unknown"}}},
    )

    assert not await hass.config_entries.async_setup(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert config_entry.runtime_data is None
    verification.assert_not_awaited()


async def test_removed_median_does_not_prevent_selected_station_from_loading(
    hass, config_entry, mqtt_startup,
):
    _, verification = mqtt_startup
    hass.config_entries.async_update_entry(
        config_entry,
        options={**config_entry.options, CONF_SELECTED_MEDIAN_ENTITIES: ["median_removed"]},
    )

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.LOADED
    assert config_entry.options[CONF_SELECTED_MEDIAN_ENTITIES] == ["median_removed"]
    assert _entity_id(hass, _TEMPERATURE_UNIQUE_ID) is not None
    verification.assert_awaited_once()


async def test_working_pollen_source_loads_when_mqtt_is_unavailable(
    hass, config_entry, mqtt_startup, mocker
):
    status, verification = mqtt_startup
    status.connected = status.subscribed = False
    hass.config_entries.async_update_entry(
        config_entry, options={**config_entry.options, CONF_INCLUDE_DWD_POLLEN: True}
    )
    forecast = {
        "today": "high",
        "today_raw": "3",
        "tomorrow_raw": "2",
        "dayafter_to_raw": "1",
    }
    pollen_started = asyncio.Event()
    release_pollen = asyncio.Event()

    async def read_forecast():
        pollen_started.set()
        await release_pollen.wait()
        return {
            "species": {species: dict(forecast) for species in POLLEN_SPECIES},
            "last_update": "2026-07-23T11:00:00+02:00",
            "next_update": "2026-07-24T11:00:00+02:00",
        }

    refresh = mocker.patch.object(
        DwdPollenCoordinator,
        "_async_update_data",
        side_effect=read_forecast,
    )

    async with asyncio.TaskGroup() as tasks:
        setup = tasks.create_task(hass.config_entries.async_setup(config_entry.entry_id))
        try:
            async with asyncio.timeout(10):
                await status.checked.wait()
                await pollen_started.wait()
            assert config_entry.state is ConfigEntryState.SETUP_IN_PROGRESS
        finally:
            release_pollen.set()

    assert setup.result()
    await hass.async_block_till_done()

    assert config_entry.state is ConfigEntryState.LOADED
    runtime = config_entry.runtime_data
    assert not runtime.coordinator.last_update_success
    assert runtime.supplemental_coordinators[DWD_POLLEN_SOURCE].last_update_success
    verification.assert_awaited_once()
    refresh.assert_awaited_once()
    pollen_id = _entity_id(hass, _POLLEN_UNIQUE_ID)
    station_id = _entity_id(hass, _TEMPERATURE_UNIQUE_ID)
    assert pollen_id is not None
    assert hass.states.get(pollen_id).state == "high"
    assert station_id is not None
    assert hass.states.get(station_id).state == STATE_UNAVAILABLE


async def test_setup_is_retried_when_both_mqtt_and_selected_pollen_source_fail(
    hass, config_entry, mqtt_startup, mocker
):
    status, verification = mqtt_startup
    status.connected = status.subscribed = False
    hass.config_entries.async_update_entry(
        config_entry, options={**config_entry.options, CONF_INCLUDE_DWD_POLLEN: True}
    )
    refresh = mocker.patch.object(
        DwdPollenCoordinator, "_async_update_data", side_effect=UpdateFailed("DWD unavailable")
    )

    assert not await hass.config_entries.async_setup(config_entry.entry_id)
    assert config_entry.state is ConfigEntryState.SETUP_RETRY
    assert config_entry.runtime_data is None
    verification.assert_awaited_once()
    refresh.assert_awaited_once()
    assert _entity_id(hass, _POLLEN_UNIQUE_ID) is None
    assert _entity_id(hass, _TEMPERATURE_UNIQUE_ID) is None
