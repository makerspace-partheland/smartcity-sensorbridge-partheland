from __future__ import annotations

import asyncio
import socket
import struct
import threading
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.core import callback
from paho.mqtt.client import Client

from custom_components.sensorbridge_partheland import mqtt_service
from custom_components.sensorbridge_partheland.const import EVENT_MQTT_CONNECTED
from custom_components.sensorbridge_partheland.mqtt_service import (
    MQTTConnectionError,
    MQTTService,
    MQTTSubscriptionError,
)


_TOPICS = ["sensoren/station", "senseBox:home/median/Brandis"]


async def _read_packet(peer):
    async def read_exactly(length):
        data = bytearray()
        while len(data) < length:
            part = await asyncio.get_running_loop().sock_recv(peer, length - len(data))
            assert part, "MQTT-Socket wurde vor Ende des Pakets geschlossen"
            data.extend(part)
        return bytes(data)

    async with asyncio.timeout(5):
        header = await read_exactly(2)
        assert header[1] < 128
        return header[0], await read_exactly(header[1])


async def _read_subscription(peer, topic):
    packet_type, body = await _read_packet(peer)
    encoded_topic = topic.encode()
    assert packet_type == 0x82
    assert body[2:] == len(encoded_topic).to_bytes(2, "big") + encoded_topic + b"\x00"
    return body[:2]


@pytest.mark.parametrize(
    ("outcome", "expected_error"),
    [
        ("confirmed", None),
        ("connack-refused", MQTTConnectionError),
        ("connack-missing", MQTTConnectionError),
        ("suback-refused", MQTTSubscriptionError),
        ("suback-partial", MQTTSubscriptionError),
    ],
)
async def test_mqtt_verification_requires_broker_acknowledgements(
    hass, mocker, outcome, expected_error
):
    client_socket, broker_socket = socket.socketpair()
    broker_socket.setblocking(False)
    # Paho verarbeitet echte MQTT-Pakete. Nur TCP, TLS und der WebSocket-Upgrade
    # werden für die netzfreie Prüfung durch das Socketpaar ersetzt.
    mocker.patch.object(Client, "_create_socket", return_value=client_socket)
    if outcome in {"connack-missing", "suback-partial"}:
        mocker.patch.object(mqtt_service, "DEFAULT_TIMEOUT", 0.5)

    service = MQTTService(
        hass,
        Mock(get_mqtt_config=AsyncMock(
            return_value={"broker_url": "wss://mqtt.example.test/mqtt"}
        )),
        "verification",
    )
    on_message = AsyncMock()
    for topic in _TOPICS:
        await service.subscribe(topic, on_message)
    verification = asyncio.create_task(service.async_verify_subscriptions(_TOPICS))
    send = hass.loop.sock_sendall

    try:
        packet_type, body = await _read_packet(broker_socket)
        assert packet_type == 0x10
        assert body[:8] == b"\x00\x04MQTT\x04\x02"
        assert not verification.done()

        if outcome == "connack-refused":
            await send(broker_socket, b"\x20\x02\x00\x05")
        elif outcome != "connack-missing":
            await send(broker_socket, b"\x20\x02\x00\x00")
            first_mid = await _read_subscription(broker_socket, _TOPICS[0])
            assert not verification.done()
            if outcome == "suback-refused":
                await send(broker_socket, b"\x90\x03" + first_mid + b"\x80")
            else:
                await send(broker_socket, b"\x90\x03" + first_mid + b"\x00")
                second_mid = await _read_subscription(broker_socket, _TOPICS[1])
                assert not service.subscriptions_ready
                assert not verification.done()
                if outcome == "confirmed":
                    await send(broker_socket, b"\x90\x03" + second_mid + b"\x00")

        if expected_error is None:
            await asyncio.wait_for(verification, 5)
            assert service.subscriptions_ready
            confirmed_at = service.topic_confirmed_at(_TOPICS[0])
            assert confirmed_at is not None
            assert service.is_topic_active(_TOPICS[0])
            service._on_disconnect(service.client, None, Mock(), 128)
            assert not service.is_topic_active(_TOPICS[0])
            assert service.topic_confirmed_at(_TOPICS[0]) == confirmed_at
        else:
            with pytest.raises(expected_error):
                await asyncio.wait_for(verification, 5)
            assert not service.subscriptions_ready
        on_message.assert_not_awaited()
    finally:
        if not verification.done():
            verification.cancel()
            await asyncio.gather(verification, return_exceptions=True)
        try:
            await service.disconnect()
        finally:
            broker_socket.close()
            client_socket.close()


@pytest.mark.parametrize("reply_to_unavailable", [True, False], ids=["refused", "no-suback"])
async def test_runtime_keeps_confirmed_topic_when_another_is_unavailable(
    hass, mocker, reply_to_unavailable
):
    client_socket, broker_socket = socket.socketpair()
    broker_socket.setblocking(False)
    mocker.patch.object(Client, "_create_socket", return_value=client_socket)
    mocker.patch.object(mqtt_service, "DEFAULT_TIMEOUT", 0.5)
    service = MQTTService(
        hass,
        Mock(get_mqtt_config=AsyncMock(
            return_value={"broker_url": "wss://mqtt.example.test/mqtt"}
        )),
        "partial-runtime",
    )
    for topic in _TOPICS:
        await service.subscribe(topic, AsyncMock())
    verification = asyncio.create_task(
        service.async_verify_subscriptions(_TOPICS, require_all=False)
    )

    try:
        packet_type, _ = await _read_packet(broker_socket)
        assert packet_type == 0x10
        await hass.loop.sock_sendall(broker_socket, b"\x20\x02\x00\x00")
        mids = {}
        for _ in _TOPICS:
            packet_type, body = await _read_packet(broker_socket)
            assert packet_type == 0x82
            mids[body[4:-1].decode()] = body[:2]
        assert set(mids) == set(_TOPICS)
        if reply_to_unavailable:
            await hass.loop.sock_sendall(broker_socket, b"\x90\x03" + mids[_TOPICS[0]] + b"\x80")
        await hass.loop.sock_sendall(broker_socket, b"\x90\x03" + mids[_TOPICS[1]] + b"\x00")

        await asyncio.wait_for(verification, 5)
        assert not service.subscriptions_ready
        assert not service.is_topic_active(_TOPICS[0])
        assert service.is_topic_active(_TOPICS[1])
    finally:
        if not verification.done():
            verification.cancel()
            await asyncio.gather(verification, return_exceptions=True)
        try:
            await service.disconnect()
        finally:
            broker_socket.close()
            client_socket.close()


async def test_topic_confirmation_survives_reconnect_but_not_unsubscribe(hass, mocker):
    service = MQTTService(hass, Mock(), "confirmation")
    topic = _TOPICS[0]
    client = Mock()
    service.client = client
    service._connected = True
    service._active_subscriptions.add(topic)
    service._callbacks[topic] = AsyncMock()
    mocker.patch.object(service, "_network_loop_running", return_value=True)
    monotonic = mocker.patch("custom_components.sensorbridge_partheland.mqtt_service.time.monotonic")
    monotonic.return_value = 100.0

    service._topic_confirmed_at[topic] = monotonic()
    assert service.is_topic_active(topic)
    assert service.topic_confirmed_at(topic) == 100.0

    service._on_disconnect(client, None, Mock(), 128)
    assert not service.is_topic_active(topic)
    assert service.topic_confirmed_at(topic) == 100.0

    monotonic.return_value = 130.0
    service._connected = True
    service._active_subscriptions.add(topic)
    assert service.is_topic_active(topic)
    assert service.topic_confirmed_at(topic) == 100.0

    service._remove_message_topic(topic)
    assert service.topic_confirmed_at(topic) is None
    await service.disconnect()


async def test_routine_transport_failures_are_debug_only(hass, caplog):
    service = MQTTService(hass, Mock(), "transport-logs")
    service.client = Mock()
    service._broker_url = "wss://mqtt.example.test/mqtt"
    caplog.set_level("DEBUG", logger="custom_components.sensorbridge_partheland.mqtt_service")

    service._on_connect(service.client, None, Mock(), 5)
    service._connected = True
    service._on_disconnect(service.client, None, Mock(), 128)

    messages = [record.getMessage() for record in caplog.records]
    assert any("abgelehnt" in message for message in messages)
    assert any("unterbrochen" in message for message in messages)
    assert not [r for r in caplog.records if r.name == mqtt_service.__name__ and r.levelname != "DEBUG"]


@pytest.mark.parametrize(
    ("cancel_verification", "unload"),
    [(False, True), (True, True), (False, False)],
    ids=["expired-unload", "cancelled-unload", "expired-retry"],
)
async def test_abandoned_connection_is_retired_without_waiting_in_disconnect(
    hass, mocker, cancel_verification, unload
):
    client_socket, broker_socket = socket.socketpair()
    retry_socket, retry_broker = socket.socketpair()
    retry_broker.setblocking(False)
    entered = asyncio.Event()
    release = threading.Event()
    connected = asyncio.Event()

    def open_blocking_socket():
        hass.loop.call_soon_threadsafe(entered.set)
        if not release.wait(5):
            raise TimeoutError("Der Test hat den blockierten Socketaufbau nicht freigegeben")
        return client_socket

    attempts = iter((open_blocking_socket, lambda: retry_socket))
    mocker.patch.object(Client, "_create_socket", side_effect=lambda: next(attempts)())
    loop_start = mocker.spy(Client, "loop_start")
    mocker.patch.object(mqtt_service, "DEFAULT_TIMEOUT", 3 if cancel_verification else 0.5)

    service = MQTTService(
        hass,
        Mock(get_mqtt_config=AsyncMock(
            return_value={"broker_url": "wss://mqtt.example.test/mqtt"}
        )),
        "verification",
    )
    await service.subscribe(_TOPICS[0], AsyncMock())

    @callback
    def track_connection(event):
        if event.data.get("entry_id") == "verification":
            connected.set()

    remove_listener = hass.bus.async_listen(EVENT_MQTT_CONNECTED, track_connection)
    verification = asyncio.create_task(service.async_verify_subscriptions([_TOPICS[0]]))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if cancel_verification:
            verification.cancel()
        with pytest.raises(asyncio.CancelledError if cancel_verification else MQTTConnectionError):
            await asyncio.wait_for(verification, 2)

        abandoned = service._abandoned_connect
        assert abandoned is not None and not abandoned.done()
        if unload:
            await asyncio.wait_for(service.disconnect(), 1)
            cleanup = service._deferred_disconnect
            assert cleanup is not None and not cleanup.done()
        else:
            # Eine weiterhin benötigte Runtime darf diese Prüfung überspringen
            # und die Verbindung nach Abschluss des alten Versuchs neu aufbauen.
            assert not await asyncio.wait_for(service.connect(), 1)

        assert not release.is_set()
        release.set()
        assert not await asyncio.wait_for(asyncio.shield(abandoned), 2)
        if unload:
            await asyncio.wait_for(asyncio.shield(cleanup), 2)
        assert client_socket.fileno() == -1
        loop_start.assert_not_called()
        assert not connected.is_set()
        assert not service.is_connected

        if not unload:
            assert await service.connect()
            packet_type, _ = await _read_packet(retry_broker)
            assert packet_type == 0x10
            await hass.loop.sock_sendall(retry_broker, b"\x20\x02\x00\x00")
            mid = await _read_subscription(retry_broker, _TOPICS[0])
            await hass.loop.sock_sendall(retry_broker, b"\x90\x03" + mid + b"\x00")
            await asyncio.wait_for(connected.wait(), 2)
            assert service.subscriptions_ready
    finally:
        release.set()
        remove_listener()
        if not verification.done():
            verification.cancel()
            await asyncio.gather(verification, return_exceptions=True)
        try:
            await service.disconnect()
        finally:
            broker_socket.close()
            client_socket.close()
            retry_broker.close()
            retry_socket.close()


@pytest.mark.parametrize("packet_error", [struct.error, KeyError, ValueError])
async def test_socket_io_and_reconnect_stay_on_home_assistant_loop(hass, mocker, packet_error):
    first_client, first_peer = socket.socketpair()
    second_client, second_peer = socket.socketpair()
    for peer in (first_peer, second_peer):
        peer.setblocking(False)
    buffered = Mock(wraps=first_client, pending=Mock(return_value=1))
    first_failure = ConnectionRefusedError("Broker noch nicht erreichbar")
    mocker.patch.object(Client, "_create_socket", side_effect=[buffered, first_failure, second_client])
    original_read = Client.loop_read
    fail_read = False

    def read_socket(client):
        assert asyncio.get_running_loop() is hass.loop
        if fail_read and client.socket() is buffered:
            raise packet_error("Testfehler beim Dekodieren eines Pakets")
        return original_read(client)

    mocker.patch.object(Client, "loop_read", new=read_socket)
    thread_start = mocker.spy(Client, "loop_start")
    mqtt_tick = asyncio.Event()
    operation = Client.loop_misc

    def keepalive(client):
        assert asyncio.get_running_loop() is hass.loop
        mqtt_tick.set()
        return operation(client)

    mocker.patch.object(Client, "loop_misc", new=keepalive)
    config = Mock(get_mqtt_config=AsyncMock(
        return_value={
            "broker_url": "wss://mqtt.example.test/mqtt",
            "reconnect_max_delay": 1,
        }
    ))
    service = MQTTService(hass, config, "async-reconnect")
    topic = _TOPICS[0]
    received = asyncio.Queue()

    async def on_message(topic, payload):
        assert asyncio.get_running_loop() is hass.loop
        received.put_nowait((topic, payload))

    await service.subscribe(topic, on_message)
    try:
        assert await service.connect()
        for peer, payload in ((first_peer, b"first"), (second_peer, b"second")):
            packet_type, _ = await _read_packet(peer)
            assert packet_type == 0x10
            await hass.loop.sock_sendall(peer, b"\x20\x02\x00\x00")
            mid = await _read_subscription(peer, topic)
            await hass.loop.sock_sendall(peer, b"\x90\x03" + mid + b"\x00")
            name = topic.encode()
            publish = len(name).to_bytes(2, "big") + name + payload
            await hass.loop.sock_sendall(peer, bytes((0x30, len(publish))) + publish)
            assert await asyncio.wait_for(received.get(), 2) == (topic, payload)
            assert service.is_topic_active(topic)
            if peer is first_peer:
                await asyncio.wait_for(mqtt_tick.wait(), 2)
                assert buffered.pending.called
                fail_read = True
                first_peer.close()

        thread_start.assert_not_called()
        assert first_client.fileno() == -1
        assert config.get_mqtt_config.await_count == 3
    finally:
        await service.disconnect()
        for sock in (first_client, first_peer, second_client, second_peer):
            sock.close()

    assert service._socket_fd is None
    assert service._mqtt_tick is None
    assert service._reconnect_timer is None
    assert not service.is_topic_active(topic)


async def test_cancelled_direct_connect_closes_socket_after_handshake(hass, mocker):
    sock, peer = socket.socketpair()
    entered = asyncio.Event()
    release = threading.Event()
    closed = asyncio.Event()

    def open_socket():
        hass.loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return sock

    def close_socket():
        sock.close()
        hass.loop.call_soon_threadsafe(closed.set)

    mocked_socket = Mock(wraps=sock)
    mocked_socket.close.side_effect = close_socket

    def open_tracked_socket(client):
        open_socket()
        return mocked_socket

    mocker.patch.object(Client, "_create_socket", new=open_tracked_socket)
    service = MQTTService(
        hass,
        Mock(get_mqtt_config=AsyncMock(
            return_value={"broker_url": "wss://mqtt.example.test/mqtt"}
        )),
        "cancelled-connection",
    )
    starting = asyncio.create_task(service.connect())
    try:
        await asyncio.wait_for(entered.wait(), 2)
        starting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await starting
        assert service._socket_fd is None
        assert not await asyncio.wait_for(service.connect(), 1)
        assert not release.is_set()
        release.set()
        await asyncio.wait_for(closed.wait(), 2)
        assert not service.is_connected
        assert service.client is None
        assert service._cancelled_opening is None
    finally:
        release.set()
        await service.disconnect()
        sock.close()
        peer.close()


async def test_buffered_packets_do_not_delay_subscription_confirmation(hass, mocker):
    sock, peer = socket.socketpair()
    peer.setblocking(False)
    buffer = bytearray()
    has_signal = False

    def recv(size):
        nonlocal has_signal
        if not buffer:
            return sock.recv(size)
        if has_signal:
            assert sock.recv(1) == b"x"
            has_signal = False
        data = bytes(buffer[:size])
        del buffer[:size]
        return data

    transport = Mock(wraps=sock, pending=lambda: 0 if has_signal else len(buffer))
    transport.recv.side_effect = recv
    mocker.patch.object(Client, "_create_socket", return_value=transport)
    service = MQTTService(
        hass,
        Mock(get_mqtt_config=AsyncMock(
            return_value={"broker_url": "wss://mqtt.example.test/mqtt"}
        )),
        "buffered-read",
    )
    topic = _TOPICS[0]
    await service.subscribe(topic, AsyncMock())
    try:
        assert await service.connect()
        packet_type, _ = await _read_packet(peer)
        assert packet_type == 0x10
        await hass.loop.sock_sendall(peer, b"\x20\x02\x00\x00")
        mid = await _read_subscription(peer, topic)

        # Der Socket wird nur einmal lesbar. Danach liegen alle restlichen
        # MQTT-Pakete ausschließlich im simulierten TLS-Puffer.
        buffer.extend(b"\x30\x04\x00\x01az" * 96)
        buffer.extend(b"\x90\x03" + mid + b"\x00")
        has_signal = True
        await hass.loop.sock_sendall(peer, b"x")
        async with asyncio.timeout(2):
            while not service.is_topic_active(topic):
                await asyncio.sleep(0.01)
        assert not buffer
    finally:
        await service.disconnect()
        peer.close()
        sock.close()
