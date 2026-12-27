from __future__ import annotations

import asyncio
import json
import logging

import pytest

from homeassistant.components.sensor import SensorDeviceClass

from custom_components.sensorbridge_partheland.api_client import DeviceCatalogClient, DeviceCatalogError
from custom_components.sensorbridge_partheland.config_service import ConfigService
from custom_components.sensorbridge_partheland.translation_helper import TranslationHelper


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


async def test_sensor_names_retry_and_return_independent_results(hass, mocker):
    service = ConfigService(hass)
    hass.config.language = "de"
    fetch = mocker.patch.object(
        TranslationHelper, "get_sensor_names",
        side_effect=[{}, {"temperature": "Temperatur"}, {"temperature": "Temperature"},
                     {"temperature": "Neue Temperatur"}],
    )
    assert await service.get_sensor_names() == {}
    names = await service.get_sensor_names()
    names["temperature"] = "Verändert"
    assert await service.get_sensor_names() == {"temperature": "Temperatur"}
    hass.config.language = "en"
    assert await service.get_sensor_names() == {"temperature": "Temperature"}
    hass.config.language = "de"
    assert await service.get_sensor_names() == {"temperature": "Temperatur"}
    assert fetch.await_count == 3
    await asyncio.sleep(0)
    assert await service.get_sensor_names() == {"temperature": "Neue Temperatur"}
    assert fetch.await_count == 4


async def test_device_categories_follow_the_home_assistant_system_language(hass):
    service = ConfigService(hass)
    hass.config.language = "de"
    german = await service.get_device_categories()
    hass.config.language = "en"
    english = await service.get_device_categories()

    assert german["waterlevel"] == "Wassersensor"
    assert german["moisture"] == "Boden- und Blattsensor"
    assert english["waterlevel"] == "Water Sensor"
    assert english["moisture"] == "Soil and Leaf Sensor"


@pytest.mark.parametrize(
    ("read", "expected", "level"),
    [
        (ConfigService.get_sensor_names, {}, logging.WARNING),
        (ConfigService.get_device_categories, {}, logging.WARNING),
        (ConfigService.get_ui_text, {}, logging.WARNING),
        (ConfigService.get_error_messages, {}, logging.WARNING),
        (ConfigService.debug_translations, {"error": "Sprachdaten fehlen"}, None),
    ],
)
async def test_config_service_handles_translation_load_failure(hass, mocker, caplog, read, expected, level):
    load = mocker.patch.object(TranslationHelper, read.__name__, side_effect=OSError("Sprachdaten fehlen"))

    assert await read(ConfigService(hass)) == expected

    load.assert_awaited_once_with()
    levels = [
        record.levelno
        for record in caplog.records
        if record.name == ConfigService.__module__ and "Sprachdaten fehlen" in record.getMessage()
    ]
    assert levels == ([] if level is None else [level])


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


@pytest.mark.parametrize(
    ("contents", "message"),
    [
        (None, "Konfigurationsdatei nicht gefunden"),
        (b'{"mqtt_config":', "JSON-Fehler"),
        (b"[]", "muss ein JSON-Objekt enthalten"),
        (b"\xff", "Fehler beim Laden der Konfiguration"),
        (b'{"mqtt_config": {}}', "Fehlende Konfigurationsschlüssel"),
    ],
)
async def test_invalid_config_file_cannot_be_used(hass, tmp_path, contents, message, caplog):
    service = ConfigService(hass)
    service._config_path = tmp_path / "config.json"
    if contents is not None:
        service._config_path.write_bytes(contents)

    assert await service.load_config() == {}
    assert not await service.validate_config()
    assert any(message in record.getMessage() for record in caplog.records)


@pytest.fixture
def configured_service(hass, tmp_path):
    def create(**sections):
        config = {
            "mqtt_config": {"broker_url": "wss://example.invalid", "topics": []},
            "median_entities": [],
            "sensor_categories": {},
            "field_mapping": {},
            "field_aliases": {},
            **sections,
        }
        service = ConfigService(hass)
        service._config_path = tmp_path / "config.json"
        service._config_path.write_text(json.dumps(config), encoding="utf-8")
        return service

    return create


@pytest.mark.parametrize(
    "sections",
    [
        {"mqtt_config": {"topics": []}},
        {"mqtt_config": {"broker_url": "wss://example.invalid"}},
        {"mqtt_config": None},
        {"median_entities": {}},
    ],
)
async def test_validation_rejects_malformed_required_sections(configured_service, sections):
    service = configured_service(**sections)
    assert not await service.validate_config()


async def test_malformed_config_sections_supply_no_settings(configured_service):
    service = configured_service(
        mqtt_config=None, parsing=[], sensor_categories="senseBox",
        availability=[], field_mapping=[], field_aliases=[],
    )
    assert await service.get_mqtt_config() == {}
    assert await service.get_parsing_config() == {}
    assert await service.get_sensor_categories() == {}
    assert await service.get_availability_config() == {}
    assert await service.get_field_mapping() == {}
    assert await service.get_field_aliases() == {}


async def test_invalid_median_entries(configured_service):
    median = {"id": "median_Brandis", "location": "Brandis", "name": "Median Brandis"}
    service = configured_service(median_entities=[None, median])
    assert await service.get_median_entities() == [{**median, "type": "median"}]
    assert await service.get_median_by_id("nicht_vorhanden") is None


@pytest.mark.parametrize(
    ("default_settings", "seconds"),
    [
        ({"default_stale_seconds": 900}, 900),
        ({"default": "15", "default_stale_seconds": 120}, 900),
        ({"default": " 1H 30m 5s "}, 5405),
        ({"default": "5s"}, 60),
        ({"default": " "}, None),
        ({"default": "ungültig"}, None),
        ({"default_stale_seconds": 0}, None),
    ],
)
async def test_default_inactivity_timeout(configured_service, default_settings, seconds):
    service = configured_service(availability=default_settings)
    assert await service.get_availability_config() == {
        "default_stale_seconds": seconds, "per_type": {}, "per_device": {},
    }


async def test_type_and_station_inactivity_timeouts_are_normalized_independently(configured_service):
    service = configured_service(availability={
        "default": "30m",
        "per_type": {"sensebox": "15m", "median": 20, "invalid": []},
        "per_device": {"LDDS75_Naunhof_1": "1h30m", "short": "1s", "invalid": -1},
    })
    assert await service.get_availability_config() == {
        "default_stale_seconds": 1800,
        "per_type": {"sensebox": 900, "median": 60},
        "per_device": {"LDDS75_Naunhof_1": 5400, "short": 60},
    }


async def test_catalog_gap_preserves_only_existing_selection(hass, mocker):
    service = ConfigService(hass)
    stored = {
        "id": "parthe", "name": "Parthe 1", "type": "WaterLevel",
        "sensors": ["water_level"], "sensor_metadata": {"water_level": {"unit": "MMT"}},
        "topic_pattern": "sensoren/parthe",
    }
    service.register_entry_data({"device_metadata": {"parthe": stored}})
    live = {
        "id": "naunhof", "name": "Naunhof Nr 1", "type": "senseBox",
        "sensors": ["temperature"], "last_seen": "2099-01-01T00:00:00Z",
    }
    mocker.patch.object(DeviceCatalogClient, "async_get_devices", return_value=[live])

    assert await service.get_devices_by_type("WaterLevel") == []
    assert "WaterLevel" not in await service.get_selection_candidates()
    candidates = await service.get_selection_candidates(["parthe"])
    assert candidates["WaterLevel"] == [stored]
    assert await service.get_device_by_id("parthe") == stored
    snapshot = await service.snapshot_devices(["parthe", "unbekannt"])
    assert snapshot["parthe"] == stored
    assert snapshot["unbekannt"] == {
        "id": "unbekannt", "name": "unbekannt", "type": "Unknown", "sensors": [], "sensor_metadata": {},
    }


async def test_catalog_outage_preserves_saved_station_until_catalog_recovers(hass, mocker):
    service = ConfigService(hass)
    stored = {
        "id": "station", "type": "senseBox", "name": "Alter Standortname",
        "sensors": ["humidity", "temperature"],
        "sensor_metadata": {"temperature": {"unit": "alt"}, "humidity": {"unit": "%"}},
    }
    service.register_entry_data({"device_metadata": {"station": stored}})
    service.register_entry_data({"device_metadata": []})
    live = {
        "id": "station", "type": "senseBox", "name": "Neuer Standortname",
        "sensors": ["temperature", "", "pressure"],
        "sensor_metadata": {"temperature": {"unit": "CEL"}},
    }
    fetch = mocker.patch.object(DeviceCatalogClient, "async_get_devices", side_effect=[
        DeviceCatalogError("Katalog nicht erreichbar"), [live],
    ])

    assert await service.get_device_by_id("station") == stored
    assert await service.snapshot_devices(["station"]) == {"station": stored}
    fetch.assert_awaited_once()
    await service.async_get_catalog(force_refresh=True)
    recovered = await service.get_device_by_id("station")
    assert recovered["name"] == "Neuer Standortname"
    assert recovered["sensors"] == ["temperature", "pressure", "humidity"]
    assert recovered["sensor_metadata"] == {"temperature": {"unit": "CEL"}, "humidity": {"unit": "%"}}


@pytest.mark.parametrize("lookup", ["median_Brandis", "Brandis"])
async def test_local_median_remains_resolvable_when_station_is_missing(configured_service, mocker, lookup):
    service = configured_service(
        median_entities=[{"id": "median_Brandis", "location": "Brandis", "name": "Median Brandis"}]
    )
    mocker.patch.object(DeviceCatalogClient, "async_get_devices", return_value=[])
    assert await service.get_device_by_id(lookup) == {
        "id": lookup, "name": "Median Brandis", "type": "median",
    }


async def test_snapshot_keeps_last_entry_when_station_lookup_returns_no_data(hass, mocker):
    service = ConfigService(hass)
    stored = {
        "id": "parthe", "name": "Parthe 1", "type": "WaterLevel",
        "topic_pattern": "sensoren/parthe", "sensors": ["water_level"],
        "sensor_metadata": {"water_level": {"unit": "MMT"}},
    }
    service.register_entry_data({"device_metadata": {"parthe": stored}})
    mocker.patch.object(service, "get_device_by_id", return_value=None)

    snapshot = await service.snapshot_devices(["parthe"])
    assert snapshot == {"parthe": stored}


async def test_catalog_refresh_changes_single_device_and_keeps_saved_sensors(hass, mocker):
    service = ConfigService(hass)
    service.register_entry_data({"device_metadata": {"station": {
        "id": "station", "type": "senseBox", "sensors": ["humidity"],
        "sensor_metadata": {"humidity": {"unit": "%"}},
    }}})
    old = {"id": "station", "name": "Alt", "type": "senseBox",
           "sensors": ["temperature"], "sensor_metadata": {}}
    new = {"id": "station", "name": "Neu", "type": "senseBox",
           "sensors": ["pressure"], "sensor_metadata": {}}
    fetch = mocker.patch.object(DeviceCatalogClient, "async_get_devices", side_effect=[
        [old], DeviceCatalogError("offline"), [new],
    ])
    first = await service.get_device_by_id("station")
    assert first["name"] == "Alt"
    assert first["sensors"] == ["temperature", "humidity"]
    with pytest.raises(DeviceCatalogError):
        await service.async_get_catalog(force_refresh=True)
    fallback = await service.get_device_by_id("station")
    assert fallback["sensors"] == ["humidity"]
    catalog = await service.async_get_catalog(force_refresh=True)
    assert catalog[0]["name"] == "Neu"
    updated = await service.get_device_by_id("station")
    assert updated["name"] == "Neu"
    assert updated["sensors"] == ["pressure", "humidity"]
    assert fetch.await_count == 3


async def test_catalog_keeps_metadata_for_chained_field_aliases(configured_service):
    service = configured_service(field_aliases={"old": "middle", "middle": "temperature"})
    service._catalog = [{
        "id": "station", "type": "senseBox", "sensors": ["old"],
        "sensor_metadata": {"old": {"unit": "°C"}},
    }]
    device = await service.get_device_by_id("station")
    assert device["sensors"] == ["temperature"]
    assert device["sensor_metadata"] == {"temperature": {"unit": "°C"}}
