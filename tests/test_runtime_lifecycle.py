from __future__ import annotations

import asyncio
from contextlib import suppress
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import callback
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady
from homeassistant.helpers.icon import async_get_icons
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from custom_components.sensorbridge_partheland import (
    _PENDING_RUNTIME_SHUTDOWNS,
    _PENDING_RUNTIME_TASKS,
    _async_schedule_pending_runtime_cleanup,
    _async_start_supplemental_source,
    async_remove_config_entry_device,
    async_setup_entry,
    async_unload_entry,
)
from custom_components.sensorbridge_partheland.config_service import ConfigService
from custom_components.sensorbridge_partheland.const import (
    CONFIG_ENTRY_VERSION,
    CONF_SELECTED_DEVICES,
    CONF_INCLUDE_DWD_POLLEN,
    CONF_INCLUDE_DWD_PRECIPITATION_BELGERSHAIN,
    CONF_INCLUDE_DWD_PRECIPITATION_BRANDIS,
    CONF_INCLUDE_GEOBOX_BRANDIS,
    DOMAIN,
    DWD_POLLEN_SOURCE,
    DWD_PRECIPITATION_STATIONS,
    EVENT_MQTT_CONNECTED,
    EVENT_MQTT_DISCONNECTED,
    GEOBOX_BRANDIS_SOURCE,
    PLATFORMS,
)
from custom_components.sensorbridge_partheland.coordinator import (
    SensorBridgeCoordinator,
)
from custom_components.sensorbridge_partheland.mqtt_service import MQTTService
from custom_components.sensorbridge_partheland.runtime import (
    SensorBridgeRuntimeData,
)


def _runtime(
    coordinator: AsyncMock | None = None,
    supplemental_coordinators: dict[str, AsyncMock] | None = None,
) -> SensorBridgeRuntimeData:
    runtime = SensorBridgeRuntimeData(
        config_service=Mock(),
        coordinator=coordinator or AsyncMock(),
        supplemental_coordinators=supplemental_coordinators or {},
    )
    runtime.pending_platforms = {str(platform) for platform in PLATFORMS}
    return runtime


def _prepare_setup(hass, mocker, runtimes, *, cleanup_error=None):
    mocker.patch(
        "custom_components.sensorbridge_partheland._async_create_runtime",
        new_callable=AsyncMock,
        side_effect=runtimes,
    )
    forward_entry_setups = mocker.patch.object(
        hass.config_entries,
        "async_forward_entry_setups",
        new_callable=AsyncMock,
    )
    mocker.patch(
        "custom_components.sensorbridge_partheland."
        "_async_cleanup_unselected_entities_and_devices",
        new_callable=AsyncMock,
        side_effect=cleanup_error,
    )
    return forward_entry_setups


async def test_home_assistant_loads_sensorbridge(hass):
    assert await async_setup_component(hass, DOMAIN, {})
    assert DOMAIN in hass.config.components

    icons = await async_get_icons(hass, "entity", [DOMAIN])
    sensor_icons = icons[DOMAIN]["sensor"]
    assert sensor_icons["legacy_device_meta"]["default"] == "mdi:sensor"
    assert sensor_icons["pollen_hazel"]["default"] == "mdi:flower-pollen"
    assert sensor_icons["water_level"]["default"] == "mdi:waves"
    assert sensor_icons["water_depth"]["default"] == "mdi:waves"


async def test_invalid_local_configuration_stops_setup_before_platforms(hass, mocker):
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    mocker.patch.object(ConfigService, "validate_config", return_value=False)
    forward = mocker.patch.object(hass.config_entries, "async_forward_entry_setups")

    with pytest.raises(ConfigEntryError) as exc:
        await async_setup_entry(hass, entry)
    assert exc.value.translation_domain == DOMAIN
    assert exc.value.translation_key == "invalid_local_configuration"

    forward.assert_not_awaited()
    assert getattr(entry, "runtime_data", None) is None


async def test_supplemental_constructor_failure_allows_mqtt_setup(hass, mocker, caplog):
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_INCLUDE_DWD_POLLEN: True})
    entry.add_to_hass(hass)
    runtime = _runtime()
    forward = _prepare_setup(hass, mocker, [runtime])
    mocker.patch(
        "custom_components.sensorbridge_partheland.coordinator.DwdPollenCoordinator",
        side_effect=ValueError("Pollenquelle fehlt"),
    )
    assert await async_setup_entry(hass, entry)
    forward.assert_awaited_once_with(entry, PLATFORMS)
    assert "Pollenquelle fehlt" in caplog.text
    assert not runtime.supplemental_coordinators
    assert not runtime.pending_supplemental_shutdowns


async def test_registry_cleanup_error_keeps_successfully_started_entry(hass, mocker, caplog):
    runtime = _runtime()
    forward = _prepare_setup(hass, mocker, [runtime], cleanup_error=RuntimeError("Registry gesperrt"))
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    assert await async_setup_entry(hass, entry)
    forward.assert_awaited_once_with(entry, PLATFORMS)
    assert entry.runtime_data is runtime
    assert "Registry gesperrt" in caplog.text
    runtime.coordinator.async_shutdown.assert_not_awaited()


async def test_setup_sets_entry_runtime_data(hass, mocker):
    coordinator = AsyncMock()
    runtime = _runtime(coordinator)
    _prepare_setup(hass, mocker, [runtime])
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)

    assert await async_setup_entry(hass, entry) is True

    assert entry.runtime_data is runtime
    assert entry.runtime_data.coordinator is coordinator
    assert entry.runtime_data.supplemental_coordinators == {}


async def test_supplemental_setup_failure_is_isolated(hass, mocker):
    coordinator = AsyncMock()
    pollen_coordinator = AsyncMock()
    precipitation_coordinator = AsyncMock()
    precipitation_coordinator.async_refresh.side_effect = RuntimeError(
        "supplemental setup failed"
    )
    runtime = _runtime(coordinator)
    _prepare_setup(hass, mocker, [runtime])
    mocker.patch(
        "custom_components.sensorbridge_partheland.coordinator.DwdPollenCoordinator",
        return_value=pollen_coordinator,
    )
    mocker.patch(
        "custom_components.sensorbridge_partheland.coordinator.DwdPrecipitationCoordinator",
        return_value=precipitation_coordinator,
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_INCLUDE_DWD_POLLEN: True,
            CONF_INCLUDE_DWD_PRECIPITATION_BRANDIS: True,
        },
    )
    entry.add_to_hass(hass)

    assert await async_setup_entry(hass, entry) is True

    coordinator.async_shutdown.assert_not_awaited()
    pollen_coordinator.async_shutdown.assert_not_awaited()
    precipitation_coordinator.async_shutdown.assert_awaited_once_with()
    assert entry.runtime_data is runtime
    assert runtime.supplemental_coordinators == {
        DWD_POLLEN_SOURCE: pollen_coordinator
    }


@pytest.mark.parametrize(
    "failing_source",
    [
        DWD_POLLEN_SOURCE,
        "dwd_precipitation_07362",
        "dwd_precipitation_07323",
        GEOBOX_BRANDIS_SOURCE,
    ],
)
async def test_each_supplemental_start_failure_is_isolated(
    hass, mocker, failing_source
):
    coordinator = AsyncMock()
    source_coordinators = {
        DWD_POLLEN_SOURCE: AsyncMock(),
        "dwd_precipitation_07362": AsyncMock(),
        "dwd_precipitation_07323": AsyncMock(),
        GEOBOX_BRANDIS_SOURCE: AsyncMock(),
    }
    source_coordinators[
        failing_source
    ].async_refresh.side_effect = RuntimeError("source failed")
    runtime = _runtime(coordinator)
    forward_entry_setups = _prepare_setup(hass, mocker, [runtime])
    mocker.patch(
        "custom_components.sensorbridge_partheland.coordinator.DwdPollenCoordinator",
        return_value=source_coordinators[DWD_POLLEN_SOURCE],
    )
    mocker.patch(
        "custom_components.sensorbridge_partheland.coordinator.DwdPrecipitationCoordinator",
        side_effect=lambda _hass, _entry, station_id: source_coordinators[
            DWD_PRECIPITATION_STATIONS[station_id]["source"]
        ],
    )
    mocker.patch(
        "custom_components.sensorbridge_partheland.coordinator.GeoBoxBrandisCoordinator",
        return_value=source_coordinators[GEOBOX_BRANDIS_SOURCE],
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_INCLUDE_DWD_POLLEN: True,
            CONF_INCLUDE_DWD_PRECIPITATION_BRANDIS: True,
            CONF_INCLUDE_DWD_PRECIPITATION_BELGERSHAIN: True,
            CONF_INCLUDE_GEOBOX_BRANDIS: True,
        },
    )
    entry.add_to_hass(hass)

    assert await async_setup_entry(hass, entry) is True

    forward_entry_setups.assert_awaited_once_with(entry, PLATFORMS)
    coordinator.async_shutdown.assert_not_awaited()
    assert set(runtime.supplemental_coordinators) == (
        set(source_coordinators) - {failing_source}
    )
    for source, supplemental in source_coordinators.items():
        supplemental.async_refresh.assert_awaited_once_with()
        if source == failing_source:
            supplemental.async_shutdown.assert_awaited_once_with()
        else:
            supplemental.async_shutdown.assert_not_awaited()


async def test_failed_supplemental_cleanup_is_not_entity_visible(hass, mocker):
    main_coordinator = AsyncMock()
    supplemental = AsyncMock()
    supplemental.async_refresh.side_effect = RuntimeError("source failed")
    supplemental.async_shutdown.side_effect = [
        RuntimeError("shutdown failed"),
        RuntimeError("still busy"),
        None,
    ]
    runtime = _runtime(main_coordinator)
    retry = mocker.patch("custom_components.sensorbridge_partheland.asyncio.sleep", new_callable=AsyncMock)

    await _async_start_supplemental_source(
        hass,
        runtime,
        DWD_POLLEN_SOURCE,
        lambda: supplemental,
    )

    assert runtime.supplemental_coordinators == {}
    assert runtime.pending_supplemental_shutdowns == {
        DWD_POLLEN_SOURCE: supplemental
    }

    await asyncio.wait_for(runtime.pending_supplemental_cleanup_task, 2)

    assert runtime.pending_supplemental_shutdowns == {}
    assert supplemental.async_shutdown.await_count == 3
    retry.assert_awaited_once_with(1)


async def test_unload_takes_over_pending_supplemental_shutdown(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    runtime = _runtime()
    runtime.pending_platforms.clear()
    entry.runtime_data = runtime
    supplemental = AsyncMock()
    supplemental.async_refresh.side_effect = RuntimeError("Start fehlgeschlagen")
    supplemental.async_shutdown.side_effect = [
        RuntimeError("Abbau fehlgeschlagen"), RuntimeError("Quelle noch belegt"), None,
    ]
    await _async_start_supplemental_source(hass, runtime, DWD_POLLEN_SOURCE, lambda: supplemental)
    task = runtime.pending_supplemental_cleanup_task
    try:
        async with asyncio.timeout(2):
            while supplemental.async_shutdown.await_count < 2:
                await asyncio.sleep(0)
        assert not task.done()
        assert await async_unload_entry(hass, entry)
        assert task.cancelled()
        assert runtime.pending_supplemental_cleanup_task is None
        assert not runtime.pending_supplemental_shutdowns
        supplemental.async_shutdown.assert_awaited_with()
        assert supplemental.async_shutdown.await_count == 3
        runtime.coordinator.async_shutdown.assert_awaited_once_with()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_transient_coordinator_failure_becomes_not_ready(hass, mocker):
    coordinator = AsyncMock()
    coordinator.async_start.side_effect = UpdateFailed(
        "mqtt unavailable"
    )
    runtime = _runtime(coordinator)
    _prepare_setup(hass, mocker, [runtime])
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)

    with pytest.raises(ConfigEntryNotReady) as exc:
        await async_setup_entry(hass, entry)
    assert exc.value.translation_domain == DOMAIN
    assert exc.value.translation_key == "startup_retry"
    assert str(exc.value.__cause__) == "mqtt unavailable"

    coordinator.async_shutdown.assert_awaited_once_with()
    assert entry.runtime_data is None


async def test_setup_cancellation_cleans_started_runtime(hass, mocker):
    coordinator = AsyncMock()
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def pending_refresh():
        started.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    async def cancel_after_refresh_started():
        await asyncio.wait_for(started.wait(), 2)
        raise asyncio.CancelledError

    supplemental = AsyncMock()
    supplemental.async_refresh.side_effect = pending_refresh
    mocker.patch(
        "custom_components.sensorbridge_partheland.coordinator.DwdPollenCoordinator",
        return_value=supplemental,
    )
    coordinator.async_start.side_effect = cancel_after_refresh_started
    runtime = _runtime(coordinator)
    _prepare_setup(hass, mocker, [runtime])
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_INCLUDE_DWD_POLLEN: True})
    entry.add_to_hass(hass)

    with pytest.raises(asyncio.CancelledError):
        await async_setup_entry(hass, entry)

    assert cancelled.is_set()
    supplemental.async_shutdown.assert_awaited_once_with()
    coordinator.async_shutdown.assert_awaited_once_with()
    assert entry.runtime_data is None


async def test_platform_setup_failure_rolls_back_complete_runtime(hass, mocker):
    coordinator = AsyncMock()
    pollen_coordinator = AsyncMock()
    runtime = _runtime(coordinator)
    forward_entry_setups = _prepare_setup(hass, mocker, [runtime])
    forward_entry_setups.side_effect = RuntimeError("platform setup failed")
    unload_platform = mocker.patch.object(
        hass.config_entries,
        "async_forward_entry_unload",
        new_callable=AsyncMock,
        return_value=True,
    )
    mocker.patch(
        "custom_components.sensorbridge_partheland.coordinator.DwdPollenCoordinator",
        return_value=pollen_coordinator,
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_INCLUDE_DWD_POLLEN: True},
    )
    entry.add_to_hass(hass)

    with pytest.raises(RuntimeError, match="platform setup failed"):
        await async_setup_entry(hass, entry)

    forward_entry_setups.assert_awaited_once_with(entry, PLATFORMS)
    assert unload_platform.await_count == len(PLATFORMS)
    assert {
        call.args[1] for call in unload_platform.await_args_list
    } == {str(platform) for platform in PLATFORMS}
    coordinator.async_shutdown.assert_awaited_once_with()
    pollen_coordinator.async_shutdown.assert_awaited_once_with()
    assert entry.runtime_data is None


async def test_failed_platform_unload_keeps_runtime_active(hass, mocker):
    coordinator = AsyncMock()
    supplemental = AsyncMock()
    runtime = _runtime(
        coordinator,
        {DWD_POLLEN_SOURCE: supplemental},
    )
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    entry.runtime_data = runtime
    unload_platform = mocker.patch.object(
        hass.config_entries,
        "async_forward_entry_unload",
        new_callable=AsyncMock,
        return_value=False,
    )

    assert await async_unload_entry(hass, entry) is False

    assert unload_platform.await_count == 3 * len(PLATFORMS)
    coordinator.async_shutdown.assert_not_awaited()
    supplemental.async_shutdown.assert_not_awaited()
    assert entry.runtime_data is runtime


@pytest.mark.parametrize("first_result", [False, ValueError("Plattform belegt")])
async def test_platform_unload_is_retried_before_failed_unload(hass, mocker, first_result):
    coordinator = AsyncMock()
    runtime = _runtime(coordinator)
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    entry.runtime_data = runtime
    platform_attempts = {}

    async def _unload_platform(_entry, platform):
        platform_attempts[platform] = platform_attempts.get(platform, 0) + 1
        if platform == str(PLATFORMS[-1]) and platform_attempts[platform] == 1:
            if isinstance(first_result, Exception):
                raise first_result
            return first_result
        return True

    unload_platform = mocker.patch.object(
        hass.config_entries,
        "async_forward_entry_unload",
        new_callable=AsyncMock,
        side_effect=_unload_platform,
    )

    assert await async_unload_entry(hass, entry) is True

    assert unload_platform.await_count == len(PLATFORMS) + 1
    assert all(
        platform_attempts[str(platform)] == 1 for platform in PLATFORMS[:-1]
    )
    assert platform_attempts[str(PLATFORMS[-1])] == 2
    coordinator.async_shutdown.assert_awaited_once_with()
    assert entry.runtime_data is None


async def test_unload_before_platform_start_and_repeated_unload(hass, mocker):
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    runtime = _runtime()
    runtime.pending_platforms.clear()
    entry.runtime_data = runtime
    unload = mocker.patch.object(hass.config_entries, "async_forward_entry_unload")

    assert await async_unload_entry(hass, entry)
    assert entry.runtime_data is None
    assert await async_unload_entry(hass, entry)
    unload.assert_not_awaited()
    runtime.coordinator.async_shutdown.assert_awaited_once_with()


async def test_unload_accepts_a_platform_that_never_started(hass, mocker):
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    runtime = _runtime()
    entry.runtime_data = runtime
    unload = mocker.patch.object(
        hass.config_entries, "async_forward_entry_unload",
        side_effect=ValueError("Platform sensor was never loaded"),
    )
    assert await async_unload_entry(hass, entry)
    unload.assert_awaited_once_with(entry, "sensor")
    runtime.coordinator.async_shutdown.assert_awaited_once_with()
    assert entry.runtime_data is None


async def test_successful_unload_shuts_runtime_down_once(hass, mocker):
    coordinator = AsyncMock()
    pollen_coordinator = AsyncMock()
    precipitation_coordinator = AsyncMock()
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    entry.runtime_data = _runtime(
        coordinator,
        {
            DWD_POLLEN_SOURCE: pollen_coordinator,
            "dwd_precipitation_07362": precipitation_coordinator,
        },
    )
    mocker.patch.object(
        hass.config_entries,
        "async_forward_entry_unload",
        new_callable=AsyncMock,
        return_value=True,
    )

    assert await async_unload_entry(hass, entry) is True

    coordinator.async_shutdown.assert_awaited_once_with()
    pollen_coordinator.async_shutdown.assert_awaited_once_with()
    precipitation_coordinator.async_shutdown.assert_awaited_once_with()
    assert entry.runtime_data is None


@pytest.mark.parametrize("failures", [1, 2])
async def test_unload_retries_failed_runtime_resources_internally(
    hass, mocker, failures
):
    coordinator = AsyncMock()
    failed_supplemental = AsyncMock()
    failed_supplemental.async_shutdown.side_effect = [
        RuntimeError("shutdown failed") for _ in range(failures)
    ] + [None]
    successful_supplemental = AsyncMock()
    runtime = _runtime(
        coordinator,
        {
            DWD_POLLEN_SOURCE: failed_supplemental,
            "dwd_precipitation_07362": successful_supplemental,
        },
    )
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    entry.runtime_data = runtime
    unload_platform = mocker.patch.object(
        hass.config_entries,
        "async_forward_entry_unload",
        new_callable=AsyncMock,
        return_value=True,
    )

    assert await async_unload_entry(hass, entry) is True

    assert unload_platform.await_count == len(PLATFORMS)
    coordinator.async_shutdown.assert_awaited_once_with()
    successful_supplemental.async_shutdown.assert_awaited_once_with()
    assert failed_supplemental.async_shutdown.await_count == failures + 1
    assert entry.runtime_data is None


@pytest.mark.parametrize("failed_source", ["mqtt", DWD_POLLEN_SOURCE])
async def test_incomplete_runtime_cleanup_keeps_home_assistant_reloadable(
    hass, mocker, failed_source
):
    coordinator = AsyncMock()
    pollen = AsyncMock()
    runtime = _runtime(coordinator, {DWD_POLLEN_SOURCE: pollen})
    failed, successful = (
        (coordinator, pollen) if failed_source == "mqtt" else (pollen, coordinator)
    )
    failed.async_shutdown.side_effect = RuntimeError("shutdown failed")
    replacement = _runtime(AsyncMock())
    _prepare_setup(hass, mocker, [runtime, replacement])
    schedule_cleanup = mocker.patch(
        "custom_components.sensorbridge_partheland._async_schedule_pending_runtime_cleanup"
    )
    entry = MockConfigEntry(domain=DOMAIN, version=CONFIG_ENTRY_VERSION, data={})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    unload_platform = mocker.patch.object(
        hass.config_entries,
        "async_forward_entry_unload",
        new_callable=AsyncMock,
        return_value=True,
    )

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert getattr(entry, "runtime_data", None) is None
    assert unload_platform.await_count == len(PLATFORMS)
    assert failed.async_shutdown.await_count == 3
    successful.async_shutdown.assert_awaited_once_with()
    assert hass.data[DOMAIN][_PENDING_RUNTIME_SHUTDOWNS][entry.entry_id] is runtime
    schedule_cleanup.assert_called_once_with(hass, entry, runtime)

    failed.async_shutdown.side_effect = None
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data is replacement
    assert failed.async_shutdown.await_count == 4
    successful.async_shutdown.assert_awaited_once_with()
    assert _PENDING_RUNTIME_SHUTDOWNS not in hass.data.get(DOMAIN, {})


async def test_pending_runtime_cleanup_retries_without_followup_setup(
    hass, mocker
):
    coordinator = AsyncMock()
    failed_supplemental = AsyncMock()
    failed_supplemental.async_shutdown.side_effect = [
        RuntimeError("shutdown failed"),
        RuntimeError("shutdown failed"),
        RuntimeError("shutdown failed"),
        None,
    ]
    runtime = _runtime(
        coordinator,
        {DWD_POLLEN_SOURCE: failed_supplemental},
    )
    runtime.platforms_unloaded = True
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    entry.runtime_data = runtime
    entry_id = entry.entry_id
    hass.data.setdefault(DOMAIN, {})[_PENDING_RUNTIME_SHUTDOWNS] = {
        entry_id: runtime
    }
    sleep = mocker.patch(
        "custom_components.sensorbridge_partheland.asyncio.sleep",
        new_callable=AsyncMock,
    )

    _async_schedule_pending_runtime_cleanup(hass, entry, runtime)
    task = hass.data[DOMAIN][_PENDING_RUNTIME_TASKS][entry_id][1]
    _async_schedule_pending_runtime_cleanup(hass, entry, runtime)
    assert hass.data[DOMAIN][_PENDING_RUNTIME_TASKS][entry_id][1] is task
    await asyncio.wait_for(task, 2)

    assert entry.runtime_data is None
    assert _PENDING_RUNTIME_TASKS not in hass.data[DOMAIN]
    assert failed_supplemental.async_shutdown.await_count == 4
    coordinator.async_shutdown.assert_awaited_once_with()
    sleep.assert_awaited_once_with(1)
    assert _PENDING_RUNTIME_SHUTDOWNS not in hass.data[DOMAIN]


def test_new_pending_runtime_replaces_stale_cleanup_task(hass, mocker):
    old_runtime = _runtime()
    new_runtime = _runtime()
    old_task = Mock()
    old_task.done.return_value = False
    new_task = Mock()
    new_task.done.return_value = False
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    entry_id = entry.entry_id
    hass.data.setdefault(DOMAIN, {})[_PENDING_RUNTIME_TASKS] = {
        entry_id: (old_runtime, old_task)
    }

    def _create_background_task(coroutine, _name, eager_start):
        coroutine.close()
        assert eager_start is False
        return new_task

    create_background_task = mocker.patch.object(
        hass,
        "async_create_background_task",
        side_effect=_create_background_task,
    )

    _async_schedule_pending_runtime_cleanup(
        hass, entry, new_runtime
    )

    create_background_task.assert_called_once()
    assert hass.data[DOMAIN][_PENDING_RUNTIME_TASKS][entry_id] == (
        new_runtime,
        new_task,
    )


async def test_setup_cleans_pending_unload_runtime_before_new_runtime(
    hass, mocker
):
    old_coordinator = AsyncMock()
    old_supplemental = AsyncMock()
    old_runtime = _runtime(
        old_coordinator,
        {DWD_POLLEN_SOURCE: old_supplemental},
    )
    old_runtime.platforms_unloaded = True
    old_runtime.coordinator_shutdown = True
    new_runtime = _runtime(AsyncMock())
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    entry.runtime_data = None
    hass.data.setdefault(DOMAIN, {})[_PENDING_RUNTIME_SHUTDOWNS] = {
        entry.entry_id: old_runtime
    }
    _prepare_setup(hass, mocker, [new_runtime])

    assert await async_setup_entry(hass, entry) is True

    old_supplemental.async_shutdown.assert_awaited_once_with()
    assert _PENDING_RUNTIME_SHUTDOWNS not in hass.data[DOMAIN]
    assert entry.runtime_data is new_runtime


async def test_setup_does_not_replace_incompletely_stopped_runtime(
    hass, mocker
):
    coordinator = AsyncMock()
    failed_supplemental = AsyncMock()
    failed_supplemental.async_shutdown.side_effect = RuntimeError(
        "shutdown failed"
    )
    runtime = _runtime(
        coordinator,
        {DWD_POLLEN_SOURCE: failed_supplemental},
    )
    runtime.platforms_unloaded = True
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    entry.runtime_data = runtime
    create_runtime = mocker.patch(
        "custom_components.sensorbridge_partheland._async_create_runtime",
        new_callable=AsyncMock,
    )

    with pytest.raises(ConfigEntryNotReady) as exc:
        await async_setup_entry(hass, entry)
    assert exc.value.translation_domain == DOMAIN
    assert exc.value.translation_key == "previous_runtime_cleanup"

    assert failed_supplemental.async_shutdown.await_count == 3
    coordinator.async_shutdown.assert_awaited_once_with()
    create_runtime.assert_not_awaited()
    assert entry.runtime_data is runtime


async def test_failed_setup_schedules_incomplete_runtime_shutdown(
    hass, mocker
):
    coordinator = AsyncMock()
    coordinator.async_shutdown.side_effect = RuntimeError("shutdown failed")
    runtime = _runtime(coordinator)
    forward_entry_setups = _prepare_setup(hass, mocker, [runtime])
    forward_entry_setups.side_effect = RuntimeError("platform setup failed")
    mocker.patch.object(
        hass.config_entries,
        "async_forward_entry_unload",
        new_callable=AsyncMock,
        return_value=True,
    )
    schedule_cleanup = mocker.patch(
        "custom_components.sensorbridge_partheland."
        "_async_schedule_pending_runtime_cleanup"
    )
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)

    with pytest.raises(RuntimeError, match="platform setup failed"):
        await async_setup_entry(hass, entry)

    assert coordinator.async_shutdown.await_count == 3
    assert entry.runtime_data is runtime
    assert (
        hass.data[DOMAIN][_PENDING_RUNTIME_SHUTDOWNS][entry.entry_id]
        is runtime
    )
    schedule_cleanup.assert_called_once_with(hass, entry, runtime)

    with pytest.raises(ConfigEntryNotReady) as exc:
        await async_setup_entry(hass, entry)
    assert exc.value.translation_domain == DOMAIN
    assert exc.value.translation_key == "pending_runtime_cleanup"

    assert coordinator.async_shutdown.await_count == 6
    forward_entry_setups.assert_awaited_once()
    assert hass.data[DOMAIN][_PENDING_RUNTIME_SHUTDOWNS][entry.entry_id] is runtime


@pytest.mark.parametrize(
    "rollback_failure",
    [False, RuntimeError("rollback failed")],
)
async def test_failed_setup_rollback_is_retried_before_next_setup(
    hass, mocker, rollback_failure
):
    old_coordinator = AsyncMock()
    old_runtime = _runtime(old_coordinator)
    new_runtime = _runtime(AsyncMock())
    forward_entry_setups = _prepare_setup(
        hass, mocker, [old_runtime, new_runtime]
    )
    forward_entry_setups.side_effect = RuntimeError("platform setup failed")
    unload_platform = mocker.patch.object(
        hass.config_entries,
        "async_forward_entry_unload",
        new_callable=AsyncMock,
    )
    if isinstance(rollback_failure, Exception):
        unload_platform.side_effect = rollback_failure
    else:
        unload_platform.return_value = rollback_failure
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    schedule_cleanup = mocker.patch(
        "custom_components.sensorbridge_partheland."
        "_async_schedule_pending_runtime_cleanup"
    )

    with pytest.raises(RuntimeError, match="platform setup failed"):
        await async_setup_entry(hass, entry)

    assert entry.runtime_data is old_runtime
    assert old_runtime.platforms_unloaded is False
    old_coordinator.async_shutdown.assert_not_awaited()
    schedule_cleanup.assert_called_once_with(hass, entry, old_runtime)

    unload_platform.side_effect = None
    unload_platform.return_value = True
    forward_entry_setups.side_effect = None

    assert await async_setup_entry(hass, entry) is True

    assert unload_platform.await_count == 4 * len(PLATFORMS)
    old_coordinator.async_shutdown.assert_awaited_once_with()
    assert entry.runtime_data is new_runtime


async def test_coordinator_shutdown_retries_only_failed_steps(mocker):
    coordinator = object.__new__(SensorBridgeCoordinator)
    coordinator._base_shutdown_complete = False
    coordinator._mqtt_disconnect_complete = False
    coordinator._mqtt_state_dirty = False
    coordinator._mqtt_state_save_scheduled = False
    coordinator._async_save_mqtt_state = AsyncMock()
    coordinator._mqtt_topics = ["topic/a"]
    successful_unsub = Mock()
    retrying_unsub = Mock(
        side_effect=[RuntimeError("listener failed"), None]
    )
    coordinator._mqtt_unsubs = [successful_unsub, retrying_unsub]
    coordinator.mqtt_service = Mock(
        unsubscribe=AsyncMock(),
        disconnect=AsyncMock(
            side_effect=[RuntimeError("disconnect failed"), None]
        ),
    )
    coordinator.error_handler = Mock(handle_error=AsyncMock())
    base_shutdown = mocker.patch.object(
        DataUpdateCoordinator,
        "async_shutdown",
        new_callable=AsyncMock,
    )

    with pytest.raises(RuntimeError, match="Coordinator-Shutdown"):
        await coordinator.async_shutdown()

    await coordinator.async_shutdown()

    base_shutdown.assert_awaited_once_with()
    coordinator.mqtt_service.unsubscribe.assert_awaited_once_with("topic/a")
    assert coordinator.mqtt_service.disconnect.await_count == 2
    successful_unsub.assert_called_once_with()
    assert retrying_unsub.call_count == 2
    assert coordinator._mqtt_topics == []
    assert coordinator._mqtt_unsubs == []


async def test_removing_a_selected_device_forgets_its_mqtt_state(hass, mocker):
    coordinator = Mock(async_forget_mqtt_state=AsyncMock())
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_SELECTED_DEVICES: ["device-a"]},
    )
    entry.add_to_hass(hass)
    entry.runtime_data = SensorBridgeRuntimeData(
        config_service=Mock(),
        coordinator=coordinator,
        supplemental_coordinators={},
    )
    device_entry = Mock(
        id="device-registry-id",
        identifiers={(DOMAIN, "device-a")},
    )
    entity_registry = Mock(entities={})
    device_registry = Mock()
    mocker.patch(
        "custom_components.sensorbridge_partheland.er.async_get",
        return_value=entity_registry,
    )
    mocker.patch(
        "custom_components.sensorbridge_partheland.dr.async_get",
        return_value=device_registry,
    )

    assert await async_remove_config_entry_device(hass, entry, device_entry)

    coordinator.async_forget_mqtt_state.assert_awaited_once_with("device-a")
    device_registry.async_remove_device.assert_called_once_with(device_entry.id)
    device_registry.async_update_device.assert_not_called()


async def test_coordinator_preserves_unexpected_start_error():
    coordinator = object.__new__(SensorBridgeCoordinator)
    coordinator._setup_mqtt_topics = AsyncMock(
        side_effect=RuntimeError("programming error")
    )
    coordinator.error_handler = Mock(handle_error=AsyncMock())

    with pytest.raises(RuntimeError, match="programming error"):
        await coordinator.async_start()

    coordinator.error_handler.handle_error.assert_awaited_once()


async def test_mqtt_connection_events_are_scoped_to_entry(hass):
    entry = MockConfigEntry(domain=DOMAIN, entry_id="entry-a", data={})
    entry.add_to_hass(hass)
    coordinator = SensorBridgeCoordinator(
        hass, entry, Mock(), Mock(is_connected=True), Mock(), Mock()
    )
    notify = Mock()
    remove_listener = coordinator.async_add_listener(notify)
    try:
        for handler in (coordinator._on_mqtt_connected_event, coordinator._on_mqtt_disconnected_event):
            await handler(Mock(data={"entry_id": "entry-b"}))
        notify.assert_not_called()
        await coordinator._on_mqtt_connected_event(Mock(data={"entry_id": "entry-a"}))
        assert notify.call_count == 1
        await coordinator._on_mqtt_disconnected_event(Mock(data={"entry_id": "entry-a"}))
        assert notify.call_count == 2
        assert not coordinator.last_update_success
    finally:
        remove_listener()
        await DataUpdateCoordinator.async_shutdown(coordinator)


async def test_mqtt_service_emits_entry_scoped_connection_event(hass):
    config_service = Mock()
    service = MQTTService(hass, config_service, "entry-a")
    service._resubscribe_all = AsyncMock()
    events = []

    @callback
    def record_event(event):
        events.append(event)

    remove_connected_listener = hass.bus.async_listen(
        EVENT_MQTT_CONNECTED, record_event
    )
    remove_disconnected_listener = hass.bus.async_listen(
        EVENT_MQTT_DISCONNECTED, record_event
    )
    processor = asyncio.create_task(service._process_events())

    try:
        await service._event_queue.put(("connect", None))
        await service._event_queue.put(("disconnect", None))
        await service._event_queue.join()
    finally:
        processor.cancel()
        with suppress(asyncio.CancelledError):
            await processor
        remove_connected_listener()
        remove_disconnected_listener()

    service._resubscribe_all.assert_awaited_once_with()
    assert [event.event_type for event in events] == [
        EVENT_MQTT_CONNECTED,
        EVENT_MQTT_DISCONNECTED,
    ]
    assert [event.data for event in events] == [
        {"entry_id": "entry-a"},
        {"entry_id": "entry-a"},
    ]


async def test_entries_receive_separate_runtime_objects(hass, mocker):
    first_coordinator = AsyncMock()
    second_coordinator = AsyncMock()
    first_runtime = _runtime(first_coordinator)
    second_runtime = _runtime(second_coordinator)
    _prepare_setup(hass, mocker, [first_runtime, second_runtime])
    first_entry = MockConfigEntry(domain=DOMAIN, data={})
    second_entry = MockConfigEntry(domain=DOMAIN, data={})
    first_entry.add_to_hass(hass)
    second_entry.add_to_hass(hass)

    assert await async_setup_entry(hass, first_entry) is True
    assert await async_setup_entry(hass, second_entry) is True

    assert first_entry.runtime_data is first_runtime
    assert second_entry.runtime_data is second_runtime
    assert first_entry.runtime_data is not second_entry.runtime_data
    assert first_entry.runtime_data.coordinator is first_coordinator
    assert second_entry.runtime_data.coordinator is second_coordinator
