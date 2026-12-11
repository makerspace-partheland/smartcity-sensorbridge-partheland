from __future__ import annotations

import pytest

from homeassistant.components.sensor import SensorDeviceClass

from custom_components.sensorbridge_partheland.config_service import ConfigService


async def test_local_config_no_longer_contains_device_catalog(hass):
    service = ConfigService(hass)

    config = await service.load_config()

    assert "known_devices" not in config
    assert "median_entities" in config
    assert len(config["median_entities"]) == len(
        {entity["id"] for entity in config["median_entities"]}
    )
    assert await service.validate_config() is True


async def test_selection_candidates_filter_new_and_preserve_existing(hass):
    service = ConfigService(hass)
    service._catalog = [
        {
            "id": "recent",
            "name": "Recent",
            "type": "senseBox",
            "last_seen": "2099-07-22T00:00:00Z",
            "operationalstatus": None,
            "sensors": ["temperature"],
        },
        {
            "id": "defective",
            "name": "Defective",
            "type": "senseBox",
            "last_seen": "2099-07-22T00:00:00Z",
            "operationalstatus": "defective",
            "sensors": ["temperature"],
        },
        {
            "id": "planned",
            "name": "Planned",
            "type": "senseBox",
            "last_seen": "2099-07-22T00:00:00Z",
            "operationalstatus": "planned",
            "sensors": ["temperature"],
        },
    ]

    new_grouped = await service.get_selection_candidates()
    existing_grouped = await service.get_selection_candidates(
        ["defective", "planned", "removed"]
    )

    assert [device["id"] for device in new_grouped["senseBox"]] == ["recent"]
    existing_ids = {
        device["id"]
        for devices in existing_grouped.values()
        for device in devices
    }
    assert existing_ids == {"recent", "defective", "planned", "removed"}


async def test_entry_snapshot_supplies_sensors_when_live_measurements_are_empty(hass):
    service = ConfigService(hass)
    service.register_entry_data(
        {
            "device_metadata": {
                "station": {
                    "id": "station",
                    "name": "Station",
                    "type": "senseBox",
                    "sensors": ["temperature"],
                    "sensor_metadata": {"temperature": {"unit": "CEL"}},
                    "topic_pattern": "senseBox:home/station",
                }
            }
        }
    )
    service._catalog = [
        {
            "id": "station",
            "name": "Station",
            "type": "senseBox",
            "sensors": [],
            "sensor_metadata": {},
            "topic_pattern": "senseBox:home/station",
        }
    ]

    device = await service.get_device_by_id("station")

    assert device["sensors"] == ["temperature"]
    assert device["sensor_metadata"] == {"temperature": {"unit": "CEL"}}


async def test_water_level_catalog_excludes_technical_fields_and_keeps_new_measurements(
    hass,
):
    service = ConfigService(hass)
    service.register_entry_data(
        {
            "device_metadata": {
                "parthe": {
                    "id": "parthe",
                    "name": "Parthe 1",
                    "type": "Unknown",
                    "sensors": ["water_level", "latitude", "water_name"],
                    "sensor_metadata": {
                        "water_level": {"unit": "MMT"},
                        "latitude": {"unit": "DD"},
                        "water_name": {"unit": "C62"},
                    },
                }
            }
        }
    )
    service._catalog = [
        {
            "id": "parthe",
            "name": "Parthe 1",
            "type": "WaterLevel",
            "sensors": ["water_level", "distance", "water_temperature"],
            "sensor_metadata": {
                "water_level": {"unit": "MMT"},
                "distance": {"unit": "MMT"},
                "water_temperature": {"unit": "CEL"},
            },
        }
    ]

    device = await service.get_device_by_id("parthe")

    assert device is not None
    assert device["sensors"] == ["water_level", "water_temperature"]
    assert device["sensor_metadata"] == {
        "water_level": {"unit": "MMT"},
        "water_temperature": {"unit": "CEL"},
    }


async def test_catalog_keeps_supported_measurements_of_other_device_types(
    hass,
):
    service = ConfigService(hass)
    service._catalog = [
        {
            "id": "sensebox",
            "name": "SenseBox",
            "type": "senseBox",
            "sensors": ["temperature", "humidity", "battery"],
            "sensor_metadata": {},
        },
        {
            "id": "moisture",
            "name": "Bodenfeuchte",
            "type": "Moisture",
            "sensors": [
                "soil_temperature",
                "soil_moisture",
                "soil_conductivity",
                "leaf_temperature",
            ],
            "sensor_metadata": {},
        },
    ]

    catalog = await service.async_get_catalog()

    assert catalog[0]["sensors"] == ["temperature", "humidity"]
    assert catalog[1]["sensors"] == [
        "soil_temperature",
        "soil_moisture",
        "soil_conductivity",
        "leaf_temperature",
    ]


async def test_soil_conductivity_uses_the_native_sensor_device_class(hass):
    service = ConfigService(hass)

    device_classes = await service.get_device_class_mapping()

    assert device_classes["CONDUCTIVITY"] is SensorDeviceClass.CONDUCTIVITY


async def test_sensor_names_follow_the_home_assistant_system_language(hass):
    service = ConfigService(hass)
    hass.config.language = "de"

    german_names = await service.get_sensor_names()

    hass.config.language = "en"
    english_names = await service.get_sensor_names()

    assert german_names["water_level"] == "Wasserstand"
    assert german_names["soil_conductivity"] == "Bodenleitfähigkeit"
    assert english_names["water_level"] == "Water Level"
    assert english_names["soil_conductivity"] == "Soil Conductivity"


async def test_all_configured_measurements_have_german_and_english_names(hass):
    service = ConfigService(hass)
    config = await service.load_config()
    aliases = await service.get_field_aliases()
    configured_fields = {
        aliases.get(field, field)
        for fields in (await service.get_sensor_categories()).values()
        for field in fields
    }

    hass.config.language = "de"
    german_names = await service.get_sensor_names()
    hass.config.language = "en"
    english_names = await service.get_sensor_names()

    assert configured_fields <= set(german_names)
    assert configured_fields <= set(english_names)
    assert config["catalog_sensor_exclusions"]["WaterLevel"]


async def test_existing_offline_candidates_keep_stored_sensor_lists(hass):
    service = ConfigService(hass)
    stored_sensors = {
        "offline_eight": [f"sensor_{index}" for index in range(8)],
        "offline_twelve": [f"sensor_{index}" for index in range(12)],
    }
    service.register_entry_data(
        {
            "device_metadata": {
                device_id: {
                    "id": device_id,
                    "name": device_id.replace("_", " ").title(),
                    "type": "senseBox",
                    "status": "online",
                    "sensors": sensors,
                    "sensor_metadata": {
                        sensor: {"unit": "unit"} for sensor in sensors
                    },
                    "topic_pattern": f"senseBox:home/{device_id}",
                }
                for device_id, sensors in stored_sensors.items()
            }
        }
    )
    service._catalog = [
        {
            "id": device_id,
            "name": device_id.replace("_", " ").title(),
            "type": "senseBox",
            "status": "offline",
            "last_seen": "2026-07-20T00:00:00Z",
            "operationalstatus": None,
            "sensors": [],
            "sensor_metadata": {},
            "topic_pattern": f"senseBox:home/{device_id}",
        }
        for device_id in stored_sensors
    ]

    grouped = await service.get_selection_candidates(stored_sensors)
    candidates = {device["id"]: device for device in grouped["senseBox"]}
    snapshot = await service.snapshot_devices(stored_sensors)

    assert candidates["offline_eight"]["status"] == "offline"
    assert len(candidates["offline_eight"]["sensors"]) == 8
    assert len(candidates["offline_twelve"]["sensors"]) == 12
    assert snapshot["offline_eight"]["sensors"] == stored_sensors["offline_eight"]
    assert snapshot["offline_twelve"]["sensors"] == stored_sensors["offline_twelve"]


async def test_mqtt_field_aliases_use_api_sensor_names(hass):
    service = ConfigService(hass)

    assert await service.get_canonical_sensor_name("Temperatur") == "temperature"
    assert await service.get_canonical_sensor_name("TempC_DS") == "soil_temperature"
    assert await service.get_canonical_sensor_name("water_level") == "water_level"


@pytest.mark.parametrize(
    ("field", "canonical"),
    [
        ("water_level", "water_level"),
        ("water_depth", "water_depth"),
        ("Water_deep_cm", "water_depth"),
    ],
)
async def test_cached_water_level_station_keeps_only_measurements_during_catalog_outage(
    hass, field, canonical
):
    service = ConfigService(hass)
    device = {
        "id": "parthe",
        "type": "Unknown",
        "sensors": [
            field,
            "water_name",
            "latitude",
            "distance",
            "water_temperature",
        ],
        "sensor_metadata": {
            "water_name": {"unit": "text"},
            field: {"unit": "MMT"},
        },
    }
    service.register_entry_data({"device_metadata": {"parthe": device}})
    service._catalog = []
    cached = await service.get_device_by_id("parthe")
    assert cached is not None
    assert cached["sensors"] == [canonical, "water_temperature"]
    assert cached["sensor_metadata"] == {canonical: {"unit": "MMT"}}
    assert await service.is_catalog_sensor_excluded(cached, "water_name")
