"""
Translation Helper für SmartCity SensorBridge Partheland
HA 2025 Compliant - Native Übersetzungsfunktionen
"""

from __future__ import annotations

import logging
import re
from typing import Dict, Optional, Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.translation import async_get_translations

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
_TRANSLATION_KEY = re.compile(r"[a-z0-9](?:[a-z0-9_]*[a-z0-9])?")


def sensor_translation_key(sensor_name: str) -> str:
    """Map old sensor fields to valid Home Assistant translation keys."""
    if _TRANSLATION_KEY.fullmatch(sensor_name):
        return sensor_name
    legacy_name = re.sub(r"[^a-z0-9_]+", "_", sensor_name.lower()).strip("_")
    return f"legacy_{legacy_name or 'sensor'}"


def sensor_names_from_translations(translations: dict[str, str]) -> dict[str, str]:
    """Liest die Sensornamen aus den Übersetzungsschlüsseln von Home Assistant."""
    prefix = f"component.{DOMAIN}.entity.sensor."
    return {
        key.removeprefix(prefix).removesuffix(".name"): name
        for key, name in translations.items()
        if key.startswith(prefix) and key.endswith(".name")
    }


class TranslationHelper:
    """HA 2025 Translation Helper für native Übersetzungsfunktionen."""
    
    def __init__(self, hass: HomeAssistant) -> None:
        """Initialisiert den Translation Helper."""
        self.hass = hass
    
    async def get_sensor_names(self) -> Dict[str, str]:
        """Gibt die Sensor-Namen-Übersetzungen zurück (Legacy-Support)."""
        try:
            translations = await async_get_translations(
                self.hass, self.hass.config.language, "entity", [DOMAIN]
            )

            sensor_names: Dict[str, str] = {}

            # HA kann verschachtelte oder flache Schlüssel liefern
            entity_translations = translations.get("entity")
            if isinstance(entity_translations, dict):
                sensor_translations = entity_translations.get("sensor", {})
                for sensor_key, sensor_data in sensor_translations.items():
                    if isinstance(sensor_data, dict) and "name" in sensor_data:
                        sensor_names[sensor_key] = sensor_data["name"]
            else:
                for key, value in translations.items():
                    if "entity.sensor." in key and key.endswith(".name"):
                        key_part = key.split("entity.sensor.", 1)[1]
                        sensor_key = key_part.rsplit(".name", 1)[0]
                        sensor_names[sensor_key] = value

            _LOGGER.debug(
                "Sensor-Namen aus HA 2025 Übersetzungen geladen: %s", sensor_names
            )
            return sensor_names
            
        except Exception as e:
            _LOGGER.warning("Fehler beim Laden der Sensor-Namen-Übersetzungen: %s", e)
            return {}
    
    async def _get_common_text(self, section: str) -> Dict[str, str]:
        """Read a group of shared strings from Home Assistant's translation cache."""
        try:
            translations = await async_get_translations(
                self.hass, self.hass.config.language, "common", [DOMAIN]
            )
        except Exception as err:
            _LOGGER.warning("Die Übersetzungen konnten nicht geladen werden: %s", err)
            return {}

        prefix = f"component.{DOMAIN}.common.{section}_"
        return {
            key.removeprefix(prefix): value
            for key, value in translations.items()
            if key.startswith(prefix)
        }

    async def get_device_categories(self) -> Dict[str, str]:
        """Gibt die übersetzten Gerätekategorien zurück."""
        return await self._get_common_text("device_category")

    async def get_ui_text(self) -> Dict[str, str]:
        """Gibt die Texte zum Zählen der Sensoren zurück."""
        return await self._get_common_text("ui")

    async def get_error_messages(self) -> Dict[str, str]:
        """Gibt die übersetzten Fehlermeldungen zurück."""
        return await self._get_common_text("error")

    async def get_state_text(self) -> Dict[str, str]:
        """Gibt die übersetzten Zustände zurück."""
        return await self._get_common_text("state")

    def format_field_name(self, field_name: str, sensor_names: Optional[Dict[str, str]] = None) -> str:
        """Gibt den übersetzten Namen des Sensors zurück."""
        if sensor_names:
            return sensor_names.get(sensor_translation_key(field_name), field_name)
        
        # Fallback: Verwende den ursprünglichen Feldnamen
        return field_name
    
    def format_device_category(self, category: str, device_categories: Optional[Dict[str, str]] = None) -> str:
        """Gibt den übersetzten Namen der Gerätekategorie zurück."""
        if device_categories:
            return device_categories.get(category.lower(), category)
        
        # Fallback: Verwende den ursprünglichen Kategorienamen
        return category
    
    async def debug_translations(self) -> Dict[str, Any]:
        """Debug-Methode um alle verfügbaren Übersetzungen zu überprüfen."""
        try:
            debug_info = {}
            
            # Entity-Übersetzungen laden
            entity_translations = await async_get_translations(
                self.hass, self.hass.config.language, "entity", [DOMAIN]
            )
            debug_info["entity_translations"] = entity_translations
            
            # Config-Übersetzungen laden
            config_translations = await async_get_translations(
                self.hass, self.hass.config.language, "config", [DOMAIN]
            )
            debug_info["config_translations"] = config_translations
            
            # State-Übersetzungen laden
            state_translations = await self.get_state_text()
            debug_info["state_translations"] = state_translations
            
            debug_info["sensor_names"] = sensor_names_from_translations(entity_translations)

            _LOGGER.info("Translation Debug Info: %s", debug_info)
            return debug_info
            
        except Exception as e:
            _LOGGER.error("Fehler beim Debug der Übersetzungen: %s", e)
            return {"error": str(e)} 