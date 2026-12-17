from __future__ import annotations

import time
from unittest.mock import PropertyMock

from aiohttp import ClientError
import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from custom_components.sensorbridge_partheland.api_client import DeviceCatalogClient
from custom_components.sensorbridge_partheland.const import (
    CONF_DEVICE_METADATA,
    CONF_INCLUDE_DWD_POLLEN,
    CONF_INCLUDE_DWD_PRECIPITATION_BELGERSHAIN,
    CONF_INCLUDE_DWD_PRECIPITATION_BRANDIS,
    CONF_INCLUDE_GEOBOX_BRANDIS,
    CONF_SELECTED_DEVICES,
    CONF_SELECTED_MEDIAN_ENTITIES,
    CONFIG_ENTRY_VERSION,
    DOMAIN,
)
from custom_components.sensorbridge_partheland.coordinator import (
    DwdPollenCoordinator,
    DwdPrecipitationCoordinator,
    GeoBoxBrandisCoordinator,
)
from custom_components.sensorbridge_partheland.mqtt_service import MQTTService


@pytest.fixture
async def diagnostics_entry(hass, mocker):
    station = {
        "id": "LDDS75_Naunhof_1",
        "name": "Parthe 1",
        "type": "WaterLevel",
        "topic_pattern": "sensoren/privater-kanal",
        "latitude": 51.123456,
        "longitude": 12.654321,
        "external_urls": {"makerspace": "https://privat.example.test/messstelle"},
        "sensors": ["water_level"],
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=CONFIG_ENTRY_VERSION,
        title="Privater Eintrag",
        unique_id="interne-kennung",
        data={
            CONF_DEVICE_METADATA: {station["id"]: station},
            CONF_SELECTED_DEVICES: ["alte-auswahl", "zweite-alte-quelle"],
            "auth": [{"password": "test-passwort", "token": "test-zugang"}],
        },
        options={
            CONF_SELECTED_DEVICES: [station["id"]],
            CONF_SELECTED_MEDIAN_ENTITIES: ["median_Naunhof"],
            CONF_INCLUDE_DWD_POLLEN: True,
            CONF_INCLUDE_DWD_PRECIPITATION_BRANDIS: True,
            CONF_INCLUDE_DWD_PRECIPITATION_BELGERSHAIN: True,
            CONF_INCLUDE_GEOBOX_BRANDIS: True,
            "private": "vertrauliche-option",
        },
    )
    entry.add_to_hass(hass)
    mocker.patch.object(DeviceCatalogClient, "async_get_devices", return_value=[station])
    mocker.patch.object(MQTTService, "async_verify_subscriptions", return_value=None)
    mocker.patch.object(MQTTService, "is_connected", new_callable=PropertyMock, return_value=True)
    mocker.patch.object(DwdPollenCoordinator, "_async_fetch_source", return_value={})
    mocker.patch.object(DwdPrecipitationCoordinator, "_async_fetch_source", return_value={})
    mocker.patch.object(
        GeoBoxBrandisCoordinator, "_async_fetch_source", side_effect=ClientError("privater-fehler")
    )
    assert await async_setup_component(hass, "diagnostics", {})
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    try:
        yield entry
    finally:
        if entry.state is ConfigEntryState.LOADED:
            await hass.config_entries.async_unload(entry.entry_id)


async def _download(client, entry):
    response = await client.get(f"/api/diagnostics/config_entry/{entry.entry_id}")
    assert response.status == 200
    assert response.content_type == "application/json"
    assert response.content_disposition.type == "attachment"
    assert response.content_disposition.filename.endswith(".json")
    text = (await response.text()).casefold()
    for private in (
        "LDDS75", "Naunhof", "Parthe 1", "privater-kanal", "senseBox:home/",
        "51.123456", "12.654321", "privat.example.test", "Privater Eintrag",
        "interne-kennung", "alte-auswahl", "test-passwort", "test-zugang",
        "vertrauliche-option", "privater-fehler", "privater-messwert", "Brandis",
        "Belgershain", "geobox_brandis_01038", "dwd_precipitation_07362",
        "dwd_precipitation_07323",
    ):
        assert private.casefold() not in text
    return (await response.json())["data"]


async def test_anonymous_entry_download(hass_client, diagnostics_entry):
    client = await hass_client()
    coordinator = diagnostics_entry.runtime_data.coordinator
    mqtt = coordinator.mqtt_service
    topic = "sensoren/privater-kanal"
    mqtt._active_subscriptions.add(topic)
    mqtt._topic_confirmed_at[topic] = time.monotonic()
    coordinator.data["median_Naunhof"] = {"raw": "privater-messwert"}

    data = await _download(client, diagnostics_entry)
    assert data == {
        "config_entry": {"version": CONFIG_ENTRY_VERSION, "state": "loaded"},
        "station_count": 1,
        "median_count": 1,
        "supplemental_sources": [
            {"type": "dwd_pollen", "last_update_success": True},
            {"type": "dwd_precipitation", "last_update_success": True},
            {"type": "dwd_precipitation", "last_update_success": True},
            {"type": "geobox", "last_update_success": False},
        ],
        "mqtt": {
            "connected": True,
            "confirmed_subscriptions": 1,
            "stations": [{
                "subscription_confirmed": True,
                "status": "Unbekannt",
                "inactivity_limit_seconds": 5400,
            }],
            "medians": [{
                "subscription_confirmed": False,
                "status": "Offline",
                "inactivity_limit_seconds": 1800,
            }],
        },
    }
    mqtt._topic_confirmed_at[topic] -= 5400
    stale = await _download(client, diagnostics_entry)
    assert stale["mqtt"]["stations"][0]["status"] == "Veraltet"
    await coordinator.update_sensor_data("LDDS75_Naunhof_1", {"water_level": 32.4})
    recovered = await _download(client, diagnostics_entry)
    assert recovered["mqtt"]["stations"][0]["status"] == "Online"


async def test_unloaded_entry_keeps_only_configured_sources(hass, hass_client, diagnostics_entry):
    entry = diagnostics_entry
    assert await hass.config_entries.async_unload(entry.entry_id)
    hass.config_entries.async_update_entry(entry, options={CONF_INCLUDE_DWD_POLLEN: True})
    data = await _download(await hass_client(), entry)
    assert data == {
        "config_entry": {"version": CONFIG_ENTRY_VERSION, "state": "not_loaded"},
        "station_count": 2,
        "median_count": 0,
        "supplemental_sources": [{"type": "dwd_pollen", "last_update_success": None}],
        "mqtt": None,
    }


async def test_disconnect_hides_old_confirmations(hass_client, diagnostics_entry, mocker):
    mqtt = diagnostics_entry.runtime_data.coordinator.mqtt_service
    mqtt._active_subscriptions.update(mqtt._callbacks)
    mocker.patch.object(MQTTService, "is_connected", new_callable=PropertyMock, return_value=False)
    data = await _download(await hass_client(), diagnostics_entry)
    assert data["mqtt"]["connected"] is False
    assert data["mqtt"]["confirmed_subscriptions"] == 0
    for group in ("stations", "medians"):
        assert data["mqtt"][group][0]["status"] == "Offline"
        assert data["mqtt"][group][0]["subscription_confirmed"] is False
