import asyncio
import socket
import threading
from unittest.mock import AsyncMock, Mock

import paho.mqtt.client as mqtt
import pytest

from custom_components.sensorbridge_partheland import mqtt_service
from custom_components.sensorbridge_partheland.mqtt_service import (
    MQTTConnectionError,
    MQTTService,
    MQTTSubscriptionError,
)


_TOPIC = "sensoren/parthe"


@pytest.fixture
def mqtt_client():
    sockets = []

    def make_client():
        sock, peer = socket.socketpair()
        sockets.extend((sock, peer))
        client = Mock()
        client.socket.return_value = sock
        client.want_write.return_value = False
        client.connect.return_value = mqtt.MQTT_ERR_SUCCESS
        return client

    yield make_client
    for sock in sockets:
        sock.close()


@pytest.fixture
async def connected_service(hass, mqtt_client):
    service = MQTTService(hass, Mock(), "mqtt-test")
    client = mqtt_client()
    service.client = client
    service._connected = True
    service._socket_fd = client.socket().fileno()
    try:
        yield service, client
    finally:
        await service.disconnect()


@pytest.mark.parametrize(
    ("topics", "error"),
    [([], None), ([""], "konkrete"), (["sensoren/+"], "konkrete"),
     (["sensoren/#"], "konkrete"), ([_TOPIC], "nicht vorgemerkt")],
)
async def test_verification_checks_expected_topics_before_connecting(hass, topics, error):
    config = Mock(get_mqtt_config=AsyncMock())
    service = MQTTService(hass, config, "mqtt-test")
    if error is None:
        await service.async_verify_subscriptions(topics)
    else:
        with pytest.raises(MQTTSubscriptionError, match=error):
            await service.async_verify_subscriptions(topics)
    config.get_mqtt_config.assert_not_awaited()


@pytest.mark.parametrize("refused", [False, True])
async def test_unsubscribe_of_active_topic_and_pending_message(hass, connected_service, refused):
    service, client = connected_service

    def subscribe(topic, qos):
        hass.loop.call_soon_threadsafe(service._on_subscribe, client, None, 7, [0])
        return mqtt.MQTT_ERR_SUCCESS, 7

    client.subscribe.side_effect = subscribe
    on_message = AsyncMock()
    await service.subscribe(_TOPIC, on_message)
    assert service.is_topic_active(_TOPIC)
    reading = Mock(topic=_TOPIC, payload=b"reading")
    service._on_message(client, None, reading)
    if refused:
        client.unsubscribe.return_value = (mqtt.MQTT_ERR_NO_CONN, None)
        with pytest.raises(RuntimeError, match=_TOPIC):
            await service.unsubscribe(_TOPIC)
        assert service.is_topic_active(_TOPIC)
        assert service.topic_confirmed_at(_TOPIC) is not None
        assert _TOPIC in service._pending_messages

    client.unsubscribe.return_value = (mqtt.MQTT_ERR_SUCCESS, 8)
    await service.unsubscribe(_TOPIC)
    client.unsubscribe.assert_called_with(_TOPIC)
    service._on_message(client, None, reading)
    assert not service.is_topic_active(_TOPIC)
    assert service.topic_confirmed_at(_TOPIC) is None
    assert not service._pending_messages
    assert not service._message_topics
    assert await service.restore_subscriptions()
    client.subscribe.assert_called_once_with(_TOPIC, 0)


@pytest.mark.parametrize(
    ("result", "error"),
    [((mqtt.MQTT_ERR_INVAL, None), MQTTSubscriptionError), (OSError("Verbindung verloren"), MQTTConnectionError)],
)
async def test_subscribe_send_failure_leaves_topic_unconfirmed(connected_service, result, error):
    service, client = connected_service
    if isinstance(result, Exception):
        client.subscribe.side_effect = result
    else:
        client.subscribe.return_value = result
    with pytest.raises(error):
        await service.subscribe(_TOPIC, AsyncMock())
    assert not service.is_topic_active(_TOPIC)
    assert service.topic_confirmed_at(_TOPIC) is None


async def test_verification_reports_invalid_paho_topic(connected_service):
    service, client = connected_service
    topic = "sensoren/\x00"
    service._connected = False
    await service.subscribe(topic, AsyncMock())
    service._connected = True
    client.subscribe.side_effect = ValueError("Invalid topic")
    with pytest.raises(MQTTSubscriptionError, match="ungültig"):
        await service.async_verify_subscriptions([topic])
    assert not service.subscriptions_ready


async def test_late_callbacks_from_previous_client_do_not_confirm_current_subscription(
    hass, connected_service
):
    service, client = connected_service
    previous_client = Mock()
    sent = asyncio.Event()

    def subscribe(topic, qos):
        hass.loop.call_soon_threadsafe(sent.set)
        return mqtt.MQTT_ERR_SUCCESS, 4

    client.subscribe.side_effect = subscribe
    pending = asyncio.create_task(service.subscribe(_TOPIC, AsyncMock()))
    try:
        await asyncio.wait_for(sent.wait(), 2)
        async with asyncio.timeout(2):
            while 4 not in service._subscription_waiters:
                await asyncio.sleep(0)
        service._on_disconnect(previous_client, None, Mock(), 128)
        service._on_connect(previous_client, None, Mock(), 0)
        service._on_subscribe(previous_client, None, 4, [0])
        await asyncio.sleep(0)
        assert service.is_connected
        assert service._event_queue.empty()
        assert not service.is_topic_active(_TOPIC)
        assert not pending.done()

        service._on_subscribe(client, None, 4, [0])
        await asyncio.wait_for(pending, 2)
        assert service.is_topic_active(_TOPIC)
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


async def test_cancelled_subscription_cannot_later_activate_the_topic(hass, connected_service):
    service, client = connected_service
    client.subscribe.return_value = (mqtt.MQTT_ERR_SUCCESS, 17)
    assert asyncio.get_running_loop() is hass.loop
    pending = asyncio.create_task(service.subscribe(_TOPIC, AsyncMock()))
    await asyncio.sleep(0)
    assert 17 in service._subscription_waiters
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending

    service._on_subscribe(client, None, 17, [0])
    assert not service.is_topic_active(_TOPIC)
    assert service.topic_confirmed_at(_TOPIC) is None
    with pytest.raises(MQTTSubscriptionError, match="neuen Verbindungsaufbau"):
        await service.subscribe(_TOPIC, AsyncMock())
    service._on_connect(client, None, Mock(), 0)
    assert not service.is_connected


async def test_full_event_queue_keeps_queued_transition_and_accepts_next_one(hass, caplog):
    service = MQTTService(hass, Mock(), "mqtt-test")
    service._event_queue = asyncio.Queue(maxsize=1)
    service._queue_event("connect", None)
    service._queue_event("disconnect", 128)
    assert service._event_queue.get_nowait() == ("connect", None)
    service._event_queue.task_done()
    assert caplog.messages.count("Event-Queue voll, ignoriere disconnect-Event") == 1
    service._queue_event("disconnect", 0)
    assert service._event_queue.get_nowait() == ("disconnect", 0)
    service._event_queue.task_done()
    await asyncio.wait_for(service._event_queue.join(), 2)


@pytest.mark.parametrize("old_disconnect_fails", [False, True])
async def test_replacing_client_retires_old_session_before_connecting(hass, mocker, mqtt_client, old_disconnect_fails):
    config = Mock(get_mqtt_config=AsyncMock(return_value={
        "broker_url": "wss://mqtt.example.test:8443/new-path",
        "reconnect_min_delay": 0, "reconnect_max_delay": 0,
    }))
    service = MQTTService(hass, config, "mqtt-test")
    old = mqtt_client()
    service.client = old
    service._socket_fd = old.socket().fileno()
    service._connected = True
    service._force_client_recreation = True
    service._callbacks[_TOPIC] = AsyncMock()
    service._active_subscriptions.add(_TOPIC)

    def retire():
        service._on_disconnect(old, None, Mock(), 0)
        if old_disconnect_fails:
            raise OSError("Alte Verbindung bereits beendet")

    old.disconnect.side_effect = retire
    client = mqtt_client()
    new_client = mocker.patch.object(mqtt_service.mqtt, "Client", return_value=client)
    try:
        assert await service.connect()
        assert old.socket().fileno() == -1
        old.disconnect.assert_called_once_with()
        client.connect.assert_called_once_with("mqtt.example.test", 8443, 60)
        client.ws_set_options.assert_called_once_with(path="/new-path")
        assert service._reconnect_min_delay == service._reconnect_max_delay == 1
        assert not service.is_topic_active(_TOPIC)
        assert not service.subscriptions_ready
        assert await service.connect()
        new_client.assert_called_once()
    finally:
        await service.disconnect()
    assert not await service.connect()


@pytest.mark.parametrize("url", ["mqtt://mqtt.example.test", "wss://mqtt.example.test:invalid/mqtt"])
async def test_invalid_broker_address_never_starts_a_client(hass, mocker, url):
    config = Mock(get_mqtt_config=AsyncMock(return_value={"broker_url": url}))
    service = MQTTService(hass, config, "mqtt-test")
    client = mocker.patch.object(mqtt_service.mqtt, "Client")
    assert not await service.connect()
    assert not service.is_connected
    client.assert_not_called()


async def test_refused_connection_does_not_start_workers(hass, mocker):
    config = Mock(get_mqtt_config=AsyncMock(return_value={
        "broker_url": "wss://mqtt.example.test/mqtt",
        "keepalive": None, "reconnect_min_delay": None,
    }))
    service = MQTTService(hass, config, "mqtt-test")
    client = Mock()
    client.connect.side_effect = ConnectionRefusedError()
    mocker.patch.object(mqtt_service.mqtt, "Client", return_value=client)
    assert not await service.connect()
    client.connect.assert_called_once_with("mqtt.example.test", 443, 60)
    assert (service._reconnect_min_delay, service._reconnect_max_delay) == (1, 120)
    client.loop_start.assert_not_called()
    assert not service.is_connected


@pytest.mark.parametrize("phase", ["configuration", "tls", "opening"])
async def test_disconnect_during_connection_change_prevents_restart(hass, mocker, phase):
    entered = asyncio.Event()
    release = threading.Event()
    allow_config = asyncio.Event()

    async def get_config():
        if phase == "configuration":
            entered.set()
            await allow_config.wait()
        return {"broker_url": "wss://mqtt.example.test/mqtt"}

    def pause_worker():
        hass.loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)

    service = MQTTService(hass, Mock(get_mqtt_config=get_config), "mqtt-test")
    client = Mock()
    client.connect.return_value = mqtt.MQTT_ERR_SUCCESS
    new_client = mocker.patch.object(mqtt_service.mqtt, "Client", return_value=client)
    if phase == "tls":
        mocker.patch.object(service, "_create_ssl_context", new=pause_worker)
    elif phase == "opening":
        def open_socket(*args):
            pause_worker()
            return mqtt.MQTT_ERR_SUCCESS

        client.connect = open_socket

    starting = asyncio.create_task(service.connect())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        stopping = asyncio.create_task(service.disconnect())
        await asyncio.sleep(0)
    finally:
        release.set()
        allow_config.set()
    assert not await asyncio.wait_for(starting, 2)
    await asyncio.wait_for(stopping, 2)
    if phase == "opening":
        client.disconnect.assert_called_once_with()
    else:
        new_client.assert_not_called()
    assert not service.is_connected
    assert service._event_processor_task is None
    assert service._message_processor_task is None


async def test_disconnect_invalidates_subscription_in_progress(hass, connected_service):
    service, client = connected_service
    client.subscribe.return_value = (mqtt.MQTT_ERR_SUCCESS, 12)
    pending = asyncio.create_task(service.subscribe(_TOPIC, AsyncMock()))
    try:
        await asyncio.sleep(0)
        assert 12 in service._subscription_waiters
        service._on_disconnect(client, None, Mock(), 128)
        with pytest.raises(MQTTConnectionError, match="getrennt"):
            await asyncio.wait_for(pending, 2)
        service._on_subscribe(client, None, 12, [0])
        assert not service.subscriptions_ready
        assert service.topic_confirmed_at(_TOPIC) is None
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


async def test_disconnect_releases_verification_waiting_for_connack(hass, mocker):
    service = MQTTService(hass, Mock(), "mqtt-test")
    await service.subscribe(_TOPIC, AsyncMock())
    started = asyncio.Event()

    async def start_without_connack():
        started.set()
        return True

    mocker.patch.object(service, "connect", side_effect=start_without_connack)
    verifying = asyncio.create_task(service.async_verify_subscriptions([_TOPIC]))
    try:
        await asyncio.wait_for(started.wait(), 2)
        await service.disconnect()
        with pytest.raises(MQTTConnectionError, match="getrennt"):
            await asyncio.wait_for(verifying, 2)
    finally:
        verifying.cancel()
        await asyncio.gather(verifying, return_exceptions=True)


async def test_broker_rejection_of_client_id_uses_new_identifier_on_next_connection(hass, mocker, mqtt_client):
    config = Mock(get_mqtt_config=AsyncMock(return_value={"broker_url": "wss://mqtt.example.test/mqtt"}))
    service = MQTTService(hass, config, "mqtt-test")
    first, second = mqtt_client(), mqtt_client()
    make_client = mocker.patch.object(mqtt_service.mqtt, "Client", side_effect=[first, second])
    try:
        assert await service.connect()
        first.on_connect(first, None, Mock(), 2)
        service._on_disconnect(first, None, Mock(), 2)
        assert not service.is_connected
        assert await service.connect()
        first_call, second_call = make_client.call_args_list
        assert second_call.kwargs["client_id"] != first_call.kwargs["client_id"]
        second.connect.assert_called_once_with("mqtt.example.test", 443, 60)
    finally:
        await service.disconnect()


async def test_failure_of_one_topic_callback_does_not_discard_the_next_message(hass, caplog):
    service = MQTTService(hass, Mock(), "mqtt-test")
    delivered = asyncio.Event()
    failed = AsyncMock(side_effect=RuntimeError("Messwert nicht lesbar"))

    async def accept(topic, payload):
        assert topic == "sensoren/b" and payload == b"second"
        delivered.set()

    await service.subscribe("sensoren/a", failed)
    await service.subscribe("sensoren/b", accept)
    service.client = Mock()
    service._connected = True
    service._on_message(service.client, None, Mock(topic="sensoren/a", payload=b"first"))
    service._on_message(service.client, None, Mock(topic="sensoren/b", payload=b"second"))
    service._start_message_processor()
    try:
        await asyncio.wait_for(delivered.wait(), 2)
        failed.assert_awaited_once_with("sensoren/a", b"first")
        assert "Messwert nicht lesbar" in caplog.text
    finally:
        await service.disconnect()
