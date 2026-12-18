import pytest
from homeassistant.core import Event

from custom_components.sensorbridge_partheland.const import (
    DOMAIN,
    EVENT_MQTT_CONNECTED,
    EVENT_MQTT_DISCONNECTED,
    EVENT_SENSOR_DATA_RECEIVED,
    NAME,
)
from custom_components.sensorbridge_partheland.logbook import async_describe_events


@pytest.fixture
def descriptions(hass):
    handlers = {}

    def register(domain, event_type, describe):
        assert domain == DOMAIN
        assert event_type not in handlers
        handlers[event_type] = describe

    async_describe_events(hass, register)
    return handlers


@pytest.mark.parametrize(
    ("event_type", "message"),
    [
        (EVENT_MQTT_CONNECTED, "MQTT verbunden"),
        (EVENT_MQTT_DISCONNECTED, "MQTT-Verbindung verloren"),
    ],
)
def test_mqtt_logbook_entry(descriptions, event_type, message):
    assert descriptions[event_type](Event(event_type)) == {"name": NAME, "message": message}


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (
            {"device_id": "Parthe 1", "entity_id": "sensor.pegel", "entity_count": 2},
            {"message": "Daten empfangen für Parthe 1 (2 Entities)", "entity_id": "sensor.pegel"},
        ),
        (
            {"device_id": "Parthe 1", "entity_id": "sensor.pegel"},
            {"message": "Daten empfangen für Parthe 1", "entity_id": "sensor.pegel"},
        ),
        (
            {"device_id": "Parthe 1", "entity_count": 0},
            {"message": "Daten empfangen für Parthe 1 (0 Entities)"},
        ),
        ({"device_id": "Parthe 1"}, {"message": "Daten empfangen für Parthe 1"}),
        ({}, {"message": "Daten empfangen für unbekanntes Gerät"}),
    ],
    ids=["id-and-count", "id-only", "zero-count-only", "device-only", "unknown-device"],
)
def test_received_data_logbook_entry(descriptions, data, expected):
    event = Event(EVENT_SENSOR_DATA_RECEIVED, data)
    assert descriptions[event.event_type](event) == {"name": NAME, **expected}
