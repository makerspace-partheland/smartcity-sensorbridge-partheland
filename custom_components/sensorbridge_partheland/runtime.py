"""Laufzeitdaten eines SensorBridge-Config-Entries."""

from __future__ import annotations

import asyncio
from collections.abc import Set
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DOMAIN

if TYPE_CHECKING:
    from .config_service import ConfigService
    from .coordinator import SensorBridgeCoordinator


def split_sensor_id(unique_id: str, device_ids: Set[str]) -> tuple[str, str] | None:
    """Trennt die längste passende Messstellenkennung vom Feldnamen."""
    separator = unique_id.rfind("_")
    while separator >= 0:
        device_id = unique_id[:separator]
        if device_id in device_ids:
            return device_id, unique_id[separator + 1:]
        separator = unique_id.rfind("_", 0, separator)
    return None


def entry_settings(entry: ConfigEntry) -> dict[str, Any]:
    """Liest die Auswahl aus den Optionen oder aus einem älteren Eintrag."""
    return {**entry.data, **entry.options}


@dataclass(slots=True)
class AvailabilityLogState:
    """Merkt sich gemeldete Ausfälle auch bei einem erneuten Einrichtungsversuch."""

    broker_unavailable: bool = False
    mqtt_sources: dict[str, str] = field(default_factory=dict)
    unavailable_services: set[str] = field(default_factory=set)


def availability_log_state(hass: HomeAssistant, entry_id: str) -> AvailabilityLogState:
    entries: dict[str, AvailabilityLogState] = hass.data.setdefault(DOMAIN, {}).setdefault(
        "availability_logs", {}
    )
    return entries.setdefault(entry_id, AvailabilityLogState())


def clear_availability_log_state(hass: HomeAssistant, entry_id: str) -> None:
    hass.data.get(DOMAIN, {}).get("availability_logs", {}).pop(entry_id, None)


@dataclass(slots=True)
class SensorBridgeRuntimeData:
    """Bündelt alle Laufzeitobjekte eines Config-Entries."""

    config_service: ConfigService
    coordinator: SensorBridgeCoordinator
    supplemental_coordinators: dict[str, Any]
    pending_supplemental_shutdowns: dict[str, Any] = field(
        default_factory=dict
    )
    pending_supplemental_cleanup_task: asyncio.Task[Any] | None = field(
        default=None,
        repr=False,
    )
    platforms_unloaded: bool = False
    pending_platforms: set[str] = field(default_factory=set)
    coordinator_shutdown: bool = False
    shutdown_lock: asyncio.Lock = field(
        default_factory=asyncio.Lock,
        repr=False,
    )


SensorBridgeConfigEntry = ConfigEntry[SensorBridgeRuntimeData | None]
