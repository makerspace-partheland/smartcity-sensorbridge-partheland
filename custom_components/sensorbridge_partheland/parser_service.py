"""
Parser Service für SmartCity SensorBridge Partheland
HA 2025 Compliant - Reines Message Parsing
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Dict, Optional

from homeassistant.core import HomeAssistant

from .interfaces import ParserServiceProtocol, ConfigServiceProtocol

_LOGGER = logging.getLogger(__name__)


def _sensor_names(value: Any) -> list[str] | None:
    """Liest eine gültige Sensorliste aus Katalog- oder Median-Metadaten."""
    if not isinstance(value, list):
        return None
    return [sensor for sensor in value if isinstance(sensor, str)]


class ParserService(ParserServiceProtocol):
    """HA 2025 Parser Service für reines Message Parsing."""

    def __init__(self, hass: HomeAssistant, config_service: ConfigServiceProtocol) -> None:
        """Initialisiert den Parser Service."""
        self.hass = hass
        self.config_service = config_service
        self._parsing_config: Optional[Dict[str, Any]] = None
        self._field_mapping: Optional[Dict[str, Any]] = None

    async def parse_message(self, topic: str, payload: Any) -> Optional[Dict[str, Any]]:
        """Parst eine MQTT-Nachricht."""
        try:
            if not self._is_valid_topic(topic):
                _LOGGER.debug("Ungültiges Topic-Pattern: %s", topic)
                return None

            data = self._decode_payload(topic, payload)
            if data is None:
                return None

            sensor_data = await self._get_sensor_data(topic, data)
            if not sensor_data:
                return None

            _LOGGER.debug("Message erfolgreich geparst: %s", topic)
            return sensor_data

        except Exception as e:
            _LOGGER.error("Fehler beim Parsen der Message %s: %s", topic, e)
            return None

    async def validate_message(self, topic: str, payload: Any) -> bool:
        """Validiert eine MQTT-Nachricht."""
        if not self._is_valid_topic(topic):
            _LOGGER.debug("Ungültiges Topic-Pattern: %s", topic)
            return False
        return self._decode_payload(topic, payload) is not None

    async def get_sensor_data(self, topic: str, payload: Any) -> Optional[Dict[str, Any]]:
        """Extrahiert Sensordaten aus einer Nachricht."""
        data = self._decode_payload(topic, payload)
        if data is None:
            return None
        return await self._get_sensor_data(topic, data)

    def _decode_payload(
        self, topic: str, payload: Any
    ) -> Optional[Dict[str, Any]]:
        """Dekodiert und parst eine MQTT-Nutzlast genau einmal."""
        try:
            if not payload:
                _LOGGER.debug("Leere Payload für Topic %s", topic)
                return None
            if isinstance(payload, bytes):
                try:
                    payload_str = payload.decode("utf-8")
                except UnicodeDecodeError:
                    _LOGGER.debug("Ungültige UTF-8 Payload für Topic %s", topic)
                    return None
            elif isinstance(payload, str):
                payload_str = payload
            else:
                _LOGGER.debug(
                    "Ungültiger Payload-Typ für Topic %s: %s",
                    topic,
                    type(payload),
                )
                return None

            data = json.loads(payload_str)
            if not isinstance(data, dict):
                _LOGGER.debug("JSON-Objekt für Topic %s erwartet", topic)
                return None
            return data
        except json.JSONDecodeError:
            _LOGGER.debug("Ungültiges JSON für Topic %s", topic)
            return None
        except Exception as e:
            _LOGGER.error("Fehler beim Dekodieren der Sensordaten: %s", e)
            return None

    async def _get_sensor_data(
        self, topic: str, data: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        """Extrahiert Sensordaten aus einem bereits geparsten JSON-Objekt."""
        try:
            # Parsing-Konfiguration laden
            if self._parsing_config is None:
                self._parsing_config = await self.config_service.get_parsing_config()
            parsing_config = self._parsing_config

            # Topic-Typ bestimmen
            topic_type = self._get_topic_type(topic)

            # Je nach Topic-Typ parsen
            if topic_type == "sensebox":
                return await self._parse_sensebox_message(
                    topic, data, parsing_config
                )
            elif topic_type == "specialized_sensors":
                return await self._parse_specialized_message(
                    topic, data, parsing_config
                )
            else:
                _LOGGER.debug("Unbekannter Topic-Typ: %s", topic_type)
                return None

        except Exception as e:
            _LOGGER.error("Fehler beim Extrahieren der Sensordaten: %s", e)
            return None

    async def _parse_sensebox_message(
        self,
        topic: str,
        data: Dict[str, Any],
        parsing_config: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        """Parst senseBox-Nachrichten."""
        try:
            # Device-ID aus Topic extrahieren
            device_id = self._extract_device_id_from_topic(topic)
            if not device_id:
                return None

            # Median-Erkennung
            sensebox_config = parsing_config.get("sensebox")
            if not isinstance(sensebox_config, dict):
                return None
            median_detection = sensebox_config.get("median_detection", {})
            if not isinstance(median_detection, dict):
                median_detection = {}
            is_median = self._is_median_topic(topic, median_detection)

            # Bei Median-Topics wird als "device_id" der Standortname extrahiert
            # (z. B. senseBox:home/median/Naunhof -> "Naunhof"). Für die
            # interne Zuordnung und Entity-Matches mappen wir auf die
            # konfigurierte Median-ID (z. B. "median_Naunhof"), sofern vorhanden.
            if is_median:
                device_id = await self._map_median_location_to_id(device_id)

            # Fields-Pfad bestimmen - für Median-Topics direkt im Root-Level
            if is_median:
                fields = data  # Median-Topics haben keine fields-Struktur
            else:
                fields_path = sensebox_config.get("data_path", "fields")
                if not isinstance(fields_path, str):
                    return None
                fields = data.get(fields_path, {})
            if not isinstance(fields, dict) or not fields:
                _LOGGER.debug("Keine Fields in senseBox-Nachricht gefunden")
                return None

            # Konfigurierte Sensoren für dieses Gerät laden
            configured_sensors = await self._get_configured_sensors_for_device(
                device_id, is_median, device_type="sensebox"
            )
            if not configured_sensors:
                return None

            # Median-Felder bleiben unverändert. Gerätefelder werden auf die
            # kanonischen Feldnamen des API-Katalogs abgebildet.
            sensor_data = {}
            for field_name, field_value in fields.items():
                if not isinstance(field_name, str) or not isinstance(
                    field_value, (int, float)
                ):
                    continue
                sensor_name = (
                    field_name
                    if is_median
                    else await self.config_service.get_canonical_sensor_name(field_name)
                )
                if sensor_name not in configured_sensors:
                    continue
                converted_value = await self._apply_unit_conversion(
                    sensor_name, field_value
                )
                sensor_data[sensor_name] = converted_value

            if not sensor_data:
                return None

            return {
                "device_id": device_id,
                "device_type": "sensebox",
                "topic": topic,
                "sensor_data": sensor_data,
                "is_median": is_median
            }

        except Exception as e:
            _LOGGER.error("Fehler beim Parsen der senseBox-Nachricht: %s", e)
            return None

    async def _get_configured_sensors_for_device(
        self,
        device_id: str,
        is_median: bool,
        device_type: Optional[str] = None,
    ) -> Optional[list[str]]:
        """Lädt die konfigurierten Sensoren für ein Gerät.

        device_id: Bei normalen Topics ist das die Geräte-ID aus dem Topic.
                   Bei Median-Topics ist das der Standort-Name (z. B. "Brandis").

        device_type: Erwartete Werte "sensebox" oder "specialized"; None für auto.
        """
        try:
            if is_median:
                # Median-Entities über den ConfigService beziehen (HA 2025 konforme Struktur)
                median_entities = await self.config_service.get_median_entities()

                # Unterstütze sowohl Standortnamen (z. B. "Naunhof") als auch
                # Median-IDs (z. B. "median_Naunhof").
                for median_entity in median_entities:
                    if not isinstance(median_entity, dict):
                        continue
                    location = median_entity.get("location")
                    topic_pattern = median_entity.get("topic_pattern", "")
                    median_id = median_entity.get("id")

                    # Direkter ID-Match
                    if median_id == device_id:
                        return _sensor_names(median_entity.get("sensors"))

                    # Match nach Location (senseBox:home/median/<Location>)
                    if location == device_id:
                        return _sensor_names(median_entity.get("sensors"))

                    # Wenn device_id wie "median_<Location>" aussieht, Location extrahieren
                    if isinstance(device_id, str) and device_id.startswith("median_"):
                        loc_from_id = device_id[len("median_"):]
                        if location == loc_from_id:
                            return _sensor_names(median_entity.get("sensors"))

                    # Fallback: Ende des Topic-Patterns muss mit /<device_id> übereinstimmen
                    if isinstance(
                        topic_pattern, str
                    ) and topic_pattern.endswith(f"/{device_id}"):
                        return _sensor_names(median_entity.get("sensors"))

                return None

            device = await self.config_service.get_device_by_id(device_id)
            if not device:
                return None
            return _sensor_names(device.get("sensors"))

        except Exception as e:
            _LOGGER.error("Fehler beim Laden der konfigurierten Sensoren für Gerät %s: %s", device_id, e)
            return None

    async def _parse_specialized_message(
        self,
        topic: str,
        data: Dict[str, Any],
        parsing_config: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        """Parst spezialisierte Sensor-Nachrichten."""
        try:
            # Device-ID aus Topic extrahieren
            device_id = self._extract_device_id_from_topic(topic)
            if not device_id:
                return None

            # Fields-Pfad bestimmen – ausschließlich "fields" (bzw. konfigurierbarer Pfad)
            specialized_config = parsing_config.get("specialized_sensors")
            if not isinstance(specialized_config, dict):
                return None
            fields_path = specialized_config.get("data_path", "fields")
            if not isinstance(fields_path, str):
                return None
            fields = data.get(fields_path, {})
            if not isinstance(fields, dict) or not fields:
                _LOGGER.debug("Keine Fields in spezialisierter Nachricht gefunden")
                return None

            # RSSI-Only-Filter
            ignore_rssi_only = specialized_config.get("ignore_rssi_only", True)
            if ignore_rssi_only and self._is_rssi_only_message(fields):
                _LOGGER.debug("RSSI-Only-Nachricht ignoriert")
                return None

            # Konfigurierte Sensoren für dieses Gerät laden
            configured_sensors = await self._get_configured_sensors_for_device(
                device_id, False, device_type="specialized"
            )
            if not configured_sensors:
                return None

            # MQTT-Rohfelder auf API-Feldnamen normalisieren.
            sensor_data = {}
            for field_name, field_value in fields.items():
                if not isinstance(field_name, str) or not isinstance(
                    field_value, (int, float)
                ):
                    continue
                sensor_name = await self.config_service.get_canonical_sensor_name(
                    field_name
                )
                if sensor_name not in configured_sensors:
                    continue
                converted_value = await self._apply_unit_conversion(
                    sensor_name, field_value
                )
                sensor_data[sensor_name] = converted_value

            if not sensor_data:
                return None

            return {
                "device_id": device_id,
                "device_type": "specialized",
                "topic": topic,
                "sensor_data": sensor_data,
                "is_median": False
            }

        except Exception as e:
            _LOGGER.error("Fehler beim Parsen der spezialisierten Nachricht: %s", e)
            return None

    def _is_valid_topic(self, topic: str) -> bool:
        """Prüft ob das Topic einem gültigen Pattern entspricht."""
        valid_patterns = [
            r"^senseBox:home/[^/]+$",  # senseBox:home/DeviceID
            r"^senseBox:home/median/[^/]+$",  # senseBox:home/median/Location
            r"^sensoren/[^/]+$",  # sensoren/DeviceID
        ]

        for pattern in valid_patterns:
            if re.match(pattern, topic):
                return True

        return False

    def _get_topic_type(self, topic: str) -> str:
        """Bestimmt den Topic-Typ."""
        if topic.startswith("senseBox:home"):
            return "sensebox"
        elif topic.startswith("sensoren"):
            return "specialized_sensors"
        else:
            return "unknown"

    def _extract_device_id_from_topic(self, topic: str) -> Optional[str]:
        """Extrahiert die Device-ID aus dem Topic."""
        # senseBox:home/DeviceID bzw. senseBox:home/median/Location
        if topic.startswith("senseBox:home/"):
            return topic.split("/")[-1]

        # sensoren/DeviceID -> DeviceID
        elif topic.startswith("sensoren/"):
            return topic.split("/")[-1]

        return None

    def _is_median_topic(self, topic: str, median_detection: Dict[str, Any]) -> bool:
        """Prüft ob es sich um ein Median-Topic handelt."""
        topic_pattern = median_detection.get("topic_pattern", "senseBox:home/median")
        return topic.startswith(topic_pattern)

    async def _map_median_location_to_id(self, location_or_id: str) -> str:
        """Mappt einen Median-Standortnamen auf die konfigurierte Median-ID.

        Falls bereits eine Median-ID übergeben wurde oder keine Konfiguration
        gefunden wird, wird der Eingabewert zurückgegeben.
        """
        try:
            median_entities = await self.config_service.get_median_entities()

            for entity in median_entities:
                if not isinstance(entity, dict):
                    continue
                if (
                    entity.get("id") == location_or_id
                    or entity.get("location") == location_or_id
                ):
                    entity_id = entity.get("id")
                    return (
                        entity_id
                        if isinstance(entity_id, str)
                        else location_or_id
                    )
        except Exception:
            pass
        return location_or_id

    def _is_rssi_only_message(self, fields: Dict[str, Any]) -> bool:
        """Prüft ob es sich um eine RSSI-Only-Nachricht handelt."""
        # Nur RSSI-Felder vorhanden
        names = [field for field in fields if isinstance(field, str)]
        rssi_fields = [field for field in names if "rssi" in field.lower()]
        non_rssi_fields = [
            field for field in names if "rssi" not in field.lower()
        ]

        return len(rssi_fields) > 0 and len(non_rssi_fields) == 0

    async def _apply_unit_conversion(self, field_name: str, field_value: float) -> float:
        """Wendet Einheitenkonvertierung auf einen Feldwert an, falls konfiguriert."""
        try:
            # Hauptkonfiguration laden
            config = await self.config_service.load_config()

            # Einheitenkonvertierungen aus der Konfiguration laden
            field_mapping = config.get("field_mapping")
            if not isinstance(field_mapping, dict):
                return field_value
            unit_conversions = field_mapping.get("unit_conversions")
            if not isinstance(unit_conversions, dict):
                return field_value

            # Prüfen ob für dieses Feld eine Konvertierung konfiguriert ist
            if field_name in unit_conversions:
                conversion_config = unit_conversions[field_name]
                if not isinstance(conversion_config, dict):
                    return field_value
                conversion_factor = conversion_config.get("conversion_factor", 1.0)
                if not isinstance(conversion_factor, (int, float)):
                    return field_value
                from_unit = conversion_config.get("from_unit", "")
                to_unit = conversion_config.get("to_unit", "")

                # Konvertierung anwenden
                converted_value = field_value * conversion_factor

                _LOGGER.debug(
                    "Einheitenkonvertierung für %s: %.2f %s -> %.2f %s (Faktor: %.3f)",
                    field_name, field_value, from_unit, converted_value, to_unit, conversion_factor
                )

                return converted_value

            # Keine Konvertierung konfiguriert, Originalwert zurückgeben
            return field_value

        except Exception as e:
            _LOGGER.error("Fehler bei der Einheitenkonvertierung für %s: %s", field_name, e)
            return field_value
