from __future__ import annotations

import asyncio
import json
import logging
import ssl
import threading
import time
from contextlib import suppress
from unittest.mock import AsyncMock, Mock, call, patch

import paho.mqtt.client as mqtt
import pytest
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.core import callback
from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE
from pytest_homeassistant.common import MockConfigEntry

from custom_components.sensorbridge_partheland import async_remove_entry
from custom_components.sensorbridge_partheland.const import (
    CONF_SELECTED_DEVICES,
    CONF_SELECTED_MEDIAN_ENTITIES,
    DOMAIN,
    EVENT_MQTT_CONNECTED,
    EVENT_SENSOR_DATA_RECEIVED,
    MAX_MQTT_PAYLOAD_BYTES,
)
from custom_components.sensorbridge_partheland.coordinator import (
    SensorBridgeCoordinator,
)
from custom_components.sensorbridge_partheland.mqtt_service import (
    MQTTConnectionError,
    MQTTService,
    MQTTSubscriptionError,
)


class UnhashableReasonCode:
    __hash__ = None
    value = 7

    def __eq__(self, other):
        return other == self.value


class RecoveringMQTTService:
    def __init__(self) -> None:
        self.connection_attempts = 0
        self.callbacks = {}
        self.active_subscriptions = set()
        self._connected = False

    async def connect(self) -> bool:
        self.connection_attempts += 1
        self._connected = self.connection_attempts >= 2
        return self._connected

    async def async_verify_subscriptions(self, expected_topics, *, require_all=True):
        if not await self.connect():
            raise MQTTConnectionError("MQTT nicht verbunden")
        await self.restore_subscriptions()
        assert set(expected_topics) == self.active_subscriptions

    async def disconnect(self) -> None:
        self._connected = False
        self.active_subscriptions.clear()

    async def subscribe(self, topic, callback) -> None:
        self.callbacks[topic] = callback

    async def unsubscribe(self, topic) -> None:
        self.callbacks.pop(topic, None)
        self.active_subscriptions.discard(topic)

    async def restore_subscriptions(self) -> bool:
        if not self._connected:
            return False
        self.active_subscriptions = set(self.callbacks)
        return True

    @property
    def is_connected(self) -> bool:
        return self._connected

    def is_topic_active(self, topic):
        return self._connected and topic in self.active_subscriptions

    def topic_confirmed_at(self, topic):
        return None

    @property
    def subscriptions_ready(self) -> bool:
        return self._connected and set(self.callbacks).issubset(
            self.active_subscriptions
        )


class ConnectingMQTTService(RecoveringMQTTService):
    def __init__(self):
        super().__init__()
        self.attempting = asyncio.Event()
        self.confirmed = asyncio.Event()

    async def async_verify_subscriptions(self, expected_topics, *, require_all=True):
        await self.connect()
        self.attempting.set()
        await self.confirmed.wait()
        assert set(expected_topics) == self.active_subscriptions

    async def connect(self) -> bool:
        self.connection_attempts += 1
        return True

    def finish_connection(self) -> None:
        self.confirmed.set()
        self._connected = True
        self.active_subscriptions = set(self.callbacks)


def _coordinator(hass, entry, config_service, mqtt_service):
    return SensorBridgeCoordinator(
        hass=hass,
        entry=entry,
        config_service=config_service,
        mqtt_service=mqtt_service,
        parser_service=Mock(),
        error_handler=Mock(handle_error=AsyncMock()),
    )


async def _wait_for_subscribe_calls(client, expected_count):
    for _attempt in range(50):
        if client.subscribe.call_count >= expected_count:
            return
        await asyncio.sleep(0)
    raise AssertionError(
        f"Erwartete {expected_count} Subscribe-Aufrufe, "
        f"erhielt {client.subscribe.call_count}"
    )


async def _wait_for_subscription_waiter(service, mid):
    for _attempt in range(50):
        if mid in service._subscription_waiters:
            return
        await asyncio.sleep(0)
    raise AssertionError(f"Kein Subscription-Waiter für MID {mid}")


async def _wait_for_messages(messages, expected_count):
    for _attempt in range(50):
        if len(messages) >= expected_count:
            return
        await asyncio.sleep(0)
    raise AssertionError(
        f"Erwartete {expected_count} Nachrichten, erhielt {len(messages)}"
    )


def test_mqtt_ssl_context_verifies_broker_identity(hass):
    service = MQTTService(hass, Mock(), "entry-a")

    context = service._create_ssl_context()

    assert context.check_hostname is True
    assert context.verify_mode == ssl.CERT_REQUIRED


async def test_mqtt_tls_configuration_failure_stops_before_connect(hass):
    client = Mock()
    client.tls_set_context.side_effect = ssl.SSLError(
        "TLS-Konfiguration fehlgeschlagen"
    )
    config_service = Mock(
        get_mqtt_config=AsyncMock(
            return_value={"broker_url": "wss://mqtt.example.test/mqtt"}
        )
    )
    service = MQTTService(hass, config_service, "entry-a")

    with patch(
        "custom_components.sensorbridge_partheland.mqtt_service.mqtt.Client",
        return_value=client,
    ):
        assert await service.connect() is False

    client.connect.assert_not_called()
    client.loop_start.assert_not_called()


@pytest.mark.parametrize("restart_setup", [False, True])
async def test_initial_mqtt_outage_recovers_once(hass, caplog, restart_setup):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SELECTED_DEVICES: ["device-a"]},
    )
    entry.add_to_hass(hass)
    config_service = Mock(
        get_device_by_id=AsyncMock(
            return_value={"topic_pattern": "topic/a"}
        ),
        get_mqtt_config=AsyncMock(return_value={"keepalive": 60}),
        get_availability_config=AsyncMock(return_value={}),
    )
    mqtt_service = RecoveringMQTTService()
    coordinator = _coordinator(hass, entry, config_service, mqtt_service)

    logger = "custom_components.sensorbridge_partheland.coordinator"
    caplog.set_level(logging.INFO, logger=logger)
    await coordinator.async_start()

    assert coordinator.last_update_success is False
    assert mqtt_service.callbacks == {
        "topic/a": coordinator._mqtt_message_wrapper
    }

    if restart_setup:
        await coordinator.async_shutdown()
        mqtt_service = RecoveringMQTTService()
        coordinator = _coordinator(hass, entry, config_service, mqtt_service)
        assert not await coordinator.async_start()

    await coordinator.async_refresh()

    assert coordinator.last_update_success is True
    assert mqtt_service.connection_attempts == 2
    assert mqtt_service.active_subscriptions == {"topic/a"}
    messages = [r.getMessage() for r in caplog.records if r.name == logger and
                r.levelno >= logging.INFO and r.getMessage() != "Coordinator erfolgreich beendet"]
    assert messages == [
        "Die MQTT-Verbindung ist unterbrochen.",
        "Über MQTT können wieder Daten empfangen werden.",
    ]
    await coordinator.async_shutdown()


async def test_initial_mqtt_connection_pending_recovers_without_error(hass, caplog):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SELECTED_DEVICES: ["device-a"]},
    )
    entry.add_to_hass(hass)
    config_service = Mock(
        get_device_by_id=AsyncMock(return_value={"topic_pattern": "topic/a"}),
        get_mqtt_config=AsyncMock(return_value={"keepalive": 60}),
        get_availability_config=AsyncMock(return_value={}),
    )
    mqtt_service = ConnectingMQTTService()
    coordinator = _coordinator(hass, entry, config_service, mqtt_service)
    caplog.set_level(
        logging.ERROR,
        logger="custom_components.sensorbridge_partheland.coordinator",
    )

    start = asyncio.create_task(coordinator.async_start())
    await asyncio.wait_for(mqtt_service.attempting.wait(), timeout=1)
    assert not start.done()
    mqtt_service.finish_connection()
    await asyncio.wait_for(start, timeout=1)
    assert coordinator.last_update_success is True
    assert mqtt_service.connection_attempts == 1
    assert mqtt_service.callbacks == {"topic/a": coordinator._mqtt_message_wrapper}
    assert not any(
        "MQTT-Verbindung wird hergestellt" in record.getMessage()
        for record in caplog.records
    )

    updates = []
    remove_listener = coordinator.async_add_listener(
        lambda: updates.append(coordinator.last_update_success)
    )
    hass.bus.async_fire(
        EVENT_MQTT_CONNECTED,
        {"entry_id": entry.entry_id},
    )
    await hass.async_block_till_done()

    assert mqtt_service.active_subscriptions == {"topic/a"}
    assert updates == [True]
    assert coordinator.last_update_success is True
    remove_listener()
    await coordinator.async_shutdown()


async def test_mqtt_outage_and_partial_subscription_recovery_are_logged_once(hass, caplog):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SELECTED_DEVICES: ["station"], CONF_SELECTED_MEDIAN_ENTITIES: ["median"]},
    )
    entry.add_to_hass(hass)
    config = Mock(
        get_device_by_id=AsyncMock(return_value={"name": "Station", "topic_pattern": "station/a"}),
        get_median_entities=AsyncMock(return_value=[
            {"id": "median", "name": "Median Brandis", "topic_pattern": "median/b"}
        ]),
        get_availability_config=AsyncMock(return_value={}),
        get_mqtt_config=AsyncMock(return_value={}),
    )
    mqtt = RecoveringMQTTService()
    mqtt.connection_attempts = 1
    coordinator = _coordinator(hass, entry, config, mqtt)
    assert await coordinator.async_start()
    logger = "custom_components.sensorbridge_partheland.coordinator"
    caplog.set_level(logging.INFO, logger=logger)
    caplog.clear()
    event = Mock(data={"entry_id": entry.entry_id})
    try:
        await mqtt.disconnect()
        mqtt.connect = AsyncMock(return_value=False)
        await coordinator._on_mqtt_disconnected_event(event)
        await coordinator._on_mqtt_disconnected_event(event)
        await coordinator.async_refresh()
        await coordinator.async_refresh()

        mqtt._connected = True
        mqtt.restore_subscriptions = AsyncMock(return_value=False)
        await coordinator.async_refresh()
        assert not coordinator.last_update_success
        assert [r.getMessage() for r in caplog.records if r.name == logger] == [
            "Die MQTT-Verbindung ist unterbrochen."
        ]

        mqtt.active_subscriptions.add("station/a")
        await coordinator._on_mqtt_connected_event(event)
        await coordinator.async_refresh()
        await coordinator.async_refresh()
        assert coordinator.last_update_success
        assert coordinator.source_status("median", "median") == "Offline"

        mqtt.active_subscriptions.add("median/b")
        await coordinator.async_refresh()
        await coordinator.async_refresh()
        assert [(r.levelname, r.getMessage()) for r in caplog.records if r.name == logger] == [
            ("INFO", "Die MQTT-Verbindung ist unterbrochen."),
            ("INFO", "Über MQTT können wieder Daten empfangen werden."),
            ("INFO", "Für Median Brandis fehlt die Bestätigung des MQTT-Abonnements."),
            ("INFO", "Die MQTT-Quelle Median Brandis ist wieder verfügbar."),
        ]
    finally:
        await coordinator.async_shutdown()


async def test_mqtt_update_failure_keeps_old_data_and_reports_failure(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SELECTED_DEVICES: ["device-a"]},
    )
    entry.add_to_hass(hass)
    config_service = Mock(
        get_device_by_id=AsyncMock(
            return_value={"topic_pattern": "topic/a"}
        ),
        get_mqtt_config=AsyncMock(return_value={"keepalive": 60}),
        get_availability_config=AsyncMock(return_value={}),
    )
    mqtt_service = RecoveringMQTTService()
    coordinator = _coordinator(hass, entry, config_service, mqtt_service)
    coordinator._sensor_data = {"device-a": {"temperature": 20}}

    await coordinator.async_start()

    assert coordinator.last_update_success is False
    assert coordinator.data == {"device-a": {"temperature": 20}}
    await coordinator.async_shutdown()


async def test_mqtt_state_restores_fresh_values_after_coordinator_reload(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="mqtt-restore-fresh",
        data={CONF_SELECTED_DEVICES: ["LDDS75_Naunhof_1"]},
    )
    entry.add_to_hass(hass)
    first = _coordinator(hass, entry, Mock(), RecoveringMQTTService())
    first._sensor_data = {"LDDS75_Naunhof_1": {"water_level": 30.1}}
    first._device_received_at = {"LDDS75_Naunhof_1": time.time() - 4 * 60}
    first._mqtt_state_dirty = True
    await first._async_save_mqtt_state()

    restored = _coordinator(hass, entry, Mock(), RecoveringMQTTService())
    await restored._async_restore_mqtt_state()

    last_seen = restored.get_device_last_seen("LDDS75_Naunhof_1")
    assert restored.data == {"LDDS75_Naunhof_1": {"water_level": 30.1}}
    assert last_seen is not None
    assert time.monotonic() - last_seen < 5 * 60


async def test_mqtt_state_keeps_elapsed_offline_time_after_reload(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="mqtt-restore-expired",
        data={CONF_SELECTED_DEVICES: ["LDDS75_Naunhof_1"]},
    )
    entry.add_to_hass(hass)
    first = _coordinator(hass, entry, Mock(), RecoveringMQTTService())
    first._sensor_data = {"LDDS75_Naunhof_1": {"water_level": 30.1}}
    first._device_received_at = {"LDDS75_Naunhof_1": time.time() - 95 * 60}
    first._mqtt_state_dirty = True
    await first._async_save_mqtt_state()

    restored = _coordinator(hass, entry, Mock(), RecoveringMQTTService())
    await restored._async_restore_mqtt_state()

    last_seen = restored.get_device_last_seen("LDDS75_Naunhof_1")
    assert last_seen is not None
    assert time.monotonic() - last_seen >= 95 * 60


async def test_mqtt_state_does_not_restore_without_saved_data(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="mqtt-restore-empty",
        data={CONF_SELECTED_DEVICES: ["LDDS75_Naunhof_1"]},
    )
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry, Mock(), RecoveringMQTTService())

    await coordinator._async_restore_mqtt_state()

    assert coordinator.data == {}
    assert coordinator.get_device_last_seen("LDDS75_Naunhof_1") is None


async def test_mqtt_restore_does_not_overwrite_newer_received_data(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="mqtt-restore-newer",
        data={CONF_SELECTED_DEVICES: ["LDDS75_Naunhof_1"]},
    )
    entry.add_to_hass(hass)
    first = _coordinator(hass, entry, Mock(), RecoveringMQTTService())
    first._sensor_data = {"LDDS75_Naunhof_1": {"water_level": 30.1}}
    first._device_received_at = {"LDDS75_Naunhof_1": time.time() - 4 * 60}
    first._mqtt_state_dirty = True
    await first._async_save_mqtt_state()

    restored = _coordinator(hass, entry, Mock(), RecoveringMQTTService())
    restored._sensor_data = {"LDDS75_Naunhof_1": {"water_level": 31.4}}
    restored._device_received_at = {"LDDS75_Naunhof_1": time.time()}
    await restored._async_restore_mqtt_state()

    assert restored.data == {"LDDS75_Naunhof_1": {"water_level": 31.4}}


async def test_mqtt_restore_ignores_removed_source(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="mqtt-restore-selection",
        data={CONF_SELECTED_DEVICES: ["LDDS75_Naunhof_1"]},
    )
    entry.add_to_hass(hass)
    first = _coordinator(hass, entry, Mock(), RecoveringMQTTService())
    first._sensor_data = {"LDDS75_Naunhof_1": {"water_level": 30.1}}
    first._device_received_at = {"LDDS75_Naunhof_1": time.time()}
    first._mqtt_state_dirty = True
    await first._async_save_mqtt_state()

    removed = MockConfigEntry(
        domain=DOMAIN,
        entry_id=entry.entry_id,
        data={CONF_SELECTED_DEVICES: []},
    )
    restored = _coordinator(hass, removed, Mock(), RecoveringMQTTService())
    await restored._async_restore_mqtt_state()

    assert restored.data == {}


async def test_removing_a_config_entry_deletes_its_persisted_mqtt_state(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="mqtt-restore-remove-entry",
        data={CONF_SELECTED_DEVICES: ["LDDS75_Naunhof_1"]},
    )
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry, Mock(), RecoveringMQTTService())
    coordinator._sensor_data = {"LDDS75_Naunhof_1": {"water_level": 30.1}}
    coordinator._device_received_at = {"LDDS75_Naunhof_1": time.time()}
    coordinator._mqtt_state_dirty = True
    await coordinator._async_save_mqtt_state()

    await async_remove_entry(hass, entry)

    restored = _coordinator(hass, entry, Mock(), RecoveringMQTTService())
    await restored._async_restore_mqtt_state()

    assert restored.data == {}


async def test_mqtt_state_uses_the_native_final_write_for_pending_data(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="mqtt-restore-final-write",
        data={CONF_SELECTED_DEVICES: ["LDDS75_Naunhof_1"]},
    )
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry, Mock(), RecoveringMQTTService())
    coordinator._sensor_data = {"LDDS75_Naunhof_1": {"water_level": 30.1}}
    coordinator._device_received_at = {"LDDS75_Naunhof_1": time.time()}
    coordinator._mqtt_state_dirty = True
    coordinator._mqtt_state_save_scheduled = True
    coordinator._mqtt_state_store.async_delay_save(
        coordinator._serialize_mqtt_state,
        30,
    )

    hass.bus.async_fire(EVENT_HOMEASSISTANT_FINAL_WRITE)
    await hass.async_block_till_done()

    assert coordinator._mqtt_state_save_scheduled is False
    restored = _coordinator(hass, entry, Mock(), RecoveringMQTTService())
    await restored._async_restore_mqtt_state()
    assert restored.data == {"LDDS75_Naunhof_1": {"water_level": 30.1}}


async def test_mqtt_state_schedules_one_native_save_per_window(hass, mocker):
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="mqtt-restore-save-window",
        data={CONF_SELECTED_DEVICES: ["LDDS75_Naunhof_1"]},
    )
    entry.add_to_hass(hass)
    coordinator = _coordinator(hass, entry, Mock(), RecoveringMQTTService())
    coordinator.config_service.get_device_by_id = AsyncMock(return_value={"id": "LDDS75_Naunhof_1"})
    delayed_save = mocker.spy(coordinator._mqtt_state_store, "async_delay_save")

    await coordinator.update_sensor_data("LDDS75_Naunhof_1", {"water_level": 30.1})
    await coordinator.update_sensor_data("LDDS75_Naunhof_1", {"water_level": 30.2})

    assert delayed_save.call_count == 1


async def test_mqtt_topic_setup_is_idempotent_and_deduplicated(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_SELECTED_DEVICES: ["device-a", "device-b"],
            CONF_SELECTED_MEDIAN_ENTITIES: ["median-a"],
        },
    )
    entry.add_to_hass(hass)
    config_service = Mock(
        get_device_by_id=AsyncMock(
            side_effect=[
                {"topic_pattern": "topic/a"},
                {"topic_pattern": "topic/b"},
                {"topic_pattern": "topic/a"},
                {"topic_pattern": "topic/b"},
            ]
        ),
        get_median_entities=AsyncMock(
            return_value=[
                {"id": "median-a", "topic_pattern": "topic/a"}
            ]
        ),
    )
    coordinator = _coordinator(
        hass, entry, config_service, RecoveringMQTTService()
    )

    await coordinator._setup_mqtt_topics()
    await coordinator._setup_mqtt_topics()

    assert coordinator._mqtt_topics == ["topic/a", "topic/b"]


async def test_no_mqtt_topics_skips_broker_connection(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    config_service = Mock(
        get_mqtt_config=AsyncMock(return_value={"keepalive": 60}),
        get_availability_config=AsyncMock(return_value={}),
    )
    mqtt_service = Mock(
        connect=AsyncMock(),
        disconnect=AsyncMock(),
        subscribe=AsyncMock(),
        unsubscribe=AsyncMock(),
        is_connected=False,
        subscriptions_ready=False,
    )
    coordinator = _coordinator(hass, entry, config_service, mqtt_service)

    await coordinator.async_start()

    assert coordinator.last_update_success is True
    mqtt_service.connect.assert_not_awaited()
    await coordinator.async_shutdown()


@pytest.fixture
def station_and_median(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SELECTED_DEVICES: ["station"], CONF_SELECTED_MEDIAN_ENTITIES: ["median"]},
    )
    entry.add_to_hass(hass)
    config = Mock(
        get_device_by_id=AsyncMock(return_value={"topic_pattern": "sensoren/station"}),
        get_median_entities=AsyncMock(return_value=[{"id": "median", "topic_pattern": "senseBox:home/median/Ort"}]),
        get_mqtt_config=AsyncMock(return_value={"keepalive": 60}),
        get_availability_config=AsyncMock(return_value={}),
    )
    mqtt_service = RecoveringMQTTService()
    mqtt_service.connection_attempts = 1
    coordinator = _coordinator(hass, entry, config, mqtt_service)
    return coordinator


async def test_missing_median_topic_is_retried_without_disabling_the_station(station_and_median):
    coordinator = station_and_median
    mqtt_service = coordinator.mqtt_service
    medians = coordinator.config_service.get_median_entities
    medians.side_effect = [[], [{"id": "median"}], [{"id": "median", "topic_pattern": "median/Ort"}]]
    try:
        assert await coordinator.async_start()
        assert mqtt_service.active_subscriptions == {"sensoren/station"}

        await coordinator.async_refresh()
        assert coordinator.last_update_success
        assert mqtt_service.active_subscriptions == {"sensoren/station"}

        await coordinator.async_refresh()
        assert coordinator.last_update_success
        assert mqtt_service.active_subscriptions == {"sensoren/station", "median/Ort"}
    finally:
        await coordinator.async_shutdown()


@pytest.mark.parametrize("error", [MQTTSubscriptionError("Topic abgelehnt"), RuntimeError("Clientfehler")])
async def test_error_registering_topic_is_reported_at_start(station_and_median, error):
    coordinator = station_and_median
    coordinator.mqtt_service.subscribe = AsyncMock(side_effect=error)
    try:
        if isinstance(error, MQTTSubscriptionError):
            assert not await coordinator.async_start()
            assert isinstance(coordinator.last_exception, UpdateFailed)
            assert str(coordinator.last_exception) == str(error)
        else:
            with pytest.raises(RuntimeError, match="Clientfehler"):
                await coordinator.async_start()
            coordinator.error_handler.handle_error.assert_any_await(error, "Subscribe to Topics")
        assert not coordinator.mqtt_service.active_subscriptions
    finally:
        await coordinator.async_shutdown()


async def test_registered_topic_delivers_readings_and_recovers_after_connection_loss(station_and_median):
    coordinator = station_and_median
    topic = "sensoren/station"
    payload = b'{"fields":{"temperature":0}}'
    error = ValueError("Nachricht nicht lesbar")
    coordinator.parser_service.parse_message = AsyncMock(side_effect=[
        None, error, {"device_id": "station", "sensor_data": {"temperature": 0}},
    ])
    try:
        assert await coordinator.async_start()
        receive = coordinator.mqtt_service.callbacks[topic]
        await receive(topic, b'{"fields":{"rssi":-87}}')
        await receive(topic, b"?")
        assert coordinator.get_device_last_seen("station") is None
        assert coordinator.data == {}
        coordinator.error_handler.handle_error.assert_awaited_once_with(error, f"Handle MQTT Message: {topic}")

        event = Mock(data={"entry_id": coordinator.entry.entry_id})
        await coordinator.mqtt_service.disconnect()
        await coordinator._on_mqtt_disconnected_event(event)
        await coordinator._on_mqtt_connected_event(event)
        assert not coordinator.last_update_success
        assert await coordinator.mqtt_service.connect()
        assert await coordinator.mqtt_service.restore_subscriptions()
        await receive(topic, payload)
        assert coordinator.last_update_success
        assert coordinator.data == {"station": {"temperature": 0}}
        assert coordinator.get_device_last_seen("station") is not None
    finally:
        await coordinator.async_shutdown()


async def test_stale_source_needs_a_reading_after_new_subscription(station_and_median, hass, caplog):
    first = station_and_median
    config = first.config_service
    config.get_mqtt_config.side_effect = OSError("Keepalive nicht verfügbar")
    config.get_availability_config.side_effect = OSError("Inaktivitätsfristen nicht verfügbar")
    first.mqtt_service.topic_confirmed_at = lambda topic: time.monotonic() - 301
    caplog.set_level(logging.INFO, logger="custom_components.sensorbridge_partheland.coordinator")
    assert await first.async_start()
    assert first.get_stale_after_seconds() == 300
    assert first.source_status("station", None) == "Veraltet"
    await first.async_shutdown()

    mqtt_service = RecoveringMQTTService()
    mqtt_service.connection_attempts = 1
    restarted = _coordinator(hass, first.entry, config, mqtt_service)
    recovery_message = "Die MQTT-Quelle station ist wieder verfügbar."
    try:
        assert await restarted.async_start()
        assert restarted.source_status("station", None) is None
        assert recovery_message not in caplog.messages
        await restarted.update_sensor_data("station", {"water_level": 30.1})
        assert restarted.source_status("station", None) == "Online"
        assert caplog.messages.count(recovery_message) == 1
    finally:
        await restarted.async_shutdown()


@pytest.mark.parametrize("stored", [OSError("Lesefehler"), {"devices": []}], ids=["unreadable", "invalid-format"])
async def test_invalid_store_does_not_prevent_mqtt_start(station_and_median, mocker, stored):
    coordinator = station_and_median
    load = mocker.patch.object(coordinator._mqtt_state_store, "async_load")
    if isinstance(stored, OSError):
        load.side_effect = stored
    else:
        load.return_value = stored
    try:
        assert await coordinator.async_start()
        assert coordinator.mqtt_service.subscriptions_ready
        assert coordinator.data == {}
        assert coordinator.get_device_last_seen("station") is None
    finally:
        await coordinator.async_shutdown()


@pytest.mark.parametrize(
    ("timestamp", "data"),
    [(True, {"temperature": 1}), (0, {"temperature": 1}), ("future", {"temperature": 1}),
     ("past", []), ("past", {"temperature": [12]})],
)
async def test_restore_prunes_invalid_source_but_keeps_other_source(station_and_median, mocker, timestamp, data):
    coordinator = station_and_median
    now = 1_800_000_000
    clock = mocker.patch("custom_components.sensorbridge_partheland.coordinator.time")
    clock.time.return_value = now
    clock.monotonic.return_value = 5000
    if timestamp == "future":
        timestamp = now + 3600
    elif timestamp == "past":
        timestamp = now - 60
    median = {"received_at": now - 120, "data": {"temperature": 0, "label": "Ort", "valid": True, "extra": None}}
    store = coordinator._mqtt_state_store
    await store.async_save({"devices": {"station": {"received_at": timestamp, "data": data}, "median": median}})
    try:
        assert await coordinator.async_start()
        assert coordinator.data == {"median": median["data"]}
        assert coordinator.get_device_last_seen("station") is None
        assert coordinator.get_device_last_seen("median") == 4880
        assert await store.async_load() == {"devices": {"median": median}}
    finally:
        await coordinator.async_shutdown()


async def test_forget_mqtt_state_persists_only_remaining_readings(station_and_median):
    coordinator = station_and_median
    await coordinator.update_sensor_data("median", {"temperature": 12})
    await coordinator.update_sensor_data("station", {"water_level": 0, "bad": float("nan")})
    try:
        await coordinator.async_forget_mqtt_state("median")
        assert coordinator.get_device_last_seen("median") is None
        assert set(coordinator.data) == {"station"}
        stored = await coordinator._mqtt_state_store.async_load()
        assert set(stored["devices"]) == {"station"}
        assert stored["devices"]["station"]["data"] == {"water_level": 0}
    finally:
        await coordinator.async_shutdown()


async def test_failed_shutdown_retries_only_unfinished_topics_and_storage(station_and_median, mocker):
    coordinator = station_and_median
    mqtt_service = coordinator.mqtt_service
    assert await coordinator.async_start()
    await coordinator.update_sensor_data("station", {"water_level": 30.1})
    unsubscribe = mqtt_service.unsubscribe

    async def unsubscribe_after_first_attempt(topic):
        if topic == "sensoren/station" and cancel_topic.await_count == 1:
            raise OSError("Abmelden fehlgeschlagen")
        await unsubscribe(topic)

    cancel_topic = mocker.patch.object(mqtt_service, "unsubscribe", side_effect=unsubscribe_after_first_attempt)
    disconnect = mocker.spy(mqtt_service, "disconnect")
    failure = OSError("Speichern fehlgeschlagen")
    with patch.object(coordinator._mqtt_state_store, "async_save", side_effect=failure):
        with pytest.raises(RuntimeError, match=r"unvollständig \(2 Fehler\)") as caught:
            await coordinator.async_shutdown()
    coordinator.error_handler.handle_error.assert_awaited_once_with(caught.value, "Coordinator Shutdown")
    assert cancel_topic.await_args_list == [call("sensoren/station"), call("senseBox:home/median/Ort")]
    assert set(mqtt_service.callbacks) == {"sensoren/station"}
    await coordinator.async_shutdown()
    disconnect.assert_awaited_once_with()
    assert cancel_topic.await_args_list[-1] == call("sensoren/station")
    assert cancel_topic.await_count == 3
    assert not mqtt_service.callbacks
    persisted = await coordinator._mqtt_state_store.async_load()
    assert persisted["devices"]["station"]["data"] == {"water_level": 30.1}


async def test_base_shutdown_failure_survives_error_reporting_failure(station_and_median, mocker):
    coordinator = station_and_median
    assert await coordinator.async_start()
    disconnect = mocker.spy(coordinator.mqtt_service, "disconnect")
    failure = RuntimeError("HA-Abbau fehlgeschlagen")
    coordinator.error_handler.handle_error.side_effect = OSError("Fehlermeldung fehlgeschlagen")
    with patch.object(DataUpdateCoordinator, "async_shutdown", side_effect=failure):
        with pytest.raises(RuntimeError, match="Coordinator-Shutdown") as caught:
            await coordinator.async_shutdown()
    assert caught.value.__cause__ is failure
    assert not coordinator.mqtt_service.callbacks
    await coordinator.async_shutdown()
    assert coordinator._shutdown_requested
    disconnect.assert_awaited_once_with()


async def test_mqtt_connect_event_subscribes_each_topic_once(hass):
    service = MQTTService(hass, Mock(), "entry-a")
    client = Mock()
    client.subscribe.side_effect = [
        (mqtt.MQTT_ERR_SUCCESS, 1),
        (mqtt.MQTT_ERR_SUCCESS, 2),
    ]
    service.client = client
    service._connected = True
    service._callbacks = {
        "topic/a": Mock(),
        "topic/b": Mock(),
    }
    processor = asyncio.create_task(service._process_events())

    try:
        await service._event_queue.put(("connect", None))
        await _wait_for_subscribe_calls(client, 1)
        service._on_subscribe(client, None, 1, [0])
        await _wait_for_subscribe_calls(client, 2)
        service._on_subscribe(client, None, 2, [0])
        for _attempt in range(50):
            if service.subscriptions_ready:
                break
            await asyncio.sleep(0)
    finally:
        processor.cancel()
        with suppress(asyncio.CancelledError):
            await processor

    assert client.subscribe.call_args_list == [
        call("topic/a", 0),
        call("topic/b", 0),
    ]


async def test_failed_resubscription_remains_retryable(hass):
    service = MQTTService(hass, Mock(), "entry-a")
    client = Mock()
    client.subscribe.side_effect = [
        (mqtt.MQTT_ERR_NO_CONN, 1),
        (mqtt.MQTT_ERR_SUCCESS, 2),
    ]
    service.client = client
    service._connected = True
    service._callbacks = {"topic/a": Mock()}

    assert await service.restore_subscriptions() is False
    assert service.subscriptions_ready is False
    retry = asyncio.create_task(service.restore_subscriptions())
    await _wait_for_subscribe_calls(client, 2)
    service._on_subscribe(client, None, 2, [0])
    assert await retry is True
    assert service.subscriptions_ready is True

    assert await service.restore_subscriptions() is True
    assert client.subscribe.call_count == 2


async def test_parallel_resubscription_subscribes_topic_once(hass):
    service = MQTTService(hass, Mock(), "entry-a")
    client = Mock()
    client.subscribe.return_value = (mqtt.MQTT_ERR_SUCCESS, 1)
    service.client = client
    service._connected = True
    service._callbacks = {"topic/a": Mock()}

    restore = asyncio.gather(
        service.restore_subscriptions(),
        service.restore_subscriptions(),
    )
    await _wait_for_subscribe_calls(client, 1)
    service._on_subscribe(client, None, 1, [0])
    assert await restore == [True, True]

    client.subscribe.assert_called_once_with("topic/a", 0)


async def test_rejected_suback_remains_retryable(hass):
    service = MQTTService(hass, Mock(), "entry-a")
    client = Mock()
    client.subscribe.side_effect = [
        (mqtt.MQTT_ERR_SUCCESS, 1),
        (mqtt.MQTT_ERR_SUCCESS, 2),
    ]
    service.client = client
    service._connected = True
    service._callbacks = {"topic/a": Mock()}

    rejected = asyncio.create_task(service.restore_subscriptions())
    await _wait_for_subscribe_calls(client, 1)
    service._on_subscribe(client, None, 1, [135])
    assert await rejected is False
    assert service.subscriptions_ready is False

    accepted = asyncio.create_task(service.restore_subscriptions())
    await _wait_for_subscribe_calls(client, 2)
    service._on_subscribe(client, None, 2, [0])
    assert await accepted is True
    assert service.subscriptions_ready is True


async def test_late_suback_after_timeout_is_not_reused(hass):
    service = MQTTService(hass, Mock(), "entry-a")
    service._subscription_ack_timeout = 0.01
    client = Mock()
    client.subscribe.side_effect = [
        (mqtt.MQTT_ERR_SUCCESS, 1),
        (mqtt.MQTT_ERR_SUCCESS, 1),
    ]
    service.client = client
    service._connected = True
    service._loop_started = True
    service._callbacks = {"topic/a": Mock()}

    assert await service.restore_subscriptions() is False
    service._on_subscribe(client, None, 1, [0])
    await asyncio.sleep(0)

    service._connected = True
    retry = asyncio.create_task(service.restore_subscriptions())
    await _wait_for_subscribe_calls(client, 2)
    assert await retry is False
    service._on_subscribe(client, None, 1, [0])
    await asyncio.sleep(0)
    assert service.subscriptions_ready is False
    assert service._subscription_results == {}


async def test_late_suback_after_disconnect_is_not_reused(hass):
    service = MQTTService(hass, Mock(), "entry-a")
    client = Mock()
    client.subscribe.side_effect = [
        (mqtt.MQTT_ERR_SUCCESS, 1),
        (mqtt.MQTT_ERR_SUCCESS, 1),
    ]
    service.client = client
    service._connected = True
    service._loop_started = True
    service._callbacks = {"topic/a": Mock()}

    pending = asyncio.create_task(service.restore_subscriptions())
    await _wait_for_subscribe_calls(client, 1)
    await _wait_for_subscription_waiter(service, 1)
    service._fail_pending_subscriptions()
    assert await pending is False
    service._on_subscribe(client, None, 1, [0])
    await asyncio.sleep(0)

    retry = asyncio.create_task(service.restore_subscriptions())
    await _wait_for_subscribe_calls(client, 2)
    assert await retry is False
    service._on_subscribe(client, None, 1, [0])
    await asyncio.sleep(0)
    assert service.subscriptions_ready is False
    assert service._subscription_results == {}


async def test_coordinator_reconnects_when_paho_thread_died(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    config_service = Mock(
        get_mqtt_config=AsyncMock(return_value={}),
    )
    service = MQTTService(hass, config_service, entry.entry_id)
    service.client = Mock()
    service.client._thread = Mock()
    service.client._thread.is_alive.return_value = False
    service._connected = True
    service._loop_started = True
    coordinator = _coordinator(hass, entry, config_service, service)
    coordinator._mqtt_topics = {"topic/a"}

    with pytest.raises(UpdateFailed, match="MQTT nicht verbunden"):
        await coordinator._async_update_data()

    config_service.get_mqtt_config.assert_awaited_once_with()
    assert service.is_connected is False


async def test_unexpected_mqtt_start_error_propagates(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SELECTED_DEVICES: ["device-a"]},
    )
    entry.add_to_hass(hass)
    config_service = Mock(
        get_device_by_id=AsyncMock(
            return_value={"topic_pattern": "topic/a"}
        ),
        get_mqtt_config=AsyncMock(return_value={"keepalive": 60}),
        get_availability_config=AsyncMock(return_value={}),
    )
    mqtt_service = Mock(
        connect=AsyncMock(),
        disconnect=AsyncMock(),
        subscribe=AsyncMock(),
        unsubscribe=AsyncMock(),
        async_verify_subscriptions=AsyncMock(
            side_effect=RuntimeError("subscription bug")
        ),
        is_connected=True,
        subscriptions_ready=False,
    )
    coordinator = _coordinator(
        hass, entry, config_service, mqtt_service
    )

    try:
        await coordinator.async_start()
    except RuntimeError as err:
        assert str(err) == "subscription bug"
    else:
        raise AssertionError("unexpected MQTT error was swallowed")

    await coordinator.async_shutdown()


def test_unhashable_paho_disconnect_reason_is_handled(hass):
    service = MQTTService(hass, Mock(), "entry-a")
    client = Mock()
    service.client = client
    service._connected = True

    service._on_disconnect(
        client,
        None,
        {},
        UnhashableReasonCode(),
    )

    assert service.is_connected is False


async def test_mqtt_event_processor_stops_cleanly(hass):
    service = MQTTService(hass, Mock(), "entry-a")

    service._start_event_processor()
    task = service._event_processor_task

    assert task is not None
    assert task.done() is False

    await service._stop_event_processor()

    assert task.done() is True
    assert service._event_processor_task is None


def test_oversized_mqtt_message_is_rejected_before_scheduling(hass, mocker):
    service = MQTTService(hass, Mock(), "entry-a")
    service._callbacks["topic/a"] = AsyncMock()
    schedule = mocker.patch.object(hass.loop, "call_soon_threadsafe")
    message = Mock(
        topic="topic/a",
        payload=b"x" * (MAX_MQTT_PAYLOAD_BYTES + 1),
    )

    service._on_message(Mock(), None, message)

    schedule.assert_not_called()
    assert service._pending_messages == {}
    assert list(service._message_topics) == []


def test_mqtt_backlog_is_bounded_by_subscribed_topics(hass, mocker):
    service = MQTTService(hass, Mock(), "entry-a")
    service._callbacks = {
        "topic/a": AsyncMock(),
        "topic/b": AsyncMock(),
    }
    schedule = mocker.patch.object(hass.loop, "call_soon_threadsafe")

    for sequence in range(100):
        for topic in service._callbacks:
            service._on_message(
                Mock(),
                None,
                Mock(topic=topic, payload=str(sequence).encode()),
            )

    assert len(service._pending_messages) == 2
    assert len(service._message_topics) == 2
    assert service._queued_message_topics == {"topic/a", "topic/b"}
    assert schedule.call_count == 2


async def test_mqtt_overload_keeps_latest_message_for_each_topic(hass):
    service = MQTTService(hass, Mock(), "entry-a")
    messages = []

    async def collect(topic, payload):
        messages.append((topic, payload))

    service._callbacks = {
        "topic/a": collect,
        "topic/b": collect,
    }
    for payload in (b"old-a", b"newer-a", b"latest-a"):
        service._on_message(
            Mock(), None, Mock(topic="topic/a", payload=payload)
        )
    service._on_message(
        Mock(), None, Mock(topic="topic/b", payload=b"latest-b")
    )

    service._start_message_processor()
    try:
        await _wait_for_messages(messages, 2)
    finally:
        await service._stop_message_processor()

    assert messages == [
        ("topic/a", b"latest-a"),
        ("topic/b", b"latest-b"),
    ]


@pytest.mark.parametrize("with_timestamp", [True, False])
async def test_mqtt_preserves_hourly_measurement_before_rssi(hass, with_timestamp):
    service = MQTTService(hass, Mock(), "entry-a")
    messages = []
    topic = "sensoren/LDDS75_Naunhof_1"

    async def collect(received_topic, payload):
        messages.append((received_topic, payload))

    service._callbacks[topic] = collect
    common = {"timestamp": 1796939689} if with_timestamp else {}
    reading = json.dumps({**common, "fields": {"water_level": 458}}).encode()
    signal = json.dumps({**common, "fields": {"rssi": -111}}).encode()
    for payload in (reading, signal, signal):
        service._on_message(Mock(), None, Mock(topic=topic, payload=payload))

    service._start_message_processor()
    try:
        await _wait_for_messages(messages, 1)
    finally:
        await service._stop_message_processor()

    assert messages == [(topic, reading)]


async def test_mqtt_uses_one_message_processor_task(hass, mocker):
    service = MQTTService(hass, Mock(), "entry-a")
    create_background_task = mocker.spy(
        hass, "async_create_background_task"
    )

    service._start_message_processor()
    first_task = service._message_processor_task
    service._start_message_processor()

    assert first_task is service._message_processor_task
    assert create_background_task.call_count == 1
    await service._stop_message_processor()


async def test_dead_paho_loop_does_not_block_new_connect_attempt(hass):
    config_service = Mock(
        get_mqtt_config=AsyncMock(return_value={})
    )
    service = MQTTService(hass, config_service, "entry-a")
    service.client = Mock()
    service.client._thread = Mock()
    service.client._thread.is_alive.return_value = False
    service._loop_started = True
    service._connected = True

    assert await service.connect() is False

    config_service.get_mqtt_config.assert_awaited_once_with()
    assert service._loop_started is False
    assert service.is_connected is False


async def test_disconnect_during_connect_does_not_restart_runtime(hass):
    connect_started = threading.Event()
    finish_connect = threading.Event()
    client = Mock()

    def blocking_connect(*args):
        connect_started.set()
        assert finish_connect.wait(timeout=5)
        return mqtt.MQTT_ERR_SUCCESS

    client.connect.side_effect = blocking_connect
    config_service = Mock(
        get_mqtt_config=AsyncMock(
            return_value={
                "broker_url": "wss://mqtt.example.test/mqtt",
                "keepalive": 37,
            }
        )
    )
    service = MQTTService(hass, config_service, "entry-a")

    with patch(
        "custom_components.sensorbridge_partheland.mqtt_service.mqtt.Client",
        return_value=client,
    ):
        connect_task = hass.async_create_task(service.connect())
        assert await hass.async_add_executor_job(connect_started.wait, 2)

        disconnect_task = hass.async_create_task(service.disconnect())
        await asyncio.sleep(0)
        assert service._stopping is True
        finish_connect.set()

        assert await connect_task is False
        await disconnect_task

    client.connect.assert_called_once_with("mqtt.example.test", 443, 37)
    client.loop_start.assert_not_called()
    assert service._loop_started is False
    assert service.is_connected is False
    assert service._event_processor_task is None


@pytest.mark.parametrize("reject", [True, False], ids=["refused", "no-suback"])
async def test_partial_reconnect_notifies_active_topics(hass, reject):
    topics = ["sensoren/station", "senseBox:home/median/Brandis"]
    service = MQTTService(hass, Mock(), "partial-reconnect")
    service._subscription_ack_timeout = 0.1
    client = Mock()
    client.subscribe.side_effect = [
        (mqtt.MQTT_ERR_SUCCESS, 1),
        (mqtt.MQTT_ERR_SUCCESS, 2),
    ]
    service._loop_started = True
    service.client = client
    service._connected = True
    service._callbacks = {topic: AsyncMock() for topic in topics}
    events = []
    @callback
    def record_event(event):
        events.append(dict(event.data))

    remove_listener = hass.bus.async_listen(EVENT_MQTT_CONNECTED, record_event)
    processor = asyncio.create_task(service._process_events())

    try:
        await service._event_queue.put(("connect", None))
        await _wait_for_subscribe_calls(client, 1)
        service._on_subscribe(client, None, 1, [0])
        await _wait_for_subscribe_calls(client, 2)
        if reject:
            service._on_subscribe(client, None, 2, [128])
        await asyncio.wait_for(service._event_queue.join(), 2)
        for _attempt in range(50):
            if events:
                break
            await asyncio.sleep(0)
    finally:
        remove_listener()
        processor.cancel()
        with suppress(asyncio.CancelledError):
            await processor

    assert events == [{"entry_id": "partial-reconnect"}]
    assert service.is_topic_active(topics[0])
    assert not service.is_topic_active(topics[1])


async def test_resubscription_limits_concurrency_and_retries_rejections(hass, mocker):
    service = MQTTService(hass, Mock(), "entry-a")
    service.client = Mock()
    service._connected = True
    service._callbacks = {f"topic/{i}": Mock() for i in range(40)}
    pending = 0
    peak = 0
    attempts = []

    async def subscribe(topic):
        nonlocal pending, peak
        pending += 1
        peak = max(peak, pending)
        attempts.append(topic)
        await asyncio.sleep(0)
        pending -= 1
        if topic == "topic/7":
            raise MQTTSubscriptionError("abgelehnt")
        service._active_subscriptions.add(topic)

    mocker.patch.object(service, "_subscribe_topic", side_effect=subscribe)
    assert await service.restore_subscriptions() is False
    assert peak == 16
    assert len(attempts) == 40
    assert "topic/7" not in service._active_subscriptions

    async def accept(topic):
        service._active_subscriptions.add(topic)
    mocker.patch.object(service, "_subscribe_topic", side_effect=accept)
    assert await service.restore_subscriptions() is True


async def test_cancelling_resubscription_cancels_pending_subscriptions(hass, mocker):
    service = MQTTService(hass, Mock(), "entry-a")
    service.client = Mock()
    service._connected = True
    service._callbacks = {f"topic/{i}": Mock() for i in range(20)}
    entered = asyncio.Event()
    cancelled = []

    async def subscribe(topic):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(topic)

    mocker.patch.object(service, "_subscribe_topic", side_effect=subscribe)
    task = asyncio.create_task(service.restore_subscriptions())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(cancelled) == 16
    assert not service._subscription_lock.locked()


async def test_resubscription_matches_reverse_acknowledgements(hass):
    service = MQTTService(hass, Mock(), "entry-a")
    client = Mock()
    client.subscribe.side_effect = [(mqtt.MQTT_ERR_SUCCESS, i) for i in range(1, 4)]
    service.client = client
    service._connected = True
    service._callbacks = {f"topic/{i}": Mock() for i in range(3)}
    task = asyncio.create_task(service.restore_subscriptions())
    await _wait_for_subscribe_calls(client, 3)
    for mid in (3, 2, 1):
        await _wait_for_subscription_waiter(service, mid)
        service._on_subscribe(client, None, mid, [0])
    assert await task is True
    assert service._active_subscriptions == set(service._callbacks)


async def test_resubscription_stops_after_connection_changes(hass, mocker):
    service = MQTTService(hass, Mock(), "entry-a")
    service.client = Mock()
    service._connected = True
    service._callbacks = {f"topic/{i}": Mock() for i in range(20)}
    calls = []

    async def subscribe(topic):
        calls.append(topic)
        service._connection_generation += 1

    mocker.patch.object(service, "_subscribe_topic", side_effect=subscribe)
    assert await service.restore_subscriptions() is False
    assert len(calls) == 16


@pytest.mark.parametrize(
    ("readings", "devices", "count", "first"),
    [
        ({"stamp": "now", "water_level": 0, "temperature": 4.5}, [{"id": "parthe"}], 2, "water_level"),
        ({"stamp": "now"}, [], 0, None),
        ({"humidity": 50}, [None], 0, None),
        ({"humidity": 50}, [["ungültig"]], 0, None),
        ({"temperature": 2, "humidity": 50}, [OSError("offline"), {"id": "parthe"}], 1, "humidity"),
    ],
)
async def test_received_event_preserves_first_sensor_and_count(
    hass, station_and_median, readings, devices, count, first
):
    coordinator = station_and_median
    coordinator.config_service.get_device_by_id.side_effect = devices
    events = []

    @callback
    def record(event):
        events.append(dict(event.data))

    remove = hass.bus.async_listen(EVENT_SENSOR_DATA_RECEIVED, record)
    try:
        await coordinator.update_sensor_data("Parthe 1", readings)
        await hass.async_block_till_done()
        assert coordinator.data["Parthe 1"] == readings
        assert events == [{
            "device_id": "Parthe 1",
            "entity_count": count,
            "entity_id": f"sensor.parthe_1_{first}" if first else None,
        }]
        assert coordinator.config_service.get_device_by_id.await_count == len(devices)
    finally:
        remove()
        await coordinator.async_shutdown()
