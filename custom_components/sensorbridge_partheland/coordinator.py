"""
Coordinator für SmartCity SensorBridge Partheland
HA 2025 Compliant - Reine Orchestrierung
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Dict, List, Optional

from aiohttp import ClientError, ClientTimeout
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .mqtt_service import MQTTConnectionError, MQTTSubscriptionError
from .runtime import availability_log_state, entry_settings
from .const import (
    DEFAULT_SCAN_INTERVAL,
    DWD_POLLEN_SOURCE,
    DWD_POLLEN_URL,
    DWD_PRECIPITATION_STATIONS,
    GEOBOX_BRANDIS_URL,
    GEOBOX_BRANDIS_SOURCE,
    EVENT_MQTT_CONNECTED,
    EVENT_MQTT_DISCONNECTED,
    EVENT_SENSOR_DATA_RECEIVED,
)
from .geobox import GEOBOX_BRANDIS_STATION_ID, GeoBoxDataError, parse_geobox_brandis
from .http_response import async_read_json
from .pollen import PollenDataError, parse_dwd_pollen
from .precipitation import (
    PrecipitationDataError,
    async_read_precipitation_archive,
    parse_dwd_precipitation,
)
from .interfaces import (
    ConfigServiceProtocol,
    CoordinatorProtocol,
    EntityFactoryProtocol,
    ErrorHandlerProtocol,
    MQTTServiceProtocol,
    ParserServiceProtocol,
)

_LOGGER = logging.getLogger(__name__)
_GEOBOX_OUT_FIELDS = (
    "de_id,de_label,de_lng,de_lat,de_datetime,de_ta200,de_prec,"
    "de_prec_sum,de_rh200,de_gr200,de_wv200"
)
_MQTT_STATE_STORE_VERSION = 1
_MQTT_STATE_SAVE_DELAY = 30
_MAX_SUPPLEMENTAL_JSON_BYTES = 1024 * 1024


class _MqttUnavailable(UpdateFailed):
    """Der MQTT-Empfang ist unterbrochen oder ein Abonnement fehlt."""


@dataclass(frozen=True)
class _MqttSource:
    topic: str
    name: str
    device_type: str


async def async_selected_topics(
    config_service: ConfigServiceProtocol,
    selected_devices: list[str],
    selected_medians: list[str],
) -> list[str]:
    """Ermittelt für jede gewählte Quelle das zu bestätigende MQTT-Topic."""
    sources = await _async_mqtt_sources(config_service, selected_devices, selected_medians)
    return list(dict.fromkeys(source.topic for source in sources.values()))


async def _async_mqtt_sources(
    config_service: ConfigServiceProtocol,
    selected_devices: list[str],
    selected_medians: list[str],
    *,
    require_all: bool = True,
) -> dict[str, _MqttSource]:
    """Ordnet jeder ausgewählten Messstelle und jedem Median das MQTT-Topic zu."""
    sources: dict[str, _MqttSource] = {}
    for device_id in selected_devices:
        device = await config_service.get_device_by_id(device_id) or {}
        topic = device.get("topic_pattern")
        if not isinstance(topic, str) or not topic or "+" in topic or "#" in topic:
            if require_all:
                raise MQTTSubscriptionError(f"Kein konkretes MQTT-Topic für Messstelle {device_id}")
            continue
        name = device.get("name")
        device_type = device.get("type")
        sources[device_id] = _MqttSource(
            topic,
            name if isinstance(name, str) and name else device_id,
            device_type if isinstance(device_type, str) else "",
        )

    if selected_medians:
        medians = {
            median["id"]: median
            for median in await config_service.get_median_entities()
            if isinstance(median, dict) and "id" in median
        }
        for median_id in selected_medians:
            median = medians.get(median_id, {})
            topic = median.get("topic_pattern")
            if not isinstance(topic, str) or not topic or "+" in topic or "#" in topic:
                if require_all:
                    raise MQTTSubscriptionError(f"Kein konkretes MQTT-Topic für Median {median_id}")
                continue
            name = median.get("name")
            sources[median_id] = _MqttSource(
                topic, name if isinstance(name, str) and name else median_id, "median"
            )
    return sources


class SensorBridgeCoordinator(DataUpdateCoordinator, CoordinatorProtocol):
    """HA 2025 DataUpdateCoordinator für MQTT Push-basierte Datenverarbeitung."""
    
    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        config_service: ConfigServiceProtocol,
        mqtt_service: MQTTServiceProtocol,
        parser_service: ParserServiceProtocol,
        entity_factory: EntityFactoryProtocol,
        error_handler: ErrorHandlerProtocol
    ) -> None:
        """Initialisiert den Coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name="SensorBridge Coordinator",
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),  # Health Check Intervall
            request_refresh_debouncer=Debouncer(
                hass, _LOGGER, cooldown=1, immediate=True
            ),
            config_entry=entry  # HA 2025+ Compliance: Config Entry explizit übergeben
        )
        
        self.entry = entry
        self.config_service = config_service
        self.mqtt_service = mqtt_service
        self.parser_service = parser_service
        self.entity_factory = entity_factory
        self.error_handler = error_handler
        
        # Konfiguration
        settings = entry_settings(entry)
        self.selected_devices: List[str] = settings.get("selected_devices", [])
        self.selected_median_entities: List[str] = settings.get("selected_median_entities", [])
        
        # Daten-Storage
        self._sensor_data: Dict[str, Dict[str, Any]] = {}
        self._entities: Dict[str, Dict[str, Any]] = {}
        self._mqtt_sources: dict[str, _MqttSource] = {}
        self._logged_outages = availability_log_state(hass, entry.entry_id)
        self._mqtt_topics: List[str] = []
        self._device_last_seen: Dict[str, float] = {}
        self._device_received_at: Dict[str, float] = {}
        self._mqtt_state_store = Store[dict[str, Any]](
            hass,
            _MQTT_STATE_STORE_VERSION,
            f"{self.entry.domain}.{entry.entry_id}.mqtt_state",
        )
        self._mqtt_state_dirty = False
        self._mqtt_state_save_scheduled = False
        self._stale_after_seconds: int = 300
        self._default_stale_seconds: int = 300
        self._per_type_stale: Dict[str, int] = {}
        self._per_device_stale: Dict[str, int] = {}
        self._mqtt_unsubs: List[Any] = []
        self._ha_entity_ids_by_device: Dict[str, set[str]] = {}
        self._base_shutdown_complete = False
        self._mqtt_disconnect_complete = False
        
        _LOGGER.debug("Coordinator initialisiert für %d Geräte", len(self.selected_devices))
    
    async def async_start(self) -> bool:
        """Startet den Koordinator und meldet das Ergebnis der ersten Verbindungsprüfung."""
        try:
            _LOGGER.debug("Starte Coordinator")
            
            topic_error = None
            try:
                await self._setup_mqtt_topics()
                await self._subscribe_to_topics()
            except MQTTSubscriptionError as err:
                topic_error = UpdateFailed(str(err))

            # Stale-Threshold anhand Keepalive konfigurieren (mind. 300s)
            try:
                mqtt_conf = await self.config_service.get_mqtt_config()
                keepalive = int(mqtt_conf.get("keepalive", 60))
                base_keepalive = max(keepalive * 4, 300)
                self._default_stale_seconds = base_keepalive
                self._stale_after_seconds = base_keepalive
            except Exception:
                self._stale_after_seconds = 300
                self._default_stale_seconds = 300

            # Availability-Konfiguration laden (überschreibt Defaults)
            try:
                avail = await self.config_service.get_availability_config()
                if isinstance(avail.get("default_stale_seconds"), int):
                    self._default_stale_seconds = max(60, avail["default_stale_seconds"])
                # per_type: Keys auf lowercase normalisieren, damit "senseBox"/"Temperature" etc. matchen
                raw_per_type = avail.get("per_type", {}) or {}
                self._per_type_stale = {str(k).lower(): int(v) for k, v in raw_per_type.items()}
                # per_device bleibt 1:1
                self._per_device_stale = avail.get("per_device", {}) or {}
            except Exception:
                self._per_type_stale = {}
                self._per_device_stale = {}

            await self._async_restore_mqtt_state()

            # Auf MQTT Connect/Disconnect Events reagieren, um UI-Update zu triggern
            if not self._mqtt_unsubs:
                self._mqtt_unsubs.append(
                    self.hass.bus.async_listen(
                        EVENT_MQTT_CONNECTED, self._on_mqtt_connected_event
                    )
                )
                self._mqtt_unsubs.append(
                    self.hass.bus.async_listen(
                        EVENT_MQTT_DISCONNECTED,
                        self._on_mqtt_disconnected_event,
                    )
                )

            try:
                if topic_error is not None:
                    raise topic_error
                data = await self._async_update_data(initial=True)
            except UpdateFailed as err:
                self.async_set_update_error(err)
                return False

            self.async_set_updated_data(data)
            _LOGGER.info("Coordinator gestartet")
            return True
        except Exception as err:
            await self.error_handler.handle_error(
                err, "Coordinator Start"
            )
            raise
    
    async def async_shutdown(self) -> None:
        """Beendet den Coordinator."""
        _LOGGER.debug("Beende Coordinator")
        errors: list[Exception] = []

        if not self._base_shutdown_complete:
            try:
                # DataUpdateCoordinator-Shutdown räumt den Debouncer-Timer und
                # geplante Refreshes auf.
                await super().async_shutdown()
            except Exception as err:
                errors.append(err)
            else:
                self._base_shutdown_complete = True

        try:
            await self._unsubscribe_from_topics()
        except Exception as err:
            errors.append(err)

        if not self._mqtt_disconnect_complete:
            try:
                await self.mqtt_service.disconnect()
            except Exception as err:
                errors.append(err)
            else:
                self._mqtt_disconnect_complete = True

        remaining_unsubs = []
        for unsub in self._mqtt_unsubs:
            try:
                unsub()
            except Exception as err:
                errors.append(err)
                remaining_unsubs.append(unsub)
        self._mqtt_unsubs = remaining_unsubs

        try:
            await self._async_save_mqtt_state()
        except Exception as err:
            errors.append(err)

        if errors:
            shutdown_error = RuntimeError(
                f"Coordinator-Shutdown unvollständig ({len(errors)} Fehler)"
            )
            try:
                await self.error_handler.handle_error(
                    shutdown_error, "Coordinator Shutdown"
                )
            except Exception:
                pass
            raise shutdown_error from errors[0]

        _LOGGER.info("Coordinator erfolgreich beendet")
    
    async def update_sensor_data(self, device_id: str, sensor_data: Dict[str, Any]) -> None:
        """Aktualisiert Sensordaten."""
        try:
            _LOGGER.debug("Aktualisiere Sensordaten für Gerät %s", device_id)
            
            # Daten speichern
            self._sensor_data[device_id] = dict(sensor_data)

            # Last seen aktualisieren (monotonic, robust gegen Zeitänderungen)
            self._device_last_seen[device_id] = time.monotonic()
            self._device_received_at[device_id] = time.time()
            if (
                device_id in self._logged_outages.mqtt_sources
                and not self._logged_outages.broker_unavailable
            ):
                self._log_source_availability(device_id)
            self._mqtt_state_dirty = True
            if not self._mqtt_state_save_scheduled:
                self._mqtt_state_save_scheduled = True
                self._mqtt_state_store.async_delay_save(
                    self._serialize_mqtt_state,
                    _MQTT_STATE_SAVE_DELAY,
                )
            
            # Entities erstellen/aktualisieren
            entities = await self.entity_factory.create_entities_for_device(device_id, sensor_data)
            for entity in entities:
                entity_id = entity["entity_id"]
                self._entities[entity_id] = entity
            
            # Event auslösen – KEINE Home Assistant internen Objekte anhängen
            representative_entity_id = entities[0]["entity_id"] if entities else None
            self.hass.bus.async_fire(
                EVENT_SENSOR_DATA_RECEIVED,
                {
                    "device_id": device_id,
                    "entity_count": len(entities),
                    "entity_id": representative_entity_id,
                },
            )
            
            # Auch bei häufigen Meldungen müssen die Fristen stiller Quellen geprüft werden.
            if self.last_update_success:
                self.async_update_listeners()
            else:
                self.async_set_updated_data(self._sensor_data)
            
        except Exception as e:
            await self.error_handler.handle_error(e, f"Update Sensor Data for {device_id}")
    
    
    
    @property
    def data(self) -> Dict[str, Any]:
        """Gibt die aktuellen Daten zurück."""
        return self._sensor_data
    
    @data.setter
    def data(self, value: Dict[str, Any]) -> None:
        """Setter für die Daten (wird von DataUpdateCoordinator verwendet)."""
        self._sensor_data = value
    
    async def _async_update_data(self, *, initial: bool = False) -> Dict[str, Any]:
        """Health Check und Fallback-Mechanismus (MQTT-Daten kommen Push-basiert)."""
        try:
            data = await self._async_check_mqtt(initial=initial)
        except _MqttUnavailable:
            if self._mqtt_sources:
                self._log_mqtt_availability()
                # Der Coordinator würde den bereits protokollierten Ausfall erneut melden.
                self.last_update_success = False
            raise
        if self._mqtt_sources:
            self._log_mqtt_availability()
            if isinstance(self.last_exception, _MqttUnavailable):
                self.last_update_success = True
        return data

    async def _async_check_mqtt(self, *, initial: bool) -> Dict[str, Any]:
        _LOGGER.debug("Führe Health Check durch")

        if not initial and self._selected_source_ids().difference(self._mqtt_sources):
            previous_topics = set(self._mqtt_topics)
            try:
                await self._setup_mqtt_topics()
                new_topics = [topic for topic in self._mqtt_topics if topic not in previous_topics]
                await self._subscribe_to_topics(new_topics)
            except (MQTTConnectionError, MQTTSubscriptionError) as err:
                raise UpdateFailed(str(err)) from err
        if not self._mqtt_topics:
            return self._sensor_data.copy()
        if initial:
            try:
                await self.mqtt_service.async_verify_subscriptions(self._mqtt_topics, require_all=False)
            except (MQTTConnectionError, MQTTSubscriptionError) as err:
                raise _MqttUnavailable(str(err)) from err
            return self._sensor_data.copy()

        if not self.mqtt_service.is_connected:
            _LOGGER.debug("MQTT-Verbindung nicht aktiv; starte Verbindung")
            connection_started = await self.mqtt_service.connect()
            if not connection_started:
                raise _MqttUnavailable("MQTT nicht verbunden")

        if not self.mqtt_service.is_connected:
            raise _MqttUnavailable("MQTT-Verbindung wird hergestellt")

        if not self.mqtt_service.subscriptions_ready:
            if not await self.mqtt_service.restore_subscriptions() and not any(
                self.mqtt_service.is_topic_active(topic) for topic in self._mqtt_topics
            ):
                raise _MqttUnavailable("MQTT-Topics nicht abonniert")

        return self._sensor_data.copy()

    async def _on_mqtt_connected_event(self, event: Any) -> None:
        """Reagiere auf MQTT-Connect: UI-Update triggern."""
        if event.data.get("entry_id") != self.entry.entry_id:
            return
        try:
            if self._shutdown_requested or not self.mqtt_service.is_connected:
                return
            self._log_mqtt_availability()
            self.async_set_updated_data(self._sensor_data)
        except Exception as e:
            _LOGGER.debug("Fehler beim Verarbeiten des MQTT-Connect-Events: %s", e)

    async def _on_mqtt_disconnected_event(self, event: Any) -> None:
        """Reagiere auf MQTT-Disconnect: UI-Update triggern (Entities können unavailable werden)."""
        if event.data.get("entry_id") != self.entry.entry_id:
            return
        if self._shutdown_requested:
            return
        self._log_broker_loss()
        self.last_exception = _MqttUnavailable("MQTT nicht verbunden")
        if self.last_update_success:
            self.last_update_success = False
            self.async_update_listeners()

    def _log_broker_loss(self) -> None:
        if not self._logged_outages.broker_unavailable:
            _LOGGER.info("Die MQTT-Verbindung ist unterbrochen.")
            self._logged_outages.broker_unavailable = True

    def _log_mqtt_availability(self) -> None:
        if not self.mqtt_service.is_connected:
            self._log_broker_loss()
            return
        if self._logged_outages.broker_unavailable:
            if not any(self.mqtt_service.is_topic_active(topic) for topic in self._mqtt_topics):
                return
            _LOGGER.info("Über MQTT können wieder Daten empfangen werden.")
            self._logged_outages.broker_unavailable = False
        for device_id in self._mqtt_sources:
            self._log_source_availability(device_id)

    def _log_source_availability(self, device_id: str) -> None:
        source = self._mqtt_sources[device_id]
        status = self.source_status(device_id, source.device_type)
        if status in ("Offline", "Veraltet"):
            if device_id in self._logged_outages.mqtt_sources:
                return
            self._logged_outages.mqtt_sources[device_id] = status
            if status == "Offline":
                _LOGGER.info("Für %s fehlt die Bestätigung des MQTT-Abonnements.", source.name)
            else:
                minutes = self.get_effective_stale_seconds(device_id, source.device_type) / 60
                _LOGGER.info(
                    "%s hat seit mindestens %g Minuten keine Messwerte gesendet.",
                    source.name, minutes,
                )
        elif device_id in self._logged_outages.mqtt_sources:
            if status is None and self._logged_outages.mqtt_sources[device_id] == "Veraltet":
                return
            del self._logged_outages.mqtt_sources[device_id]
            _LOGGER.info("Die MQTT-Quelle %s ist wieder verfügbar.", source.name)

    def source_status(self, device_id: str, device_type: str | None) -> str | None:
        """Bewertet den Empfang für genau eine Messstelle oder einen Median."""
        source = self._mqtt_sources.get(device_id)
        if source is None or not self.mqtt_service.is_topic_active(source.topic):
            return "Offline"
        last_seen = self.get_device_last_seen(device_id)
        limit = self.get_effective_stale_seconds(device_id, device_type)
        now = time.monotonic()
        if last_seen is not None:
            return "Online" if now - last_seen <= limit else "Veraltet"
        confirmed_at = self.mqtt_service.topic_confirmed_at(source.topic)
        if confirmed_at is not None and now - confirmed_at >= limit:
            return "Veraltet"
        return None

    def get_device_last_seen(self, device_id: str) -> Optional[float]:
        """Gibt den Last-Seen Zeitstempel (monotonic seconds) für ein Gerät zurück."""
        return self._device_last_seen.get(device_id)

    def get_stale_after_seconds(self) -> int:
        """Gibt den Stale-Threshold in Sekunden zurück."""
        return self._stale_after_seconds

    def get_effective_stale_seconds(self, device_id: str, device_type: Optional[str] = None) -> int:
        """Berechnet den effektiven Stale-Threshold für ein Gerät.

        Reihenfolge: per_device > per_type > default
        """
        # Per-Device
        if device_id in self._per_device_stale:
            return self._per_device_stale[device_id]
        # Per-Type
        if device_type and device_type.lower() in self._per_type_stale:
            return self._per_type_stale[device_type.lower()]
        # Default
        return self._default_stale_seconds

    def _selected_source_ids(self) -> set[str]:
        """Gibt nur die aktuell gewählten MQTT-Quellen zurück."""
        return set(self.selected_devices) | set(self.selected_median_entities)

    @staticmethod
    def _is_persistable_value(value: Any) -> bool:
        """Prüft, ob ein MQTT-Wert verlustfrei als JSON abgelegt werden kann."""
        if value is None or isinstance(value, (str, bool)):
            return True
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(float(value))
        )

    def _serialize_mqtt_state(self) -> dict[str, Any]:
        """Bereitet die letzten echten MQTT-Werte für den HA-Store vor."""
        self._mqtt_state_save_scheduled = False
        self._mqtt_state_dirty = False
        devices: dict[str, dict[str, Any]] = {}
        for device_id in self._selected_source_ids():
            data = self._sensor_data.get(device_id)
            received_at = self._device_received_at.get(device_id)
            if not data or received_at is None:
                continue
            serializable_data = {
                field: value
                for field, value in data.items()
                if isinstance(field, str)
                and self._is_persistable_value(value)
            }
            if serializable_data:
                devices[device_id] = {
                    "received_at": received_at,
                    "data": serializable_data,
                }
        return {"devices": devices}

    async def _async_save_mqtt_state(self) -> None:
        """Schreibt einen offenen MQTT-Stand beim geordneten Abbau sofort."""
        if not self._mqtt_state_dirty:
            return
        try:
            await self._mqtt_state_store.async_save(self._serialize_mqtt_state())
        except Exception:
            self._mqtt_state_dirty = True
            raise

    async def async_forget_mqtt_state(self, device_id: str) -> None:
        """Entfernt den gespeicherten Zustand einer abgewählten Messquelle."""
        self._sensor_data.pop(device_id, None)
        self._device_last_seen.pop(device_id, None)
        self._device_received_at.pop(device_id, None)
        self._mqtt_state_dirty = True
        await self._async_save_mqtt_state()

    async def _async_restore_mqtt_state(self) -> None:
        """Stellt die letzten MQTT-Werte mit ihrem tatsächlichen Alter wieder her."""
        try:
            stored = await self._mqtt_state_store.async_load()
        except Exception as err:
            _LOGGER.warning("Der letzte MQTT-Stand konnte nicht gelesen werden: %s", err)
            return
        if not isinstance(stored, dict):
            return
        devices = stored.get("devices")
        if not isinstance(devices, dict):
            return

        now_epoch = time.time()
        now_monotonic = time.monotonic()
        needs_prune = False
        for device_id, saved in devices.items():
            if (
                not isinstance(device_id, str)
                or device_id not in self._selected_source_ids()
                or not isinstance(saved, dict)
            ):
                needs_prune = True
                continue
            if device_id in self._sensor_data:
                continue
            received_at = saved.get("received_at")
            data = saved.get("data")
            if (
                not isinstance(received_at, (int, float))
                or isinstance(received_at, bool)
                or not 0 < received_at <= now_epoch
                or not isinstance(data, dict)
            ):
                needs_prune = True
                continue
            restored_data = {
                field: value
                for field, value in data.items()
                if isinstance(field, str)
                and self._is_persistable_value(value)
            }
            if not restored_data:
                needs_prune = True
                continue
            elapsed = now_epoch - received_at
            self._sensor_data[device_id] = restored_data
            self._device_received_at[device_id] = float(received_at)
            self._device_last_seen[device_id] = now_monotonic - elapsed
        if needs_prune:
            await self._mqtt_state_store.async_save(self._serialize_mqtt_state())

    def _find_representative_entity_id(self, device_id: str) -> Optional[str]:
        """Findet eine beliebige Entity-ID, die zu einem Gerät gehört."""
        try:
            # Bevorzugt echte HA-Entity-IDs, die sich registriert haben
            ids = self._ha_entity_ids_by_device.get(device_id)
            if ids:
                for ent_id in ids:
                    return ent_id
            for ent_id, ent in self._entities.items():
                if ent.get("device_id") == device_id:
                    return ent_id
        except Exception:
            pass
        return None

    def register_ha_entity_for_device(self, device_id: str, entity_id: str) -> None:
        """Registriert die echte HA-Entity-ID für ein Gerät (für Logbuch-Zuordnung)."""
        try:
            if device_id not in self._ha_entity_ids_by_device:
                self._ha_entity_ids_by_device[device_id] = set()
            self._ha_entity_ids_by_device[device_id].add(entity_id)
        except Exception:
            pass
    
    async def _setup_mqtt_topics(self) -> None:
        """Richtet MQTT-Topics ein."""
        sources = await _async_mqtt_sources(
            self.config_service,
            [device for device in self.selected_devices if device not in self._mqtt_sources],
            [median for median in self.selected_median_entities if median not in self._mqtt_sources],
            require_all=False,
        )
        self._mqtt_sources.update(sources)

        self._mqtt_topics = list(dict.fromkeys(source.topic for source in self._mqtt_sources.values()))
        if not self._mqtt_topics and (self.selected_devices or self.selected_median_entities):
            raise MQTTSubscriptionError("Für die ausgewählten Messquellen sind keine MQTT-Topics verfügbar")

    async def _subscribe_to_topics(self, topics: list[str] | None = None) -> None:
        """Merkt MQTT-Themen vor und abonniert sie bei bestehender Verbindung."""
        first_error = None
        for topic in self._mqtt_topics if topics is None else topics:
            try:
                await self.mqtt_service.subscribe(topic, self._mqtt_message_wrapper)
            except (MQTTConnectionError, MQTTSubscriptionError) as err:
                first_error = first_error or err
            except Exception as err:
                await self.error_handler.handle_error(err, "Subscribe to Topics")
                raise
        if first_error is not None and not any(
            self.mqtt_service.is_topic_active(topic) for topic in self._mqtt_topics
        ):
            raise first_error
    
    async def _mqtt_message_wrapper(self, topic: str, payload: Any) -> None:
        """Verarbeitet eine vom MQTT-Worker zugelassene Nachricht."""
        await self._handle_mqtt_message(topic, payload)
    
    async def _unsubscribe_from_topics(self) -> None:
        """Kündigt MQTT-Topics."""
        _LOGGER.debug("Kündige MQTT-Topics")
        remaining_topics = []
        errors: list[Exception] = []

        for topic in self._mqtt_topics:
            try:
                await self.mqtt_service.unsubscribe(topic)
            except Exception as err:
                remaining_topics.append(topic)
                errors.append(err)

        self._mqtt_topics = remaining_topics
        if errors:
            raise RuntimeError(
                f"{len(errors)} MQTT-Topics konnten nicht gekündigt werden"
            ) from errors[0]
        _LOGGER.debug("MQTT-Topics gekündigt")
    
    async def _handle_mqtt_message(self, topic: str, payload: Any) -> None:
        """Behandelt MQTT-Nachrichten."""
        try:
            _LOGGER.debug("Behandle MQTT-Nachricht: %s", topic)
            
            # Message parsen
            parsed_data = await self.parser_service.parse_message(topic, payload)
            if not parsed_data:
                # Keine relevanten Daten zurückgeliefert (z. B. RSSI-Only/Meta oder nicht konfigurierte Felder)
                _LOGGER.debug(
                    "Parser lieferte keine verarbeitbaren Daten für Topic %s (Nachricht ggf. ignoriert)",
                    topic,
                )
                return
            
            _LOGGER.debug("MQTT-Nachricht erfolgreich geparst: %s", parsed_data)
            
            # Sensordaten aktualisieren
            device_id = parsed_data["device_id"]
            sensor_data = parsed_data["sensor_data"]
            
            await self.update_sensor_data(device_id, sensor_data)
            
        except Exception as e:
            await self.error_handler.handle_error(e, f"Handle MQTT Message: {topic}")
    
    async def get_entities(self) -> Dict[str, Dict[str, Any]]:
        """Gibt alle Entities zurück."""
        return self._entities
    
    async def get_device_entities(self, device_id: str) -> List[Dict[str, Any]]:
        """Gibt Entities für ein spezifisches Gerät zurück."""
        device_entities = []
        
        for entity_id, entity_data in self._entities.items():
            if entity_data.get("device_id") == device_id:
                device_entities.append(entity_data)
        
        return device_entities 


class _SupplementalSourceCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Protokolliert die Erreichbarkeit einer Zusatzquelle einmal je Übergang."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        logger: logging.Logger,
        name: str,
        update_interval: timedelta,
        source_key: str,
    ) -> None:
        super().__init__(
            hass,
            logger,
            name=name,
            update_interval=update_interval,
            config_entry=entry,
            always_update=False,
        )
        self._unavailable_services = availability_log_state(
            hass, entry.entry_id
        ).unavailable_services
        self._source_key = source_key
        if source_key in self._unavailable_services:
            self.last_update_success = False

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            data = await self._async_fetch_source()
        except (ClientError, TimeoutError) as err:
            if self._source_key not in self._unavailable_services:
                self.logger.info("%s ist nicht erreichbar: %s", self.name, err)
                self._unavailable_services.add(self._source_key)
            # Der HA-Koordinator meldet den Übergang sonst zusätzlich als Fehler.
            self.last_update_success = False
            raise UpdateFailed(str(err)) from err
        if self._source_key in self._unavailable_services:
            self.logger.info("%s ist wieder erreichbar", self.name)
            self._unavailable_services.remove(self._source_key)
            self.last_update_success = True
        return data

    async def _async_fetch_source(self) -> dict[str, Any]:
        raise NotImplementedError


class DwdPollenCoordinator(_SupplementalSourceCoordinator):
    """Lädt die DWD-Pollenflugvorhersage unabhängig von MQTT."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            entry,
            logging.getLogger(f"{__package__}.pollen"),
            "DWD Pollenflug Tiefland Sachsen",
            timedelta(hours=1),
            DWD_POLLEN_SOURCE,
        )

    async def _async_fetch_source(self) -> dict[str, Any]:
        try:
            session = async_get_clientsession(self.hass)
            async with session.get(
                DWD_POLLEN_URL,
                headers={"Accept-Encoding": "identity"},
                allow_redirects=False,
                auto_decompress=False,
                timeout=ClientTimeout(total=10),
            ) as response:
                response.raise_for_status()
                payload = await async_read_json(
                    response, max_bytes=_MAX_SUPPLEMENTAL_JSON_BYTES
                )
            return parse_dwd_pollen(payload)
        except (PollenDataError, ValueError) as err:
            raise UpdateFailed(
                f"DWD-Pollenflug enthält ungültige Daten: {err}"
            ) from err


class DwdPrecipitationCoordinator(_SupplementalSourceCoordinator):
    """Lädt eine feste DWD-Niederschlagsstation unabhängig von MQTT."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, station_id: str
    ) -> None:
        station = DWD_PRECIPITATION_STATIONS[station_id]
        super().__init__(
            hass,
            entry,
            logging.getLogger(f"{__package__}.precipitation"),
            f"DWD Niederschlag {station['name']}",
            timedelta(minutes=15),
            station["source"],
        )
        self.station_id = station_id
        self._url = station["url"]
        self._etag: str | None = None
        self._last_modified: str | None = None
        self._archive: bytes | None = None

    async def _async_fetch_source(self) -> dict[str, Any]:
        headers = {"Accept-Encoding": "identity"}
        if self._etag:
            headers["If-None-Match"] = self._etag
        if self._last_modified:
            headers["If-Modified-Since"] = self._last_modified
        try:
            session = async_get_clientsession(self.hass)
            async with session.get(
                self._url,
                headers=headers,
                allow_redirects=False,
                auto_decompress=False,
                timeout=ClientTimeout(total=15),
            ) as response:
                if response.status == 304 and self._archive is not None:
                    return await self.hass.async_add_executor_job(
                        parse_dwd_precipitation,
                        self._archive,
                        self.station_id,
                    )
                response.raise_for_status()
                archive = await async_read_precipitation_archive(response)
                etag = response.headers.get("ETag")
                last_modified = response.headers.get("Last-Modified")
            parsed = await self.hass.async_add_executor_job(
                parse_dwd_precipitation, archive, self.station_id
            )
            self._archive = archive
            self._etag = etag
            self._last_modified = last_modified
            return parsed
        except (PrecipitationDataError, ValueError) as err:
            raise UpdateFailed(
                f"DWD-Niederschlag {self.station_id} enthält ungültige Daten: {err}"
            ) from err


class GeoBoxBrandisCoordinator(_SupplementalSourceCoordinator):
    """Lädt die öffentliche GeoBox-Station Brandis unabhängig von MQTT."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            entry,
            logging.getLogger(f"{__package__}.geobox"),
            "GeoBox Agrarwetter Brandis",
            timedelta(minutes=15),
            GEOBOX_BRANDIS_SOURCE,
        )
        self._etag: str | None = None
        self._payload: Any = None

    async def _async_fetch_source(self) -> dict[str, Any]:
        headers = {"Accept-Encoding": "identity"}
        if self._etag:
            headers["If-None-Match"] = self._etag
        try:
            session = async_get_clientsession(self.hass)
            async with session.get(
                GEOBOX_BRANDIS_URL,
                headers=headers,
                allow_redirects=False,
                auto_decompress=False,
                params={
                    "where": f"de_id='{GEOBOX_BRANDIS_STATION_ID}'",
                    "outFields": _GEOBOX_OUT_FIELDS,
                    "returnGeometry": "false",
                    "f": "json",
                },
                timeout=ClientTimeout(total=15),
            ) as response:
                if response.status == 304:
                    if self._payload is None:
                        raise GeoBoxDataError(
                            "GeoBox-Antwort 304 ohne Cache"
                        )
                    return parse_geobox_brandis(self._payload)
                response.raise_for_status()
                payload = await async_read_json(
                    response, max_bytes=_MAX_SUPPLEMENTAL_JSON_BYTES
                )
                etag = response.headers.get("ETag")
            parsed = parse_geobox_brandis(payload)
            self._payload = payload
            self._etag = etag
            return parsed
        except (GeoBoxDataError, ValueError) as err:
            raise UpdateFailed(
                f"GeoBox-Station Brandis enthält ungültige Daten: {err}"
            ) from err
