from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EntityCategory
from homeassistant.helpers import device_registry as dr, entity_registry as er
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
from custom_components.sensorbridge_partheland.error_handler import ErrorHandler
from custom_components.sensorbridge_partheland.interfaces import MQTTServiceProtocol
from custom_components.sensorbridge_partheland.parser_service import ParserService
from custom_components.sensorbridge_partheland.runtime import SensorBridgeRuntimeData


def _station(device_id, *fields):
    return {
        "id": device_id,
        "name": device_id,
        "type": "senseBox",
        "topic_pattern": f"senseBox:home/{device_id}",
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
    mqtt.is_topic_active.side_effect = lambda topic: topic in {
        "senseBox:home/station", "senseBox:home/removed"
    }
    mqtt.topic_confirmed_at.return_value = hass.loop.time()
    coordinator = SensorBridgeCoordinator(
        hass,
        entry,
        service,
        mqtt,
        ParserService(hass, service),
        ErrorHandler(hass),
    )
    await coordinator._setup_mqtt_topics()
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


async def test_uv_readings_are_converted_to_watts_per_square_metre(hass, sensor_entry):
    sensor_entry.api.return_value = [
        _station("station", "temperature", "uv"),
        _station("removed", "temperature"),
    ]
    sensor_entry.refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    registry = er.async_get(hass)
    uv_id = registry.async_get_entity_id("sensor", DOMAIN, "station_uv")
    temperature_id = registry.async_get_entity_id("sensor", DOMAIN, "station_temperature")
    assert uv_id is not None and temperature_id is not None

    for payload, expected in (
        (b'{"fields":{"UV-Intensitaet":50,"Temperatur":18.4}}', 0.5),
        (b'{"fields":{"uv":1234,"Temperatur":18.4}}', 12.34),
        (b'{"fields":{"UV-Intensitaet":0,"Temperatur":18.4}}', 0),
    ):
        await sensor_entry.coordinator._handle_mqtt_message("senseBox:home/station", payload)
        await hass.async_block_till_done()
        state = hass.states.get(uv_id)
        assert float(state.state) == pytest.approx(expected)
        assert state.attributes["unit_of_measurement"] == "W/m²"
        assert state.attributes["device_class"] == "irradiance"
        assert float(hass.states.get(temperature_id).state) == 18.4


@pytest.mark.parametrize("legacy", [False, True])
async def test_sensebox_case_temperature_is_diagnostic(hass, sensor_entry, legacy):
    registry = er.async_get(hass)
    if legacy:
        old = registry.async_get_or_create(
            "sensor", DOMAIN, "station_GehaeuseTemp",
            config_entry=sensor_entry.entry, suggested_object_id="meine_gehaeusetemperatur",
        )
    sensor_entry.api.return_value = [
        _station("station", "temperature", "temperature_case"),
        _station("removed", "temperature"),
    ]
    sensor_entry.refresh()
    await hass.async_block_till_done(wait_background_tasks=True)

    case_id = registry.async_get_entity_id("sensor", DOMAIN, "station_temperature_case")
    if legacy:
        assert case_id is None
        case_id = registry.async_get_entity_id("sensor", DOMAIN, "station_GehaeuseTemp")
        assert case_id == old.entity_id
    air_id = registry.async_get_entity_id("sensor", DOMAIN, "station_temperature")
    assert case_id is not None and air_id is not None
    assert registry.async_get(case_id).entity_category is EntityCategory.DIAGNOSTIC
    assert registry.async_get(air_id).entity_category is None
    if not legacy:
        assert registry.async_get(case_id).disabled_by is er.RegistryEntryDisabler.INTEGRATION
        assert hass.states.get(case_id) is None
        registry.async_update_entity(case_id, disabled_by=None)
        assert await hass.config_entries.async_reload(sensor_entry.entry.entry_id)
        await hass.async_block_till_done()
    assert registry.async_get(case_id).disabled_by is None

    await sensor_entry.coordinator._handle_mqtt_message(
        "senseBox:home/station", b'{"fields":{"Temperatur":17.5,"GehaeuseTemp":21.5}}'
    )
    await hass.async_block_till_done()
    assert float(hass.states.get(case_id).state) == 21.5
    assert float(hass.states.get(air_id).state) == 17.5


async def test_optional_sensors_preserve_user_choices_on_reload(hass, sensor_entry):
    registry = er.async_get(hass)
    optional = ("temperature_case", "noise_max", "pm10_max", "pm2_5_max")
    regular = ("temperature", "noise", "pm10", "pm2_5")
    sensor_entry.api.return_value = [
        _station("station", *regular, *optional),
        _station("removed", "temperature"),
    ]
    sensor_entry.refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    ids = {
        field: registry.async_get_entity_id("sensor", DOMAIN, f"station_{field}")
        for field in (*optional, *regular, "__device_meta")
    }
    assert all(ids.values())
    for field, entity_id in ids.items():
        if field in optional:
            assert registry.async_get(entity_id).disabled_by is er.RegistryEntryDisabler.INTEGRATION
            assert hass.states.get(entity_id) is None
        else:
            assert registry.async_get(entity_id).disabled_by is None
            assert hass.states.get(entity_id) is not None

    registry.async_update_entity(ids["noise_max"], disabled_by=None)
    registry.async_update_entity(ids["pm10_max"], disabled_by=er.RegistryEntryDisabler.USER)
    registry.async_update_entity(ids["pm2_5"], disabled_by=er.RegistryEntryDisabler.USER)
    before = {key: registry.async_get(eid).disabled_by for key, eid in ids.items()}
    assert await hass.config_entries.async_reload(sensor_entry.entry.entry_id)
    await hass.async_block_till_done()
    for field, entity_id in ids.items():
        assert registry.async_get_entity_id("sensor", DOMAIN, f"station_{field}") == entity_id
        assert registry.async_get(entity_id).disabled_by is before[field]
        assert (hass.states.get(entity_id) is None) == (before[field] is not None)


async def test_catalog_refresh_skips_only_fully_registered_stations(hass, sensor_entry, mocker):
    create = mocker.spy(sensor, "create_device_entities")
    sensor_entry.refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert create.await_count == 0

    sensor_entry.api.return_value = [
        _station("station", "temperature", "humidity"),
        _station("removed", "temperature"),
    ]
    sensor_entry.refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert create.await_count == 1
    registry = er.async_get(hass)
    assert registry.async_get_entity_id("sensor", DOMAIN, "station_humidity") is not None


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


async def test_catalog_sensor_budget_survives_refresh_and_reload(
    hass, sensor_entry, monkeypatch, mocker
):
    monkeypatch.setattr(
        "custom_components.sensorbridge_partheland.config_service.MAX_CATALOG_SENSORS_PER_DEVICE", 2
    )
    monkeypatch.setattr(sensor, "MAX_CATALOG_SENSORS_PER_DEVICE", 2)
    entry = sensor_entry.entry
    registry = er.async_get(hass)
    sensor_entry.api.return_value = [_station("station", "humidity")]
    sensor_entry.refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert set(entry.data[CONF_DEVICE_METADATA]["station"]["sensors"]) == {
        "temperature", "humidity"
    }

    sensor_entry.api.return_value = [_station("station", "pressure")]
    sensor_entry.refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert set(entry.data[CONF_DEVICE_METADATA]["station"]["sensors"]) == {
        "temperature", "humidity"
    }

    # Auch ein älterer Eintrag ohne vollständig gespeicherten Katalogstand
    # darf bei bereits belegter Registry keine weiteren Sensoren anlegen.
    lookup = mocker.spy(dr.async_get(hass), "async_get_device_by_identifier")
    restarted_service = ConfigService(hass)
    assert [
        entity.unique_id
        for entity in await sensor.create_device_entities(
            sensor_entry.coordinator, "station", restarted_service
        )
    ] == ["station___device_meta"]
    lookup.assert_called_once_with((DOMAIN, "station"), entry.entry_id)
    assert registry.async_get_entity_id("sensor", DOMAIN, "station_pressure") is None
    assert registry.async_get_entity_id("sensor", DOMAIN, "station_temperature") is not None
    assert registry.async_get_entity_id("sensor", DOMAIN, "station_humidity") is not None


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


async def test_empty_station_selection_skips_catalog_refresh(hass, sensor_entry, mocker):
    entry = sensor_entry.entry
    hass.config_entries.async_update_entry(entry, options={CONF_SELECTED_DEVICES: []})
    snapshot = mocker.spy(entry.runtime_data.config_service, "snapshot_devices")
    sensor_entry.api.reset_mock()
    sensor_entry.refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    snapshot.assert_not_awaited()
    sensor_entry.api.assert_not_awaited()


@pytest.mark.parametrize("stage", ["first-snapshot", "catalog", "second-snapshot", "entity-creation"])
async def test_replaced_runtime_discards_pending_discovery(hass, sensor_entry, mocker, stage):
    entry = sensor_entry.entry
    runtime = entry.runtime_data
    registry = er.async_get(hass)
    original_data = dict(entry.data)
    sensor_entry.api.return_value = [_station("station", "temperature", "humidity")]
    if stage == "catalog":
        owner, method = DeviceCatalogClient, "async_get_devices"
    elif stage == "entity-creation":
        owner, method = sensor, "create_device_entities"
    else:
        owner, method = runtime.config_service, "snapshot_devices"

    original = getattr(owner, method)
    calls = 0

    async def replace_after_read(*args, **kwargs):
        nonlocal calls
        result = await original(*args, **kwargs)
        calls += 1
        if calls == (2 if stage == "second-snapshot" else 1):
            entry.runtime_data = None
        return result

    mocker.patch.object(owner, method, side_effect=replace_after_read)
    try:
        sensor_entry.refresh()
        await hass.async_block_till_done(wait_background_tasks=True)
        assert entry.runtime_data is None
        assert registry.async_get_entity_id("sensor", DOMAIN, "station_humidity") is None
        assert entry.data == original_data
    finally:
        entry.runtime_data = runtime


async def test_catalog_refresh_respects_deselection_while_reading_metadata(hass, sensor_entry, mocker):
    entry = sensor_entry.entry
    service = entry.runtime_data.config_service
    sensor_entry.api.return_value = [
        _station("station", "temperature", "humidity"),
        _station("removed", "temperature", "humidity"),
    ]
    snapshot = service.snapshot_devices

    async def deselect_after_discovery(devices):
        metadata = await snapshot(devices)
        if "humidity" in metadata["removed"]["sensors"]:
            hass.config_entries.async_update_entry(entry, options={CONF_SELECTED_DEVICES: ["station"]})
        return metadata

    mocker.patch.object(service, "snapshot_devices", side_effect=deselect_after_discovery)
    sensor_entry.refresh()
    await hass.async_block_till_done(wait_background_tasks=True)
    registry = er.async_get(hass)
    assert registry.async_get_entity_id("sensor", DOMAIN, "station_humidity") is not None
    assert registry.async_get_entity_id("sensor", DOMAIN, "removed_humidity") is None
    assert set(entry.data[CONF_DEVICE_METADATA]) == {"station"}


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


async def test_cleanup_keeps_registered_sensor_when_station_is_missing_from_catalog(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_SELECTED_DEVICES: ["parthe"]})
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    level = registry.async_get_or_create("sensor", DOMAIN, "parthe_water_level", config_entry=entry)
    service = AsyncMock()
    service.get_device_by_id.return_value = None

    await sensor._async_remove_excluded_sensor_entities(hass, entry, ("parthe",), service)

    assert registry.async_get(level.entity_id) is level
    service.is_catalog_sensor_excluded.assert_not_awaited()


async def test_cleanup_uses_longest_existing_station_id(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_SELECTED_DEVICES: ["a", "a_b", "a_b_c"]})
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    record = registry.async_get_or_create(
        "sensor", DOMAIN, "a_b_c_temperature_value", config_entry=entry
    )
    service = AsyncMock()
    service.get_device_by_id.side_effect = lambda device_id: {
        "a": {"id": "a"}, "a_b": {"id": "a_b"}, "a_b_c": None
    }[device_id]
    service.is_catalog_sensor_excluded.return_value = True

    await sensor._async_remove_excluded_sensor_entities(
        hass, entry, ("a", "a_b", "a_b_c"), service
    )

    service.is_catalog_sensor_excluded.assert_awaited_once_with(
        {"id": "a_b"}, "c_temperature_value"
    )
    assert registry.async_get(record.entity_id) is None


async def test_deselection_during_sensor_creation_skips_current_and_next_station(
    hass, sensor_entry, mocker
):
    entry = sensor_entry.entry
    sensor_entry.api.return_value = [
        _station("station", "temperature", "humidity"),
        _station("removed", "temperature", "humidity"),
    ]
    create = sensor.create_device_entities

    async def deselect_during_creation(*args):
        entities = await create(*args)
        hass.config_entries.async_update_entry(entry, options={CONF_SELECTED_DEVICES: []})
        return entities

    mocker.patch.object(sensor, "create_device_entities", side_effect=deselect_during_creation)
    sensor_entry.refresh()
    await hass.async_block_till_done(wait_background_tasks=True)

    registry = er.async_get(hass)
    for station in ("station", "removed"):
        assert registry.async_get_entity_id("sensor", DOMAIN, f"{station}_humidity") is None
    assert not entry.data.get(CONF_DEVICE_METADATA)
