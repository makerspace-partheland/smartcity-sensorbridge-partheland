import logging
from unittest.mock import patch

import pytest
from homeassistant.const import MATCH_ALL
from pytest_homeassistant.common import async_capture_events

from custom_components.sensorbridge_partheland import error_handler
from custom_components.sensorbridge_partheland.config_service import ConfigService
from custom_components.sensorbridge_partheland.const import DOMAIN


@pytest.mark.parametrize(
    ("exception_type", "event_suffix", "message", "level"),
    [
        (error_handler.MQTTConnectionError, "mqtt_error",
         "Verbindung zum MQTT-Server fehlgeschlagen", logging.WARNING),
        (error_handler.ConfigValidationError, "config_error",
         "Die Konfigurationsdatei ist ungültig", logging.ERROR),
        (error_handler.MessageParsingError, "parsing_error",
         "Sensordaten konnten nicht verarbeitet werden", logging.WARNING),
        (error_handler.EntityCreationError, "entity_error",
         "Sensoren konnten nicht angelegt werden", logging.WARNING),
        (error_handler.SensorBridgeError, "generic_error",
         "Ein Fehler ist aufgetreten", logging.ERROR),
        (ValueError, "generic_error", "Ein unerwarteter Fehler ist aufgetreten", logging.ERROR),
    ],
)
async def test_error_dispatch(hass, caplog, exception_type, event_suffix, message, level):
    hass.config.language = "de"
    handler = error_handler.ErrorHandler(hass)
    events = async_capture_events(hass, MATCH_ALL)
    caplog.set_level(logging.DEBUG, logger=error_handler.__name__)

    try:
        raise exception_type("Fehlerdetails")
    except exception_type as err:
        await handler.handle_error(err, "Datenabruf")
    await hass.async_block_till_done()

    assert [(event.event_type, dict(event.data)) for event in events
            if event.event_type.startswith(f"{DOMAIN}_")] == [
        (f"{DOMAIN}_{event_suffix}", {
            "context": "Datenabruf", "message": message, "error": "Fehlerdetails",
        })
    ]
    detail, summary = [r for r in caplog.records if r.name == error_handler.__name__]
    assert detail.levelno == logging.ERROR
    assert detail.getMessage() == "SmartCity SensorBridge Fehler [Datenabruf]: Fehlerdetails (Anzahl: 1)"
    assert detail.exc_info[0] is exception_type
    assert summary.levelno == level
    assert message in summary.getMessage()
    assert "Datenabruf" in summary.getMessage()


async def test_error_limit_and_reset_per_context(hass, caplog):
    handler = error_handler.ErrorHandler(hass)
    error = ValueError("Lesefehler")
    events = async_capture_events(hass, f"{DOMAIN}_generic_error")
    caplog.set_level(logging.WARNING, logger=error_handler.__name__)
    assert handler.get_error_count("Katalog") == handler.get_total_error_count() == 0

    for _ in range(12):
        await handler.handle_error(error, "Katalog")
    await handler.handle_error(error, "Messstelle")
    await hass.async_block_till_done()

    detail_messages = [
        r.getMessage() for r in caplog.records if r.name == error_handler.__name__
        and not r.getMessage().startswith("Generischer Fehler")
    ]
    assert detail_messages == [
        *(f"SmartCity SensorBridge Fehler [Katalog]: Lesefehler (Anzahl: {n})" for n in range(1, 11)),
        "Maximale Anzahl von Fehlern für Kontext 'Katalog' erreicht. Weitere Fehler werden unterdrückt.",
        "SmartCity SensorBridge Fehler [Messstelle]: Lesefehler (Anzahl: 1)",
    ]
    assert [event.data["context"] for event in events] == ["Katalog"] * 12 + ["Messstelle"]
    assert handler.get_error_count("Katalog") == 12
    assert handler.get_total_error_count() == 13

    handler.reset_error_count("Katalog")
    assert handler.get_error_count("Katalog") == 0
    assert handler.get_error_count("Messstelle") == handler.get_total_error_count() == 1
    caplog.clear()
    await handler.handle_error(error, "Katalog")
    assert "SmartCity SensorBridge Fehler [Katalog]: Lesefehler (Anzahl: 1)" in caplog.messages

    handler.reset_error_count()
    assert handler.get_error_count("Messstelle") == handler.get_error_count("Katalog") == 0
    assert handler.get_total_error_count() == 0


async def test_missing_or_unreadable_error_messages(hass, mocker, caplog):
    handler = error_handler.ErrorHandler(hass)
    mocker.patch.object(ConfigService, "get_error_messages", side_effect=[
        {"unknown_error": "Allgemeine Meldung"}, {}, RuntimeError("Lesen fehlgeschlagen"),
    ])
    error = ValueError("Fehlerdetails")
    assert await handler.get_user_friendly_message(error) == "Allgemeine Meldung"
    assert await handler.get_user_friendly_message(error) == "Ein unerwarteter Fehler ist aufgetreten"
    assert await handler.get_user_friendly_message(error) == "Fehler bei der Fehlerbehandlung"
    assert "Fehler beim Generieren der Benutzer-Meldung: Lesen fehlgeschlagen" in caplog.messages


async def test_failed_event_dispatch_keeps_error_count(hass, caplog):
    handler = error_handler.ErrorHandler(hass)
    with patch.object(type(hass.bus), "async_fire", side_effect=RuntimeError("Ereignis nicht zugestellt")):
        await handler.handle_error(ValueError("Lesefehler"), "Messstelle")

    assert handler.get_error_count("Messstelle") == 1
    assert "Fehler bei spezifischer Fehlerbehandlung: Ereignis nicht zugestellt" in caplog.messages
