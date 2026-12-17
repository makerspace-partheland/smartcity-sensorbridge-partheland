"""Anonymisierte Diagnose des SensorBridge-Eintrags."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from .const import (
    CONF_INCLUDE_DWD_POLLEN,
    CONF_INCLUDE_GEOBOX_BRANDIS,
    CONF_SELECTED_DEVICES,
    CONF_SELECTED_MEDIAN_ENTITIES,
    DWD_POLLEN_SOURCE,
    DWD_PRECIPITATION_STATIONS,
    GEOBOX_BRANDIS_SOURCE,
)
from .runtime import SensorBridgeConfigEntry, SensorBridgeRuntimeData, entry_settings


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: SensorBridgeConfigEntry
) -> dict[str, Any]:
    """Gibt nur technische Zustände und Zähler ohne Quelldaten zurück."""
    settings = entry_settings(entry)
    stations = settings.get(CONF_SELECTED_DEVICES, [])
    medians = settings.get(CONF_SELECTED_MEDIAN_ENTITIES, [])
    runtime: SensorBridgeRuntimeData | None = getattr(entry, "runtime_data", None)
    supplemental = runtime.supplemental_coordinators if runtime else {}
    services = [
        (CONF_INCLUDE_DWD_POLLEN, DWD_POLLEN_SOURCE, "dwd_pollen"),
        *(
            (station["config_key"], station["source"], "dwd_precipitation")
            for station in DWD_PRECIPITATION_STATIONS.values()
        ),
        (CONF_INCLUDE_GEOBOX_BRANDIS, GEOBOX_BRANDIS_SOURCE, "geobox"),
    ]
    result: dict[str, Any] = {
        "config_entry": {"version": entry.version, "state": entry.state.value},
        "station_count": len(stations),
        "median_count": len(medians),
        "supplemental_sources": [
            {
                "type": category,
                "last_update_success": (
                    bool(supplemental[key].last_update_success) if key in supplemental else None
                ),
            }
            for option, key, category in services
            if settings.get(option)
        ],
        "mqtt": None,
    }
    if runtime is None:
        return result

    coordinator = runtime.coordinator
    mqtt = coordinator.mqtt_service
    confirmed_topics: set[str] = set()

    def source_info(source_id: str) -> dict[str, Any]:
        source = coordinator._mqtt_sources.get(source_id)
        device_type = source.device_type if source else None
        status = coordinator.source_status(source_id, device_type)
        confirmed = status != "Offline"
        if source is not None and confirmed:
            confirmed_topics.add(source.topic)
        return {
            "subscription_confirmed": confirmed,
            "status": status or "Unbekannt",
            "inactivity_limit_seconds": coordinator.get_effective_stale_seconds(
                source_id, device_type
            ),
        }

    station_states = [source_info(source_id) for source_id in stations]
    median_states = [source_info(source_id) for source_id in medians]
    result["mqtt"] = {
        "connected": mqtt.is_connected,
        "confirmed_subscriptions": len(confirmed_topics),
        "stations": station_states,
        "medians": median_states,
    }
    return result
