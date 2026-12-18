from __future__ import annotations

import logging
from datetime import timedelta
from unittest.mock import AsyncMock, Mock

import pytest

from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import EntityPlatform
from pytest_homeassistant.common import MockConfigEntry

from custom_components.sensorbridge_partheland import sensor as sensor_module
from custom_components.sensorbridge_partheland.const import DOMAIN
from custom_components.sensorbridge_partheland.sensor import (
    SensorBridgeSensor,
    _resolve_sensor_unique_id,
)

_LOGGER = logging.getLogger(__name__)


def _sensor_dependencies(hass):
    coordinator = Mock(
        hass=hass,
        data={},
        last_update_success=True,
        mqtt_service=Mock(is_connected=True),
    )
    coordinator.async_add_listener.return_value = lambda: None
    coordinator.source_status.return_value = None
    coordinator.get_device_last_seen.return_value = None

    config_service = Mock()
    config_service.get_field_mapping = AsyncMock(return_value={})
    config_service.get_sensor_names = AsyncMock(
        return_value={"temperature": "Temperatur"}
    )
    config_service.get_icons = AsyncMock(return_value={})
    config_service.get_sensor_categories = AsyncMock(return_value={})
    return coordinator, config_service


def _temperature_sensor(coordinator, config_service):
    return SensorBridgeSensor(
        coordinator,
        {
            "device_id": "station",
            "device_name": "Station Brandis",
            "sensor_type": "temperature",
        },
        config_service,
    )


def _sensor_platform(hass, entry):
    platform = EntityPlatform(
        hass=hass,
        logger=_LOGGER,
        domain="sensor",
        platform_name=DOMAIN,
        platform=None,
        scan_interval=timedelta(seconds=30),
        entity_namespace=None,
    )
    platform.config_entry = entry
    return platform


async def test_existing_legacy_unique_id_is_preserved(hass, mocker):
    registry = Mock()
    registry.async_get_entity_id.side_effect = (
        lambda domain, platform, unique_id: (
            "sensor.station_temperatur"
            if unique_id == "station_Temperatur"
            else None
        )
    )
    mocker.patch(
        "custom_components.sensorbridge_partheland.sensor.er.async_get",
        return_value=registry,
    )
    config_service = Mock()
    config_service.get_legacy_sensor_names = AsyncMock(
        return_value=["Temperatur"]
    )

    unique_id = await _resolve_sensor_unique_id(
        hass, "station", "temperature", config_service
    )

    assert unique_id == "station_Temperatur"


async def test_new_sensor_uses_canonical_unique_id(hass, mocker):
    registry = Mock()
    registry.async_get_entity_id.return_value = None
    mocker.patch(
        "custom_components.sensorbridge_partheland.sensor.er.async_get",
        return_value=registry,
    )
    config_service = Mock()
    config_service.get_legacy_sensor_names = AsyncMock(
        return_value=["Temperatur"]
    )

    unique_id = await _resolve_sensor_unique_id(
        hass, "station", "temperature", config_service
    )

    assert unique_id == "station_temperature"


def test_sensor_leaves_entity_id_assignment_to_registry(hass):
    coordinator, config_service = _sensor_dependencies(hass)
    sensor = _temperature_sensor(coordinator, config_service)

    assert sensor.entity_id is None
    assert sensor.suggested_object_id == "temperature"


@pytest.mark.parametrize(
    ("elapsed", "expected"),
    [
        (59, "vor 59 s"), (60, "vor 1 min"), (3599, "vor 59 min"),
        (3600, "vor 1 Std."), (5400, "vor 1 Std. 30 min"),
        (86400, "vor 1 Tg."), (90000, "vor 1 Tg. 1 Std."),
    ],
)
def test_last_seen_attribute_uses_elapsed_time(hass, mocker, elapsed, expected):
    coordinator, service = _sensor_dependencies(hass)
    coordinator.get_device_last_seen.return_value = 100
    mocker.patch.object(sensor_module, "time", Mock(monotonic=Mock(return_value=100 + elapsed)))
    entity = _temperature_sensor(coordinator, service)
    assert entity.extra_state_attributes["last_seen"] == expected


@pytest.mark.parametrize("names_available", [True, False])
async def test_name_diagnosis_and_forced_state_update(hass, names_available):
    coordinator, service = _sensor_dependencies(hass)
    if not names_available:
        service.get_sensor_names.side_effect = OSError("Namen nicht verfügbar")
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    platform = _sensor_platform(hass, entry)
    entity = _temperature_sensor(coordinator, service)
    try:
        await platform.async_add_entities([entity])
        assert await entity.test_translation() == {
            "unique_id": "station_temperature",
            "translation_key": "temperature",
            "has_entity_name": True,
            "current_name": "Temperatur" if names_available else "temperature",
            "device_name": "Station Brandis",
            "sensor_name": "temperature",
        }
        coordinator.data["station"] = {"temperature": 17}
        await entity.force_name_update()
        assert float(hass.states.get(entity.entity_id).state) == 17
    finally:
        await platform.async_reset()


async def test_name_update_reports_when_entity_is_not_attached(hass, caplog):
    coordinator, service = _sensor_dependencies(hass)
    entity = _temperature_sensor(coordinator, service)
    await entity.force_name_update()
    assert entity.entity_id is None
    assert any(
        r.name == sensor_module.__name__ and r.levelno == logging.ERROR
        and "Fehler beim erzwungenen Name-Update" in r.getMessage()
        for r in caplog.records
    )


@pytest.mark.parametrize(
    ("translations", "expected_level", "message"),
    [
        ({"component.sensorbridge_partheland.entity.sensor.temperature.name": "Temperatur"},
         logging.INFO, "Translation gefunden für temperature: Temperatur"),
        ({"entity": {"sensor": {"temperature": {"name": "Temperatur"}}}},
         logging.INFO, "Translation gefunden für temperature: Temperatur"),
        ({"entity": {"sensor": {"temperature": {}}}},
         logging.WARNING, "Invalid translation structure for temperature"),
        ({"component.other.entity.sensor.temperature.name": "Fremder Name"},
         logging.WARNING, "KEINE Translation gefunden für Key: temperature"),
        (OSError("Laden fehlgeschlagen"), logging.ERROR, "Fehler beim Translation-Test: Laden fehlgeschlagen"),
    ],
)
async def test_translation_lookup_diagnostics(hass, mocker, caplog, translations, expected_level, message):
    coordinator, service = _sensor_dependencies(hass)
    entity = _temperature_sensor(coordinator, service)
    entity.hass = hass
    hass.config.language = "de"
    load = mocker.patch("homeassistant.helpers.translation.async_get_translations")
    if isinstance(translations, OSError):
        load.side_effect = translations
    else:
        load.return_value = translations
    with caplog.at_level(logging.INFO, logger=sensor_module.__name__):
        await entity._test_translation_on_add()
    load.assert_awaited_once_with(hass, "de", "entity", [DOMAIN])
    assert any(
        r.name == sensor_module.__name__ and r.levelno == expected_level and message in r.getMessage()
        for r in caplog.records
    )


@pytest.mark.parametrize(
    ("field", "translation_key", "label"),
    [
        ("PM2.5", "legacy_pm2_5", "PM 2.5"),
        ("UV-Intensitaet", "legacy_uv_intensitaet", "UV Intensity"),
    ],
)
async def test_legacy_sensor_keeps_the_name_and_unique_id(hass, field, translation_key, label):
    coordinator, config_service = _sensor_dependencies(hass)
    config_service.get_sensor_names.return_value = {
        translation_key: label,
        "pm2_5": "PM2.5",
    }
    sensor = SensorBridgeSensor(
        coordinator,
        {"device_id": "station", "sensor_type": field},
        config_service,
    )

    await sensor._load_sensor_attributes()

    assert sensor.translation_key == translation_key
    assert sensor.unique_id == f"station_{field}"
    assert sensor.name == label


async def test_reload_preserves_registry_identity_without_suffix_drift(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    coordinator, config_service = _sensor_dependencies(hass)
    platform = _sensor_platform(hass, entry)
    reloaded_platform = None

    try:
        first_sensor = _temperature_sensor(coordinator, config_service)
        await platform.async_add_entities([first_sensor])

        entity_registry = er.async_get(hass)
        first_registry_entry = entity_registry.async_get(
            first_sensor.entity_id
        )
        assert first_sensor.entity_id == "sensor.station_brandis_temperature"
        assert first_registry_entry is not None
        assert first_registry_entry.unique_id == "station_temperature"
        assert first_registry_entry.original_name == "Temperatur"
        assert first_registry_entry.suggested_object_id is None
        assert first_registry_entry.object_id_base == "temperature"

        reloaded_sensor = _temperature_sensor(coordinator, config_service)
        assert reloaded_sensor.entity_id is None

        await platform.async_reset()
        reloaded_platform = _sensor_platform(hass, entry)
        await reloaded_platform.async_add_entities([reloaded_sensor])

        reloaded_registry_entry = entity_registry.async_get(
            reloaded_sensor.entity_id
        )
        assert reloaded_sensor.entity_id == first_sensor.entity_id
        assert reloaded_registry_entry is not None
        assert reloaded_registry_entry.unique_id == (
            first_registry_entry.unique_id
        )
        assert reloaded_registry_entry.original_name == "Temperatur"
        assert reloaded_registry_entry.suggested_object_id is None
        assert reloaded_registry_entry.object_id_base == "temperature"
    finally:
        await platform.async_reset()
        if reloaded_platform is not None:
            await reloaded_platform.async_reset()


async def test_hourly_parthe_status_uses_station_timeout_and_transport_state(hass, mocker, caplog):
    from custom_components.sensorbridge_partheland.config_service import ConfigService
    from custom_components.sensorbridge_partheland.coordinator import SensorBridgeCoordinator

    station = "LDDS75_Naunhof_1"
    topic = "test/parthe1"
    entry = MockConfigEntry(domain=DOMAIN, data={"selected_devices": [station]})
    entry.add_to_hass(hass)
    _, config = _sensor_dependencies(hass)
    config.get_device_by_id = AsyncMock(return_value={"name": "Parthe 1", "topic_pattern": topic})
    config.get_availability_config = ConfigService(hass).get_availability_config
    config.get_mqtt_config = AsyncMock(return_value={})
    clock = mocker.patch("custom_components.sensorbridge_partheland.coordinator.time")
    clock.monotonic.return_value = 40_000
    clock.time.return_value = 1_800_000_000
    mqtt = Mock(
        subscribe=AsyncMock(), async_verify_subscriptions=AsyncMock(),
        unsubscribe=AsyncMock(), disconnect=AsyncMock(), is_connected=True,
        subscriptions_ready=True,
    )
    mqtt.is_topic_active.side_effect = lambda candidate: candidate == topic and mqtt.is_connected
    mqtt.topic_confirmed_at.return_value = 40_000
    coordinator = SensorBridgeCoordinator(
        hass, entry, config, mqtt, Mock(),
        Mock(create_entities_for_device=AsyncMock(return_value=[])),
        Mock(handle_error=AsyncMock()),
    )
    meta, level = [
        SensorBridgeSensor(coordinator, {"device_id": station, "sensor_type": name}, config)
        for name in ("__device_meta", "water_level")
    ]
    platform = _sensor_platform(hass, entry)
    try:
        assert await coordinator.async_start()
        mqtt.async_verify_subscriptions.assert_awaited_once_with([topic], require_all=False)
        assert coordinator.get_effective_stale_seconds(station) == 90 * 60
        await platform.async_add_entities([meta, level])

        def states():
            return hass.states.get(level.entity_id).state, hass.states.get(meta.entity_id).state

        logger = "custom_components.sensorbridge_partheland.coordinator"
        caplog.set_level(logging.INFO, logger=logger)
        caplog.clear()
        assert states() == ("unknown", "unknown")
        clock.monotonic.return_value += 90 * 60 - 1
        await coordinator.async_refresh()
        assert states() == ("unknown", "unknown")
        assert coordinator.get_device_last_seen(station) is None
        assert not [r for r in caplog.records if r.name == logger]
        clock.monotonic.return_value += 1
        await coordinator.async_refresh()
        assert states() == ("unavailable", "Veraltet")
        await coordinator.async_refresh()

        await coordinator.update_sensor_data(station, {"water_level": 30.1})
        assert states() == ("30.1", "Online")
        await coordinator.update_sensor_data(station, {"water_level": 30.1})
        await coordinator.async_refresh()
        assert [(r.levelname, r.getMessage()) for r in caplog.records if r.name == logger] == [
            ("INFO", "Parthe 1 hat seit mindestens 90 Minuten keine Messwerte gesendet."),
            ("INFO", "Die MQTT-Quelle Parthe 1 ist wieder verfügbar."),
        ]
        clock.monotonic.return_value += 60 * 60
        await coordinator.async_refresh()
        assert states() == ("30.1", "Online")
        mqtt.is_connected = False
        coordinator.async_update_listeners()
        assert states() == ("unavailable", "Offline")
        mqtt.is_connected = True
        await coordinator.async_refresh()
        assert states() == ("30.1", "Online")
        clock.monotonic.return_value += 31 * 60
        await coordinator.async_refresh()
        assert states() == ("unavailable", "Veraltet")
    finally:
        await platform.async_reset()
        await coordinator.async_shutdown()
