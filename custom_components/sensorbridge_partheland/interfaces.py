"""
Interface-Definitionen für SmartCity SensorBridge Partheland
HA 2025 Compliant mit Protocol-Klassen für Dependency Injection
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Dict, Iterable, List, Optional, Protocol

from homeassistant.components.sensor import SensorDeviceClass


class ConfigServiceProtocol(Protocol):
    """Protocol für Config Service Interface."""

    async def load_config(self) -> Dict[str, Any]:
        """Lädt die Konfiguration asynchron."""
        ...

    async def get_devices(self) -> Dict[str, Any]:
        """Gibt alle verfügbaren Geräte zurück."""
        ...

    async def get_selection_candidates(
        self, existing_ids: Iterable[str] = ()
    ) -> Dict[str, List[Dict[str, Any]]]:
        """Gibt neue Auswahlkandidaten und bestehende Geräte zurück."""
        ...

    async def get_device_by_id(self, device_id: str) -> Optional[Dict[str, Any]]:
        """Gibt Geräteinformationen aus API oder Config Entry zurück."""
        ...

    async def is_catalog_sensor_excluded(
        self, device: dict[str, Any], sensor_name: str
    ) -> bool:
        """Prüft, ob ein Katalogfeld nur technische Geräteinformation enthält."""
        ...

    async def get_canonical_sensor_name(self, field_name: str) -> str:
        """Ordnet ein MQTT-Rohfeld dem API-Feldnamen zu."""
        ...

    async def get_mqtt_config(self) -> Dict[str, Any]:
        """Gibt die MQTT-Konfiguration zurück."""
        ...

    async def get_parsing_config(self) -> Dict[str, Any]:
        """Gibt die Parsing-Konfiguration zurück."""
        ...

    async def get_availability_config(self) -> Dict[str, Any]:
        """Gibt die Verfügbarkeitskonfiguration zurück."""
        ...

    async def get_sensor_categories(self) -> Dict[str, List[str]]:
        """Gibt die Sensor-Kategorien zurück."""
        ...

    async def get_field_mapping(self) -> Dict[str, Any]:
        """Gibt die Feldzuordnung zurück."""
        ...

    async def get_icons(self) -> Dict[str, str]:
        """Gibt die Icon-Zuordnung zurück."""
        ...

    async def get_device_class_mapping(
        self,
    ) -> Dict[str, SensorDeviceClass | None]:
        """Gibt die Home-Assistant-Device-Classes zurück."""
        ...

    async def get_legacy_sensor_names(self, sensor_name: str) -> List[str]:
        """Gibt frühere Feldnamen für einen API-Feldnamen zurück."""
        ...

    async def get_median_entities(self) -> List[Dict[str, Any]]:
        """Gibt alle Median-Entities zurück."""
        ...

    async def get_median_by_id(self, median_id: str) -> Optional[Dict[str, Any]]:
        """Gibt eine spezifische Median-Entity nach ID zurück."""
        ...

    async def validate_config(self) -> bool:
        """Validiert die Konfiguration."""
        ...

    async def get_sensor_names(self) -> Dict[str, str]:
        """Gibt die Sensor-Namen-Übersetzungen zurück."""
        ...

    async def get_device_categories(self) -> Dict[str, str]:
        """Gibt die Geräte-Kategorien-Übersetzungen zurück."""
        ...

    async def get_ui_text(self) -> Dict[str, str]:
        """Gibt die UI-Texte zurück."""
        ...

    async def get_error_messages(self) -> Dict[str, str]:
        """Gibt die Fehlermeldungen zurück."""
        ...


class MQTTServiceProtocol(Protocol):
    """Protocol für MQTT Service Interface."""
    
    async def connect(self) -> bool:
        """Verbindet zum MQTT-Broker."""
        ...
    
    async def async_verify_subscriptions(
        self, expected_topics: list[str], *, require_all: bool = True
    ) -> None:
        """Prüft die Verbindung und die Bestätigung aller geforderten Topics."""
        ...

    async def disconnect(self) -> None:
        """Trennt die MQTT-Verbindung."""
        ...
    
    async def subscribe(
        self, topic: str, callback: Callable[[str, Any], Awaitable[None]]
    ) -> None:
        """Abonniert ein MQTT-Topic."""
        ...

    async def restore_subscriptions(self) -> bool:
        """Stellt alle gewünschten MQTT-Abonnements wieder her."""
        ...
    
    async def unsubscribe(self, topic: str) -> None:
        """Kündigt ein MQTT-Topic-Abonnement."""
        ...
    
    @property
    def is_connected(self) -> bool:
        """Gibt den Verbindungsstatus zurück."""
        ...

    @property
    def subscriptions_ready(self) -> bool:
        """Gibt zurück, ob alle gewünschten Topics abonniert sind."""
        ...

    def is_topic_active(self, topic: str) -> bool:
        """Gibt zurück, ob ein einzelnes Topic derzeit bestätigt ist."""
        ...

    def topic_confirmed_at(self, topic: str) -> float | None:
        """Gibt den ersten bestätigten Zeitpunkt eines weiter vorgemerkten Topics zurück."""
        ...


class ParserServiceProtocol(Protocol):
    """Protocol für Parser Service Interface."""
    
    async def parse_message(self, topic: str, payload: Any) -> Optional[Dict[str, Any]]:
        """Parst eine MQTT-Nachricht."""
        ...
    
    async def validate_message(self, topic: str, payload: Any) -> bool:
        """Validiert eine MQTT-Nachricht."""
        ...
    
    async def get_sensor_data(self, topic: str, payload: Any) -> Optional[Dict[str, Any]]:
        """Extrahiert Sensordaten aus einer Nachricht."""
        ...


class EntityFactoryProtocol(Protocol):
    """Protocol für Entity Factory Interface."""
    
    async def create_sensor_entity(
        self, 
        device_id: str, 
        sensor_name: str, 
        sensor_data: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        """Erstellt eine Sensor-Entity."""
        ...
    
    async def get_device_info(self, device_id: str) -> Optional[Dict[str, Any]]:
        """Gibt Device-Informationen zurück."""
        ...
    
    async def get_sensor_attributes(self, sensor_name: str) -> Dict[str, Any]:
        """Gibt Sensor-Attribute zurück."""
        ...

    async def create_entities_for_device(
        self, device_id: str, sensor_data: Dict[str, Any]
    ) -> List[Dict[str, Any]]:
        """Erstellt Entitätsbeschreibungen für eine Messquelle."""
        ...


class CoordinatorProtocol(Protocol):
    """Protocol für Coordinator Interface."""
    
    async def async_start(self) -> bool:
        """Meldet, ob die MQTT-Verbindungsprüfung beim Start erfolgreich war."""
        ...
    
    async def async_shutdown(self) -> None:
        """Beendet den Coordinator."""
        ...
    
    async def update_sensor_data(self, device_id: str, sensor_data: Dict[str, Any]) -> None:
        """Aktualisiert Sensordaten."""
        ...
    
    @property
    def data(self) -> Dict[str, Any]:
        """Gibt die aktuellen Daten zurück."""
        ...


class ErrorHandlerProtocol(Protocol):
    """Protocol für Error Handler Interface."""
    
    async def handle_error(self, error: Exception, context: str) -> None:
        """Behandelt einen Fehler."""
        ...
    
    async def log_error(self, error: Exception, context: str) -> None:
        """Loggt einen Fehler."""
        ...
    
    async def get_user_friendly_message(self, error: Exception) -> str:
        """Gibt eine benutzerfreundliche Fehlermeldung zurück."""
        ...


# Type Aliases für bessere Lesbarkeit
DeviceConfig = Dict[str, Any]
SensorData = Dict[str, Any]
EntityConfig = Dict[str, Any]
MessagePayload = Any
Topic = str
DeviceID = str
SensorName = str
