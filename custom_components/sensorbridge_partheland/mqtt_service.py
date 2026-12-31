"""Asynchrone MQTT-Anbindung für SmartCity SensorBridge Partheland."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
import json
import logging
import ssl
import struct
import time
import uuid
from typing import TYPE_CHECKING, Any, Dict, Optional

import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion, MQTTErrorCode
from paho.mqtt.properties import Properties
from paho.mqtt.reasoncodes import ReasonCode
from homeassistant.core import HomeAssistant

from .const import (
    CLIENT_ID_PREFIX,
    DEFAULT_TIMEOUT,
    DOMAIN,
    EVENT_MQTT_CONNECTED,
    EVENT_MQTT_DISCONNECTED,
    MAX_MQTT_PAYLOAD_BYTES,
    MQTT_VERSION,
)
from .interfaces import ConfigServiceProtocol, MQTTServiceProtocol

if TYPE_CHECKING:
    from paho.mqtt.client import SocketLike

_LOGGER = logging.getLogger(__name__)
_MAX_RESUBSCRIPTIONS = 16


class MQTTConnectionError(RuntimeError):
    """Der Broker hat die Verbindung nicht bestätigt oder beendet."""


class MQTTSubscriptionError(RuntimeError):
    """Der Broker hat ein erforderliches Abonnement nicht bestätigt."""


def _payload_fields(payload: bytes) -> dict[str, Any]:
    """Liest die Telegraf-Felder zweier um denselben Pufferplatz konkurrierender Nachrichten."""
    try:
        message = json.loads(payload)
    except (ValueError, RecursionError):
        return {}
    fields = message.get("fields") if isinstance(message, dict) else None
    return fields if isinstance(fields, dict) else {}


def _keep_pending_reading(pending: bytes, incoming: bytes) -> bool:
    fields = _payload_fields(incoming)
    if not fields or not all("rssi" in key.lower() for key in fields):
        return False
    return any(
        "rssi" not in key.lower() and isinstance(value, (int, float))
        for key, value in _payload_fields(pending).items()
    )


class MQTTService(MQTTServiceProtocol):
    """Verwaltet MQTT-Verbindung, Abonnements und Messwerte."""

    def __init__(
        self,
        hass: HomeAssistant,
        config_service: ConfigServiceProtocol,
        entry_id: str,
    ) -> None:
        """Initialisiert den MQTT Service."""
        self.hass = hass
        self.config_service = config_service
        self.entry_id = entry_id
        self.client: Optional[mqtt.Client] = None
        self._connected = False
        self._connection_generation = 0
        self._connection_confirmation: asyncio.Future[bool] | None = None
        self._abandoned_connect: asyncio.Task[bool] | None = None
        self._cancelled_opening: asyncio.Future[MQTTErrorCode] | None = None
        self._deferred_disconnect: asyncio.Task[None] | None = None
        self._callbacks: Dict[
            str, Callable[[str, Any], Awaitable[None]]
        ] = {}
        self._active_subscriptions: set[str] = set()
        self._topic_confirmed_at: Dict[str, float] = {}
        self._subscription_waiters: Dict[int, asyncio.Future[bool]] = {}
        self._subscription_quarantined_mids: set[int] = set()
        self._subscription_ack_timeout = 10
        self._client_id = f"{CLIENT_ID_PREFIX}{uuid.uuid4().hex[:8]}"
        self._broker_url: Optional[str] = None
        self._broker_port: Optional[int] = None
        self._ws_path: str = "/"  # Default WebSocket path
        self._event_queue: asyncio.Queue[tuple[str, dict[str, Any]]] = (
            asyncio.Queue()
        )
        self._event_processor_task: Optional[asyncio.Task[None]] = None
        self._pending_messages: Dict[
            str, tuple[Callable[[str, Any], Awaitable[None]], bytes]
        ] = {}
        self._queued_message_topics: set[str] = set()
        self._message_topics: deque[str] = deque()
        self._message_ready = asyncio.Event()
        self._message_processor_task: Optional[asyncio.Task[None]] = None
        self._ssl_context: Optional[ssl.SSLContext] = None
        self._keepalive: int = 60
        self._reconnect_min_delay: int = 1
        self._reconnect_max_delay: int = 120
        self._subscription_lock = asyncio.Lock()
        self._connection_lock = asyncio.Lock()
        self._socket_fd: int | None = None
        self._mqtt_tick: asyncio.TimerHandle | None = None
        self._buffered_read: asyncio.Handle | None = None
        self._reconnect_timer: asyncio.TimerHandle | None = None
        self._reconnect_delay = 0
        self._force_client_recreation = False
        self._stopping = False

    async def connect(self) -> bool:
        """Verbindet zum MQTT-Broker."""
        if self._abandoned_connect_pending():
            return False
        async with self._connection_lock:
            if self._connect_stopped() or self._cancelled_opening is not None:
                return False
            if not self._force_client_recreation and self._network_loop_running():
                return True
            self._connected = False
            self._active_subscriptions.clear()
            self._fail_pending_subscriptions()
            return await self._connect_locked()

    async def async_verify_subscriptions(
        self, expected_topics: list[str], *, require_all: bool = True
    ) -> None:
        """Prüft die Verbindung und die Broker-Bestätigung für vorgemerkte Topics."""
        topics = tuple(dict.fromkeys(expected_topics))
        if not topics:
            return
        if any(not topic or "+" in topic or "#" in topic for topic in topics):
            raise MQTTSubscriptionError("Für die Prüfung sind konkrete MQTT-Topics erforderlich")

        connection_confirmed = self.is_connected
        try:
            async with asyncio.timeout(DEFAULT_TIMEOUT), self._subscription_lock:
                if self._abandoned_connect_pending():
                    raise MQTTConnectionError("Ein abgebrochener MQTT-Verbindungsversuch wird noch beendet")
                if not set(topics).issubset(self._callbacks):
                    raise MQTTSubscriptionError("Die erwarteten MQTT-Topics sind nicht vorgemerkt")
                confirmation: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
                self._connection_confirmation = confirmation
                try:
                    start = self.hass.async_create_background_task(
                        self.connect(), f"{DOMAIN} MQTT connect {self.entry_id}", eager_start=False
                    )
                    try:
                        started = await asyncio.shield(start)
                    except asyncio.CancelledError:
                        if not start.done():
                            self._abandoned_connect = start
                            start.add_done_callback(self._finish_abandoned_connect)
                        raise
                    if not started:
                        raise MQTTConnectionError("MQTT-Verbindung zum Broker fehlgeschlagen")
                    if not self.is_connected and not await confirmation:
                        raise MQTTConnectionError("MQTT-Verbindung vom Broker abgelehnt oder getrennt")
                    if not self.is_connected or self._stopping:
                        raise MQTTConnectionError("MQTT-Verbindung wurde getrennt")
                    connection_confirmed = True
                    client, generation = self.client, self._connection_generation
                    pending_topics = [
                        topic for topic in topics if topic not in self._active_subscriptions
                    ]
                    if require_all:
                        for topic in pending_topics:
                            try:
                                await self._subscribe_topic(topic)
                            except ValueError as err:
                                raise MQTTSubscriptionError(f"MQTT-Topic {topic} ist ungültig") from err
                    else:
                        results = await asyncio.gather(
                            *(self._subscribe_topic(topic) for topic in pending_topics),
                            return_exceptions=True,
                        )
                        for result in results:
                            if isinstance(result, BaseException) and not isinstance(
                                result, (MQTTSubscriptionError, ValueError)
                            ):
                                raise result
                    if (
                        self.client is not client
                        or self._connection_generation != generation
                        or not self.is_connected
                        or self._stopping
                    ):
                        raise MQTTConnectionError("MQTT-Verbindung wurde während der Prüfung getrennt")
                    if not require_all and not any(self.is_topic_active(topic) for topic in topics):
                        raise MQTTSubscriptionError("Kein MQTT-Abonnement wurde bestätigt")
                finally:
                    self._connection_confirmation = None
                    confirmation.cancel()
        except TimeoutError as err:
            if connection_confirmed:
                if not require_all and any(self.is_topic_active(topic) for topic in topics):
                    return
                raise MQTTSubscriptionError("Der Broker hat nicht alle MQTT-Abonnements bestätigt") from err
            raise MQTTConnectionError("Der Broker hat die MQTT-Verbindung nicht bestätigt") from err

    def _abandoned_connect_pending(self) -> bool:
        return self._abandoned_connect is not None and not self._abandoned_connect.done()

    def _finish_abandoned_connect(self, task: asyncio.Task[bool]) -> None:
        if self._abandoned_connect is task:
            self._abandoned_connect = None

    def _connect_stopped(self) -> bool:
        return self._stopping or asyncio.current_task() is self._abandoned_connect

    def _notify_connection_confirmation(self, accepted: bool) -> None:
        if (confirmation := self._connection_confirmation) is not None and not confirmation.done():
            confirmation.set_result(accepted)

    async def _connect_locked(self) -> bool:
        """Verbindet unter exklusiver Kontrolle des Verbindungszustands."""
        try:
            # MQTT-Konfiguration laden
            mqtt_config = await self.config_service.get_mqtt_config()
            if self._connect_stopped():
                return False

            self._broker_url = mqtt_config.get("broker_url")
            # Optional konfigurierbare Parameter mit Bounds
            try:
                self._keepalive = int(mqtt_config.get("keepalive", 60))
                self._keepalive = max(15, min(self._keepalive, 600))
            except Exception:
                self._keepalive = 60
            try:
                self._reconnect_min_delay = int(mqtt_config.get("reconnect_min_delay", 1))
                self._reconnect_max_delay = int(mqtt_config.get("reconnect_max_delay", 120))
                if self._reconnect_min_delay < 1:
                    self._reconnect_min_delay = 1
                if self._reconnect_max_delay < self._reconnect_min_delay:
                    self._reconnect_max_delay = self._reconnect_min_delay
            except Exception:
                # Defaults bleiben erhalten
                pass

            if not self._broker_url:
                _LOGGER.error("Keine Broker-URL in der Konfiguration gefunden")
                return False

            # Broker-URL parsen
            broker_host, broker_port = self._parse_broker_url(self._broker_url)
            self._broker_port = broker_port

            _LOGGER.debug("Verbinde zum MQTT-Broker: %s:%d", broker_host, broker_port)

            self._retire_client()

            # SSL-Context im Executor erstellen (vermeidet Blocking im Event Loop)
            if self._broker_url.startswith("wss://"):
                self._ssl_context = await self.hass.async_add_executor_job(self._create_ssl_context)
            if self._connect_stopped():
                return False

            # MQTT Client erstellen (Callback API Version 2)
            client = mqtt.Client(
                callback_api_version=CallbackAPIVersion.VERSION2,
                client_id=self._client_id,
                protocol=mqtt.MQTTv311 if MQTT_VERSION == 4 else mqtt.MQTTv5,
                transport="websockets",
                # Paho darf den Socket aus einem Leseaufruf heraus nicht neu öffnen.
                reconnect_on_failure=False,
            )
            self.client = client
            self._subscription_quarantined_mids.clear()
            self._force_client_recreation = False
            client.ws_set_options(path=self._ws_path)
            if self._broker_url.startswith("wss://") and self._ssl_context:
                try:
                    client.tls_set_context(self._ssl_context)
                except (ValueError, OSError) as err:
                    _LOGGER.error("TLS-Konfiguration fehlgeschlagen: %s", err)
                    return False
            client.max_inflight_messages_set(20)

            # Paho öffnet TCP, TLS und den WebSocket in einem blockierenden Aufruf.
            # Erst danach übernimmt die Ereignisschleife die Socket-Zugriffe.
            opening = self.hass.async_add_executor_job(
                client.connect, broker_host, broker_port, self._keepalive
            )
            try:
                result = await asyncio.shield(opening)
            except asyncio.CancelledError:
                self.client = None
                self._cancelled_opening = opening
                opening.add_done_callback(lambda done: self._finish_cancelled_open(client, done))
                raise
            except (OSError, mqtt.WebsocketConnectionError) as err:
                _LOGGER.debug("MQTT-Verbindungsaufbau fehlgeschlagen: %s", err)
                self._retire_client()
                return False
            if result != mqtt.MQTT_ERR_SUCCESS or self._connect_stopped():
                self._retire_client()
                return False

            if (sock := client.socket()) is None or sock.fileno() < 0:
                self._retire_client()
                return False
            client.on_connect = self._on_connect
            client.on_disconnect = self._on_disconnect
            client.on_message = self._on_message
            client.on_subscribe = self._on_subscribe
            client.on_socket_register_write = self._register_writer
            client.on_socket_unregister_write = self._unregister_writer
            self._socket_fd = sock.fileno()
            self.hass.loop.add_reader(self._socket_fd, self._read_socket, client, sock)
            if client.want_write():
                self._register_writer(client, None, sock)
            self._schedule_tick(client, sock)
            self._cancel_reconnect()
            self._start_event_processor()
            self._start_message_processor()
            return True

        except Exception as err:
            self._retire_client()
            _LOGGER.error("Fehler beim MQTT-Verbinden: %s", err)
            return False

    def _network_loop_running(self) -> bool:
        """Prüft, ob der MQTT-Socket bei der Ereignisschleife registriert ist."""
        return self._socket_fd is not None

    def _register_writer(self, client: mqtt.Client, userdata: Any, sock: SocketLike) -> None:
        if client is self.client and (fd := self._socket_fd) is not None:
            self.hass.loop.add_writer(fd, self._run_socket_operation, client, client.loop_write)

    def _unregister_writer(self, client: mqtt.Client, userdata: Any, sock: SocketLike) -> None:
        if client is self.client and (fd := self._socket_fd) is not None:
            self.hass.loop.remove_writer(fd)

    def _read_socket(self, client: mqtt.Client, sock: SocketLike) -> None:
        if client is not self.client or self._socket_fd is None:
            return
        self._cancel_buffered_read()
        pending = getattr(sock, "pending", None)
        before = pending() if pending is not None else 0
        # Warte bei ausbleibendem Fortschritt auf neue Socket-Bereitschaft.
        # Bei gefülltem TLS-Puffer liest die nächste Runde ohne Wartezeit weiter.
        for _ in range(16):
            if not self._run_socket_operation(client, client.loop_read):
                return
            after = pending() if pending is not None else 0
            if not after or (before and after >= before):
                return
            before = after
        self._buffered_read = self.hass.loop.call_soon(self._read_socket, client, sock)

    def _cancel_buffered_read(self) -> None:
        if (handle := self._buffered_read) is not None:
            self._buffered_read = None
            handle.cancel()

    def _schedule_tick(self, client: mqtt.Client, sock: SocketLike) -> None:
        self._mqtt_tick = self.hass.loop.call_later(1, self._tick, client, sock)

    def _tick(self, client: mqtt.Client, sock: SocketLike) -> None:
        if client is not self.client or self._socket_fd is None:
            return
        self._mqtt_tick = None
        if getattr(sock, "pending", lambda: 0)():
            self._read_socket(client, sock)
        if self._run_socket_operation(client, client.loop_misc):
            self._schedule_tick(client, sock)

    def _run_socket_operation(
        self, client: mqtt.Client, operation: Callable[[], int]
    ) -> bool:
        if client is not self.client or self._socket_fd is None:
            return False
        try:
            result = operation()
        except (OSError, mqtt.WebsocketConnectionError, KeyError, ValueError, struct.error) as err:
            _LOGGER.debug("MQTT-Socket fehlgeschlagen: %s", err)
            result = mqtt.MQTT_ERR_CONN_LOST
        if result != mqtt.MQTT_ERR_SUCCESS and self._socket_fd is not None:
            self._connection_lost(result)
            self._retire_client()
        return self._socket_fd is not None

    def _detach_socket(self) -> None:
        self._cancel_buffered_read()
        if (fd := self._socket_fd) is not None:
            self._socket_fd = None
            self.hass.loop.remove_reader(fd)
            self.hass.loop.remove_writer(fd)
        if (timer := self._mqtt_tick) is not None:
            self._mqtt_tick = None
            timer.cancel()

    def _take_client(self) -> mqtt.Client | None:
        self._detach_socket()
        client, self.client = self.client, None
        return client

    def _retire_client(self) -> None:
        if (client := self._take_client()) is not None:
            self._close_inactive_client(client)

    @staticmethod
    def _close_client(client: mqtt.Client) -> None:
        try:
            if client.disconnect() == mqtt.MQTT_ERR_SUCCESS and client.want_write():
                client.loop_write()
        finally:
            if (sock := client.socket()) is not None:
                sock.close()

    def _close_inactive_client(self, client: mqtt.Client) -> None:
        try:
            self._close_client(client)
        except (OSError, mqtt.WebsocketConnectionError) as err:
            _LOGGER.debug("Inaktive MQTT-Verbindung konnte nicht regulär getrennt werden: %s", err)

    def _finish_cancelled_open(
        self, client: mqtt.Client, opening: asyncio.Future[MQTTErrorCode]
    ) -> None:
        try:
            if not opening.cancelled():
                opening.exception()
                self._close_inactive_client(client)
        finally:
            self._cancelled_opening = None

    def _schedule_reconnect(self) -> None:
        if self._stopping or self._reconnect_timer is not None:
            return
        self._reconnect_delay = max(
            self._reconnect_min_delay,
            min(self._reconnect_delay * 2, self._reconnect_max_delay),
        )
        self._reconnect_timer = self.hass.loop.call_later(
            self._reconnect_delay, self._start_reconnect
        )

    def _cancel_reconnect(self) -> None:
        if (timer := self._reconnect_timer) is not None:
            self._reconnect_timer = None
            timer.cancel()

    def _start_reconnect(self) -> None:
        self._reconnect_timer = None
        self.hass.async_create_background_task(
            self._retry_connection(), f"{DOMAIN} MQTT reconnect {self.entry_id}", eager_start=False
        )

    async def _retry_connection(self) -> None:
        if not await self.connect():
            self._schedule_reconnect()

    def _create_ssl_context(self) -> ssl.SSLContext:
        """Erstellt SSL-Context im Executor (vermeidet Blocking im Event Loop)."""
        return ssl.create_default_context()

    def _parse_broker_url(self, broker_url: str) -> tuple[str, int]:
        """Parst die Broker-URL und gibt Host und Port zurück."""
        try:
            if broker_url.startswith("wss://"):
                _LOGGER.debug("Parse WebSocket URL: %s", broker_url)
                # WebSocket URL: wss://host:port/path
                url_parts = broker_url.replace("wss://", "").split("/", 1)
                host_port = url_parts[0].split(":")

                if len(host_port) == 2:
                    host = host_port[0]
                    port = int(host_port[1])
                else:
                    host = host_port[0]
                    port = 443  # Default WebSocket Port

                # Pfad extrahieren (falls vorhanden)
                path = "/" + url_parts[1] if len(url_parts) > 1 else "/"
                self._ws_path = path

                _LOGGER.debug("Parsed WebSocket: Host=%s, Port=%d, Path=%s", host, port, path)
                return host, port
            else:
                raise ValueError(f"Unsupported broker URL format: {broker_url}")

        except Exception as e:
            _LOGGER.error("Fehler beim Parsen der Broker-URL %s: %s", broker_url, e)
            raise ValueError(f"Invalid broker URL: {broker_url}")

    async def disconnect(self) -> None:
        """Trennt die MQTT-Verbindung."""
        self._stopping = True
        self._cancel_reconnect()
        self._notify_connection_confirmation(False)
        if self._abandoned_connect_pending():
            # Der Paho-Aufruf im Executor kann noch einen Socket öffnen. Der
            # Abbau übernimmt ihn unter der Sperre, sobald der Aufruf endet.
            if self._deferred_disconnect is None:
                self._deferred_disconnect = self.hass.async_create_background_task(
                    self._disconnect(), f"{DOMAIN} MQTT disconnect {self.entry_id}", eager_start=False
                )
            return
        if (deferred := self._deferred_disconnect) is not None:
            try:
                await asyncio.shield(deferred)
            finally:
                if deferred.done() and self._deferred_disconnect is deferred:
                    self._deferred_disconnect = None
            return
        await self._disconnect()

    async def _disconnect(self) -> None:
        async with self._connection_lock:
            self._connected = False
            self._active_subscriptions.clear()
            self._fail_pending_subscriptions()
            try:
                if (client := self._take_client()) is not None:
                    self._close_client(client)
            finally:
                await self._stop_event_processor()
                await self._stop_message_processor()

    async def subscribe(
        self,
        topic: str,
        callback: Callable[[str, Any], Awaitable[None]],
    ) -> None:
        """Merkt ein Topic und abonniert es bei bestehender Verbindung."""
        self._callbacks[topic] = callback
        async with self._subscription_lock:
            if (
                not self.client
                or not self._connected
                or topic in self._active_subscriptions
            ):
                return
            await self._subscribe_topic(topic)

    async def _subscribe_topic(self, topic: str) -> None:
        """Abonniert ein vorgemerktes Topic beim Broker."""
        if not self.client or not self._connected:
            raise MQTTConnectionError("MQTT ist nicht verbunden")

        client, generation = self.client, self._connection_generation
        try:
            result, mid = client.subscribe(topic, 0)
        except OSError as err:
            raise MQTTConnectionError("MQTT-Verbindung wurde während des Abonnements getrennt") from err
        if result == mqtt.MQTT_ERR_NO_CONN:
            raise MQTTConnectionError("MQTT ist nicht verbunden")
        if result != mqtt.MQTT_ERR_SUCCESS or mid is None:
            raise MQTTSubscriptionError(
                f"MQTT-Topic {topic} konnte nicht abonniert werden: {result}"
            )
        if mid in self._subscription_quarantined_mids:
            self._force_client_recreation = True
            self._connected = False
            raise MQTTSubscriptionError(
                "MQTT-Abonnement benötigt einen neuen Verbindungsaufbau"
            )
        acknowledged: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self._subscription_waiters[mid] = acknowledged

        try:
            accepted = await asyncio.wait_for(
                acknowledged,
                timeout=self._subscription_ack_timeout,
            )
        except asyncio.TimeoutError as err:
            if client is self.client and generation == self._connection_generation:
                self._subscription_quarantined_mids.add(mid)
            raise MQTTSubscriptionError(
                f"MQTT-Topic {topic} wurde vom Broker nicht bestätigt"
            ) from err
        except asyncio.CancelledError:
            if client is self.client and generation == self._connection_generation:
                self._subscription_quarantined_mids.add(mid)
            raise
        finally:
            if self._subscription_waiters.get(mid) is acknowledged:
                del self._subscription_waiters[mid]

        if client is not self.client or generation != self._connection_generation or not self._connected:
            raise MQTTConnectionError("MQTT-Verbindung wurde während des Abonnements getrennt")
        if not accepted:
            raise MQTTSubscriptionError(
                f"MQTT-Topic {topic} wurde vom Broker abgelehnt"
            )
        self._active_subscriptions.add(topic)
        self._topic_confirmed_at.setdefault(topic, time.monotonic())
        _LOGGER.debug("Topic erfolgreich abonniert: %s (MID: %d)", topic, mid)

    async def restore_subscriptions(self) -> bool:
        """Stellt alle vorgemerkten Topic-Abonnements wieder her."""
        return await self._resubscribe_all()

    async def unsubscribe(self, topic: str) -> None:
        """Deabonniert ein MQTT-Topic."""
        async with self._subscription_lock:
            if not self.client or not self._connected:
                self._remove_message_topic(topic)
                self._active_subscriptions.discard(topic)
                return

            try:
                result = self.client.unsubscribe(topic)

                if result[0] == mqtt.MQTT_ERR_SUCCESS:
                    self._remove_message_topic(topic)
                    self._active_subscriptions.discard(topic)
                    _LOGGER.debug("Topic erfolgreich deabonniert: %s", topic)
                else:
                    raise RuntimeError(
                        f"MQTT-Topic {topic} konnte nicht gekündigt werden: "
                        f"{result[0]}"
                    )

            except Exception as e:
                _LOGGER.error(
                    "Fehler beim Deabonnieren von Topic %s: %s", topic, e
                )
                raise

    @property
    def is_connected(self) -> bool:
        """Gibt zurück ob die MQTT-Verbindung aktiv ist."""
        return self._connected and self._network_loop_running()

    @property
    def subscriptions_ready(self) -> bool:
        """Gibt zurück, ob alle vorgemerkten Topics aktiv sind."""
        return self._connected and set(self._callbacks).issubset(
            self._active_subscriptions
        )

    def is_topic_active(self, topic: str) -> bool:
        """Gibt zurück, ob ein einzelnes Topic derzeit bestätigt ist."""
        return self.is_connected and topic in self._active_subscriptions

    def topic_confirmed_at(self, topic: str) -> float | None:
        """Gibt den ersten bestätigten Zeitpunkt eines weiter vorgemerkten Topics zurück."""
        if topic not in self._callbacks:
            return None
        return self._topic_confirmed_at.get(topic)

    @staticmethod
    def _reason_code_value(reason_code: Any) -> Any:
        """Gibt einen stabil vergleichbaren Paho-Reason-Code zurück."""
        value = getattr(reason_code, "value", reason_code)
        try:
            return int(value)
        except (TypeError, ValueError):
            return str(value)

    def _on_connect(
        self,
        client: mqtt.Client,
        userdata: Any,
        flags: mqtt.ConnectFlags,
        reason_code: ReasonCode,
        properties: Properties | None = None,
    ) -> None:
        """Callback für MQTT-Verbindung (API Version 2)."""
        if client is not self.client or self._stopping or self._abandoned_connect_pending():
            return
        if self._force_client_recreation:
            return
        if reason_code == 0:
            self._connection_generation += 1
            self._connected = True
            self._active_subscriptions.clear()
            self._reconnect_delay = 0
            self._notify_connection_confirmation(True)
            _LOGGER.debug("MQTT-Verbindung vom Broker bestätigt")

            self._queue_event("connect", None)
        else:
            self._connected = False
            self._notify_connection_confirmation(False)
            # Neue API verwendet ReasonCode-Objekte statt Integer-Codes
            reason_code_value = self._reason_code_value(reason_code)
            error_messages = {
                1: "Unacceptable protocol version",
                2: "Identifier rejected",
                3: "Server unavailable",
                4: "Bad username or password",
                5: "Not authorized"
            }
            error_msg = error_messages.get(reason_code_value, f"Unknown error code: {reason_code_value}")
            _LOGGER.debug(
                "MQTT-Verbindung vom Broker abgelehnt: %s (Code: %s)",
                error_msg,
                reason_code_value,
            )

            # Bei WebSocket-Verbindung zusätzliche Debug-Info
            if self._broker_url and self._broker_url.startswith("wss://"):
                _LOGGER.debug("WebSocket-Verbindung abgelehnt. URL: %s, Pfad: %s",
                            self._broker_url, self._ws_path)
                if reason_code_value in (2, 133):  # Identifier rejected
                    _LOGGER.debug("Client-ID wurde vom Broker abgelehnt")
                    # Neue Client-ID generieren für nächsten Versuch
                    self._client_id = f"{CLIENT_ID_PREFIX}{uuid.uuid4().hex[:8]}"

    def _on_disconnect(
        self,
        client: mqtt.Client,
        userdata: Any,
        flags: mqtt.DisconnectFlags,
        reason_code: ReasonCode,
        properties: Properties | None = None,
    ) -> None:
        """Callback für MQTT-Trennung (API Version 2)."""
        if client is not self.client:
            return
        self._connection_lost(reason_code)

    def _connection_lost(self, reason_code: Any) -> None:
        was_running = self._network_loop_running()
        self._detach_socket()
        self._connection_generation += 1
        self._connected = False
        self._active_subscriptions.clear()
        self._notify_connection_confirmation(False)
        self._fail_pending_subscriptions()
        # Freundlichere Fehlermeldung für gängige Gründe
        if reason_code == 0:
            _LOGGER.debug("MQTT-Verbindung ordnungsgemäß getrennt")
        else:
            # Neue API verwendet ReasonCode-Objekte statt Integer-Codes
            reason_code_value = self._reason_code_value(reason_code)
            reason_map = {
                getattr(mqtt, "MQTT_ERR_CONN_LOST", 7): "Verbindung verloren",
                getattr(mqtt, "MQTT_ERR_NO_CONN", 4): "Keine Verbindung",
                getattr(mqtt, "MQTT_ERR_PROTOCOL", 2): "Protokollfehler",
                getattr(mqtt, "MQTT_ERR_INVAL", 3): "Ungültiger Zustand",
            }
            msg = reason_map.get(reason_code_value, f"RC: {reason_code_value}")
            _LOGGER.debug("MQTT-Verbindung unterbrochen (%s)", msg)

        if not self._stopping:
            self._queue_event("disconnect", reason_code)
            if was_running:
                self._schedule_reconnect()

    def _on_subscribe(
        self,
        client: mqtt.Client,
        userdata: Any,
        mid: int,
        reason_codes: list[Any],
        properties: Any = None,
    ) -> None:
        """Verarbeitet die Bestätigung eines Topic-Abonnements."""
        if client is not self.client:
            return
        if (waiter := self._subscription_waiters.get(mid)) is None or waiter.done():
            return
        values = [self._reason_code_value(code) for code in reason_codes]
        waiter.set_result(len(values) == 1 and values[0] in (0, 1, 2))

    def _fail_pending_subscriptions(self) -> None:
        """Beendet wartende Abonnements nach einem Verbindungsabbruch."""
        self._subscription_quarantined_mids.update(self._subscription_waiters)
        for waiter in self._subscription_waiters.values():
            if not waiter.done():
                waiter.set_result(False)
        self._subscription_waiters.clear()

    def _on_message(self, client: mqtt.Client, userdata: Any, msg: mqtt.MQTTMessage) -> None:
        """Callback für MQTT-Nachrichten."""
        topic = msg.topic
        payload = msg.payload

        payload_length = len(payload)
        _LOGGER.debug(
            "MQTT-Nachricht empfangen: Topic=%s, Payload-Length=%d",
            topic,
            payload_length,
        )
        if payload_length > MAX_MQTT_PAYLOAD_BYTES:
            _LOGGER.debug(
                "MQTT-Nachricht für Topic %s überschreitet die zulässige Größe",
                topic,
            )
            return

        should_wake = False
        callback = self._callbacks.get(topic)
        if callback is None:
            _LOGGER.debug("Kein Callback für Topic %s registriert", topic)
            return

        replacing = topic in self._pending_messages
        if replacing and topic.startswith("sensoren/"):
            _, pending = self._pending_messages[topic]
            if _keep_pending_reading(pending, payload):
                return
        self._pending_messages[topic] = (callback, payload)
        if topic not in self._queued_message_topics:
            self._queued_message_topics.add(topic)
            self._message_topics.append(topic)
            should_wake = True

        if replacing:
            _LOGGER.debug(
                "Ersetze wartende MQTT-Nachricht durch aktuellen Wert: %s",
                topic,
            )
        if should_wake:
            self._message_ready.set()

    async def _resubscribe_all(self) -> bool:
        """Abonniert alle zuvor registrierten Topics nach einem Reconnect erneut."""
        async with self._subscription_lock:
            if not self.client or not self._connected:
                return False
            if not self._callbacks:
                return True
            client, generation = self.client, self._connection_generation

            async def subscribe_pending(topic: str) -> bool:
                try:
                    if topic not in self._active_subscriptions:
                        await self._subscribe_topic(topic)
                    return True
                except (MQTTConnectionError, MQTTSubscriptionError) as err:
                    _LOGGER.debug("MQTT-Abonnement für %s fehlgeschlagen: %s", topic, err)
                except Exception:
                    _LOGGER.exception("Unerwarteter Fehler beim Abonnieren von %s", topic)
                return False

            topics = [topic for topic in self._callbacks if topic not in self._active_subscriptions]
            success = True
            for start in range(0, len(topics), _MAX_RESUBSCRIPTIONS):
                if (self.client is not client or self._connection_generation != generation
                        or not self._connected or self._stopping):
                    return False
                batch = topics[start:start + _MAX_RESUBSCRIPTIONS]
                if len(batch) == 1:
                    results = [await subscribe_pending(batch[0])]
                else:
                    results = await asyncio.gather(*(subscribe_pending(topic) for topic in batch))
                success = all(results) and success
            return (success and self.client is client
                    and self._connection_generation == generation
                    and self._connected and not self._stopping
                    and self.subscriptions_ready)

    async def _execute_callback_safe(
        self,
        callback: Callable[[str, Any], Awaitable[None]],
        topic: str,
        payload: Any,
    ) -> None:
        """Führt einen Message-Callback innerhalb des begrenzten Workers aus."""
        try:
            await callback(topic, payload)
        except Exception as e:
            _LOGGER.error("Fehler bei Callback-Ausführung für Topic %s: %s", topic, e)

    def _remove_message_topic(self, topic: str) -> None:
        """Entfernt Callback und wartende Nachricht eines Topics."""
        self._callbacks.pop(topic, None)
        self._topic_confirmed_at.pop(topic, None)
        self._pending_messages.pop(topic, None)
        if topic in self._queued_message_topics:
            self._queued_message_topics.discard(topic)
            try:
                self._message_topics.remove(topic)
            except ValueError:
                pass

    def _start_message_processor(self) -> None:
        """Startet genau einen Worker für eingehende MQTT-Nachrichten."""
        if (
            self._message_processor_task
            and not self._message_processor_task.done()
        ):
            return
        self._message_processor_task = self.hass.async_create_background_task(
            self._process_messages(),
            f"{DOMAIN} MQTT messages {self.entry_id}",
            eager_start=False,
        )

    async def _stop_message_processor(self) -> None:
        """Stoppt den Message-Worker und verwirft ausstehende Zustände."""
        task = self._message_processor_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        if self._message_processor_task is task:
            self._message_processor_task = None
        self._pending_messages.clear()
        self._queued_message_topics.clear()
        self._message_topics.clear()
        self._message_ready.clear()

    async def _process_messages(self) -> None:
        """Verarbeitet fair höchstens eine wartende Nachricht je Topic."""
        while True:
            await self._message_ready.wait()
            while True:
                if not self._message_topics:
                    self._message_ready.clear()
                    break
                topic = self._message_topics.popleft()
                self._queued_message_topics.discard(topic)
                message = self._pending_messages.pop(topic, None)
                if message is None:
                    continue
                callback, payload = message
                await self._execute_callback_safe(callback, topic, payload)

    def _queue_event(self, event_type: str, event_data: Any) -> None:
        """Merkt eine Änderung des Verbindungszustands vor."""
        try:
            self._event_queue.put_nowait((event_type, event_data))
        except asyncio.QueueFull:
            _LOGGER.warning("Event-Queue voll, ignoriere %s-Event", event_type)

    def _start_event_processor(self) -> None:
        """Startet den Event-Processor."""
        if self._event_processor_task and not self._event_processor_task.done():
            return

        self._event_processor_task = self.hass.async_create_background_task(
            self._process_events(),
            f"{DOMAIN} MQTT events {self.entry_id}",
            eager_start=False,
        )
        _LOGGER.debug("Event-Processor gestartet")

    async def _stop_event_processor(self) -> None:
        """Stoppt den Event-Processor."""
        task = self._event_processor_task
        if task is None:
            return
        if not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        if self._event_processor_task is task:
            self._event_processor_task = None
        _LOGGER.debug("Event-Processor beendet")

    async def _process_events(self) -> None:
        """Verarbeitet Events aus der Queue."""
        try:
            while True:
                event_type = None
                try:
                    # Event aus Queue holen
                    event_type, event_data = await asyncio.wait_for(
                        self._event_queue.get(), timeout=1.0
                    )

                    # Event verarbeiten - mit robusteren Null-Checks
                    if event_type == "connect":
                        if self.hass is not None and hasattr(self.hass, 'bus') and self.hass.bus is not None:
                            try:
                                subscriptions_ready = await self.restore_subscriptions()
                                if subscriptions_ready or self._active_subscriptions:
                                    self.hass.bus.async_fire(
                                        EVENT_MQTT_CONNECTED,
                                        {"entry_id": self.entry_id},
                                    )
                                if not subscriptions_ready:
                                    _LOGGER.debug(
                                        "MQTT verbunden, aber Topics nicht "
                                        "vollständig abonniert"
                                    )
                            except Exception as e:
                                _LOGGER.error("Fehler beim Firen des Connect-Events: %s", e)
                        else:
                            _LOGGER.warning("Home Assistant Bus nicht verfügbar für Connect-Event")
                    elif event_type == "disconnect":
                        if self.hass is not None and hasattr(self.hass, 'bus') and self.hass.bus is not None:
                            try:
                                self.hass.bus.async_fire(
                                    EVENT_MQTT_DISCONNECTED,
                                    {"entry_id": self.entry_id},
                                )
                            except Exception as e:
                                _LOGGER.error("Fehler beim Firen des Disconnect-Events: %s", e)
                        else:
                            _LOGGER.warning("Home Assistant Bus nicht verfügbar für Disconnect-Event")
                    else:
                        _LOGGER.warning("Unbekannter Event-Typ: %s", event_type)

                    # Event als verarbeitet markieren
                    self._event_queue.task_done()

                except asyncio.TimeoutError:
                    # Timeout - weiter machen
                    continue
                except Exception as e:
                    _LOGGER.error("Fehler beim Verarbeiten von Event %s: %s", 
                                event_type or "unbekannt", e)

        except asyncio.CancelledError:
            _LOGGER.debug("Event-Processor beendet")
        except Exception as e:
            _LOGGER.error("Event-Processor Fehler: %s", e)
