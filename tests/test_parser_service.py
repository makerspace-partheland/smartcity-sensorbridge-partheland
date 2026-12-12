from __future__ import annotations

import json
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.sensorbridge_partheland.parser_service import ParserService


def _config_service(device_type: str, sensors: list[str]):
    service = Mock()
    service.get_parsing_config = AsyncMock(
        return_value={
            "sensebox": {
                "data_path": "fields",
                "median_detection": {"topic_pattern": "senseBox:home/median"},
            },
            "specialized_sensors": {
                "data_path": "fields",
                "ignore_rssi_only": True,
            },
        }
    )
    service.get_device_by_id = AsyncMock(
        return_value={"id": "station", "type": device_type, "sensors": sensors}
    )
    aliases = {
        "Temperatur": "temperature",
        "GehaeuseTemp": "temperature_case",
        "TempC_DS": "soil_temperature",
    }
    service.get_canonical_sensor_name = AsyncMock(
        side_effect=lambda field: aliases.get(field, field)
    )
    service.load_config = AsyncMock(
        return_value={"field_mapping": {"unit_conversions": {}}}
    )
    service.get_median_entities = AsyncMock(return_value=[])
    return service


async def test_sensebox_raw_fields_are_mapped_to_api_names(hass):
    parser = ParserService(
        hass,
        _config_service("senseBox", ["temperature", "temperature_case"]),
    )

    parsed = await parser.parse_message(
        "senseBox:home/station",
        '{"fields":{"Temperatur":21.5,"GehaeuseTemp":22.0,"ignored":4}}',
    )

    assert parsed["sensor_data"] == {
        "temperature": 21.5,
        "temperature_case": 22.0,
    }


async def test_specialized_raw_fields_are_mapped_to_api_names(hass):
    parser = ParserService(
        hass,
        _config_service("Moisture", ["soil_temperature"]),
    )

    parsed = await parser.parse_message(
        "sensoren/station", '{"fields":{"TempC_DS":12.4,"rssi":-90}}'
    )

    assert parsed["sensor_data"] == {"soil_temperature": 12.4}


async def test_water_level_uses_the_ingested_millimeter_value_and_converts_to_centimeter(
    hass,
):
    service = _config_service("WaterLevel", ["water_level"])
    service.get_canonical_sensor_name = AsyncMock(
        side_effect=lambda field: field
    )
    service.load_config = AsyncMock(
        return_value={
            "field_mapping": {
                "unit_conversions": {
                    "water_level": {
                        "from_unit": "mm",
                        "to_unit": "cm",
                        "conversion_factor": 0.1,
                    }
                }
            }
        }
    )
    parser = ParserService(hass, service)

    parsed = await parser.parse_message(
        "sensoren/LDDS75_Naunhof_1",
        '{"fields":{"distance":1334,"distance_to_ground":1820,'
        '"water_level":486,"latitude":51.2850054,"rssi":-111}}',
    )

    assert parsed["sensor_data"] == {"water_level": 48.6}


async def test_parse_message_parses_json_exactly_once(hass, mocker):
    parser = ParserService(
        hass,
        _config_service("senseBox", ["temperature"]),
    )
    loads = mocker.patch(
        "custom_components.sensorbridge_partheland.parser_service.json.loads",
        wraps=json.loads,
    )

    parsed = await parser.parse_message(
        "senseBox:home/station",
        b'{"fields":{"Temperatur":21.5}}',
    )

    assert parsed["sensor_data"] == {"temperature": 21.5}
    loads.assert_called_once()


@pytest.mark.parametrize("payload", [b"", b"\xff", '{"fields":', "[]", {"fields": {}}])
async def test_invalid_payload_is_rejected_before_catalog_lookup(hass, payload):
    service = _config_service("senseBox", ["temperature"])
    parser = ParserService(hass, service)
    topic = "senseBox:home/station"

    assert not await parser.validate_message(topic, payload)
    assert await parser.parse_message(topic, payload) is None
    assert await parser.get_sensor_data(topic, payload) is None
    service.get_parsing_config.assert_not_awaited()


@pytest.mark.parametrize(
    "topic", ["other/station", "senseBox:home/", "senseBox:home/median/", "sensoren/station/extra"]
)
async def test_invalid_topic_is_rejected_even_with_a_valid_reading(hass, topic):
    parser = ParserService(hass, _config_service("senseBox", ["temperature"]))
    payload = '{"fields":{"Temperatur":17}}'

    assert not await parser.validate_message(topic, payload)
    assert await parser.parse_message(topic, payload) is None


@pytest.mark.parametrize("topic", ["other/station", "senseBox:home/", "sensoren/"])
async def test_extraction_needs_a_known_topic_type_and_device_id(hass, topic):
    parser = ParserService(hass, _config_service("senseBox", ["temperature"]))
    assert await parser.get_sensor_data(topic, '{"fields":{"Temperatur":17}}') is None


@pytest.mark.parametrize(
    ("topic_suffix", "metadata", "expected_id"),
    [
        ("Brandis", {"location": "Brandis", "id": "median_Brandis"}, "median_Brandis"),
        ("median_Brandis", {"id": "median_Brandis"}, "median_Brandis"),
        ("Brandis", {"location": "Brandis"}, "Brandis"),
        ("median_Brandis", {"location": "Brandis"}, "median_Brandis"),
        ("Brandis", {"topic_pattern": "senseBox:home/median/Brandis"}, "Brandis"),
    ],
)
async def test_median_matches_catalog_and_keeps_raw_field_names(hass, topic_suffix, metadata, expected_id):
    service = _config_service("senseBox", [])
    service.get_median_entities.return_value = [
        None, {"id": "median_Naunhof"}, {**metadata, "sensors": ["Temperatur", "PM10"]},
    ]
    parser = ParserService(hass, service)
    topic = f"senseBox:home/median/{topic_suffix}"
    payload = '{"Temperatur":0,"Luftdruck":980,"PM10":null}'

    assert await parser.validate_message(topic, payload)
    assert await parser.parse_message(topic, payload) == {
        "device_id": expected_id, "device_type": "sensebox", "topic": topic,
        "sensor_data": {"Temperatur": 0}, "is_median": True,
    }


async def test_median_ignores_unknown_location_and_unavailable_catalog(hass):
    service = _config_service("senseBox", ["temperature"])
    service.get_median_entities.return_value = [{"id": "median_Naunhof", "sensors": ["Temperatur"]}]
    parser = ParserService(hass, service)
    topic = "senseBox:home/median/Brandis"

    assert await parser.parse_message(topic, '{"Temperatur":16}') is None
    service.get_median_entities.side_effect = OSError("Katalog nicht erreichbar")
    assert await parser.parse_message(topic, '{"Temperatur":16}') is None
    service.get_device_by_id.assert_not_awaited()


async def test_median_uses_default_topic_pattern_and_requires_top_level_readings(hass):
    service = _config_service("senseBox", [])
    service.get_parsing_config.return_value = {"sensebox": {"median_detection": None}}
    service.get_median_entities.return_value = [
        {"location": "Naunhof", "id": "median_Naunhof", "sensors": ["Temperatur"]},
    ]
    parser = ParserService(hass, service)
    topic = "senseBox:home/median/Naunhof"

    assert await parser.parse_message(topic, '{"fields":{"Temperatur":16}}') is None
    parsed = await parser.parse_message(topic, '{"Temperatur":16}')
    assert parsed["device_id"] == "median_Naunhof"
    assert parsed["sensor_data"] == {"Temperatur": 16}


@pytest.mark.parametrize("topic", ["senseBox:home/station", "sensoren/station"])
@pytest.mark.parametrize("payload", [
    '{}', '{"fields":[]}', '{"fields":{"Temperatur":"fehlt","anderes_feld":1}}',
])
async def test_no_measurement_without_a_configured_numeric_field(hass, topic, payload):
    parser = ParserService(hass, _config_service("Temperature", ["temperature"]))
    assert await parser.parse_message(topic, payload) is None


@pytest.mark.parametrize("topic", ["senseBox:home/station", "sensoren/station"])
@pytest.mark.parametrize("device", [None, {"sensors": "temperature"}])
async def test_missing_station_or_sensor_list_produces_no_measurement(hass, topic, device):
    service = _config_service("Temperature", ["temperature"])
    service.get_device_by_id.return_value = device
    parser = ParserService(hass, service)
    assert await parser.parse_message(topic, '{"fields":{"Temperatur":12}}') is None


@pytest.mark.parametrize(
    ("topic", "section"),
    [("senseBox:home/station", "sensebox"), ("sensoren/station", "specialized_sensors")],
)
@pytest.mark.parametrize("settings", [None, {"data_path": None}])
async def test_no_reading_when_the_field_path_cannot_be_resolved(hass, topic, section, settings):
    service = _config_service("Temperature", ["temperature"])
    service.get_parsing_config.return_value = {section: settings}
    parser = ParserService(hass, service)
    assert await parser.parse_message(topic, '{"fields":{"Temperatur":17}}') is None


@pytest.mark.parametrize("topic", ["senseBox:home/station", "sensoren/station"])
async def test_no_unmapped_reading_when_field_name_lookup_fails(hass, topic):
    service = _config_service("Temperature", ["temperature"])
    service.get_canonical_sensor_name.side_effect = LookupError("Feldzuordnung fehlt")
    parser = ParserService(hass, service)

    assert await parser.parse_message(topic, '{"fields":{"Temperatur":17}}') is None
    service.load_config.assert_not_awaited()


async def test_specialized_station_ignores_rssi_only_but_keeps_partial_reading(hass):
    service = _config_service("Temperature", ["temperature", "humidity"])
    parser = ParserService(hass, service)
    topic = "sensoren/station"
    assert await parser.parse_message(topic, '{"fields":{"rssi":-87}}') is None
    parsed = await parser.parse_message(topic, '{"fields":{"Temperatur":0,"rssi":-87}}')
    assert parsed["sensor_data"] == {"temperature": 0}


@pytest.mark.parametrize("config", [
    {},
    {"field_mapping": {"unit_conversions": None}},
    {"field_mapping": {"unit_conversions": {"water_level": 0.1}}},
    {"field_mapping": {"unit_conversions": {"water_level": {"conversion_factor": "ungültig"}}}},
])
async def test_unusable_conversion_preserves_reading(hass, config):
    service = _config_service("WaterLevel", ["water_level"])
    service.load_config.return_value = config
    parser = ParserService(hass, service)
    parsed = await parser.parse_message("sensoren/station", '{"fields":{"water_level":486}}')
    assert parsed["sensor_data"] == {"water_level": 486}


async def test_unavailable_conversion_config_preserves_reading(hass):
    service = _config_service("WaterLevel", ["water_level"])
    service.load_config.side_effect = OSError("Konfiguration konnte nicht gelesen werden")
    parser = ParserService(hass, service)
    parsed = await parser.parse_message("sensoren/station", '{"fields":{"water_level":486}}')
    assert parsed["sensor_data"] == {"water_level": 486}
