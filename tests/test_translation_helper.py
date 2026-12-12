import logging

import pytest

from custom_components.sensorbridge_partheland import translation_helper
from custom_components.sensorbridge_partheland.const import DOMAIN
from custom_components.sensorbridge_partheland.translation_helper import TranslationHelper


async def test_nested_translations_only_supply_named_sensors(hass, mocker):
    hass.config.language = "de"
    load = mocker.patch.object(translation_helper, "async_get_translations", return_value={
        "entity": {
            "sensor": {
                "water_level": {"name": "Wasserstand"},
                "temperature_case": {"name": "Gehäusetemperatur"},
                "status": {"state": {"online": "Online"}},
                "invalid": "Kein Namenseintrag",
            },
            "switch": {"other": {"name": "Schalter"}},
        }
    })

    names = await TranslationHelper(hass).get_sensor_names()

    assert names == {"water_level": "Wasserstand", "temperature_case": "Gehäusetemperatur"}
    load.assert_awaited_once_with(hass, "de", "entity", [DOMAIN])


@pytest.mark.parametrize(
    ("read", "section", "expected", "level"),
    [
        (TranslationHelper.get_sensor_names, "entity", {}, logging.WARNING),
        (TranslationHelper.get_device_categories, "common", {}, logging.WARNING),
        (TranslationHelper.debug_translations, "entity", {"error": "Laden fehlgeschlagen"}, None),
    ],
)
async def test_translation_load_failure(hass, mocker, caplog, read, section, expected, level):
    hass.config.language = "de"
    load = mocker.patch.object(
        translation_helper, "async_get_translations", side_effect=OSError("Laden fehlgeschlagen")
    )

    assert await read(TranslationHelper(hass)) == expected

    load.assert_awaited_once_with(hass, "de", section, [DOMAIN])
    levels = [
        record.levelno
        for record in caplog.records
        if record.name == translation_helper.__name__ and "Laden fehlgeschlagen" in record.getMessage()
    ]
    assert levels == ([] if level is None else [level])


def test_field_names_with_and_without_translation(hass):
    helper = TranslationHelper(hass)
    names = {"water_level": "Wasserstand", "legacy_pm2_5": "Feinstaub PM2,5"}

    assert helper.format_field_name("water_level", names) == "Wasserstand"
    assert helper.format_field_name("PM2.5", names) == "Feinstaub PM2,5"
    assert helper.format_field_name("PM10", names) == "PM10"
    assert helper.format_field_name("PM2.5") == "PM2.5"


async def test_category_names_with_and_without_translation(hass):
    hass.config.language = "de"
    helper = TranslationHelper(hass)
    categories = await helper.get_device_categories()

    assert helper.format_device_category("WaterLevel", categories) == "Wassersensor"
    assert helper.format_device_category("NeueKategorie", categories) == "NeueKategorie"
    assert helper.format_device_category("WaterLevel") == "WaterLevel"
