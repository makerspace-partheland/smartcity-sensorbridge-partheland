from __future__ import annotations

from unittest.mock import AsyncMock, Mock

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.sensorbridge_partheland import sensor as sensor_platform
from custom_components.sensorbridge_partheland.const import (
    CONF_SELECTED_DEVICES,
    CONF_SELECTED_MEDIAN_ENTITIES,
    DOMAIN,
    DWD_POLLEN_SOURCE,
    DWD_PRECIPITATION_STATIONS,
    GEOBOX_BRANDIS_SOURCE,
)
from custom_components.sensorbridge_partheland.runtime import (
    SensorBridgeRuntimeData,
)


def _entry(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_SELECTED_DEVICES: ["device-a"],
            CONF_SELECTED_MEDIAN_ENTITIES: ["median-a"],
        },
    )
    entry.add_to_hass(hass)
    entry.runtime_data = SensorBridgeRuntimeData(
        config_service=Mock(),
        coordinator=Mock(),
        supplemental_coordinators={
            DWD_POLLEN_SOURCE: Mock(),
            **{
                station["source"]: Mock()
                for station in DWD_PRECIPITATION_STATIONS.values()
            },
            GEOBOX_BRANDIS_SOURCE: Mock(),
        },
    )
    return entry


@pytest.mark.parametrize(
    "failing_group",
    [
        "device",
        "median",
        "pollen",
        "dwd_precipitation_07362",
        "dwd_precipitation_07323",
        "geobox",
    ],
)
async def test_one_entity_group_failure_does_not_drop_other_groups(
    hass, mocker, failing_group
):
    entry = _entry(hass)
    entities = {
        "device": object(),
        "median": object(),
        "pollen": object(),
        "dwd_precipitation_07362": object(),
        "dwd_precipitation_07323": object(),
        "geobox": object(),
    }
    device_factory = mocker.patch.object(
        sensor_platform,
        "create_device_entities",
        new_callable=AsyncMock,
        return_value=[entities["device"]],
    )
    median_factory = mocker.patch.object(
        sensor_platform,
        "create_median_entities",
        new_callable=AsyncMock,
        return_value=[entities["median"]],
    )
    pollen_factory = mocker.patch(
        "custom_components.sensorbridge_partheland.pollen."
        "create_pollen_entities",
        return_value=[entities["pollen"]],
    )
    precipitation_entities = iter(
        [
            [entities["dwd_precipitation_07362"]],
            [entities["dwd_precipitation_07323"]],
        ]
    )
    precipitation_factory = mocker.patch(
        "custom_components.sensorbridge_partheland.precipitation."
        "create_precipitation_entities",
        side_effect=lambda _coordinator: next(precipitation_entities),
    )
    geobox_factory = mocker.patch(
        "custom_components.sensorbridge_partheland.geobox."
        "create_geobox_entities",
        return_value=[entities["geobox"]],
    )

    if failing_group == "device":
        device_factory.side_effect = RuntimeError("device failed")
    elif failing_group == "median":
        median_factory.side_effect = RuntimeError("median failed")
    elif failing_group == "pollen":
        pollen_factory.side_effect = RuntimeError("pollen failed")
    elif failing_group.startswith("dwd_precipitation"):
        precipitation_entities = iter(
            [
                RuntimeError("precipitation failed")
                if failing_group == "dwd_precipitation_07362"
                else [entities["dwd_precipitation_07362"]],
                RuntimeError("precipitation failed")
                if failing_group == "dwd_precipitation_07323"
                else [entities["dwd_precipitation_07323"]],
            ]
        )

        def _precipitation_result(_coordinator):
            result = next(precipitation_entities)
            if isinstance(result, Exception):
                raise result
            return result

        precipitation_factory.side_effect = _precipitation_result
    elif failing_group == "geobox":
        geobox_factory.side_effect = RuntimeError("geobox failed")

    add_entities = Mock()
    try:
        await sensor_platform.async_setup_entry(hass, entry, add_entities)
        expected = [
            entity
            for group, entity in entities.items()
            if group != failing_group
        ]
        add_entities.assert_called_once_with(expected)
    finally:
        await entry._async_process_on_unload(hass)


async def test_async_add_entities_failure_propagates(hass, mocker):
    entry = _entry(hass)
    mocker.patch.object(
        sensor_platform,
        "create_device_entities",
        new_callable=AsyncMock,
        return_value=[],
    )
    mocker.patch.object(
        sensor_platform,
        "create_median_entities",
        new_callable=AsyncMock,
        return_value=[],
    )
    mocker.patch(
        "custom_components.sensorbridge_partheland.pollen."
        "create_pollen_entities",
        return_value=[],
    )
    mocker.patch(
        "custom_components.sensorbridge_partheland.precipitation."
        "create_precipitation_entities",
        return_value=[],
    )
    mocker.patch(
        "custom_components.sensorbridge_partheland.geobox."
        "create_geobox_entities",
        return_value=[],
    )
    add_entities = Mock(side_effect=RuntimeError("platform failed"))

    with pytest.raises(RuntimeError, match="platform failed"):
        await sensor_platform.async_setup_entry(hass, entry, add_entities)


@pytest.mark.parametrize(
    ("factory", "lookup", "source_id"),
    [
        (sensor_platform.create_device_entities, "get_device_by_id", "station"),
        (sensor_platform.create_median_entities, "get_median_by_id", "median_Brandis"),
    ],
)
@pytest.mark.parametrize("lookup_failed", [False, True], ids=["removed", "catalog-error"])
async def test_missing_source_creates_no_entities(hass, factory, lookup, source_id, lookup_failed):
    service = AsyncMock()
    fetch = getattr(service, lookup)
    if lookup_failed:
        fetch.side_effect = OSError("Katalog nicht erreichbar")
    else:
        fetch.return_value = None

    assert await factory(Mock(hass=hass), source_id, service) == []
    fetch.assert_awaited_once_with(source_id)


async def test_median_only_setup_adds_median_sensors_without_catalog_timer(hass, mocker):
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_SELECTED_MEDIAN_ENTITIES: ["median_Brandis"]})
    entry.add_to_hass(hass)
    service = AsyncMock()
    service.get_field_mapping.return_value = {}
    service.get_median_by_id.return_value = {
        "name": "Median Brandis", "location": "Brandis", "sensors": ["Temperatur", "PM10"],
    }
    entry.runtime_data = SensorBridgeRuntimeData(
        config_service=service, coordinator=Mock(hass=hass), supplemental_coordinators={}
    )
    add_entities = Mock()
    timer = mocker.patch.object(sensor_platform, "async_track_time_interval")
    await sensor_platform.async_setup_entry(hass, entry, add_entities)
    (entities,) = add_entities.call_args.args
    assert [entity.unique_id for entity in entities] == [
        "median_Brandis___device_meta", "median_Brandis_Temperatur", "median_Brandis_PM10",
    ]
    assert all(entity.extra_state_attributes["location"] == "Brandis" for entity in entities)
    service.get_device_by_id.assert_not_awaited()
    timer.assert_not_called()


async def test_water_level_is_the_first_measurement_even_when_listed_last(hass):
    service = AsyncMock()
    service.get_field_mapping.return_value = {}
    service.get_device_by_id.return_value = {
        "name": "Parthe 1", "type": "WaterLevel", "sensors": ["temperature", "water_level"],
    }
    service.get_legacy_sensor_names.return_value = []
    coordinator = Mock(hass=hass, data={"parthe": {"water_level": 30.1}})
    entities = await sensor_platform.create_device_entities(coordinator, "parthe", service)
    diagnostic, level, temperature = entities
    assert diagnostic.unique_id == "parthe___device_meta"
    assert level.unique_id == "parthe_water_level"
    assert level.native_value == 30.1
    assert temperature.unique_id == "parthe_temperature"
    assert temperature.native_value is None
    coordinator.data["parthe"] = None
    assert level.native_value is None
