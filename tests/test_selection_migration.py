from __future__ import annotations

from copy import deepcopy
from unittest.mock import PropertyMock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EntityCategory
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant.common import MockConfigEntry

from custom_components.sensorbridge_partheland import (
    async_migrate_entry,
    async_remove_config_entry_device,
)
from custom_components.sensorbridge_partheland.api_client import (
    DeviceCatalogClient,
    DeviceCatalogError,
)
from custom_components.sensorbridge_partheland.const import (
    CONF_DEVICE_METADATA,
    CONF_INCLUDE_DWD_POLLEN,
    CONF_INCLUDE_DWD_PRECIPITATION_BELGERSHAIN,
    CONF_INCLUDE_DWD_PRECIPITATION_BRANDIS,
    CONF_INCLUDE_GEOBOX_BRANDIS,
    CONF_SELECTED_DEVICES,
    CONF_SELECTED_MEDIAN_ENTITIES,
    CONFIG_ENTRY_VERSION,
    DOMAIN,
    DWD_POLLEN_SOURCE,
    DWD_PRECIPITATION_STATIONS,
    GEOBOX_BRANDIS_SOURCE,
    NAME,
)
from custom_components.sensorbridge_partheland.coordinator import (
    DwdPollenCoordinator,
    DwdPrecipitationCoordinator,
    GeoBoxBrandisCoordinator,
)
from custom_components.sensorbridge_partheland.mqtt_service import MQTTService


_LEGACY_SELECTION = {
    CONF_SELECTED_DEVICES: ["legacy-station"],
    CONF_SELECTED_MEDIAN_ENTITIES: ["median_Naunhof"],
    CONF_INCLUDE_DWD_POLLEN: True,
    CONF_INCLUDE_DWD_PRECIPITATION_BRANDIS: False,
    CONF_INCLUDE_DWD_PRECIPITATION_BELGERSHAIN: True,
    CONF_INCLUDE_GEOBOX_BRANDIS: False,
}

_OVERRIDING_SELECTION = {
    CONF_SELECTED_DEVICES: ["option-station"],
    CONF_SELECTED_MEDIAN_ENTITIES: ["median_Brandis"],
    CONF_INCLUDE_DWD_POLLEN: False,
    CONF_INCLUDE_DWD_PRECIPITATION_BRANDIS: True,
    CONF_INCLUDE_DWD_PRECIPITATION_BELGERSHAIN: False,
    CONF_INCLUDE_GEOBOX_BRANDIS: True,
}


def _cached_station(device_id: str) -> dict:
    return {
        "id": device_id,
        "name": f"Messstelle {device_id}",
        "type": "senseBox",
        "topic_pattern": f"senseBox:home/{device_id}",
        "latitude": 51.27,
        "longitude": 12.59,
        "sensors": ["temperature"],
        "sensor_metadata": {"temperature": {"unit": "°C"}},
    }


@pytest.fixture
def offline_sources(mocker) -> None:
    mocker.patch.object(
        DeviceCatalogClient,
        "async_get_devices",
        side_effect=DeviceCatalogError("Der Messstellenkatalog ist nicht erreichbar"),
    )
    mocker.patch.object(MQTTService, "connect", return_value=True)
    mocker.patch.object(MQTTService, "async_verify_subscriptions", return_value=None)
    for property_name in ("is_connected", "subscriptions_ready"):
        mocker.patch.object(
            MQTTService, property_name, new_callable=PropertyMock, return_value=True
        )
    for coordinator in (
        DwdPollenCoordinator,
        DwdPrecipitationCoordinator,
        GeoBoxBrandisCoordinator,
    ):
        mocker.patch.object(coordinator, "_async_update_data", return_value={})


async def test_device_classes_preserve_registered_sensors_and_readings(hass, mocker, offline_sources):
    sources = {
        "station": ("senseBox", {"pressure": 997.5}),
        "soil": ("Moisture", {"soil_moisture": 32.5}),
        "leaf": ("Moisture", {"leaf_moisture": 73}),
        "river": ("WaterLevel", {"water_level": 30.1}),
        "tank": ("WaterLevel", {"water_depth": 84.2}),
    }
    metadata = {
        key: {**_cached_station(key), "type": kind, "sensors": list(values)}
        for key, (kind, values) in sources.items()
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        data={
            CONF_DEVICE_METADATA: metadata,
            CONF_SELECTED_DEVICES: list(sources),
            CONF_SELECTED_MEDIAN_ENTITIES: ["median_Naunhof"],
        },
    )
    entry.add_to_hass(hass)
    mocker.patch.object(MQTTService, "is_topic_active", return_value=True)
    registry = er.async_get(hass)
    expected = {
        "station_Luftdruck": ("atmospheric_pressure", "hPa", 997.5),
        "median_Naunhof_Luftdruck": ("atmospheric_pressure", "hPa", 1001.2),
        "soil_soil_moisture": ("moisture", "%", 32.5),
        "leaf_leaf_moisture": ("moisture", "%", 73),
        "river_water_level": ("distance", "cm", 30.1),
        "tank_water_depth": ("distance", "cm", 84.2),
    }
    ids = {
        key: registry.async_get_or_create(
            "sensor", DOMAIN, key, config_entry=entry,
            suggested_object_id=f"bestehend_{index}",
            original_device_class="pressure" if key.endswith("Luftdruck") else None,
        ).entity_id
        for index, key in enumerate(expected)
    }

    def check_states():
        for key, (device_class, unit, value) in expected.items():
            assert registry.async_get_entity_id("sensor", DOMAIN, key) == ids[key]
            state = hass.states.get(ids[key])
            assert state.attributes["device_class"] == device_class
            assert state.attributes["unit_of_measurement"] == unit
            assert float(state.state) == value
            assert registry.async_get(ids[key]).original_device_class == device_class
        for source in (*sources, "median_Naunhof"):
            status_id = registry.async_get_entity_id("sensor", DOMAIN, f"{source}___device_meta")
            status = hass.states.get(status_id)
            assert status.state == "Online"
            assert status.attributes["device_class"] == "enum"
            assert set(status.attributes["options"]) == {"Online", "Offline", "Veraltet"}
            assert registry.async_get(status_id).entity_category is EntityCategory.DIAGNOSTIC

    try:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        coordinator = entry.runtime_data.coordinator
        for source, (_, values) in sources.items():
            await coordinator.update_sensor_data(source, values)
        await coordinator.update_sensor_data("median_Naunhof", {"Luftdruck": 1001.2})
        await hass.async_block_till_done()
        check_states()
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        check_states()
    finally:
        if entry.state is ConfigEntryState.LOADED:
            await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    ("legacy_version", "existing_selection", "omitted_key"),
    [
        (1, {}, None),
        (2, {}, None),
        (2, _OVERRIDING_SELECTION, None),
        (2, {}, CONF_INCLUDE_DWD_PRECIPITATION_BRANDIS),
    ],
    ids=["v1", "v2", "v2-options-precedence", "v2-absent-setting"],
)
async def test_migration_then_reload_preserves_selection_and_registry(
    hass, offline_sources, legacy_version, existing_selection, omitted_key
):
    legacy_selection = dict(_LEGACY_SELECTION)
    if omitted_key is not None:
        legacy_selection.pop(omitted_key)
    effective_selection = {**legacy_selection, **existing_selection}

    station_id = effective_selection[CONF_SELECTED_DEVICES][0]
    median_id = effective_selection[CONF_SELECTED_MEDIAN_ENTITIES][0]
    metadata = {"legacy-station": _cached_station("legacy-station")}
    if station_id != "legacy-station":
        metadata[station_id] = _cached_station(station_id)
    stored_data = {CONF_DEVICE_METADATA: metadata, "legacy_note": {"source": "cache"}}
    stored_options = {"existing_option": ["keep"]}
    entry_id = "sensorbridge-selection-migration"
    unique_id = "sensorbridge-existing"
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=NAME,
        entry_id=entry_id,
        unique_id=unique_id,
        version=legacy_version,
        data=deepcopy({**stored_data, **legacy_selection}),
        options=deepcopy({**stored_options, **existing_selection}),
    )
    entry.add_to_hass(hass)

    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)
    legacy_sensor_unique_id = f"{station_id}_Temperatur"
    old_sensor = entity_registry.async_get_or_create(
        "sensor",
        DOMAIN,
        legacy_sensor_unique_id,
        config_entry=entry,
        suggested_object_id="meine_messstelle",
    )

    station_device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, station_id)}, model=station_id
    )
    old_median = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, median_id)}, model=median_id
    )
    old_median_sensor = entity_registry.async_get_or_create(
        "sensor", DOMAIN, f"{median_id}_Temperatur",
        config_entry=entry, device_id=old_median.id, suggested_object_id="mein_median",
    )
    old_tracker = entity_registry.async_get_or_create(
        "device_tracker", DOMAIN, f"{station_id}_location",
        config_entry=entry, device_id=station_device.id,
    )

    expected_options = {**stored_options, **effective_selection}
    expected_supplemental = (
        {DWD_PRECIPITATION_STATIONS["07362"]["source"], GEOBOX_BRANDIS_SOURCE}
        if existing_selection
        else {DWD_POLLEN_SOURCE, DWD_PRECIPITATION_STATIONS["07323"]["source"]}
    )

    def assert_loaded_selection():
        assert hass.config_entries.async_get_entry(entry_id) is entry
        assert entry.state is ConfigEntryState.LOADED
        assert entry.version == 3
        assert entry.title == NAME
        assert entry.unique_id == unique_id
        assert entry.data == stored_data
        assert entry.options == expected_options
        for key, value in effective_selection.items():
            if isinstance(value, bool):
                assert entry.options[key] is value

        assert set(entry.runtime_data.supplemental_coordinators) == expected_supplemental
        coordinator = entry.runtime_data.coordinator
        assert coordinator.selected_devices == [station_id]
        assert coordinator.selected_median_entities == [median_id]

        sensor_id = entity_registry.async_get_entity_id(
            "sensor", DOMAIN, legacy_sensor_unique_id
        )
        assert sensor_id == old_sensor.entity_id
        assert hass.states.get(sensor_id) is not None
        station = device_registry.async_get(station_device.id)
        assert station is not None
        assert station.model is None
        assert station.entry_type is None
        assert entity_registry.async_get(sensor_id).device_id == station.id
        assert entity_registry.async_get(old_tracker.entity_id) is None
        issues = ir.async_get(hass)
        issue = issues.async_get_issue(DOMAIN, f"legacy_trackers_removed_{entry_id}")
        assert issue is not None
        assert issue.config_entry_id == entry_id
        assert issue.is_persistent
        assert issue.translation_key == "legacy_trackers_removed"
        diag_id = entity_registry.async_get_entity_id(
            "sensor", DOMAIN, f"{station_id}___device_meta"
        )
        assert diag_id is not None
        assert entity_registry.async_get(diag_id).device_id == station.id
        diag_state = hass.states.get(diag_id)
        assert diag_state is not None
        assert diag_state.attributes["latitude"] == 51.27
        assert diag_state.attributes["longitude"] == 12.59
        median_entity_id = entity_registry.async_get_entity_id(
            "sensor", DOMAIN, f"{median_id}___device_meta"
        )
        assert median_entity_id is not None
        median_device = device_registry.async_get(
            entity_registry.async_get(median_entity_id).device_id
        )
        assert median_device is not None
        assert (DOMAIN, median_id) in median_device.identifiers
        assert median_device.id == old_median.id
        assert median_device.model is None
        assert median_device.entry_type is dr.DeviceEntryType.SERVICE
        assert entity_registry.async_get_entity_id(
            "sensor", DOMAIN, old_median_sensor.unique_id
        ) == old_median_sensor.entity_id
        assert hass.states.get(old_median_sensor.entity_id) is not None
        assert entity_registry.async_get(old_median_sensor.entity_id).device_id == old_median.id
        return diag_id

    try:
        assert await hass.config_entries.async_setup(entry_id)
        await hass.async_block_till_done()
        original_diagnostic_id = assert_loaded_selection()
        original_runtime = entry.runtime_data

        assert await hass.config_entries.async_reload(entry_id)
        await hass.async_block_till_done()
        assert entry.runtime_data is not original_runtime
        assert assert_loaded_selection() == original_diagnostic_id
    finally:
        if entry.state is ConfigEntryState.LOADED:
            await hass.config_entries.async_unload(entry_id)


@pytest.mark.parametrize("version_offset", [0, 1], ids=["current", "newer"])
async def test_migration_leaves_current_and_newer_entries_intact(hass, version_offset):
    version = CONFIG_ENTRY_VERSION + version_offset
    entry = MockConfigEntry(
        domain=DOMAIN, version=version, data={"source": "cache"},
        options=deepcopy(_OVERRIDING_SELECTION),
    )
    entry.add_to_hass(hass)

    assert await async_migrate_entry(hass, entry) is (version_offset == 0)
    assert entry.version == version
    assert entry.data == {"source": "cache"}
    assert entry.options == _OVERRIDING_SELECTION


async def test_legacy_sensor_is_only_assigned_to_its_matching_station(
    hass, offline_sources
):
    from custom_components.sensorbridge_partheland import (
        _async_legacy_device_metadata,
    )

    ids = ["station", "station_nord"]
    entry = MockConfigEntry(domain=DOMAIN, version=1, data={
        CONF_DEVICE_METADATA: {key: _cached_station(key) for key in ids}
    })
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    registry.async_get_or_create(
        "sensor", DOMAIN, "station_nord_humidity", config_entry=entry
    )
    registry.async_get_or_create(
        "device_tracker", DOMAIN, "station_nord_location", config_entry=entry
    )
    registry.async_get_or_create(
        "sensor", DOMAIN, "station_nord___device_meta", config_entry=entry
    )
    registry.async_get_or_create(
        "sensor", DOMAIN, "station_pressure", config_entry=entry
    )

    metadata = await _async_legacy_device_metadata(hass, entry, ids)
    assert metadata["station"]["sensors"] == ["temperature", "pressure"]
    assert metadata["station_nord"]["sensors"] == ["temperature", "humidity"]


async def test_foreign_identifier_cannot_remove_a_selected_median(hass):
    entry = MockConfigEntry(domain=DOMAIN, options={CONF_SELECTED_MEDIAN_ENTITIES: ["median_Brandis"]})
    entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    foreign = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("other_integration", "median_Brandis")}
    )
    assert not await async_remove_config_entry_device(hass, entry, foreign)
    assert entry.options[CONF_SELECTED_MEDIAN_ENTITIES] == ["median_Brandis"]
    assert registry.async_get(foreign.id) is not None


async def test_removing_median_preserves_other_sources_after_reload(hass, mocker, offline_sources):
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=CONFIG_ENTRY_VERSION,
        data={CONF_DEVICE_METADATA: {"station": _cached_station("station")}},
        options={
            CONF_SELECTED_DEVICES: ["station"],
            CONF_SELECTED_MEDIAN_ENTITIES: ["median_Naunhof", "median_Brandis"],
        },
    )
    entry.add_to_hass(hass)
    devices = dr.async_get(hass)
    entities = er.async_get(hass)
    try:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        diagnostic = entities.async_get_entity_id("sensor", DOMAIN, "median_Naunhof___device_meta")
        assert diagnostic is not None
        median = devices.async_get(entities.async_get(diagnostic).device_id)
        assert median is not None
        assert median.entry_type is dr.DeviceEntryType.SERVICE
        assert median.model is None
        station_sensor = entities.async_get_entity_id("sensor", DOMAIN, "station_temperature")
        assert station_sensor is not None
        station = devices.async_get(entities.async_get(station_sensor).device_id)
        assert station is not None
        assert station.entry_type is None
        assert station.model is None
        removed = er.async_entries_for_device(entities, median.id)
        assert removed
        preserved = {
            key: entities.async_get_entity_id("sensor", DOMAIN, key)
            for key in ("station_temperature", "median_Brandis___device_meta")
        }
        assert all(preserved.values())
        forget = mocker.spy(entry.runtime_data.coordinator, "async_forget_mqtt_state")

        assert await async_remove_config_entry_device(hass, entry, median)
        forget.assert_awaited_once_with("median_Naunhof")
        assert entry.options[CONF_SELECTED_MEDIAN_ENTITIES] == ["median_Brandis"]
        assert entry.options[CONF_SELECTED_DEVICES] == ["station"]
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert devices.async_get(median.id) is None
        assert entities.async_get_entity_id("sensor", DOMAIN, "median_Naunhof___device_meta") is None
        assert all(entities.async_get(item.entity_id) is None for item in removed)
        for key, entity_id in preserved.items():
            assert entities.async_get_entity_id("sensor", DOMAIN, key) == entity_id
            assert hass.states.get(entity_id) is not None
    finally:
        if entry.state is ConfigEntryState.LOADED:
            await hass.config_entries.async_unload(entry.entry_id)


async def test_deselection_removes_only_the_device_owned_by_this_entry(hass):
    from custom_components.sensorbridge_partheland import (
        _async_cleanup_unselected_entities_and_devices,
    )

    entry = MockConfigEntry(domain=DOMAIN, options={CONF_SELECTED_DEVICES: []})
    other = MockConfigEntry(domain="other_integration")
    entry.add_to_hass(hass)
    other.add_to_hass(hass)
    devices = dr.async_get(hass)
    entities = er.async_get(hass)
    removed = devices.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "removed")}
    )
    foreign = devices.async_get_or_create(
        config_entry_id=other.entry_id, identifiers={(DOMAIN, "foreign")}
    )
    unrelated = devices.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("other_integration", "unrelated")}
    )
    shared = devices.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "median_Brandis")}
    )
    devices.async_get_or_create(config_entry_id=other.entry_id, identifiers=shared.identifiers)
    foreign_sensor = entities.async_get_or_create(
        "sensor", "other_integration", "shared_temperature",
        config_entry=other, device_id=shared.id,
    )
    sensor = entities.async_get_or_create(
        "sensor",
        DOMAIN,
        "removed_humidity",
        config_entry=entry,
        device_id=removed.id,
    )

    await _async_cleanup_unselected_entities_and_devices(hass, entry)
    assert entities.async_get(sensor.entity_id) is None
    assert devices.async_get(removed.id) is None
    assert devices.async_get(foreign.id) is not None
    assert devices.async_get(unrelated.id) is not None
    assert devices.async_get(shared.id) is not None
    assert entities.async_get(foreign_sensor.entity_id) is not None
