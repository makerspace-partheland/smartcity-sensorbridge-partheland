from __future__ import annotations

from copy import deepcopy
from unittest.mock import PropertyMock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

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
        tracker_id = entity_registry.async_get_entity_id(
            "device_tracker", DOMAIN, f"{station_id}_location"
        )
        assert tracker_id is not None
        assert hass.states.get(tracker_id) is not None
        median_entity_id = entity_registry.async_get_entity_id(
            "sensor", DOMAIN, f"{median_id}___device_meta"
        )
        assert median_entity_id is not None
        median_device = device_registry.async_get(
            entity_registry.async_get(median_entity_id).device_id
        )
        assert median_device is not None
        assert (DOMAIN, median_id) in median_device.identifiers
        return tracker_id

    try:
        assert await hass.config_entries.async_setup(entry_id)
        await hass.async_block_till_done()
        original_tracker_id = assert_loaded_selection()
        original_runtime = entry.runtime_data

        assert await hass.config_entries.async_reload(entry_id)
        await hass.async_block_till_done()
        assert entry.runtime_data is not original_runtime
        assert assert_loaded_selection() == original_tracker_id
    finally:
        if entry.state is ConfigEntryState.LOADED:
            await hass.config_entries.async_unload(entry_id)
