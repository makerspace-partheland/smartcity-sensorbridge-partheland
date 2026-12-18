from __future__ import annotations

import logging
from io import StringIO
from pathlib import Path
from threading import get_ident
from types import SimpleNamespace

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from custom_components.sensorbridge_partheland.config_service import ConfigService
from custom_components.sensorbridge_partheland.const import DOMAIN


@pytest.fixture
async def translation_services(hass):
    assert await async_setup_component(hass, DOMAIN, {})


async def test_debug_translations_uses_the_loaded_entry(hass, mocker, caplog, translation_services):
    entry = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.LOADED)
    entry.add_to_hass(hass)
    config_service = ConfigService(hass)
    entry.runtime_data = SimpleNamespace(config_service=config_service)
    er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        "station_temperature",
        config_entry=entry,
        translation_key="temperature",
    )
    untranslated = er.async_get(hass).async_get_or_create(
        "sensor", DOMAIN, "station_unknown", config_entry=entry, translation_key="missing_key"
    )
    debug = mocker.spy(config_service, "debug_translations")
    hass.config.language = "de"
    caplog.set_level("INFO", logger=f"custom_components.{DOMAIN}")

    await hass.services.async_call(DOMAIN, "debug_translations", blocking=True)

    debug.assert_awaited_once_with()
    assert debug.spy_return["sensor_names"]["temperature"] == "Temperatur"
    assert debug.spy_return["state_translations"]["online"] == "Online"
    assert debug.spy_return["config_service_sensor_names"]["temperature"] == "Temperatur"
    assert any("Temperatur (temperature)" in line for line in caplog.messages)
    assert any(
        record.levelname == "WARNING"
        and untranslated.entity_id in record.getMessage()
        and "missing_key" in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.parametrize(
    ("action", "section"),
    [
        ("debug_translations", "entity"),
        ("debug_translations", "config"),
        ("debug_translations", "common"),
        ("test_translations", "entity"),
        ("debug_translation_file", "entity"),
    ],
)
async def test_lookup_failure_reaches_translation_action_caller(
    hass, mocker, caplog, translation_services, action, section
):
    entry = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.LOADED)
    entry.add_to_hass(hass)
    entry.runtime_data = SimpleNamespace(config_service=ConfigService(hass))
    er.async_get(hass).async_get_or_create(
        "sensor", DOMAIN, "station_temperature", config_entry=entry, translation_key="temperature"
    )
    target = (
        "custom_components.sensorbridge_partheland.translation_helper"
        if action == "debug_translations"
        else "custom_components.sensorbridge_partheland"
    )
    async def load_translations(hass, language, category, integrations):
        if category == section:
            raise OSError("Sprachdaten fehlen")
        return {f"component.{DOMAIN}.entity.sensor.temperature.name": "Temperatur"}

    mocker.patch(f"{target}.async_get_translations", side_effect=load_translations)
    logger = f"custom_components.{DOMAIN}"
    caplog.set_level(logging.INFO, logger=logger)
    caplog.clear()

    with pytest.raises(HomeAssistantError) as error:
        await hass.services.async_call(DOMAIN, action, blocking=True)

    assert error.value.translation_domain == DOMAIN
    assert error.value.translation_key == "translation_lookup_failed"
    assert error.value.translation_placeholders == {"reason": "Sprachdaten fehlen"}
    assert not [
        record.getMessage() for record in caplog.records
        if record.name.startswith(logger)
        and (record.levelno >= logging.WARNING or "Sprachdaten fehlen" in record.getMessage())
    ]


@pytest.mark.parametrize(
    "state", [None, ConfigEntryState.NOT_LOADED, ConfigEntryState.LOADED]
)
async def test_debug_translations_requires_loaded_runtime_data(hass, state, translation_services):
    if state is not None:
        entry = MockConfigEntry(domain=DOMAIN, state=state)
        entry.add_to_hass(hass)
        if state is ConfigEntryState.NOT_LOADED:
            entry.runtime_data = SimpleNamespace(config_service=ConfigService(hass))

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "debug_translations", blocking=True)


async def test_translation_check_uses_registry_key_after_user_renaming(hass, translation_services):
    hass.config.language = "de"
    entry = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.NOT_LOADED)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    entity = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        "station_temperature",
        config_entry=entry,
        translation_key="temperature",
    )
    registry.async_update_entity(
        entity.entity_id,
        new_entity_id="sensor.mein_gartenwert",
        name="Temperatur am Gartenbeet",
    )

    await hass.services.async_call(DOMAIN, "test_translations", blocking=True)


async def test_translation_check_requires_a_sensor_from_this_platform(hass, translation_services):
    registry = er.async_get(hass)
    registry.async_get_or_create("sensor", "other_integration", "outside_sensor")
    registry.async_get_or_create("switch", DOMAIN, "outside_platform")

    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, "test_translations", blocking=True)


@pytest.mark.parametrize("translation_key", [None, "sensorbridge_missing_name"])
async def test_translation_check_reports_missing_name_or_key(hass, translation_key, translation_services):
    entry = MockConfigEntry(domain=DOMAIN, state=ConfigEntryState.NOT_LOADED)
    entry.add_to_hass(hass)
    er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        "station_untranslated",
        config_entry=entry,
        translation_key=translation_key,
    )

    with pytest.raises(HomeAssistantError) as error:
        await hass.services.async_call(DOMAIN, "test_translations", blocking=True)
    assert not isinstance(error.value, ServiceValidationError)


@pytest.mark.parametrize("failure", [None, "read", "json"])
async def test_translation_file_is_read_in_executor_without_entry(hass, mocker, failure, translation_services):
    loop_thread = get_ident()
    reads = []
    open_file = Path.open

    def open_translation_file(path, *args, **kwargs):
        if path.parts[-3:] == (DOMAIN, "translations", "de.json"):
            reads.append(get_ident())
            if failure == "read":
                raise OSError("Übersetzungsdatei fehlt")
            if failure == "json":
                return StringIO("{")
        return open_file(path, *args, **kwargs)

    mocker.patch.object(Path, "open", autospec=True, side_effect=open_translation_file)

    if failure is None:
        await hass.services.async_call(DOMAIN, "debug_translation_file", blocking=True)
    else:
        with pytest.raises(HomeAssistantError) as error:
            await hass.services.async_call(
                DOMAIN, "debug_translation_file", blocking=True
            )
        assert not isinstance(error.value, ServiceValidationError)

    assert reads and all(thread != loop_thread for thread in reads)


async def test_registration_failure_propagates_and_removes_partial_actions(hass, monkeypatch):
    registry_type = type(hass.services)
    register = registry_type.async_register

    def fail_second(registry, domain, service, *args, **kwargs):
        if domain == DOMAIN and service == "test_translations":
            raise RuntimeError("Fehler bei der Registrierung")
        return register(registry, domain, service, *args, **kwargs)

    monkeypatch.setattr(registry_type, "async_register", fail_second)
    assert not await async_setup_component(hass, DOMAIN, {})
    for action in ("debug_translations", "test_translations", "debug_translation_file"):
        assert not hass.services.has_service(DOMAIN, action)
