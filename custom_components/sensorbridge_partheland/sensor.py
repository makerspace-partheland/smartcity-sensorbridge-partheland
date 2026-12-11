"""
Sensor-Entities für SmartCity SensorBridge Partheland
HA 2025 Compliant - Sensor-Entity-Implementierung
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import logging
import time
from typing import Any, Dict, Optional, override

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.typing import StateType
from homeassistant.util import slugify

from .api_client import DeviceCatalogError
from .const import (
    CONF_DEVICE_METADATA,
    CONF_SELECTED_DEVICES,
    DOMAIN,
    DWD_POLLEN_SOURCE,
    DWD_PRECIPITATION_STATIONS,
    GEOBOX_BRANDIS_SOURCE,
    MANUFACTURER,
)
from .coordinator import SensorBridgeCoordinator
from .interfaces import ConfigServiceProtocol
from .runtime import SensorBridgeConfigEntry, entry_settings
from .translation_helper import sensor_translation_key

_LOGGER = logging.getLogger(__name__)
_CATALOG_REFRESH_INTERVAL = timedelta(minutes=15)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SensorBridgeConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up SensorBridge sensors from a config entry."""
    _LOGGER.debug("Setting up SensorBridge sensors")

    runtime = entry.runtime_data
    if runtime is None:
        raise RuntimeError("SensorBridge-Laufzeitdaten fehlen")
    coordinator = runtime.coordinator
    config_service = runtime.config_service

    entities: list[SensorEntity] = []

    settings = entry_settings(entry)
    selected_devices = tuple(settings.get(CONF_SELECTED_DEVICES, []))
    for device_id in selected_devices:
        try:
            device_entities = await create_device_entities(
                coordinator, device_id, config_service
            )
            entities.extend(device_entities)
        except Exception as err:
            _LOGGER.error(
                "Error setting up sensor entities for device %s: %s",
                device_id,
                err,
            )

    selected_median_entities = settings.get(
        "selected_median_entities", []
    )
    for median_id in selected_median_entities:
        try:
            median_entities = await create_median_entities(
                coordinator, median_id, config_service
            )
            entities.extend(median_entities)
        except Exception as err:
            _LOGGER.error(
                "Error setting up median entities for %s: %s",
                median_id,
                err,
            )

    supplemental_coordinators = runtime.supplemental_coordinators
    pollen_coordinator = supplemental_coordinators.get(DWD_POLLEN_SOURCE)
    if pollen_coordinator is not None:
        try:
            from .pollen import create_pollen_entities

            entities.extend(create_pollen_entities(pollen_coordinator))
        except Exception as err:
            _LOGGER.error("Error setting up pollen entities: %s", err)

    for station in DWD_PRECIPITATION_STATIONS.values():
        precipitation_coordinator = supplemental_coordinators.get(
            station["source"]
        )
        if precipitation_coordinator is None:
            continue
        try:
            from .precipitation import create_precipitation_entities

            entities.extend(
                create_precipitation_entities(precipitation_coordinator)
            )
        except Exception as err:
            _LOGGER.error(
                "Error setting up precipitation entities for %s: %s",
                station["source"],
                err,
            )

    geobox_coordinator = supplemental_coordinators.get(GEOBOX_BRANDIS_SOURCE)
    if geobox_coordinator is not None:
        try:
            from .geobox import create_geobox_entities

            entities.extend(create_geobox_entities(geobox_coordinator))
        except Exception as err:
            _LOGGER.error("Error setting up GeoBox entities: %s", err)

    _LOGGER.info("Created %d sensor entities", len(entities))
    await _async_remove_excluded_sensor_entities(
        hass, entry, selected_devices, config_service
    )
    async_add_entities(entities)

    if not selected_devices:
        return

    added_ids = {
        unique_id
        for entity in entities
        if isinstance(entity, SensorEntity)
        and (unique_id := entity.unique_id) is not None
    }
    catalog_task: asyncio.Task[None] | None = None

    def _active_selection() -> list[str]:
        current = set(entry_settings(entry).get(CONF_SELECTED_DEVICES, []))
        return [device_id for device_id in selected_devices if device_id in current]

    def _platform_active() -> bool:
        return (
            entry.state is ConfigEntryState.LOADED
            and getattr(entry, "runtime_data", None) is runtime
        )

    async def _async_refresh_sensors() -> None:
        if not (active_devices := _active_selection()):
            return
        # Messfelder des letzten Stands bleiben bei lückenhaften Antworten erhalten.
        await config_service.snapshot_devices(active_devices)
        if not _platform_active():
            return
        try:
            await config_service.async_get_catalog(force_refresh=True)
        except DeviceCatalogError as err:
            _LOGGER.debug("Messquellenkatalog konnte nicht aktualisiert werden: %s", err)
            return

        if not _platform_active():
            return
        metadata = await config_service.snapshot_devices(_active_selection())
        discovered_devices = {}
        for device_id in metadata:
            if not _platform_active():
                return
            if device_id not in _active_selection():
                continue
            new_entities: dict[str, SensorBridgeSensor] = {}
            for entity in await create_device_entities(
                coordinator, device_id, config_service
            ):
                unique_id = entity.unique_id
                if unique_id is not None and unique_id not in added_ids:
                    new_entities.setdefault(unique_id, entity)
            if not _platform_active():
                return
            if new_entities and device_id in _active_selection():
                async_add_entities(list(new_entities.values()))
                added_ids.update(new_entities)
                discovered_devices[device_id] = metadata[device_id]

        if discovered_devices:
            saved = entry.data.get(CONF_DEVICE_METADATA)
            hass.config_entries.async_update_entry(
                entry,
                data={
                    **entry.data,
                    CONF_DEVICE_METADATA: {
                        **(saved if isinstance(saved, dict) else {}),
                        **{
                            device_id: discovered_devices[device_id]
                            for device_id in _active_selection()
                            if device_id in discovered_devices
                        },
                    },
                },
            )

    @callback
    def _async_schedule_catalog_refresh(_now: datetime) -> None:
        nonlocal catalog_task
        if _platform_active() and (catalog_task is None or catalog_task.done()):
            catalog_task = entry.async_create_background_task(
                hass,
                _async_refresh_sensors(),
                "SensorBridge-Messquellenkatalog aktualisieren",
                eager_start=False,
            )

    cancel_interval = async_track_time_interval(
        hass,
        _async_schedule_catalog_refresh,
        _CATALOG_REFRESH_INTERVAL,
        cancel_on_shutdown=True,
    )

    @callback
    def _async_stop_catalog_refresh() -> None:
        cancel_interval()
        if catalog_task is not None:
            catalog_task.cancel()

    entry.async_on_unload(_async_stop_catalog_refresh)


async def create_device_entities(
    coordinator: SensorBridgeCoordinator,
    device_id: str,
    config_service: ConfigServiceProtocol,
) -> list[SensorBridgeSensor]:
    """Erstellt Entities für ein einzelnes Gerät."""
    entities: list[SensorBridgeSensor] = []

    try:
        # Device-Info laden
        device_info = await config_service.get_device_by_id(device_id)
        if not device_info:
            _LOGGER.warning("Device info not found for %s", device_id)
            return entities

        # Sensoren des Geräts
        raw_sensors = device_info.get("sensors", [])
        sensors = [sensor for sensor in raw_sensors if isinstance(sensor, str)]

        raw_device_type = device_info.get("type", "")
        device_type = (
            raw_device_type.lower() if isinstance(raw_device_type, str) else ""
        )
        raw_device_name = device_info.get("name")
        device_name = (
            raw_device_name if isinstance(raw_device_name, str) else device_id
        )
        attrs: dict[str, Any] = {
            "device_id": device_id,
            "device_name": device_name,
            "device_type": device_info.get("type", ""),
            "topic_pattern": device_info.get("topic_pattern"),
            "sensors": sensors,
            "sensors_count": len(sensors),
        }
        latitude = device_info.get("latitude")
        longitude = device_info.get("longitude")
        if (
            isinstance(latitude, (int, float))
            and not isinstance(latitude, bool)
            and isinstance(longitude, (int, float))
            and not isinstance(longitude, bool)
            and -90 <= latitude <= 90
            and -180 <= longitude <= 180
        ):
            attrs.update(latitude=latitude, longitude=longitude)
        for attribute, source_key in (
            ("api_id", "api_id"),
            ("api_type", "api_type"),
            ("status", "status"),
            ("catalog_last_seen", "last_seen"),
            ("operational_status", "operationalstatus"),
            ("active", "active"),
            ("location_type", "location_type"),
        ):
            value = device_info.get(source_key)
            if value is not None and value != "":
                attrs[attribute] = value
        urls = device_info.get("external_urls")
        if not isinstance(urls, dict):
            urls = {}
        for attribute, key in (
            ("makerspace_url", "makerspace"),
            ("open_sense_map_url", "openSenseMap"),
        ):
            if urls.get(key):
                attrs[attribute] = urls[key]
        meta_entity = SensorBridgeSensor(coordinator, {
            "device_id": device_id,
            "device_name": device_name,
            "sensor_type": "__device_meta",
            "attributes": attrs,
            "external_urls": urls,
        }, config_service)
        meta_entity._attr_entity_category = EntityCategory.DIAGNOSTIC
        meta_entity._attr_icon = {
            "sensebox": "mdi:memory", "median": "mdi:chart-box-outline",
            "waterlevel": "mdi:waves", "temperature": "mdi:thermometer",
        }.get(device_type, "mdi:sensor")
        entities.append(meta_entity)

        # 2) Sensor-Reihenfolge pro Typ: wichtigstes zuerst
        if device_type == "waterlevel":
            if "water_level" in sensors:
                sensors = ["water_level"] + [s for s in sensors if s != "water_level"]
        elif device_type == "temperature":
            priority = ["LuftTemp", "TempC1", "TempC2", "WasserTemp", "WasserTemp_1", "WasserTemp_2"]
            sensors = sorted(sensors, key=lambda s: (s not in priority, priority.index(s) if s in priority else 999))

        for sensor_name in sensors:
            unique_id = await _resolve_sensor_unique_id(
                coordinator.hass, device_id, sensor_name, config_service
            )
            entity_data = {
                "device_id": device_id,
                "sensor_type": sensor_name,
                "unique_id": unique_id,
                "device_name": device_info.get("name", device_id),
                "external_urls": device_info.get("external_urls", {}),
                "attributes": {
                    "device_id": device_id,
                    "device_name": device_info.get("name", device_id),
                    "sensor_type": sensor_name,
                    "device_type": device_info.get("type", "unknown"),
                },
            }

            entity = SensorBridgeSensor(
                coordinator, entity_data, config_service
            )
            entities.append(entity)

        return entities

    except Exception as e:
        _LOGGER.error(
            "Error creating device entities for %s: %s", device_id, e
        )
        return entities


async def _async_remove_excluded_sensor_entities(
    hass: HomeAssistant,
    entry: SensorBridgeConfigEntry,
    selected_devices: tuple[str, ...],
    config_service: ConfigServiceProtocol,
) -> None:
    """Entfernt früher angelegte technische Katalogfelder aus der Registry."""
    registry = er.async_get(hass)
    try:
        devices = {
            device_id: await config_service.get_device_by_id(device_id)
            for device_id in selected_devices
        }
    except Exception as err:
        _LOGGER.debug("Katalogfelder konnten nicht aufgeräumt werden: %s", err)
        return

    for registry_entry in er.async_entries_for_config_entry(
        registry, entry.entry_id
    ):
        if (
            registry_entry.domain != "sensor"
            or registry_entry.platform != DOMAIN
        ):
            continue
        for device_id in sorted(devices, key=len, reverse=True):
            device = devices[device_id]
            if not device:
                continue
            prefix = f"{device_id}_"
            if not registry_entry.unique_id.startswith(prefix):
                continue
            sensor_name = registry_entry.unique_id.removeprefix(prefix)
            if await config_service.is_catalog_sensor_excluded(
                device, sensor_name
            ):
                registry.async_remove(registry_entry.entity_id)
            break


async def create_median_entities(
    coordinator: SensorBridgeCoordinator,
    median_id: str,
    config_service: ConfigServiceProtocol,
) -> list[SensorBridgeSensor]:
    """Erstellt Entities für Median-Daten."""
    entities: list[SensorBridgeSensor] = []

    try:
        # Median-Info laden
        median_info = await config_service.get_median_by_id(median_id)
        if not median_info:
            _LOGGER.warning("Median info not found for %s", median_id)
            return entities

        # Sensoren des Medians
        raw_sensors = median_info.get("sensors", [])
        sensors = [sensor for sensor in raw_sensors if isinstance(sensor, str)]

        # Meta-Entity (Diagnose) anlegen, damit Geräte-Icon/Status klar ist
        meta_entity_data = {
            "device_id": median_id,
            "sensor_type": "__device_meta",
            "device_name": median_info.get("name", median_id),
            "attributes": {
                "device_id": median_id,
                "device_name": median_info.get("name", median_id),
                "device_type": "median",
                "location": median_info.get("location", ""),
                "sensors": sensors,
                "sensors_count": len(sensors),
            },
        }
        meta_entity = SensorBridgeSensor(coordinator, meta_entity_data, config_service)
        meta_entity._attr_icon = "mdi:chart-box-outline"
        meta_entity._attr_entity_category = EntityCategory.DIAGNOSTIC
        entities.append(meta_entity)

        for sensor_name in sensors:
            entity_data = {
                "device_id": median_id,
                "sensor_type": sensor_name,
                "device_name": median_info.get("name", median_id),
                "attributes": {
                    "device_id": median_id,
                    "device_name": median_info.get("name", median_id),
                    "sensor_type": sensor_name,
                    "device_type": "median",
                    "location": median_info.get("location", ""),
                },
            }

            entity = SensorBridgeSensor(
                coordinator, entity_data, config_service
            )
            entities.append(entity)

        return entities

    except Exception as e:
        _LOGGER.error(
            "Error creating median entities for %s: %s", median_id, e
        )
        return entities


async def _resolve_sensor_unique_id(
    hass: HomeAssistant,
    device_id: str,
    sensor_name: str,
    config_service: ConfigServiceProtocol,
) -> str:
    """Behält eine bereits registrierte Unique-ID trotz Feldumbenennung bei."""
    registry = er.async_get(hass)
    canonical_unique_id = f"{device_id}_{sensor_name}"
    candidates = [canonical_unique_id]
    for legacy_name in await config_service.get_legacy_sensor_names(sensor_name):
        legacy_unique_id = f"{device_id}_{legacy_name}"
        if legacy_unique_id not in candidates:
            candidates.append(legacy_unique_id)

    for unique_id in candidates:
        if registry.async_get_entity_id("sensor", DOMAIN, unique_id):
            return unique_id
    return canonical_unique_id


class SensorBridgeSensor(SensorEntity):
    """SensorBridge Sensor Entity."""

    _attr_should_poll = False

    def __init__(
        self,
        coordinator: SensorBridgeCoordinator,
        entity_data: Dict[str, Any],
        config_service: ConfigServiceProtocol,
    ) -> None:
        """Initialize the sensor."""
        self.coordinator = coordinator
        self.entity_data = entity_data
        self.config_service = config_service

        # Entity-Attribute setzen
        device_id = entity_data.get("device_id", "")
        sensor_name = entity_data.get("sensor_type", "")

        self._attr_unique_id = entity_data.get(
            "unique_id", f"{device_id}_{sensor_name}"
        )

        self._attr_translation_key = sensor_translation_key(sensor_name)

        device_name = entity_data.get("device_name", device_id)

        # Mit `has_entity_name=True` stellt Home Assistant den Gerätenamen
        # automatisch voran. Der Vorschlag enthält deshalb nur den Sensornamen.
        object_id = slugify(sensor_name)
        self._suggested_object_id = object_id

        self._attr_has_entity_name = True

        # Sensor-Attribute asynchron laden
        self._attr_device_class = None
        self._attr_native_unit_of_measurement = None
        self._attr_icon = "mdi:sensor"

        # State-Class bestimmen
        if sensor_name == "__device_meta":
            # Meta-Entity liefert textuellen Status (online/stale/offline)
            self._attr_state_class = None
        else:
            self._attr_state_class = SensorStateClass.MEASUREMENT

        # Device-Info setzen (ohne via_device)
        external_urls = entity_data.get("external_urls", {})
        makerspace_url = external_urls.get("makerspace")
        opensensemap_url = external_urls.get("openSenseMap")

        configuration_url = makerspace_url or opensensemap_url

        device_info_kwargs: Dict[str, Any] = {
            "identifiers": {(DOMAIN, device_id)},
            "name": device_name,
            "manufacturer": MANUFACTURER,
            "model": device_id,
        }

        if configuration_url:
            device_info_kwargs["configuration_url"] = configuration_url

        self._attr_device_info = DeviceInfo(**device_info_kwargs)

        _LOGGER.info("=== SENSOR CREATION DEBUG ===")
        _LOGGER.info("Created sensor: %s", self._attr_unique_id)
        _LOGGER.info("suggested_object_id: %s | entity_id(now): %s", object_id, getattr(self, "entity_id", None))
        _LOGGER.info("translation_key: %s", self._attr_translation_key)
        _LOGGER.info("has_entity_name: %s", self._attr_has_entity_name)
        _LOGGER.info("device_name: %s", device_name)
        _LOGGER.info("sensor_name: %s", sensor_name)

        # Debug-Translation-Test nicht automatisch ausführen

    @property
    @override
    def suggested_object_id(self) -> str | None:
        """Return the stable source-field-based object ID."""
        return self._suggested_object_id

    async def async_added_to_hass(self) -> None:
        """Wird aufgerufen wenn Entity zu Home Assistant hinzugefügt wird."""
        await super().async_added_to_hass()

        # Hass-Referenz setzen
        self.hass = self.coordinator.hass
        # Kein automatischer Translation-Test (reduziert Log-Lärm)

        # Sensor-Attribute laden
        await self._load_sensor_attributes()

        # Repräsentative HA-Entity dem Coordinator melden (für Logbuch-Zuordnung)
        try:
            device_id = self.entity_data.get("device_id")
            if device_id and hasattr(self.coordinator, "register_ha_entity_for_device"):
                self.coordinator.register_ha_entity_for_device(device_id, self.entity_id)
        except Exception:
            pass

        # Coordinator-Update-Callback registrieren
        self.async_on_remove(
            self.coordinator.async_add_listener(self.async_write_ha_state)
        )

        # Initialen State sofort schreiben, damit neue State-Texte (z. B. Deutsch) direkt sichtbar sind
        try:
            self.async_write_ha_state()
        except Exception:
            pass

        _LOGGER.debug(
            "SensorBridge sensor added to hass: %s", self._attr_unique_id
        )

    async def _load_sensor_attributes(self) -> None:
        """Lädt die Sensor-Attribute aus der Konfiguration."""
        try:
            raw_sensor_name = self.entity_data.get("sensor_type", "")
            sensor_name = (
                raw_sensor_name if isinstance(raw_sensor_name, str) else ""
            )

            # Field-Mapping laden
            field_mapping = await self.config_service.get_field_mapping()
            units = field_mapping.get("units")
            device_classes = field_mapping.get("device_classes")
            if not isinstance(units, dict):
                units = {}
            if not isinstance(device_classes, dict):
                device_classes = {}

            # Unit setzen
            unit = units.get(sensor_name)
            if isinstance(unit, str) and unit:
                self._attr_native_unit_of_measurement = unit

            # Device-Class setzen
            device_class_str = device_classes.get(sensor_name)
            if isinstance(device_class_str, str) and device_class_str:
                self._attr_device_class = await self._get_device_class(
                    device_class_str
                )

            # Icon setzen (für Meta explizit lassen)
            if sensor_name != "__device_meta":
                self._attr_icon = await self._get_sensor_icon(
                    sensor_name, device_class_str
                )

            # Home Assistant speichert den übersetzten Originalnamen in der
            # Entity-Registry. Daher richtet sich die Benennung nach der
            # Systemsprache der Instanz.
            try:
                sensor_names = await self.config_service.get_sensor_names()
                translation_key = self._attr_translation_key
                translated = (
                    sensor_names.get(translation_key)
                    if isinstance(translation_key, str)
                    else None
                )
                self._attr_name = translated or sensor_name
            except Exception as name_err:
                _LOGGER.debug("Konnte übersetzten Namen nicht laden: %s", name_err)
                self._attr_name = sensor_name

            # Device-Info setzen (ohne via_device)
            device_id = self.entity_data.get("device_id")
            if device_id:
                external_urls = self.entity_data.get("external_urls", {})
                makerspace_url = external_urls.get("makerspace")
                opensensemap_url = external_urls.get("openSenseMap")

                configuration_url = makerspace_url or opensensemap_url

                device_info_kwargs: Dict[str, Any] = {
                    "identifiers": {(DOMAIN, device_id)},
                    "name": self.entity_data.get("device_name", device_id),
                    "manufacturer": MANUFACTURER,
                    "model": device_id,
                }
                if configuration_url:
                    device_info_kwargs["configuration_url"] = configuration_url

                self._attr_device_info = DeviceInfo(**device_info_kwargs)

            _LOGGER.info(
                "Sensor attributes loaded for %s: "
                "translation_key='%s', unit='%s', device_class='%s', "
                "icon='%s'",
                self._attr_unique_id,
                self._attr_translation_key,
                unit,
                device_class_str,
                self._attr_icon,
            )

            # Namen-Änderungen ggf. in den Zustand übernehmen
            # Meta-Entity schreibt den State sehr früh ohnehin; doppelte Logbucheinträge vermeiden
            if sensor_name != "__device_meta":
                self.async_write_ha_state()

        except Exception as e:
            _LOGGER.error("Error loading sensor attributes: %s", e)

    async def _get_device_class(
        self, device_class_str: str
    ) -> Optional[SensorDeviceClass]:
        """Konvertiert String zu SensorDeviceClass."""
        try:
            # Device Class Mapping aus der Konfiguration laden
            device_class_mapping = (
                await self.config_service.get_device_class_mapping()
            )

            # Device Class Enum aus der Konfiguration holen
            if device_class_str in device_class_mapping:
                return device_class_mapping[device_class_str]

            _LOGGER.warning("Unknown device class: %s", device_class_str)
            return None

        except Exception as e:
            _LOGGER.error(
                "Error converting device class %s: %s", device_class_str, e
            )
            return None

    async def _get_sensor_icon(
        self, sensor_name: str, device_class_str: Optional[str]
    ) -> str:
        """Bestimmt das Icon für einen Sensor."""
        try:
            # Icon-Mapping aus Konfiguration laden
            icons = await self.config_service.get_icons()

            # Sensor-Kategorien laden
            sensor_categories = (
                await self.config_service.get_sensor_categories()
            )

            # Sensor-Kategorie bestimmen
            sensor_category = "unknown"
            for category, sensors in sensor_categories.items():
                if sensor_name in sensors:
                    sensor_category = category
                    break

            # Icon basierend auf Device-Class (höchste Priorität)
            if device_class_str and device_class_str in icons:
                return icons[device_class_str]

            # Icon basierend auf Sensor-Kategorie
            if sensor_category in icons:
                return icons[sensor_category]

            # Default-Icon aus Konfiguration
            return icons.get("default", "mdi:sensor")

        except Exception as e:
            _LOGGER.error("Error determining sensor icon: %s", e)
            return "mdi:sensor"

    def _format_duration(self, seconds: float) -> str:
        """Formatiert eine Dauer kurz (z. B. 'vor 5 min', 'vor 2 Std.')."""
        try:
            total_seconds = int(max(0, round(seconds)))
            if total_seconds < 60:
                return f"vor {total_seconds} s"

            total_minutes = total_seconds // 60
            if total_minutes < 60:
                return f"vor {total_minutes} min"

            total_hours = total_minutes // 60
            if total_hours < 24:
                rem_min = total_minutes % 60
                if rem_min:
                    return f"vor {total_hours} Std. {rem_min} min"
                return f"vor {total_hours} Std."

            total_days = total_hours // 24
            rem_hours = total_hours % 24
            if rem_hours:
                return f"vor {total_days} Tg. {rem_hours} Std."
            return f"vor {total_days} Tg."
        except Exception:
            return "vor 1 s"

    @property
    def native_value(self) -> StateType:
        """Gibt den aktuellen Sensor-Wert zurück."""
        raw_device_id = self.entity_data.get("device_id")
        raw_sensor_name = self.entity_data.get("sensor_type")
        device_id = raw_device_id if isinstance(raw_device_id, str) else None
        sensor_name = (
            raw_sensor_name if isinstance(raw_sensor_name, str) else None
        )

        # Meta-Entity: Online/Stale/Offline Status
        if sensor_name == "__device_meta":
            # Als textueller Sensor behandeln
            self._attr_device_class = None
            self._attr_native_unit_of_measurement = None
            # MQTT verbunden?
            mqtt_connected = False
            try:
                mqtt_connected = bool(self.coordinator.mqtt_service.is_connected)
            except Exception:
                mqtt_connected = False

            # Last Seen und Threshold
            last_seen = None
            try:
                if device_id and hasattr(
                    self.coordinator, "get_device_last_seen"
                ):
                    last_seen = self.coordinator.get_device_last_seen(device_id)
            except Exception:
                last_seen = None

            # Threshold bestimmen
            stale_after = 300
            try:
                raw_device_type = self.entity_data.get("attributes", {}).get(
                    "device_type"
                )
                device_type = (
                    raw_device_type if isinstance(raw_device_type, str) else ""
                )
                if device_id and hasattr(
                    self.coordinator, "get_effective_stale_seconds"
                ):
                    stale_after = int(
                        self.coordinator.get_effective_stale_seconds(
                            device_id, device_type
                        )
                    )
            except Exception:
                pass

            # Statuslogik
            if not mqtt_connected:
                return "Offline"
            if last_seen is None:
                return None
            import time as _t
            return (
                "Online"
                if (_t.monotonic() - last_seen) <= stale_after
                else "Veraltet"
            )

        if not device_id or not sensor_name:
            return None

        # Daten vom Coordinator holen
        coordinator_data = self.coordinator.data
        device_data = coordinator_data.get(device_id, {})
        if not isinstance(device_data, dict):
            return None
        value = device_data.get(sensor_name)
        return value if isinstance(value, (str, int, float)) else None

    @property
    def extra_state_attributes(self) -> Dict[str, Any]:
        """Gibt zusätzliche Entity-Attribute zurück."""
        attrs = dict(self.entity_data.get("attributes", {}))
        # Zusätzliche Diagnoseattribute
        try:
            mqtt_connected = getattr(self.coordinator.mqtt_service, "is_connected", False)
            attrs["mqtt_connected"] = "Ja" if bool(mqtt_connected) else "Nein"
            raw_device_id = self.entity_data.get("device_id")
            device_id = (
                raw_device_id if isinstance(raw_device_id, str) else None
            )
            last_seen = None
            if device_id and hasattr(self.coordinator, "get_device_last_seen"):
                last_seen = self.coordinator.get_device_last_seen(device_id)
            if last_seen is not None:
                delta_seconds = max(0.0, time.monotonic() - last_seen)
                attrs["last_seen"] = self._format_duration(delta_seconds)
            # Für Meta-Entity: zusätzliche Schwelle und Sensorliste/Topic
            if self.entity_data.get("sensor_type") == "__device_meta":
                # Threshold
                try:
                    raw_device_type = attrs.get("device_type")
                    device_type = (
                        raw_device_type
                        if isinstance(raw_device_type, str)
                        else ""
                    )
                    if device_id and hasattr(
                        self.coordinator, "get_effective_stale_seconds"
                    ):
                        threshold_seconds = int(
                            self.coordinator.get_effective_stale_seconds(device_id, device_type)
                        )
                        # In Minuten ausgeben, da UI/Config in Minuten arbeitet
                        attrs["inactivity_threshold_minutes"] = int(round(threshold_seconds / 60))
                except Exception:
                    pass
                # Sensors/Topic sind für Meta-Entity bereits in attributes enthalten
        except Exception:
            pass
        return attrs

    @property
    def available(self) -> bool:
        """Gibt zurück ob der Sensor verfügbar ist."""
        # Meta-Entity soll immer verfügbar sein, Status steckt im State
        if self.entity_data.get("sensor_type") == "__device_meta":
            return True
        # Globaler Coordinator-Status und MQTT-Verbindung
        if not self.coordinator.last_update_success:
            return False
        try:
            mqtt = self.coordinator.mqtt_service
            if not mqtt.is_connected or not mqtt.subscriptions_ready:
                return False
        except Exception:
            # Fallback auf Coordinator-State
            return False

        # Stale-Detection pro Gerät
        raw_device_id = self.entity_data.get("device_id")
        device_id = raw_device_id if isinstance(raw_device_id, str) else None
        last_seen = None
        if device_id and hasattr(self.coordinator, "get_device_last_seen"):
            last_seen = self.coordinator.get_device_last_seen(device_id)
        if last_seen is None:
            # Noch keine Daten empfangen → nicht als unavailable markieren
            return True
        stale_after = 300
        # Gerätetyp bestimmen (für per-type Stale)
        raw_device_type = self.entity_data.get("attributes", {}).get(
            "device_type"
        )
        device_type = (
            raw_device_type if isinstance(raw_device_type, str) else ""
        )
        # Effektiven Threshold vom Coordinator holen, falls verfügbar
        if hasattr(self.coordinator, "get_effective_stale_seconds"):
            try:
                if device_id:
                    stale_after = int(
                        self.coordinator.get_effective_stale_seconds(
                            device_id, device_type
                        )
                    )
            except Exception:
                pass
        elif hasattr(self.coordinator, "get_stale_after_seconds"):
            try:
                stale_after = int(self.coordinator.get_stale_after_seconds())
            except Exception:
                pass
        return (time.monotonic() - last_seen) <= stale_after

    async def async_will_remove_from_hass(self) -> None:
        """Wird aufgerufen wenn Entity aus Home Assistant entfernt wird."""
        await super().async_will_remove_from_hass()

        _LOGGER.debug(
            "SensorBridge sensor removed from hass: %s", self._attr_unique_id
        )

    async def test_translation(self) -> Dict[str, Any]:
        """Test-Methode um die Translation-Funktionalität zu validieren."""
        try:
            sensor_name = self.entity_data.get("sensor_type", "")
            device_name = self.entity_data.get("device_name", "")

            # Translation-Info sammeln
            test_result = {
                "unique_id": self._attr_unique_id,
                "translation_key": self._attr_translation_key,
                "has_entity_name": self._attr_has_entity_name,
                "current_name": self._attr_name,
                "device_name": device_name,
                "sensor_name": sensor_name,
            }

            _LOGGER.info(
                "Translation Test für %s: %s",
                self._attr_unique_id,
                test_result,
            )
            return test_result

        except Exception as e:
            _LOGGER.error("Fehler beim Translation-Test: %s", e)

            return {"error": str(e)}

    async def force_name_update(self) -> None:
        """Erzwingt ein Update des Entity-Namens."""
        try:
            # Entity-State aktualisieren
            self.async_write_ha_state()
            _LOGGER.info(
                "Entity-Name Update erzwungen für %s", self._attr_unique_id
            )
        except Exception as e:
            _LOGGER.error("Fehler beim erzwungenen Name-Update: %s", e)

    async def _test_translation_on_add(self) -> None:
        """Testet die Translation beim Hinzufügen zur Hass."""
        try:
            sensor_name = self._attr_translation_key

            # Translation-API direkt testen

            from homeassistant.helpers.translation import (
                async_get_translations,
            )

            translations = await async_get_translations(
                self.hass, self.hass.config.language, "entity", [DOMAIN]
            )

            entity_translations = translations.get("entity")
            sensor_translations: dict[str, Any] = {}
            if isinstance(entity_translations, dict):
                nested_sensors = entity_translations.get("sensor")
                if isinstance(nested_sensors, dict):
                    sensor_translations = nested_sensors
            else:
                prefix = f"component.{DOMAIN}.entity.sensor."
                sensor_translations = {
                    key.removeprefix(prefix).removesuffix(".name"): {
                        "name": value
                    }
                    for key, value in translations.items()
                    if isinstance(key, str)
                    and isinstance(value, str)
                    and key.startswith(prefix)
                    and key.endswith(".name")
                }

            _LOGGER.info(
                "=== TRANSLATION TEST für %s ===", self._attr_unique_id
            )
            _LOGGER.info("Language: %s", self.hass.config.language)
            _LOGGER.info("Domain: %s", DOMAIN)

            if sensor_name in sensor_translations:
                sensor_data = sensor_translations[sensor_name]
                if isinstance(sensor_data, dict) and "name" in sensor_data:
                    _LOGGER.info(
                        "Translation gefunden für %s: %s",
                        sensor_name,
                        sensor_data["name"],
                    )
                else:
                    _LOGGER.warning(
                        "Invalid translation structure for %s: %s",
                        sensor_name,
                        sensor_data,
                    )
            else:
                _LOGGER.warning(
                    "KEINE Translation gefunden für Key: %s", sensor_name
                )
                _LOGGER.warning(
                    "Verfügbare Keys: %s", list(sensor_translations.keys())
                )

        except Exception as e:
            _LOGGER.error("Fehler beim Translation-Test: %s", e)
