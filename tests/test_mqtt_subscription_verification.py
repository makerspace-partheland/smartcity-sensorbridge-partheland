from __future__ import annotations

import asyncio
import socket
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


@pytest.fixture(autouse=True)
def paho_wakeup_socketpair(mocker):
    def wakeup_sockets():
        sockets = socket.socketpair()
        for sock in sockets:
            sock.setblocking(False)
        return sockets

    mocker.patch("paho.mqtt.client._socketpair_compat", side_effect=wakeup_sockets)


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
