"""Einrichtungs- und Optionsflow für SensorBridge Partheland."""

from __future__ import annotations

import logging
from typing import Any
from uuid import uuid4

import probatio
from homeassistant import config_entries
from homeassistant.helpers.selector import (
    BooleanSelector,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
)

from .api_client import DeviceCatalogError
from .config_service import ConfigService
from .const import (
    ABORT_ALREADY_CONFIGURED,
    ABORT_NO_DEVICES,
    CONF_DEVICE_METADATA,
    CONF_INCLUDE_DWD_POLLEN,
    CONF_INCLUDE_DWD_PRECIPITATION_BELGERSHAIN,
    CONF_INCLUDE_DWD_PRECIPITATION_BRANDIS,
    CONF_INCLUDE_GEOBOX_BRANDIS,
    CONF_SEARCH_TERM,
    CONF_SELECTED_DEVICES,
    CONF_SELECTED_MEDIAN_ENTITIES,
    CONFIG_ENTRY_VERSION,
    DOMAIN,
    ERROR_CANNOT_CONNECT,
    ERROR_NO_MATCHES,
    ERROR_NO_SELECTION,
    NAME,
)
from .coordinator import async_selected_topics
from .mqtt_service import MQTTConnectionError, MQTTService, MQTTSubscriptionError
from .runtime import entry_settings

_LOGGER = logging.getLogger(__name__)
_ERROR_MQTT_CONNECTION = "mqtt_connection_failed"
_ERROR_MQTT_SUBSCRIPTION = "mqtt_subscription_failed"

_CONF_STATIONS = "stations"
_CONF_WATER_LEVEL = "water_level"
_CONF_TEMPERATURE_MOISTURE = "temperature_moisture"
_CONF_OTHER = "other"


_DEVICE_FIELDS = {
    _CONF_STATIONS: {"senseBox"},
    _CONF_WATER_LEVEL: {"WaterLevel"},
    _CONF_TEMPERATURE_MOISTURE: {"Temperature", "Moisture"},
}


async def _async_ignore_probe_message(_topic: str, _payload: Any) -> None:
    """Die Verbindungsprüfung benötigt keine Messwerte."""


class _AccumulatingSelectionFlow(config_entries.ConfigEntryBaseFlow):
    """Gemeinsamer, kumulierender Auswahlablauf."""

    config_service: ConfigService | None
    _is_options_flow = False


    def _init_selection_state(
        self,
        selected_devices: list[str] | None = None,
        selected_medians: list[str] | None = None,
        include_dwd_pollen: bool = False,
        include_dwd_precipitation_brandis: bool = False,
        include_dwd_precipitation_belgershain: bool = False,
        include_geobox_brandis: bool = False,
    ) -> None:
        self.devices: dict[str, dict[str, Any]] = {}
        self.median_entities: dict[str, dict[str, Any]] = {}
        self.selected_devices = set(selected_devices or [])
        self.selected_medians = set(selected_medians or [])
        self.include_dwd_pollen = include_dwd_pollen
        self.include_dwd_precipitation_brandis = include_dwd_precipitation_brandis
        self.include_dwd_precipitation_belgershain = (
            include_dwd_precipitation_belgershain
        )
        self.include_geobox_brandis = include_geobox_brandis
        self.visible_devices: set[str] = set()
        self.visible_medians: set[str] = set()
        self.sensor_singular_text = "Sensor"
        self.sensor_plural_text = "Sensoren"

    async def _async_initialize_config_service(self) -> None:
        if self.config_service is None:
            self.config_service = ConfigService(self.hass)

    def _init_existing_selection(self, entry: config_entries.ConfigEntry) -> list[str]:
        settings = entry_settings(entry)
        current_devices = list(settings.get(CONF_SELECTED_DEVICES, []))
        self._init_selection_state(
            current_devices,
            list(settings.get(CONF_SELECTED_MEDIAN_ENTITIES, [])),
            bool(settings.get(CONF_INCLUDE_DWD_POLLEN, False)),
            bool(settings.get(CONF_INCLUDE_DWD_PRECIPITATION_BRANDIS, False)),
            bool(settings.get(CONF_INCLUDE_DWD_PRECIPITATION_BELGERSHAIN, False)),
            bool(settings.get(CONF_INCLUDE_GEOBOX_BRANDIS, False)),
        )
        return current_devices

    async def _load_devices(self, existing_ids: list[str] | None = None) -> None:
        assert self.config_service is not None
        ui_text = await self.config_service.get_ui_text()
        self.sensor_singular_text = ui_text.get("sensor", "Sensor")
        self.sensor_plural_text = ui_text.get("sensors", "Sensoren")
        self.devices.clear()
        self.median_entities.clear()

        grouped = await self.config_service.get_selection_candidates(existing_ids or [])
        for device_list in grouped.values():
            for device in device_list:
                device_id = device.get("id")
                if isinstance(device_id, str) and device_id:
                    self.devices[device_id] = dict(device)

        await self._load_medians()

    async def _load_existing_devices(self, existing_ids: list[str]) -> None:
        assert self.config_service is not None
        self.devices.clear()
        self.median_entities.clear()
        for device_id in existing_ids:
            device = await self.config_service.get_device_by_id(device_id)
            self.devices[device_id] = dict(
                device
                or {
                    "id": device_id,
                    "name": device_id,
                    "type": "Unknown",
                    "sensors": [],
                }
            )
        await self._load_medians()

    async def _load_medians(self) -> None:
        assert self.config_service is not None
        for entity in await self.config_service.get_median_entities():
            entity_id = entity.get("id")
            if isinstance(entity_id, str) and entity_id:
                self.median_entities[entity_id] = dict(entity)
        for entity_id in self.selected_medians - set(self.median_entities):
            self.median_entities[entity_id] = {
                "id": entity_id,
                "name": entity_id,
                "type": "median",
                "sensors": [],
            }

    async def async_step_search(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        if user_input is None:
            return self._show_search_form()

        query = str(user_input.get(CONF_SEARCH_TERM, "")).strip().casefold()
        matching_devices = {
            device_id
            for device_id, device in self.devices.items()
            if _matches_query(device, query)
        }
        matching_medians = {
            entity_id
            for entity_id, entity in self.median_entities.items()
            if _matches_query(entity, query)
        }
        if not matching_devices and not matching_medians:
            return self._show_search_form(errors={"base": ERROR_NO_MATCHES})

        return self._show_device_selection_form(
            matching_devices,
            matching_medians,
        )

    async def async_step_all_devices(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        return self._show_device_selection_form(
            set(self.devices),
            set(self.median_entities),
        )

    async def async_step_device_selection(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        if user_input is None:
            return self._show_device_selection_form(
                self.visible_devices,
                self.visible_medians,
            )

        self._apply_selection(user_input)
        return self._show_selection_menu()

    def _apply_selection(self, user_input: dict[str, Any]) -> None:
        for field, device_types in _DEVICE_FIELDS.items():
            visible = {
                device_id
                for device_id in self.visible_devices
                if str(self.devices[device_id].get("type", "Unknown")) in device_types
            }
            selected = set(user_input.get(field, [])) & visible
            self.selected_devices.difference_update(visible)
            self.selected_devices.update(selected)

        other_visible = {
            device_id
            for device_id in self.visible_devices
            if not any(
                str(self.devices[device_id].get("type", "Unknown")) in types
                for types in _DEVICE_FIELDS.values()
            )
        }
        self.selected_devices.difference_update(other_visible)
        self.selected_devices.update(
            set(user_input.get(_CONF_OTHER, [])) & other_visible
        )

        selected_medians = (
            set(user_input.get(CONF_SELECTED_MEDIAN_ENTITIES, []))
            & self.visible_medians
        )
        self.selected_medians.difference_update(self.visible_medians)
        self.selected_medians.update(selected_medians)
        if self._is_options_flow:
            self.include_dwd_pollen = bool(
                user_input.get(CONF_INCLUDE_DWD_POLLEN, False)
            )
            self.include_dwd_precipitation_brandis = bool(
                user_input.get(CONF_INCLUDE_DWD_PRECIPITATION_BRANDIS, False)
            )
            self.include_dwd_precipitation_belgershain = bool(
                user_input.get(
                    CONF_INCLUDE_DWD_PRECIPITATION_BELGERSHAIN, False
                )
            )
            self.include_geobox_brandis = bool(
                user_input.get(CONF_INCLUDE_GEOBOX_BRANDIS, False)
            )

    async def async_step_selection_menu(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        return self._show_selection_menu()

    async def async_step_extras(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        if user_input is not None:
            self.include_dwd_pollen = bool(
                user_input.get(CONF_INCLUDE_DWD_POLLEN, False)
            )
            self.include_dwd_precipitation_brandis = bool(
                user_input.get(CONF_INCLUDE_DWD_PRECIPITATION_BRANDIS, False)
            )
            self.include_dwd_precipitation_belgershain = bool(
                user_input.get(CONF_INCLUDE_DWD_PRECIPITATION_BELGERSHAIN, False)
            )
            self.include_geobox_brandis = bool(
                user_input.get(CONF_INCLUDE_GEOBOX_BRANDIS, False)
            )
            return self._show_selection_menu()

        return self.async_show_form(
            step_id="extras",
            data_schema=probatio.Schema(
                {
                    probatio.Required(
                        CONF_INCLUDE_DWD_POLLEN,
                        default=self.include_dwd_pollen,
                    ): BooleanSelector(),
                    probatio.Required(
                        CONF_INCLUDE_DWD_PRECIPITATION_BRANDIS,
                        default=self.include_dwd_precipitation_brandis,
                    ): BooleanSelector(),
                    probatio.Required(
                        CONF_INCLUDE_DWD_PRECIPITATION_BELGERSHAIN,
                        default=self.include_dwd_precipitation_belgershain,
                    ): BooleanSelector(),
                    probatio.Required(
                        CONF_INCLUDE_GEOBOX_BRANDIS,
                        default=self.include_geobox_brandis,
                    ): BooleanSelector(),
                }
            ),
        )

    def _show_start_menu(self, step_id: str) -> config_entries.ConfigFlowResult:
        return self.async_show_menu(
            step_id=step_id,
            menu_options=["search", "all_devices"],
        )

    def _show_selection_menu(self) -> config_entries.ConfigFlowResult:
        return self.async_show_menu(
            step_id="selection_menu",
            menu_options=["search", "all_devices", "extras", "finish"],
            description_placeholders={
                "device_count": str(len(self.selected_devices)),
                "median_count": str(len(self.selected_medians)),
                "extra_count": str(
                    sum(
                        (
                            self.include_dwd_pollen,
                            self.include_dwd_precipitation_brandis,
                            self.include_dwd_precipitation_belgershain,
                            self.include_geobox_brandis,
                        )
                    )
                ),
            },
        )

    def _show_search_form(
        self, errors: dict[str, str] | None = None
    ) -> config_entries.ConfigFlowResult:
        return self.async_show_form(
            step_id="search",
            data_schema=probatio.Schema(
                {probatio.Required(CONF_SEARCH_TERM): TextSelector()}
            ),
            errors=errors,
            description_placeholders={
                "selected_count": str(
                    len(self.selected_devices) + len(self.selected_medians)
                )
            },
        )

    def _show_device_selection_form(
        self,
        visible_devices: set[str],
        visible_medians: set[str],
        errors: dict[str, str] | None = None,
    ) -> config_entries.ConfigFlowResult:
        self.visible_devices = set(visible_devices)
        self.visible_medians = set(visible_medians)
        fields: dict[Any, Any] = {}

        for field, device_types in _DEVICE_FIELDS.items():
            options = {
                device_id: self.devices[device_id]
                for device_id in self.visible_devices
                if str(self.devices[device_id].get("type", "Unknown")) in device_types
            }
            if options:
                fields[
                    probatio.Optional(
                        field,
                        default=sorted(self.selected_devices & set(options)),
                    )
                ] = _multi_select(
                    options,
                    self.sensor_singular_text,
                    self.sensor_plural_text,
                )

        other_options = {
            device_id: self.devices[device_id]
            for device_id in self.visible_devices
            if not any(
                str(self.devices[device_id].get("type", "Unknown")) in types
                for types in _DEVICE_FIELDS.values()
            )
        }
        if other_options:
            fields[
                probatio.Optional(
                    _CONF_OTHER,
                    default=sorted(self.selected_devices & set(other_options)),
                )
            ] = _multi_select(
                other_options,
                self.sensor_singular_text,
                self.sensor_plural_text,
            )

        if self.visible_medians:
            medians = {
                entity_id: self.median_entities[entity_id]
                for entity_id in self.visible_medians
            }
            fields[
                probatio.Optional(
                    CONF_SELECTED_MEDIAN_ENTITIES,
                    default=sorted(self.selected_medians & self.visible_medians),
                )
            ] = _multi_select(
                medians,
                self.sensor_singular_text,
                self.sensor_plural_text,
            )

        if self._is_options_flow:
            fields.update(
                {
                    probatio.Required(
                        CONF_INCLUDE_DWD_POLLEN,
                        default=self.include_dwd_pollen,
                    ): BooleanSelector(),
                    probatio.Required(
                        CONF_INCLUDE_DWD_PRECIPITATION_BRANDIS,
                        default=self.include_dwd_precipitation_brandis,
                    ): BooleanSelector(),
                    probatio.Required(
                        CONF_INCLUDE_DWD_PRECIPITATION_BELGERSHAIN,
                        default=self.include_dwd_precipitation_belgershain,
                    ): BooleanSelector(),
                    probatio.Required(
                        CONF_INCLUDE_GEOBOX_BRANDIS,
                        default=self.include_geobox_brandis,
                    ): BooleanSelector(),
                }
            )

        return self.async_show_form(
            step_id="device_selection",
            data_schema=probatio.Schema(fields),
            errors=errors,
            last_step=self._is_options_flow,
            description_placeholders={
                "result_count": str(
                    len(self.visible_devices) + len(self.visible_medians)
                ),
            },
        )

    def _selection_options(self, selected_devices: list[str]) -> dict[str, Any]:
        """Gib die vom Nutzer gewählte Konfiguration zurück."""
        return {
            CONF_SELECTED_DEVICES: selected_devices,
            CONF_SELECTED_MEDIAN_ENTITIES: sorted(self.selected_medians),
            CONF_INCLUDE_DWD_POLLEN: self.include_dwd_pollen,
            CONF_INCLUDE_DWD_PRECIPITATION_BRANDIS: (
                self.include_dwd_precipitation_brandis
            ),
            CONF_INCLUDE_DWD_PRECIPITATION_BELGERSHAIN: (
                self.include_dwd_precipitation_belgershain
            ),
            CONF_INCLUDE_GEOBOX_BRANDIS: self.include_geobox_brandis,
        }

    def _updated_entry_settings(
        self,
        entry: config_entries.ConfigEntry,
        metadata: dict[str, dict[str, Any]],
        selected_devices: list[str],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        selection = self._selection_options(selected_devices)
        data = {key: value for key, value in entry.data.items() if key not in selection}
        data[CONF_DEVICE_METADATA] = metadata
        return data, {**entry.options, **selection}


class ConfigFlow(
    _AccumulatingSelectionFlow,
    config_entries.ConfigFlow,
    domain=DOMAIN,
):
    """Konfiguriert SensorBridge Partheland."""

    VERSION = CONFIG_ENTRY_VERSION

    def __init__(self) -> None:
        self.config_service: ConfigService | None = None
        self._init_selection_state()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        if self._async_current_entries():
            return self.async_abort(reason=ABORT_ALREADY_CONFIGURED)

        await self._async_initialize_config_service()
        if not self.config_service or not await self.config_service.validate_config():
            return self.async_abort(reason=ABORT_NO_DEVICES)

        return await self._async_open_catalog(retry=False)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        if self.config_service is not None:
            return self._show_start_menu(config_entries.SOURCE_RECONFIGURE)

        entry = self._get_reconfigure_entry()
        self._init_existing_selection(entry)
        await self._async_initialize_config_service()
        assert self.config_service is not None
        self.config_service.register_entry_data(dict(entry.data))
        return await self._async_open_catalog(retry=False)

    async def async_step_retry_catalog(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        return await self._async_open_catalog(retry=True)

    async def _async_open_catalog(
        self, *, retry: bool
    ) -> config_entries.ConfigFlowResult:
        assert self.config_service is not None
        try:
            if retry:
                await self.config_service.async_get_catalog(force_refresh=True)
            await self._load_devices(sorted(self.selected_devices))
        except DeviceCatalogError:
            await self._load_existing_devices(sorted(self.selected_devices))
            return await self.async_step_catalog_unavailable()

        step_id = (
            config_entries.SOURCE_RECONFIGURE
            if self.source == config_entries.SOURCE_RECONFIGURE
            else config_entries.SOURCE_USER
        )
        return self._show_start_menu(step_id)

    async def async_step_catalog_unavailable(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        choices = ["retry_catalog"]
        if self.devices or self.median_entities:
            choices.append("all_devices")
        return self.async_show_menu(step_id="catalog_unavailable", menu_options=choices)

    async def async_step_finish(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        if not self.selected_devices and not self.selected_medians:
            return self._show_device_selection_form(
                set(self.devices),
                set(self.median_entities),
                errors={"base": ERROR_NO_SELECTION},
            )

        assert self.config_service is not None
        selected_devices = sorted(self.selected_devices)
        try:
            metadata = await self.config_service.snapshot_devices(selected_devices)
        except DeviceCatalogError:
            return self._show_device_selection_form(
                set(self.devices),
                set(self.median_entities),
                errors={"base": ERROR_CANNOT_CONNECT},
            )
        if error := await self._async_check_mqtt(selected_devices):
            return self._show_device_selection_form(
                set(self.devices), set(self.median_entities), errors={"base": error}
            )
        if self.source == config_entries.SOURCE_RECONFIGURE:
            entry = self._get_reconfigure_entry()
            data, options = self._updated_entry_settings(entry, metadata, selected_devices)
            return self.async_update_reload_and_abort(entry, data=data, options=options)
        return self.async_create_entry(
            title=NAME,
            data={CONF_DEVICE_METADATA: metadata},
            options=self._selection_options(selected_devices),
        )

    async def _async_check_mqtt(self, selected_devices: list[str]) -> str | None:
        """Prüfe, ob der Broker alle ausgewählten Abonnements bestätigt."""
        assert self.config_service is not None
        try:
            topics = await async_selected_topics(
                self.config_service, selected_devices, sorted(self.selected_medians)
            )
        except MQTTSubscriptionError:
            return _ERROR_MQTT_SUBSCRIPTION

        mqtt = MQTTService(self.hass, self.config_service, f"setup-{uuid4().hex}")
        error = None
        try:
            for topic in topics:
                await mqtt.subscribe(topic, _async_ignore_probe_message)
            await mqtt.async_verify_subscriptions(topics)
        except MQTTSubscriptionError:
            error = _ERROR_MQTT_SUBSCRIPTION
        except MQTTConnectionError:
            error = _ERROR_MQTT_CONNECTION
        finally:
            try:
                await mqtt.disconnect()
            except Exception:
                _LOGGER.warning(
                    "Die MQTT-Prüfverbindung konnte nicht vollständig getrennt werden"
                )
                error = error or _ERROR_MQTT_CONNECTION
        return error

    @staticmethod
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> "OptionsFlowHandler":
        return OptionsFlowHandler()


class OptionsFlowHandler(
    _AccumulatingSelectionFlow,
    config_entries.OptionsFlowWithReload,
):
    """Ändert die Geräteauswahl ohne bestehende Einträge zu verlieren."""

    _is_options_flow = True

    def __init__(self) -> None:
        self.config_service: ConfigService | None = None
        self._init_selection_state()

    async def async_step_device_selection(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Speichere die gewählte Auswahl über die native Formularaktion."""
        if user_input is None:
            return self._show_device_selection_form(
                self.visible_devices, self.visible_medians
            )
        self._apply_selection(user_input)
        return await self.async_step_finish()

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        current_devices = self._init_existing_selection(self.config_entry)
        await self._async_initialize_config_service()
        assert self.config_service is not None
        self.config_service.register_entry_data(dict(self.config_entry.data))

        try:
            await self._load_devices(current_devices)
        except DeviceCatalogError:
            await self._load_existing_devices(current_devices)
            return self._show_device_selection_form(
                set(self.devices),
                set(self.median_entities),
                errors={"base": ERROR_CANNOT_CONNECT},
            )

        return self._show_device_selection_form(
            set(self.devices), set(self.median_entities)
        )

    async def async_step_finish(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        if not self.selected_devices and not self.selected_medians:
            return self._show_device_selection_form(
                set(self.devices),
                set(self.median_entities),
                errors={"base": ERROR_NO_SELECTION},
            )

        assert self.config_service is not None
        selected_devices = sorted(self.selected_devices)
        try:
            metadata = await self.config_service.snapshot_devices(selected_devices)
        except DeviceCatalogError:
            return self._show_device_selection_form(
                set(self.devices),
                set(self.median_entities),
                errors={"base": ERROR_CANNOT_CONNECT},
            )

        entry = self.config_entry
        data, options = self._updated_entry_settings(entry, metadata, selected_devices)

        data_changed = self.hass.config_entries.async_update_entry(entry, data=data)
        if data_changed and options == entry.options:
            # Eine reine Cache-Aktualisierung löst keinen nativen Options-Reload aus.
            self.hass.config_entries.async_schedule_reload(entry.entry_id)
        return self.async_create_entry(title="", data=options)


def _matches_query(item: dict[str, Any], query: str) -> bool:
    if not query:
        return True
    searchable = (
        item.get("id"),
        item.get("name"),
        item.get("type"),
        item.get("api_type"),
        item.get("location"),
    )
    return any(query in str(value).casefold() for value in searchable if value)


def _multi_select(
    options: dict[str, dict[str, Any]],
    sensor_singular_text: str,
    sensor_plural_text: str,
) -> SelectSelector:
    return SelectSelector(
        SelectSelectorConfig(
            options=[
                SelectOptionDict(
                    value=device_id,
                    label=_option_label(
                        device,
                        sensor_singular_text,
                        sensor_plural_text,
                    ),
                )
                for device_id, device in sorted(
                    options.items(),
                    key=lambda item: (
                        str(item[1].get("name", "")).casefold(),
                        item[0],
                    ),
                )
            ],
            multiple=True,
            mode=SelectSelectorMode.DROPDOWN,
            custom_value=False,
        )
    )


def _option_label(
    item: dict[str, Any],
    sensor_singular_text: str,
    sensor_plural_text: str,
) -> str:
    name = item.get("name") or item.get("id", "")
    sensor_count = len(item.get("sensors", []))
    sensor_text = (
        sensor_singular_text if sensor_count == 1 else sensor_plural_text
    )
    return f"{name} ({sensor_count} {sensor_text})"
