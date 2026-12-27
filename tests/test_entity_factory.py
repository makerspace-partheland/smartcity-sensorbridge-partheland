from unittest.mock import AsyncMock

import pytest

from custom_components.sensorbridge_partheland.entity_factory import EntityFactory
from custom_components.sensorbridge_partheland.interfaces import ConfigServiceProtocol


@pytest.fixture
def config():
    service = AsyncMock(spec=ConfigServiceProtocol)
    service.get_device_by_id.return_value = {"name": "Parthe 1"}
    service.get_field_mapping.return_value = {
        "units": {"water_level": "cm"},
        "device_classes": {"water_level": "distance"},
    }
    service.get_sensor_names.return_value = {"water_level": "Wasserstand"}
    service.get_sensor_categories.return_value = {"water": ["water_level"]}
    service.get_icons.return_value = {
        "distance": "mdi:ruler", "water": "mdi:waves", "default": "mdi:gauge",
    }
    return service


async def test_device_info_and_sensor_attributes_in_created_entity(hass, config):
    factory = EntityFactory(hass, config)
    station = "LDDS75_Naunhof_1"
    timestamp = "2026-12-11T12:00:00Z"
    entities = await factory.create_entities_for_device(station, {"water_level": 0, "timestamp": timestamp})

    config.get_device_by_id.assert_awaited_once_with(station)
    assert entities == [{
        "entity_id": "sensor.ldds75_naunhof_1_water_level",
        "name": "Wasserstand",
        "device_id": station,
        "device_name": "Parthe 1",
        "device_class": "distance",
        "unit_of_measurement": "cm",
        "icon": "mdi:ruler",
        "value": 0,
        "attributes": {
            "device_id": station, "device_name": "Parthe 1",
            "sensor_type": "water_level", "last_update": timestamp,
        },
    }]


@pytest.mark.parametrize("device_info", [None, ["kein Gerätedatensatz"], OSError("Katalog nicht erreichbar")])
async def test_missing_or_unusable_device_info_creates_no_entity(hass, config, device_info):
    if isinstance(device_info, OSError):
        config.get_device_by_id.side_effect = device_info
    else:
        config.get_device_by_id.return_value = device_info

    factory = EntityFactory(hass, config)
    assert await factory.create_entities_for_device("station", {"water_level": 10}) == []


async def test_missing_names_and_malformed_attribute_mappings(hass, config):
    config.get_device_by_id.return_value = {"id": "station"}
    config.get_sensor_names.return_value = {}
    config.get_field_mapping.return_value = {"units": [], "device_classes": "distance"}
    entity = await EntityFactory(hass, config).create_sensor_entity("station", "water_level", {})

    assert entity["device_name"] == entity["attributes"]["device_name"] == "station"
    assert entity["name"] == "water_level"
    assert entity["device_class"] is None
    assert entity["unit_of_measurement"] is None
    assert entity["icon"] == "mdi:waves"


async def test_attribute_lookup_failure_returns_basic_sensor_attributes(hass, config):
    config.get_field_mapping.side_effect = OSError("Feldzuordnung nicht lesbar")
    assert await EntityFactory(hass, config).get_sensor_attributes("water_level") == {
        "name": "water_level",
        "device_class": None,
        "unit_of_measurement": None,
        "icon": "mdi:sensor",
    }


@pytest.mark.parametrize(
    ("categories", "icons", "expected_icon"),
    [
        ({"water": ["water_level"]}, {"water": "mdi:waves", "default": "mdi:gauge"}, "mdi:waves"),
        ({"water": ["distance"]}, {"default": "mdi:gauge"}, "mdi:gauge"),
        ({}, {}, "mdi:sensor"),
    ],
)
async def test_icon_falls_back_to_category_then_default(hass, config, categories, icons, expected_icon):
    config.get_sensor_categories.return_value = categories
    config.get_icons.return_value = icons
    attributes = await EntityFactory(hass, config).get_sensor_attributes("water_level")
    assert attributes["icon"] == expected_icon


async def test_icon_lookup_failure_preserves_other_sensor_attributes(hass, config):
    config.get_icons.side_effect = OSError("Symbole nicht lesbar")
    assert await EntityFactory(hass, config).get_sensor_attributes("water_level") == {
        "name": "Wasserstand",
        "device_class": "distance",
        "unit_of_measurement": "cm",
        "icon": "mdi:sensor",
    }


@pytest.mark.parametrize(
    ("device", "sensor", "expected"),
    [
        ("Naunhof_Nr1", "PM2.5", "Naunhof_Nr1_PM2.5"),
        ("Naunhof_Nr2", "PM2.5", "Naunhof_Nr2_PM2.5"),
        ("Naunhof_Nr1", "PM10", "Naunhof_Nr1_PM10"),
    ],
)
async def test_unique_id_preserves_device_and_sensor_identifiers(hass, config, device, sensor, expected):
    assert await EntityFactory(hass, config).get_entity_unique_id(device, sensor) == expected


@pytest.mark.parametrize("missing", [None, "entity_id", "name", "device_id"])
async def test_required_entity_fields(hass, config, missing):
    entity = {"entity_id": "sensor.station_water_level", "name": "Wasserstand", "device_id": "station"}
    if missing is not None:
        del entity[missing]
    valid = await EntityFactory(hass, config).validate_entity_config(entity)
    assert valid is (missing is None)


async def test_multiple_readings_use_current_device_data_for_each_message(hass, config):
    factory = EntityFactory(hass, config)
    config.get_device_by_id.side_effect = [{"name": "Alt"}, {"name": "Neu"}]

    first = await factory.create_entities_for_device("station", {"water_level": 1, "temperature": 2})
    second = await factory.create_entities_for_device("station", {"water_level": 3})

    assert [entity["device_name"] for entity in first] == ["Alt", "Alt"]
    assert [entity["value"] for entity in first] == [1, 2]
    assert second[0]["device_name"] == "Neu"
    assert second[0]["value"] == 3
    assert config.get_device_by_id.await_count == 2


async def test_device_lookup_recovers_between_readings(hass, config):
    factory = EntityFactory(hass, config)
    config.get_device_by_id.side_effect = [OSError("offline"), {"name": "Station"}]

    entities = await factory.create_entities_for_device(
        "station", {"water_level": 1, "temperature": 2}
    )

    assert len(entities) == 1
    assert entities[0]["value"] == 2
    assert entities[0]["device_name"] == "Station"
