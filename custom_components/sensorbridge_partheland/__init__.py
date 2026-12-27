"""
SmartCity SensorBridge Partheland Integration
HA 2025 Compliant - Moderne Integration für Umweltsensorik
"""

from __future__ import annotations

import asyncio
import json
import logging
from functools import partial
from pathlib import Path
from typing import Any, Callable

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import (
    ConfigEntryError,
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.helpers.translation import async_get_translations
from homeassistant.helpers.update_coordinator import UpdateFailed

from .api_client import DeviceCatalogError
from .config_service import ConfigService
from .const import (
    CONF_DEVICE_METADATA,
    CONF_INCLUDE_DWD_POLLEN,
    CONF_INCLUDE_GEOBOX_BRANDIS,
    CONF_SELECTED_DEVICES,
    CONF_SELECTED_MEDIAN_ENTITIES,
    CONFIG_ENTRY_VERSION,
    DOMAIN,
    DWD_POLLEN_DEVICE_ID,
    DWD_POLLEN_SOURCE,
    DWD_PRECIPITATION_STATIONS,
    GEOBOX_BRANDIS_DEVICE_ID,
    GEOBOX_BRANDIS_SOURCE,
    PLATFORMS,
    SELECTION_OPTION_KEYS,
)
from .entity_factory import EntityFactory
from .error_handler import ErrorHandler
from .mqtt_service import MQTTService
from .parser_service import ParserService
from .runtime import (
    SensorBridgeConfigEntry,
    SensorBridgeRuntimeData,
    clear_availability_log_state,
    entry_settings,
)
from .translation_helper import sensor_names_from_translations

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

_LOGGER = logging.getLogger(__name__)
_SHUTDOWN_ATTEMPTS = 3
_PENDING_RUNTIME_SHUTDOWNS = "pending_runtime_shutdowns"
_PENDING_RUNTIME_TASKS = "pending_runtime_tasks"


async def async_migrate_entry(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> bool:
    """Übernimmt die Auswahl vorhandener Einträge in die Optionen."""
    if config_entry.version >= CONFIG_ENTRY_VERSION:
        return config_entry.version == CONFIG_ENTRY_VERSION

    data = dict(config_entry.data)
    options = {key: data.pop(key) for key in SELECTION_OPTION_KEYS if key in data}
    options.update(config_entry.options)
    if config_entry.version == 1:
        data[CONF_DEVICE_METADATA] = await _async_legacy_device_metadata(
            hass, config_entry, list(options.get(CONF_SELECTED_DEVICES, []))
        )

    hass.config_entries.async_update_entry(
        config_entry, data=data, options=options, version=CONFIG_ENTRY_VERSION
    )
    return True


async def _async_legacy_device_metadata(
    hass: HomeAssistant, config_entry: ConfigEntry, selected_ids: list[str]
) -> dict[str, dict[str, Any]]:
    """Übernimmt Gerätedaten eines Eintrags mit der ersten Schemaversion."""
    service = ConfigService(hass)
    data = dict(config_entry.data)
    service.register_entry_data(data)

    try:
        await service.async_get_catalog()
        metadata = await service.snapshot_devices(selected_ids)
    except DeviceCatalogError:
        stored = data.get(CONF_DEVICE_METADATA, {})
        metadata = {
            device_id: dict(stored.get(device_id, {}))
            if isinstance(stored, dict)
            and isinstance(stored.get(device_id), dict)
            else {
                "id": device_id,
                "name": device_id,
                "type": "Unknown",
                "sensors": [],
                "sensor_metadata": {},
            }
            for device_id in selected_ids
        }

    aliases = await service.get_field_aliases()
    registry = er.async_get(hass)
    device_ids = set(selected_ids)
    for registry_entry in registry.entities.values():
        if (
            registry_entry.config_entry_id != config_entry.entry_id
            or registry_entry.domain != "sensor"
            or registry_entry.platform != DOMAIN
        ):
            continue
        unique_id = registry_entry.unique_id
        separator = unique_id.rfind("_")
        while separator >= 0:
            device_id = unique_id[:separator]
            if device_id not in device_ids:
                separator = unique_id.rfind("_", 0, separator)
                continue
            raw_name = unique_id[separator + 1 :]
            if raw_name == "__device_meta":
                break
            sensor_name = aliases.get(raw_name, raw_name)
            sensors = metadata[device_id].setdefault("sensors", [])
            if sensor_name not in sensors:
                sensors.append(sensor_name)
            break

    return metadata


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """Registriert die Diagnoseaktionen beim Laden der Integration."""
    hass.data.setdefault(DOMAIN, {})
    registered = []
    try:
        for name, handler in (
            ("debug_translations", debug_translations_service),
            ("test_translations", test_translations_service),
            ("debug_translation_file", debug_translation_file_service),
        ):
            hass.services.async_register(DOMAIN, name, handler)
            registered.append(name)
    except Exception:
        for name in registered:
            hass.services.async_remove(DOMAIN, name)
        _LOGGER.exception("Die SensorBridge-Diagnoseaktionen konnten nicht registriert werden")
        return False
    return True


async def _async_create_runtime(
    hass: HomeAssistant, entry: SensorBridgeConfigEntry
) -> SensorBridgeRuntimeData:
    """Erstelle voneinander getrennte Laufzeitobjekte für einen Config-Entry."""
    config_service = ConfigService(hass)
    config_service.register_entry_data(dict(entry.data))
    if not await config_service.validate_config():
        raise ConfigEntryError(
            translation_domain=DOMAIN, translation_key="invalid_local_configuration"
        )

    mqtt_service = MQTTService(hass, config_service, entry.entry_id)
    parser_service = ParserService(hass, config_service)
    entity_factory = EntityFactory(hass, config_service)
    error_handler = ErrorHandler(hass)

    from .coordinator import SensorBridgeCoordinator

    coordinator = SensorBridgeCoordinator(
        hass=hass,
        entry=entry,
        config_service=config_service,
        mqtt_service=mqtt_service,
        parser_service=parser_service,
        entity_factory=entity_factory,
        error_handler=error_handler,
    )
    return SensorBridgeRuntimeData(
        config_service=config_service,
        coordinator=coordinator,
        supplemental_coordinators={},
    )


async def _async_start_supplemental_source(
    hass: HomeAssistant,
    runtime: SensorBridgeRuntimeData,
    source: str,
    factory: Callable[[], Any],
) -> None:
    """Startet eine Zusatzquelle unabhängig von den übrigen Datenpfaden."""
    coordinator = None
    try:
        coordinator = factory()
        runtime.supplemental_coordinators[source] = coordinator
        await coordinator.async_refresh()
    except Exception as err:
        _LOGGER.warning(
            "Zusatzquelle %s konnte nicht gestartet werden: %s",
            source,
            err,
        )
        if coordinator is None:
            return
        try:
            await coordinator.async_shutdown()
        except Exception as shutdown_err:
            runtime.pending_supplemental_shutdowns[source] = coordinator
            _async_schedule_pending_supplemental_cleanup(hass, runtime)
            _LOGGER.warning(
                "Zusatzquelle %s konnte nach dem Startfehler nicht beendet "
                "werden: %s",
                source,
                shutdown_err,
            )
        runtime.supplemental_coordinators.pop(source, None)


async def _async_retry_pending_supplemental_cleanup(
    runtime: SensorBridgeRuntimeData,
) -> None:
    """Beendet fehlgeschlagene Zusatzquellen unabhängig vom Config Entry."""
    retry_delay = 1
    try:
        while runtime.pending_supplemental_shutdowns:
            for source, coordinator in list(
                runtime.pending_supplemental_shutdowns.items()
            ):
                try:
                    await coordinator.async_shutdown()
                except Exception as err:
                    _LOGGER.warning(
                        "Zusatzquelle %s konnte noch nicht beendet werden: %s",
                        source,
                        err,
                    )
                else:
                    runtime.pending_supplemental_shutdowns.pop(source, None)
            if runtime.pending_supplemental_shutdowns:
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 2, 60)
    finally:
        if runtime.pending_supplemental_cleanup_task is asyncio.current_task():
            runtime.pending_supplemental_cleanup_task = None


def _async_schedule_pending_supplemental_cleanup(
    hass: HomeAssistant,
    runtime: SensorBridgeRuntimeData,
) -> None:
    """Plant den unabhängigen Cleanup fehlgeschlagener Zusatzquellen."""
    task = runtime.pending_supplemental_cleanup_task
    if task is not None and not task.done():
        return
    runtime.pending_supplemental_cleanup_task = (
        hass.async_create_background_task(
            _async_retry_pending_supplemental_cleanup(runtime),
            f"{DOMAIN} pending supplemental cleanup",
            eager_start=False,
        )
    )


async def _async_shutdown_runtime(runtime: SensorBridgeRuntimeData) -> bool:
    """Beende alle Laufzeitobjekte unabhängig voneinander."""
    shutdown_ok = True
    cleanup_task = runtime.pending_supplemental_cleanup_task
    if (
        cleanup_task is not None
        and cleanup_task is not asyncio.current_task()
        and not cleanup_task.done()
    ):
        cleanup_task.cancel()
        try:
            await cleanup_task
        except asyncio.CancelledError:
            pass
    if runtime.pending_supplemental_cleanup_task is cleanup_task:
        runtime.pending_supplemental_cleanup_task = None

    supplemental_groups = (
        runtime.supplemental_coordinators,
        runtime.pending_supplemental_shutdowns,
    )
    for coordinators in supplemental_groups:
        for source, coordinator in list(coordinators.items()):
            try:
                await coordinator.async_shutdown()
            except Exception as err:
                shutdown_ok = False
                _LOGGER.warning(
                    "Zusatzquelle %s konnte nicht beendet werden: %s",
                    source,
                    err,
                )
            else:
                coordinators.pop(source, None)

    if not runtime.coordinator_shutdown:
        try:
            await runtime.coordinator.async_shutdown()
        except Exception as err:
            shutdown_ok = False
            _LOGGER.warning("Coordinator konnte nicht beendet werden: %s", err)
        else:
            runtime.coordinator_shutdown = True

    return shutdown_ok


async def _async_shutdown_runtime_with_retries(
    runtime: SensorBridgeRuntimeData,
) -> bool:
    """Wiederhole ausschließlich noch nicht abgeschlossene Cleanup-Schritte."""
    async with runtime.shutdown_lock:
        for _attempt in range(_SHUTDOWN_ATTEMPTS):
            if await _async_shutdown_runtime(runtime):
                return True
    return False


def _async_remove_pending_runtime(
    hass: HomeAssistant,
    entry_id: str,
    runtime: SensorBridgeRuntimeData,
) -> None:
    """Entferne einen vollständig beendeten ausstehenden Runtime-Owner."""
    pending_runtimes = hass.data.get(DOMAIN, {}).get(
        _PENDING_RUNTIME_SHUTDOWNS, {}
    )
    if pending_runtimes.get(entry_id) is runtime:
        pending_runtimes.pop(entry_id, None)
    if not pending_runtimes:
        hass.data.get(DOMAIN, {}).pop(_PENDING_RUNTIME_SHUTDOWNS, None)


async def _async_retry_pending_runtime_shutdown(
    hass: HomeAssistant,
    entry: SensorBridgeConfigEntry,
    runtime: SensorBridgeRuntimeData,
) -> None:
    """Beende eine ausstehende Runtime unabhängig von einem Folgesetup."""
    entry_id = entry.entry_id
    retry_delay = 1
    try:
        while (
            hass.data.get(DOMAIN, {})
            .get(_PENDING_RUNTIME_SHUTDOWNS, {})
            .get(entry_id)
            is runtime
        ):
            platforms_unloaded = await _async_unload_runtime_platforms(
                hass, entry, runtime
            )
            runtime_shutdown = (
                platforms_unloaded
                and await _async_shutdown_runtime_with_retries(runtime)
            )
            if runtime_shutdown:
                _async_remove_pending_runtime(hass, entry_id, runtime)
                if getattr(entry, "runtime_data", None) is runtime:
                    entry.runtime_data = None
                return
            await asyncio.sleep(retry_delay)
            retry_delay = min(retry_delay * 2, 60)
    finally:
        pending_tasks = hass.data.get(DOMAIN, {}).get(
            _PENDING_RUNTIME_TASKS, {}
        )
        task_owner = pending_tasks.get(entry_id)
        if (
            task_owner is not None
            and task_owner[0] is runtime
            and task_owner[1] is asyncio.current_task()
        ):
            pending_tasks.pop(entry_id, None)
        if not pending_tasks:
            hass.data.get(DOMAIN, {}).pop(_PENDING_RUNTIME_TASKS, None)


def _async_schedule_pending_runtime_cleanup(
    hass: HomeAssistant,
    entry: SensorBridgeConfigEntry,
    runtime: SensorBridgeRuntimeData,
) -> None:
    """Plane den unabhängigen Cleanup einer ausstehenden Runtime."""
    entry_id = entry.entry_id
    pending_tasks = hass.data.setdefault(DOMAIN, {}).setdefault(
        _PENDING_RUNTIME_TASKS, {}
    )
    task_owner = pending_tasks.get(entry_id)
    if (
        task_owner is not None
        and task_owner[0] is runtime
        and not task_owner[1].done()
    ):
        return
    task = hass.async_create_background_task(
        _async_retry_pending_runtime_shutdown(hass, entry, runtime),
        f"{DOMAIN} pending runtime cleanup {entry_id}",
        eager_start=False,
    )
    pending_tasks[entry_id] = (runtime, task)


async def _async_unload_runtime_platforms(
    hass: HomeAssistant,
    entry: SensorBridgeConfigEntry,
    runtime: SensorBridgeRuntimeData,
) -> bool:
    """Entlade jede noch aktive Plattform einzeln und idempotent."""
    if runtime.platforms_unloaded:
        return True
    if not runtime.pending_platforms:
        runtime.platforms_unloaded = True
        return True

    for _attempt in range(_SHUTDOWN_ATTEMPTS):
        for platform in list(runtime.pending_platforms):
            try:
                unload_ok = (
                    await hass.config_entries.async_forward_entry_unload(
                        entry, platform
                    )
                )
            except ValueError as err:
                if "was never loaded" not in str(err):
                    _LOGGER.warning(
                        "Fehler beim Entladen der Plattform %s: %s",
                        platform,
                        err,
                    )
                    continue
                unload_ok = True
            except Exception as err:
                _LOGGER.warning(
                    "Fehler beim Entladen der Plattform %s: %s",
                    platform,
                    err,
                )
                continue
            if unload_ok:
                runtime.pending_platforms.discard(platform)
            else:
                _LOGGER.warning(
                    "Plattform %s konnte nicht entladen werden", platform
                )
        if not runtime.pending_platforms:
            runtime.platforms_unloaded = True
            return True

    return False


async def _async_unload_runtime(
    hass: HomeAssistant,
    entry: SensorBridgeConfigEntry,
    runtime: SensorBridgeRuntimeData,
    *,
    allow_incomplete_shutdown: bool = False,
) -> bool:
    """Entlade Plattformen und Runtime mit wiederholbarem Fehler-Retry."""
    if not await _async_unload_runtime_platforms(hass, entry, runtime):
        return False

    if not await _async_shutdown_runtime_with_retries(runtime):
        _LOGGER.error(
            "Runtime-Cleanup blieb nach %d Versuchen unvollständig",
            _SHUTDOWN_ATTEMPTS,
        )
        if not allow_incomplete_shutdown:
            return False
        hass.data.setdefault(DOMAIN, {}).setdefault(
            _PENDING_RUNTIME_SHUTDOWNS, {}
        )[entry.entry_id] = runtime
        _async_schedule_pending_runtime_cleanup(hass, entry, runtime)
    else:
        _async_remove_pending_runtime(hass, entry.entry_id, runtime)

    entry.runtime_data = None
    return True


async def async_setup_entry(
    hass: HomeAssistant, entry: SensorBridgeConfigEntry
) -> bool:
    """Set up SmartCity SensorBridge Partheland from a config entry."""
    runtime: SensorBridgeRuntimeData | None = None
    platforms_started = False
    try:
        pending_runtimes = hass.data.get(DOMAIN, {}).get(
            _PENDING_RUNTIME_SHUTDOWNS, {}
        )
        pending_runtime = pending_runtimes.get(entry.entry_id)
        if pending_runtime is not None:
            platforms_unloaded = await _async_unload_runtime_platforms(
                hass, entry, pending_runtime
            )
            runtime_shutdown = (
                platforms_unloaded
                and await _async_shutdown_runtime_with_retries(
                    pending_runtime
                )
            )
            if not runtime_shutdown:
                raise ConfigEntryNotReady(
                    translation_domain=DOMAIN, translation_key="pending_runtime_cleanup"
                )
            _async_remove_pending_runtime(
                hass, entry.entry_id, pending_runtime
            )
            if getattr(entry, "runtime_data", None) is pending_runtime:
                entry.runtime_data = None

        previous_runtime = getattr(entry, "runtime_data", None)
        if previous_runtime is not None and not await _async_unload_runtime(
            hass, entry, previous_runtime
        ):
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN, translation_key="previous_runtime_cleanup"
            )

        _LOGGER.info(
            "Setting up SmartCity SensorBridge Partheland config entry: %s",
            entry.entry_id,
        )

        runtime = await _async_create_runtime(hass, entry)
        entry.runtime_data = runtime
        runtime.pending_platforms.clear()

        # Config Entry Daten loggen
        settings = entry_settings(entry)
        selected_devices = settings.get("selected_devices", [])
        selected_median_entities = settings.get(
            "selected_median_entities", []
        )
        _LOGGER.debug(
            "Config: selected_devices=%s, selected_median_entities=%s",
            selected_devices,
            selected_median_entities,
        )

        supplemental_tasks: list[asyncio.Task[None]] = []
        if settings.get(CONF_INCLUDE_DWD_POLLEN, False):
            from .coordinator import DwdPollenCoordinator

            supplemental_tasks.append(
                hass.async_create_task(
                    _async_start_supplemental_source(
                        hass,
                        runtime,
                        DWD_POLLEN_SOURCE,
                        lambda: DwdPollenCoordinator(hass, entry),
                    )
                )
            )
        for station_id, station in DWD_PRECIPITATION_STATIONS.items():
            if not settings.get(station["config_key"], False):
                continue
            from .coordinator import DwdPrecipitationCoordinator

            supplemental_tasks.append(
                hass.async_create_task(
                    _async_start_supplemental_source(
                        hass,
                        runtime,
                        station["source"],
                        partial(
                            DwdPrecipitationCoordinator,
                            hass,
                            entry,
                            station_id,
                        ),
                    )
                )
            )
        if settings.get(CONF_INCLUDE_GEOBOX_BRANDIS, False):
            from .coordinator import GeoBoxBrandisCoordinator

            supplemental_tasks.append(
                hass.async_create_task(
                    _async_start_supplemental_source(
                        hass,
                        runtime,
                        GEOBOX_BRANDIS_SOURCE,
                        lambda: GeoBoxBrandisCoordinator(hass, entry),
                    )
                )
            )

        try:
            mqtt_ready = await runtime.coordinator.async_start()
        except BaseException:
            for task in supplemental_tasks:
                task.cancel()
            await asyncio.gather(*supplemental_tasks, return_exceptions=True)
            raise
        await asyncio.gather(*supplemental_tasks)

        if not (mqtt_ready and runtime.coordinator.last_update_success) and not any(
            source.last_update_success
            for source in runtime.supplemental_coordinators.values()
        ):
            raise UpdateFailed(
                str(runtime.coordinator.last_exception or "MQTT-Empfang nicht bestätigt")
            )

        platforms_started = True
        runtime.pending_platforms = {str(platform) for platform in PLATFORMS}
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

        # Nach dem (Neu-)Setup: Nicht mehr ausgewählte Entitäten/Geräte aus den Registern entfernen
        try:
            await _async_cleanup_unselected_entities_and_devices(hass, entry)
        except Exception as cleanup_err:
            _LOGGER.warning(
                "Cleanup der nicht ausgewählten Entitäten/Geräte fehlgeschlagen: %s",
                cleanup_err,
            )

        _LOGGER.info(
            (
                "SmartCity SensorBridge Partheland successfully set up with "
                "%d devices and %d median entities"
            ),
            len(selected_devices),
            len(selected_median_entities),
        )

        return True

    except BaseException as err:
        rollback_ok = True
        if platforms_started:
            if runtime is not None:
                rollback_ok = await _async_unload_runtime_platforms(
                    hass, entry, runtime
                )
        elif runtime is not None:
            runtime.platforms_unloaded = True
        if runtime is not None:
            if rollback_ok and await _async_shutdown_runtime_with_retries(
                runtime
            ):
                entry.runtime_data = None
            else:
                entry.runtime_data = runtime
                pending_runtimes = hass.data.setdefault(
                    DOMAIN, {}
                ).setdefault(_PENDING_RUNTIME_SHUTDOWNS, {})
                pending_runtimes[entry.entry_id] = runtime
                _async_schedule_pending_runtime_cleanup(
                    hass, entry, runtime
                )
        if isinstance(err, UpdateFailed):
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN, translation_key="startup_retry",
            ) from err
        raise


async def async_unload_entry(
    hass: HomeAssistant, entry: SensorBridgeConfigEntry
) -> bool:
    """Unload a config entry."""
    _LOGGER.info("Unloading SensorBridge integration")

    runtime = entry.runtime_data
    if runtime is None:
        return True
    if not await _async_unload_runtime(
        hass, entry, runtime, allow_incomplete_shutdown=True
    ):
        return False

    clear_availability_log_state(hass, entry.entry_id)
    _LOGGER.info("SensorBridge integration unloaded successfully")
    return True


async def async_remove_entry(
    hass: HomeAssistant, entry: SensorBridgeConfigEntry
) -> None:
    """Entfernt die Empfangs- und Protokolldaten eines gelöschten Eintrags."""
    clear_availability_log_state(hass, entry.entry_id)
    store = Store[dict[str, Any]](
        hass,
        1,
        f"{DOMAIN}.{entry.entry_id}.mqtt_state",
    )
    await store.async_remove()


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: ConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Ermöglicht das direkte Löschen eines Geräts in der Geräte-Ansicht.

    - Entfernt die Geräte-/Median-ID aus der Auswahl im Config Entry
    - Triggert ein Reload, Cleanup entfernt verbleibende Entitäten/Geräte
    - Rückgabe True erlaubt Home Assistant, das Gerät zu entfernen
    """

    try:
        # Externe ID (unsere device_id/median_id) aus den Identifiers extrahieren
        external_ids = [did for (dom, did) in device_entry.identifiers if dom == DOMAIN]
        if not external_ids:
            return False

        external_id = external_ids[0]

        settings = entry_settings(entry)
        options = dict(entry.options)
        changed = False
        removed_mqtt_source = False
        removed_source: str | None = None

        # Aus ausgewählten Geräten entfernen
        if external_id in settings.get(CONF_SELECTED_DEVICES, []):
            options[CONF_SELECTED_DEVICES] = [d for d in settings.get(CONF_SELECTED_DEVICES, []) if d != external_id]
            changed = True
            removed_mqtt_source = True

        # Aus ausgewählten Median-Entities entfernen
        if external_id in settings.get(CONF_SELECTED_MEDIAN_ENTITIES, []):
            options[CONF_SELECTED_MEDIAN_ENTITIES] = [
                m for m in settings.get(CONF_SELECTED_MEDIAN_ENTITIES, []) if m != external_id
            ]
            changed = True
            removed_mqtt_source = True

        if external_id == DWD_POLLEN_DEVICE_ID:
            removed_source = DWD_POLLEN_SOURCE
            if settings.get(CONF_INCLUDE_DWD_POLLEN, False):
                options[CONF_INCLUDE_DWD_POLLEN] = False
                changed = True

        for station in DWD_PRECIPITATION_STATIONS.values():
            if external_id == station["device_id"]:
                removed_source = station["source"]
                if settings.get(station["config_key"], False):
                    options[station["config_key"]] = False
                    changed = True
                break
        if external_id == GEOBOX_BRANDIS_DEVICE_ID:
            removed_source = GEOBOX_BRANDIS_SOURCE
            if settings.get(CONF_INCLUDE_GEOBOX_BRANDIS, False):
                options[CONF_INCLUDE_GEOBOX_BRANDIS] = False
                changed = True

        if changed:
            # 1) Config-Entry aktualisieren (damit Auswahl konsistent ist)
            hass.config_entries.async_update_entry(entry, options=options)
            runtime = getattr(entry, "runtime_data", None)
            if removed_mqtt_source and runtime is not None:
                await runtime.coordinator.async_forget_mqtt_state(external_id)

        if removed_source is not None:
            runtime = getattr(entry, "runtime_data", None)
            supplemental_coordinators = (
                runtime.supplemental_coordinators if runtime is not None else {}
            )
            supplemental_coordinator = supplemental_coordinators.get(
                removed_source
            )
            if supplemental_coordinator is not None:
                await supplemental_coordinator.async_shutdown()
                supplemental_coordinators.pop(removed_source, None)

        # 2) Entitäten dieses Geräts direkt entfernen (korrekte Filterung: über config_entry_id & device_id)
        entity_registry = er.async_get(hass)
        for ent_id, reg_entry in list(entity_registry.entities.items()):
            if reg_entry.config_entry_id == entry.entry_id and reg_entry.device_id == device_entry.id:
                entity_registry.async_remove(ent_id)

        # 3) Verknüpfung des Geräts zur Config Entry lösen und Gerät entfernen
        device_registry = dr.async_get(hass)
        try:
            try:
                device_registry.async_update_device(
                    device_entry.id, remove_config_entry_id=entry.entry_id
                )
            except Exception as link_err:
                _LOGGER.debug("Konnte ConfigEntry-Verknüpfung nicht lösen: %s", link_err)

            # Gerät entfernen; falls noch andere Config-Entries verknüpft sind, ignoriert Core dies
            device_registry.async_remove_device(device_entry.id)
        except Exception as dev_err:
            _LOGGER.debug("Gerät konnte nicht direkt entfernt werden: %s", dev_err)

        # 4) Ausstehende Tasks verarbeiten, UI-Update beschleunigen
        try:
            await hass.async_block_till_done()
        except Exception:
            pass

        return True

    except Exception as e:
        _LOGGER.error("Fehler beim Entfernen des Geräts über UI: %s", e)
        return False


async def _async_cleanup_unselected_entities_and_devices(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """Entfernt Entitäten und Geräte dieser Integration, die nicht mehr ausgewählt sind.

    Vorgehen:
    - Ermittelt `selected_devices` und `selected_median_entities` aus dem Config Entry
    - Durchläuft die Entity Registry (nur Plattform == DOMAIN)
    - Ermittelt die externe ID über die Device-Identifiers (DOMAIN, external_id)
    - Entfernt Entitäten, deren externe ID nicht mehr ausgewählt ist
    - Entfernt anschließend verwaiste Geräte ohne verbleibende Entitäten
    """

    settings = entry_settings(entry)
    selected_devices = set(settings.get("selected_devices", []))
    selected_median = set(settings.get("selected_median_entities", []))
    selected_supplemental = set()
    if settings.get(CONF_INCLUDE_DWD_POLLEN, False):
        selected_supplemental.add(DWD_POLLEN_DEVICE_ID)
    for station in DWD_PRECIPITATION_STATIONS.values():
        if settings.get(station["config_key"], False):
            selected_supplemental.add(station["device_id"])
    if settings.get(CONF_INCLUDE_GEOBOX_BRANDIS, False):
        selected_supplemental.add(GEOBOX_BRANDIS_DEVICE_ID)

    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)

    selected = selected_devices | selected_median | selected_supplemental
    tracker_removed = False
    for device in dr.async_entries_for_config_entry(
        device_registry, entry.entry_id
    ):
        external_ids = {
            did for dom, did in device.identifiers if dom == DOMAIN
        }
        if not external_ids:
            continue
        selected_device = bool(external_ids & selected)
        for reg_entry in er.async_entries_for_device(
            entity_registry, device.id, include_disabled_entities=True
        ):
            if (
                reg_entry.config_entry_id != entry.entry_id
                or reg_entry.platform != DOMAIN
            ):
                continue
            legacy_tracker = reg_entry.domain == "device_tracker" and any(
                reg_entry.unique_id == f"{did}_location"
                for did in external_ids
            )
            if legacy_tracker or not selected_device:
                entity_registry.async_remove(reg_entry.entity_id)
                tracker_removed |= legacy_tracker
        if not selected_device and not er.async_entries_for_device(
            entity_registry, device.id, include_disabled_entities=True
        ):
            device_registry.async_remove_device(device.id)

    if tracker_removed:
        ir.async_create_issue(
            hass,
            DOMAIN,
            f"legacy_trackers_removed_{entry.entry_id}",
            config_entry_id=entry.entry_id,
            is_fixable=False,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key="legacy_trackers_removed",
        )


def _registered_sensors(hass: HomeAssistant) -> list[er.RegistryEntry]:
    return [
        entry for entry in er.async_get(hass).entities.values()
        if entry.domain == "sensor" and entry.platform == DOMAIN
    ]


async def debug_translations_service(call: ServiceCall) -> None:
    """Protokolliert die Übersetzungsdiagnose des geladenen Eintrags."""
    hass = call.hass
    for entry in hass.config_entries.async_loaded_entries(DOMAIN):
        runtime = getattr(entry, "runtime_data", None)
        if runtime is not None:
            break
    else:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="translation_entry_not_loaded"
        )

    info = await runtime.config_service.debug_translations()
    if "error" in info:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="translation_lookup_failed",
            translation_placeholders={"reason": str(info["error"])},
        )
    _LOGGER.info("Übersetzungsdiagnose für %s: %s", hass.config.language, info)
    names = info["sensor_names"]
    for sensor in _registered_sensors(hass):
        key = sensor.translation_key
        if key and (name := names.get(key)):
            _LOGGER.info("%s: %s (%s)", sensor.entity_id, name, key)
        else:
            _LOGGER.warning("Kein übersetzter Name für %s (Schlüssel: %s)", sensor.entity_id, key)


async def _entity_translations(hass: HomeAssistant) -> dict[str, str]:
    try:
        return await async_get_translations(hass, hass.config.language, "entity", [DOMAIN])
    except Exception as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="translation_lookup_failed",
            translation_placeholders={"reason": str(err)},
        ) from err


async def test_translations_service(call: ServiceCall) -> None:
    """Prüft die übersetzten Namen aller registrierten SensorBridge-Sensoren."""
    hass = call.hass
    sensors = _registered_sensors(hass)
    if not sensors:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="no_registered_sensors"
        )
    names = sensor_names_from_translations(await _entity_translations(hass))
    missing = []
    for sensor in sensors:
        key = sensor.translation_key
        if key and (name := names.get(key)):
            state = hass.states.get(sensor.entity_id)
            _LOGGER.info(
                "%s: Übersetzung %s (%s), Anzeigename: %s",
                sensor.entity_id, name, key, state.name if state else sensor.name,
            )
        else:
            missing.append(sensor.entity_id)
    if missing:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="missing_sensor_translations",
            translation_placeholders={"language": hass.config.language, "entities": ", ".join(missing)},
        )


async def debug_translation_file_service(call: ServiceCall) -> None:
    """Prüft die mitgelieferte deutsche Übersetzungsdatei."""
    path = Path(__file__).parent / "translations" / "de.json"
    try:
        content = await call.hass.async_add_executor_job(path.read_text, "utf-8")
        data = json.loads(content)
        sensor_keys = list(data["entity"]["sensor"].keys())
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as err:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="translation_file_failed",
            translation_placeholders={"reason": str(err)},
        ) from err
    _LOGGER.info("Deutsche Übersetzungsdatei %s: %s", path, content)
    _LOGGER.info("Übersetzungsschlüssel für Sensoren: %s", sensor_keys)
    _LOGGER.info("Von Home Assistant geladene Übersetzungen: %s", await _entity_translations(call.hass))
