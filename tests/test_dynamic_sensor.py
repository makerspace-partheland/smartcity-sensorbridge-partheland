from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_time_interval
from pytest_homeassistant.common import MockConfigEntry

from custom_components import sensorbridge_partheland
from custom_components.sensorbridge_partheland import sensor
from custom_components.sensorbridge_partheland.api_client import (
    DeviceCatalogClient,
    DeviceCatalogError,
)
from custom_components.sensorbridge_partheland.config_service import ConfigService
from custom_components.sensorbridge_partheland.const import (
    CONF_DEVICE_METADATA,
    CONF_SELECTED_DEVICES,
    CONFIG_ENTRY_VERSION,
    DOMAIN,
)
from custom_components.sensorbridge_partheland.coordinator import SensorBridgeCoordinator
from custom_components.sensorbridge_partheland.entity_factory import EntityFactory
from custom_components.sensorbridge_partheland.error_handler import ErrorHandler
from custom_components.sensorbridge_partheland.interfaces import MQTTServiceProtocol
from custom_components.sensorbridge_partheland.parser_service import ParserService
from custom_components.sensorbridge_partheland.runtime import SensorBridgeRuntimeData


def _station(device_id, *fields):
    return {
        "id": device_id,
        "name": device_id,
        "type": "senseBox",
        "sensors": list(fields),
        "sensor_metadata": {},
    }


@pytest.fixture
async def sensor_entry(hass, mocker):
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=CONFIG_ENTRY_VERSION,
        data={CONF_SELECTED_DEVICES: ["station", "removed"]},
    )
    entry.add_to_hass(hass)
    service = ConfigService(hass)
    api = mocker.patch.object(
        DeviceCatalogClient,
        "async_get_devices",
        return_value=[_station("station", "temperature"), _station("removed", "temperature")],
    )
    cancel_interval = None

    def track_catalog_interval(*args, **kwargs):
        nonlocal cancel_interval
        cancel_interval = Mock(wraps=async_track_time_interval(*args, **kwargs))
        return cancel_interval

    timer = mocker.patch.object(
        sensor, "async_track_time_interval", side_effect=track_catalog_interval
    )
    mqtt = AsyncMock(spec=MQTTServiceProtocol)
    mqtt.is_connected = True
    coordinator = SensorBridgeCoordinator(
        hass,
        entry,
        service,
        mqtt,
        ParserService(hass, service),
        EntityFactory(hass, service),
        ErrorHandler(hass),
    )
    runtime = SensorBridgeRuntimeData(
        config_service=service, coordinator=coordinator, supplemental_coordinators={}
    )

    async def setup_sensor_platform(hass, entry):
        entry.runtime_data = runtime
        await hass.config_entries.async_forward_entry_setups(entry, ("sensor",))
        return True

    async def unload_sensor_platform(hass, entry):
        unloaded = await hass.config_entries.async_unload_platforms(entry, ("sensor",))
        if unloaded:
            await coordinator.async_shutdown()
        return unloaded

    mocker.patch.object(
        sensorbridge_partheland, "async_setup_entry", side_effect=setup_sensor_platform
    )
    mocker.patch.object(
        sensorbridge_partheland, "async_unload_entry", side_effect=unload_sensor_platform
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    _, on_interval, interval = timer.call_args.args
    assert interval == timedelta(minutes=15)
    assert cancel_interval is not None
    yield SimpleNamespace(
        entry=entry,
        coordinator=coordinator,
        api=api,
        cancel_interval=cancel_interval,
        refresh=lambda: on_interval(datetime.now(UTC)),
    )
    if entry.state is ConfigEntryState.LOADED:
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_catalog_adds_new_fields_and_keeps_recent_fields_after_an_outage(
    hass, sensor_entry
):
    entry = sensor_entry.entry
    coordinator = sensor_entry.coordinator
    registry = er.async_get(hass)
    temperature_id = registry.async_get_entity_id("sensor", DOMAIN, "station_temperature")
    assert temperature_id is not None
    hass.config_entries.async_update_entry(entry, data={CONF_SELECTED_DEVICES: ["station"]})

    fresh_catalog = [
        _station("station", "humidity"),
        _station("removed", "temperature", "humidity"),
        _station("unselected", "humidity"),
    ]
    sensor_entry.api.side_effect = [
        DeviceCatalogError("Katalogdienst vorübergehend nicht erreichbar"),
        fresh_catalog,
        fresh_catalog,
        [_station("station", "temperature")],
    ]

    sensor_entry.refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert registry.async_get_entity_id("sensor", DOMAIN, "station_humidity") is None

    sensor_entry.refresh()
    sensor_entry.refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    humidity_id = registry.async_get_entity_id("sensor", DOMAIN, "station_humidity")
    assert humidity_id is not None
    assert registry.async_get_entity_id("sensor", DOMAIN, "station_temperature") == temperature_id
    assert registry.async_get_entity_id("sensor", DOMAIN, "removed_humidity") is None
    assert registry.async_get_entity_id("sensor", DOMAIN, "unselected_humidity") is None
    assert entry.runtime_data.coordinator is coordinator
    assert entry.data[CONF_SELECTED_DEVICES] == ["station"]
    assert set(entry.data[CONF_DEVICE_METADATA]["station"]["sensors"]) == {
        "temperature", "humidity"
    }
    assert sensor_entry.api.await_count == 3

    for _ in range(2):
        sensor_entry.refresh()
        await hass.async_block_till_done(wait_background_tasks=True)
    await coordinator._handle_mqtt_message(
        "senseBox:home/station", b'{"fields":{"temperature":15,"humidity":54}}'
    )
    await hass.async_block_till_done()
    assert float(hass.states.get(temperature_id).state) == 15
    assert float(hass.states.get(humidity_id).state) == 54
    assert registry.async_get_entity_id("sensor", DOMAIN, "station_humidity") == humidity_id


async def test_unload_cancels_pending_catalog_request(hass, sensor_entry):
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def pending_catalog():
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    sensor_entry.api.side_effect = pending_catalog
    sensor_entry.refresh()
    await asyncio.wait_for(started.wait(), timeout=10)

    assert await hass.config_entries.async_unload(sensor_entry.entry.entry_id)
    assert cancelled.is_set()
    sensor_entry.cancel_interval.assert_called_once_with()
    sensor_entry.api.reset_mock()
    sensor_entry.refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    sensor_entry.api.assert_not_awaited()


async def test_setup_removes_previously_registered_technical_water_level_fields(
    hass,
):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SELECTED_DEVICES: ["parthe"]},
    )
    entry.add_to_hass(hass)
    service = ConfigService(hass)
    service._catalog = [
        {
            "id": "parthe",
            "name": "Parthe 1",
            "type": "WaterLevel",
            "sensors": ["water_level", "latitude", "longitude"],
            "sensor_metadata": {},
        }
    ]
    registry = er.async_get(hass)
    water_level = registry.async_get_or_create(
        "sensor", DOMAIN, "parthe_water_level", config_entry=entry
    )
    latitude = registry.async_get_or_create(
        "sensor", DOMAIN, "parthe_latitude", config_entry=entry
    )
    longitude = registry.async_get_or_create(
        "sensor", DOMAIN, "parthe_longitude", config_entry=entry
    )

    legacy_battery = registry.async_get_or_create(
        "sensor", DOMAIN, "parthe_Bat_V", config_entry=entry
    )

    await sensor._async_remove_excluded_sensor_entities(
        hass, entry, ("parthe",), service
    )

    assert registry.async_get(water_level.entity_id) is not None
    assert registry.async_get(latitude.entity_id) is None
    assert registry.async_get(longitude.entity_id) is None
    assert registry.async_get(legacy_battery.entity_id) is None
