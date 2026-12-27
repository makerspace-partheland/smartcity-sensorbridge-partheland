import asyncio
from collections import deque
from contextlib import suppress
from datetime import UTC, datetime
from types import SimpleNamespace

import paho.mqtt.client as paho
import pytest
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.setup import async_setup_component

from custom_components.sensorbridge_partheland.api_client import (
    DeviceCatalogClient,
    DeviceCatalogError,
)
from custom_components.sensorbridge_partheland.config_flow import _option_label
from custom_components.sensorbridge_partheland.config_service import ConfigService
from custom_components.sensorbridge_partheland.const import (
    CONF_DEVICE_METADATA,
    CONF_INCLUDE_DWD_POLLEN,
    CONF_INCLUDE_DWD_PRECIPITATION_BELGERSHAIN,
    CONF_INCLUDE_DWD_PRECIPITATION_BRANDIS,
    CONF_INCLUDE_GEOBOX_BRANDIS,
    CONF_SEARCH_TERM,
    CONF_SELECTED_DEVICES,
    CONF_SELECTED_MEDIAN_ENTITIES,
    DOMAIN,
    NAME,
)


@pytest.fixture
def mock_config_service(mocker):
    """Mock für ConfigService mit realistischen Daten."""
    service = mocker.AsyncMock()

    # Core validation methods
    service.validate_config.return_value = True
    service.load_config.return_value = {
        "devices": {
            "sensebox": [
                {
                    "id": "Naunhof_Nr1",
                    "name": "Station Naunhof Nr 1",
                    "sensors": ["temperature", "humidity"],
                },
                {
                    "id": "Naunhof_Nr2",
                    "name": "Station Naunhof Nr 2",
                    "sensors": ["temperature"],
                },
            ]
        },
        "median_entities": [
            {
                "id": "median_Naunhof",
                "name": "Median Naunhof",
                "sensors": ["temperature", "humidity", "pm25"],
            }
        ],
    }

    # Device and entity retrieval
    service.get_devices.return_value = {
        "sensebox": [
            {
                "id": "Naunhof_Nr1",
                "name": "Station Naunhof Nr 1",
                "sensors": ["temperature", "humidity"],
            },
            {
                "id": "Naunhof_Nr2",
                "name": "Station Naunhof Nr 2",
                "sensors": ["temperature"],
            },
        ],
    }
    service.get_selection_candidates.return_value = {
        "senseBox": [
            {
                "id": "Naunhof_Nr1",
                "name": "Station Naunhof Nr 1",
                "type": "senseBox",
                "api_type": "SenseBoxDevice",
                "sensors": ["temperature", "humidity"],
            },
            {
                "id": "Naunhof_Nr2",
                "name": "Station Naunhof Nr 2",
                "type": "senseBox",
                "api_type": "SenseBoxDevice",
                "sensors": ["temperature"],
            },
        ],
        "WaterLevel": [
            {
                "id": "PEGEL_001",
                "name": "Pegel Kleinpösna",
                "type": "WaterLevel",
                "api_type": "WaterLevelDevice",
                "sensors": ["water_level"],
            }
        ],
        "Temperature": [
            {
                "id": "TEMP_001",
                "name": "Messpunkt Dreiskau",
                "type": "Temperature",
                "api_type": "TemperatureDevice",
                "sensors": ["air_temperature"],
            }
        ],
        "Moisture": [
            {
                "id": "MOIST_001",
                "name": "Feldsensor Belgershain",
                "type": "Moisture",
                "api_type": "MoistureDevice",
                "sensors": ["soil_moisture"],
            }
        ],
    }
    metadata = {
        "Naunhof_Nr1": {
            "id": "Naunhof_Nr1",
            "name": "Station Naunhof Nr 1",
            "type": "senseBox",
            "sensors": ["temperature", "humidity"],
            "topic_pattern": "senseBox:home/Naunhof_Nr1",
        },
        "Naunhof_Nr2": {
            "id": "Naunhof_Nr2",
            "name": "Station Naunhof Nr 2",
            "type": "senseBox",
            "sensors": ["temperature"],
            "topic_pattern": "senseBox:home/Naunhof_Nr2",
        },
        "PEGEL_001": {
            "id": "PEGEL_001",
            "name": "Pegel Kleinpösna",
            "type": "WaterLevel",
            "sensors": ["water_level"],
            "sensor_metadata": {"water_level": {"unit": "m"}},
            "topic_pattern": "sensoren/PEGEL_001",
        },
        "TEMP_001": {
            "id": "TEMP_001",
            "name": "Messpunkt Dreiskau",
            "type": "Temperature",
            "sensors": ["air_temperature"],
            "sensor_metadata": {"air_temperature": {"unit": "°C"}},
            "topic_pattern": "sensoren/TEMP_001",
        },
        "MOIST_001": {
            "id": "MOIST_001",
            "name": "Feldsensor Belgershain",
            "type": "Moisture",
            "sensors": ["soil_moisture"],
            "sensor_metadata": {"soil_moisture": {"unit": "%"}},
            "topic_pattern": "sensoren/MOIST_001",
        },
    }
    service.snapshot_devices.side_effect = lambda device_ids: {
        device_id: metadata[device_id] for device_id in device_ids
    }
    service.get_device_by_id.side_effect = metadata.get
    service.get_mqtt_config.return_value = {"broker_url": "wss://mqtt.example.invalid/mqtt"}
    service.register_entry_data = mocker.Mock()
    service.get_device_categories.return_value = {"sensebox": "SenseBox"}
    service.get_ui_text.return_value = {
        "sensor": "Sensor",
        "sensors": "Sensoren",
    }
    service.get_median_entities.return_value = [
        {
            "id": "median_Naunhof",
            "name": "Median Naunhof",
            "sensors": ["temperature", "humidity", "pm25"],
            "topic_pattern": "senseBox:home/median/Naunhof",
        }
    ]

    return service


@pytest.fixture
def mock_integration_setup(mocker, mock_config_service):
    """Mock für die Integration Setup, um den ConfigService korrekt zu injizieren."""

    # Mock async_setup_entry um echte Coordinator-Erstellung zu verhindern
    mocker.patch(
        "custom_components.sensorbridge_partheland.async_setup_entry",
        new=mocker.AsyncMock(return_value=True),
    )

    # Mock die hass.data Einträge
    def mock_hass_data(hass):
        if DOMAIN not in hass.data:
            hass.data[DOMAIN] = {}

        # Create proper service mocks
        mqtt_service = mocker.AsyncMock()
        mqtt_service.connect = mocker.AsyncMock(return_value=True)
        mqtt_service.disconnect = mocker.AsyncMock(return_value=True)
        mqtt_service.is_connected = mocker.AsyncMock(return_value=True)

        parser_service = mocker.AsyncMock()
        parser_service.parse_message = mocker.AsyncMock(
            return_value={
                "temperature": 23.5,
                "humidity": 45.2,
                "timestamp": "2025-01-01T12:00:00Z",
            }
        )

        entity_factory = mocker.AsyncMock()
        entity_factory.create_sensor_entities = mocker.AsyncMock(
            return_value=[
                {
                    "entity_id": "sensor.naunhof_nr1_temperature",
                    "name": "Temperature Naunhof Nr1",
                }
            ]
        )

        error_handler = mocker.AsyncMock()
        error_handler.handle_error = mocker.AsyncMock()

        translation_helper = mocker.AsyncMock()
        translation_helper.get_translation = mocker.AsyncMock(
            return_value="Translated Text"
        )

        # Store all services
        hass.data[DOMAIN]["config_service"] = mock_config_service
        hass.data[DOMAIN]["mqtt_service"] = mqtt_service
        hass.data[DOMAIN]["parser_service"] = parser_service
        hass.data[DOMAIN]["entity_factory"] = entity_factory
        hass.data[DOMAIN]["error_handler"] = error_handler
        hass.data[DOMAIN]["translation_helper"] = translation_helper

    # Mock direkt in hass.data
    def setup_mock_integration(
        hass, *, mock_mqtt_probe=True, mock_config_service_factory=True
    ):
        mock_hass_data(hass)
        if mock_mqtt_probe:
            mocker.patch(
                "custom_components.sensorbridge_partheland.config_flow.MQTTService",
                autospec=True,
            )

        # Verhindert das automatische echte Setup nach async_create_entry.
        mocker.patch.object(
            hass.config_entries,
            "async_setup",
            new=mocker.AsyncMock(return_value=True),
        )
        mocker.patch.object(
            hass.config_entries,
            "async_reload",
            new=mocker.AsyncMock(return_value=True),
        )

        if mock_config_service_factory:
            mocker.patch(
                "custom_components.sensorbridge_partheland.config_flow.ConfigService",
                return_value=mock_config_service,
            )

    return setup_mock_integration


@pytest.fixture
def mqtt_broker(hass, mocker):
    requests = asyncio.Queue()
    connect_results = deque()
    clients = []

    def create_client(**settings):
        client = mocker.Mock()
        client.connect.return_value = (
            connect_results.popleft() if connect_results else paho.MQTT_ERR_SUCCESS
        )
        client._thread.is_alive.return_value = True
        client.loop_start.side_effect = lambda: client.on_connect(client, None, {}, 0)

        def subscribe(topic, *args, **kwargs):
            mid = client.subscribe.call_count
            hass.loop.call_soon_threadsafe(requests.put_nowait, (client, topic, mid))
            return paho.MQTT_ERR_SUCCESS, mid

        client.subscribe.side_effect = subscribe
        clients.append((client, settings["client_id"]))
        return client

    mocker.patch(
        "custom_components.sensorbridge_partheland.mqtt_service.mqtt.Client",
        side_effect=create_client,
    )
    return SimpleNamespace(
        requests=requests, connect_results=connect_results, clients=clients
    )


async def _select_sources_for_mqtt_probe(hass):
    flow = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    flow_id = flow["flow_id"]
    await hass.config_entries.flow.async_configure(
        flow_id, {"next_step_id": "all_devices"}
    )
    await hass.config_entries.flow.async_configure(
        flow_id,
        {"stations": ["Naunhof_Nr1"], CONF_SELECTED_MEDIAN_ENTITIES: ["median_Naunhof"]},
    )
    return flow_id


async def _finish_after_broker_acknowledgements(
    hass, flow_id, mqtt_broker, *, disconnect_error=None
):
    finish = asyncio.create_task(
        hass.config_entries.flow.async_configure(flow_id, {"next_step_id": "finish"})
    )
    try:
        for expected_topic in ("senseBox:home/Naunhof_Nr1", "senseBox:home/median/Naunhof"):
            client, topic, mid = await asyncio.wait_for(mqtt_broker.requests.get(), timeout=5)
            assert topic == expected_topic
            assert not finish.done()
            assert not hass.config_entries.async_entries(DOMAIN)
            if disconnect_error is not None:
                client.disconnect.side_effect = disconnect_error
            client.on_subscribe(client, None, mid, [0])
        return await asyncio.wait_for(finish, timeout=5)
    finally:
        if not finish.done():
            finish.cancel()
            with suppress(asyncio.CancelledError):
                await finish


async def test_mqtt_probe_accepts_a_station_without_a_measurement(
    hass, mock_integration_setup, mqtt_broker
):
    mock_integration_setup(hass, mock_mqtt_probe=False)
    flow_id = await _select_sources_for_mqtt_probe(hass)
    result = await _finish_after_broker_acknowledgements(hass, flow_id, mqtt_broker)

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id is None
    (entry,) = hass.config_entries.async_entries(DOMAIN)
    assert entry.options[CONF_SELECTED_DEVICES] == ["Naunhof_Nr1"]
    assert entry.options[CONF_SELECTED_MEDIAN_ENTITIES] == ["median_Naunhof"]
    ((client, _),) = mqtt_broker.clients
    client.disconnect.assert_called()


@pytest.mark.parametrize(
    ("scenario", "failure"),
    [
        ("connection", "mqtt_connection_failed"),
        ("subscription", "mqtt_subscription_failed"),
        ("missing_topic", "mqtt_subscription_failed"),
        ("disconnect", "mqtt_connection_failed"),
    ],
    ids=[
        "mqtt_connection_failed",
        "mqtt_subscription_failed",
        "missing_topic",
        "disconnect_failed",
    ],
)
async def test_mqtt_probe_preserves_selection_and_allows_retry(
    hass,
    mock_integration_setup,
    mock_config_service,
    mqtt_broker,
    scenario,
    failure,
    caplog,
):
    mock_integration_setup(hass, mock_mqtt_probe=False)
    flow_id = await _select_sources_for_mqtt_probe(hass)
    if scenario == "connection":
        mqtt_broker.connect_results.append(paho.MQTT_ERR_NO_CONN)
        result = await hass.config_entries.flow.async_configure(
            flow_id, {"next_step_id": "finish"}
        )
    elif scenario == "subscription":
        finish = asyncio.create_task(
            hass.config_entries.flow.async_configure(flow_id, {"next_step_id": "finish"})
        )
        try:
            client, _, mid = await asyncio.wait_for(mqtt_broker.requests.get(), timeout=5)
            client.on_subscribe(client, None, mid, [128])
            result = await asyncio.wait_for(finish, timeout=5)
        finally:
            if not finish.done():
                finish.cancel()
                with suppress(asyncio.CancelledError):
                    await finish
    elif scenario == "missing_topic":
        lookup = mock_config_service.get_device_by_id.side_effect

        def lookup_without_topic(device_id):
            device = lookup(device_id)
            if device_id == "Naunhof_Nr1":
                return {key: value for key, value in device.items() if key != "topic_pattern"}
            return device

        mock_config_service.get_device_by_id.side_effect = lookup_without_topic
        try:
            result = await hass.config_entries.flow.async_configure(
                flow_id, {"next_step_id": "finish"}
            )
        finally:
            mock_config_service.get_device_by_id.side_effect = lookup
        assert not mqtt_broker.clients
    else:
        with caplog.at_level(
            "WARNING", logger="custom_components.sensorbridge_partheland.config_flow"
        ):
            result = await _finish_after_broker_acknowledgements(
                hass, flow_id, mqtt_broker, disconnect_error=OSError("Trennung fehlgeschlagen")
            )
        assert "Die MQTT-Prüfverbindung konnte nicht vollständig getrennt werden" in caplog.text

    assert result["type"] == FlowResultType.FORM
    assert result["flow_id"] == flow_id
    assert result["step_id"] == "device_selection"
    assert result["errors"] == {"base": failure}
    assert not hass.config_entries.async_entries(DOMAIN)
    defaults = {
        key.schema: key.default()
        for key in result["data_schema"].schema
        if key.schema in {"stations", CONF_SELECTED_MEDIAN_ENTITIES}
    }
    assert defaults == {
        "stations": ["Naunhof_Nr1"],
        CONF_SELECTED_MEDIAN_ENTITIES: ["median_Naunhof"],
    }
    result = await hass.config_entries.flow.async_configure(flow_id, defaults)
    assert result["type"] == FlowResultType.MENU
    retry = await _finish_after_broker_acknowledgements(hass, flow_id, mqtt_broker)
    assert retry["type"] == FlowResultType.CREATE_ENTRY
    assert retry["result"].unique_id is None
    (entry,) = hass.config_entries.async_entries(DOMAIN)
    assert entry.options[CONF_SELECTED_DEVICES] == ["Naunhof_Nr1"]
    assert entry.options[CONF_SELECTED_MEDIAN_ENTITIES] == ["median_Naunhof"]
    if scenario == "missing_topic":
        ((successful_client, _),) = mqtt_broker.clients
    else:
        (failed_client, first_id), (successful_client, second_id) = mqtt_broker.clients
        assert first_id != second_id
        failed_client.disconnect.assert_called()
    successful_client.disconnect.assert_called()


async def test_user_flow_shows_selection_form(
    hass: HomeAssistant, mock_config_service, mock_integration_setup
):
    """Der Flow startet mit der Wahl zwischen Suche und Gesamtansicht."""
    mock_integration_setup(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] == FlowResultType.MENU
    assert result["step_id"] == "user"
    assert result["menu_options"] == ["search", "all_devices"]


async def test_user_flow_abort_if_already_configured(
    hass: HomeAssistant, mock_config_service, mock_integration_setup
):
    """Ein zweiter Start sollte abbrechen, wenn bereits ein Eintrag existiert."""
    mock_integration_setup(hass)

    from pytest_homeassistant.common import MockConfigEntry

    open_dialog = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=NAME,
        data={CONF_SELECTED_DEVICES: [], CONF_SELECTED_MEDIAN_ENTITIES: []},
        unique_id="test_unique_id",
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] == FlowResultType.ABORT

    refreshed = await hass.config_entries.flow.async_configure(open_dialog["flow_id"])
    assert refreshed["type"] == FlowResultType.ABORT
    assert refreshed["reason"] == "already_configured"
    assert hass.config_entries.async_entries(DOMAIN) == [entry]


async def test_user_flow_create_entry(
    hass: HomeAssistant, mock_config_service, mock_integration_setup
):
    """Erstellen eines Eintrags nach Auswahl von Geräten/Median-Entities."""
    mock_integration_setup(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] == FlowResultType.MENU

    result2 = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"next_step_id": "all_devices"},
    )
    assert result2["type"] == FlowResultType.FORM
    assert result2["step_id"] == "device_selection"

    result3 = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            "stations": ["Naunhof_Nr1"],
            CONF_SELECTED_MEDIAN_ENTITIES: ["median_Naunhof"],
        },
    )
    assert result3["type"] == FlowResultType.MENU
    assert result3["step_id"] == "selection_menu"
    assert result3["description_placeholders"] == {
        "device_count": "1",
        "median_count": "1",
        "extra_count": "0",
    }

    result4 = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {"next_step_id": "finish"},
    )
    assert result4["type"] == FlowResultType.CREATE_ENTRY
    assert result4["result"].unique_id is None
    assert result4["title"] == NAME
    assert result4["options"][CONF_SELECTED_DEVICES] == ["Naunhof_Nr1"]
    assert result4["options"][CONF_SELECTED_MEDIAN_ENTITIES] == ["median_Naunhof"]
    assert set(result4["data"]) == {CONF_DEVICE_METADATA}
    assert "Naunhof_Nr1" in result4["data"][CONF_DEVICE_METADATA]
    assert result4["options"][CONF_INCLUDE_DWD_POLLEN] is False
    assert result4["options"][CONF_INCLUDE_DWD_PRECIPITATION_BRANDIS] is False
    assert result4["options"][CONF_INCLUDE_DWD_PRECIPITATION_BELGERSHAIN] is False
    assert result4["options"][CONF_INCLUDE_GEOBOX_BRANDIS] is False


async def test_user_flow_adds_dwd_pollen_source(
    hass: HomeAssistant, mock_config_service, mock_integration_setup
):
    """Die optionale DWD-Quelle wird erst nach ausdrücklicher Auswahl gespeichert."""
    mock_integration_setup(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "all_devices"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"stations": ["Naunhof_Nr1"]}
    )
    assert result["menu_options"] == [
        "search",
        "all_devices",
        "extras",
        "finish",
    ]

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "extras"}
    )
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "extras"
    schema_key = next(iter(result["data_schema"].schema))
    assert schema_key.schema == CONF_INCLUDE_DWD_POLLEN
    assert schema_key.default() is False

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_INCLUDE_DWD_POLLEN: True}
    )
    assert result["description_placeholders"]["extra_count"] == "1"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "finish"}
    )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id is None
    assert result["options"][CONF_INCLUDE_DWD_POLLEN] is True
    assert result["options"][CONF_SELECTED_DEVICES] == ["Naunhof_Nr1"]


async def test_user_flow_requires_a_primary_measurement_source_for_pollen(
    hass: HomeAssistant, mock_config_service, mock_integration_setup
):
    """Pollen bleibt bis zum Coordinator-Umbau eine echte Zusatzquelle."""
    mock_integration_setup(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "all_devices"}
    )
    await hass.config_entries.flow.async_configure(result["flow_id"], {})
    await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "extras"}
    )
    await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_INCLUDE_DWD_POLLEN: True}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "finish"}
    )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "device_selection"
    assert result["errors"] == {"base": "mindestens_eine_auswahl"}


async def test_user_flow_adds_dwd_precipitation_sources(
    hass: HomeAssistant, mock_config_service, mock_integration_setup
):
    """Beide festen öffentlichen DWD-Stationen sind einzeln auswählbar."""
    mock_integration_setup(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "all_devices"}
    )
    await hass.config_entries.flow.async_configure(
        result["flow_id"], {"stations": ["Naunhof_Nr1"]}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "extras"}
    )

    schema = {
        key.schema: key.default()
        for key in result["data_schema"].schema
    }
    assert schema == {
        CONF_INCLUDE_DWD_POLLEN: False,
        CONF_INCLUDE_DWD_PRECIPITATION_BRANDIS: False,
        CONF_INCLUDE_DWD_PRECIPITATION_BELGERSHAIN: False,
        CONF_INCLUDE_GEOBOX_BRANDIS: False,
    }

    await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_INCLUDE_DWD_POLLEN: False,
            CONF_INCLUDE_DWD_PRECIPITATION_BRANDIS: True,
            CONF_INCLUDE_DWD_PRECIPITATION_BELGERSHAIN: True,
            CONF_INCLUDE_GEOBOX_BRANDIS: True,
        },
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "finish"}
    )

    assert result["options"][CONF_INCLUDE_DWD_PRECIPITATION_BRANDIS] is True
    assert result["options"][CONF_INCLUDE_DWD_PRECIPITATION_BELGERSHAIN] is True
    assert result["options"][CONF_INCLUDE_GEOBOX_BRANDIS] is True


async def test_user_flow_accumulates_multiple_searches(
    hass: HomeAssistant, mock_config_service, mock_integration_setup
):
    """Auswahlen aus mehreren Suchläufen bleiben erhalten."""
    mock_integration_setup(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )

    search = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "search"}
    )
    assert search["description_placeholders"]["selected_count"] == "0"
    first = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SEARCH_TERM: "Nr 1"}
    )
    assert first["step_id"] == "device_selection"
    await hass.config_entries.flow.async_configure(
        result["flow_id"], {"stations": ["Naunhof_Nr1"]}
    )

    search = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "search"}
    )
    assert search["description_placeholders"]["selected_count"] == "1"
    second = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SEARCH_TERM: "Naunhof_Nr2"}
    )
    assert second["step_id"] == "device_selection"
    await hass.config_entries.flow.async_configure(
        result["flow_id"], {"stations": ["Naunhof_Nr2"]}
    )
    created = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "finish"}
    )

    assert created["type"] == FlowResultType.CREATE_ENTRY
    assert created["result"].unique_id is None
    assert created["options"][CONF_SELECTED_DEVICES] == [
        "Naunhof_Nr1",
        "Naunhof_Nr2",
    ]
    assert set(created["data"][CONF_DEVICE_METADATA]) == {
        "Naunhof_Nr1",
        "Naunhof_Nr2",
    }


async def test_user_flow_reports_search_without_matches(
    hass: HomeAssistant, mock_config_service, mock_integration_setup
):
    mock_integration_setup(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "search"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SEARCH_TERM: "nicht vorhanden"}
    )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "search"
    assert result["errors"] == {"base": "keine_treffer"}
    assert not hass.config_entries.async_entries(DOMAIN)

    configure = hass.config_entries.flow.async_configure
    flow_id = result["flow_id"]
    # Eine leere Suche zeigt wieder alle Gruppen.
    result = await configure(flow_id, {CONF_SEARCH_TERM: ""})
    assert result["step_id"] == "device_selection"
    assert {field.schema for field in result["data_schema"].schema} >= {
        "stations", "water_level", "temperature_moisture", CONF_SELECTED_MEDIAN_ENTITIES,
    }
    await configure(flow_id, {"stations": ["Naunhof_Nr1"]})
    menu = await configure(flow_id)
    assert menu["step_id"] == "selection_menu"
    assert menu["description_placeholders"]["device_count"] == "1"

    await configure(flow_id, {"next_step_id": "search"})
    await configure(flow_id, {CONF_SEARCH_TERM: "Nr 1"})
    refreshed = await configure(flow_id)
    assert refreshed["step_id"] == "device_selection"
    stations = next(key for key in refreshed["data_schema"].schema if key.schema == "stations")
    assert stations.default() == ["Naunhof_Nr1"]
    await configure(flow_id, {"stations": ["Naunhof_Nr1"]})
    result = await configure(flow_id, {"next_step_id": "finish"})
    assert result["type"] == FlowResultType.CREATE_ENTRY
    (entry,) = hass.config_entries.async_entries(DOMAIN)
    assert entry.options[CONF_SELECTED_DEVICES] == ["Naunhof_Nr1"]
    assert entry.unique_id is None


@pytest.mark.parametrize(
    ("query", "field", "expected_device", "expected_median"),
    [
        ("kleinpösna", "water_level", "PEGEL_001", None),
        ("TEMP_001", "temperature_moisture", "TEMP_001", None),
        ("MoistureDevice", "temperature_moisture", "MOIST_001", None),
        ("STATION NAUNHOF NR 1", "stations", "Naunhof_Nr1", None),
        ("Median Naunhof", CONF_SELECTED_MEDIAN_ENTITIES, None, "median_Naunhof"),
    ],
)
async def test_user_flow_searches_name_id_type_and_median(
    hass: HomeAssistant,
    mock_config_service,
    mock_integration_setup,
    query,
    field,
    expected_device,
    expected_median,
):
    """Suche trifft Anzeigename, Ort im Namen, ID, Typ und Median."""
    mock_integration_setup(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "search"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_SEARCH_TERM: query}
    )

    selection = {field: [expected_device or expected_median]}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], selection
    )
    assert result["type"] == FlowResultType.MENU
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "finish"}
    )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id is None
    assert result["options"][CONF_SELECTED_DEVICES] == (
        [expected_device] if expected_device else []
    )
    assert result["options"][CONF_SELECTED_MEDIAN_ENTITIES] == (
        [expected_median] if expected_median else []
    )


async def test_user_flow_selects_all_device_categories(
    hass: HomeAssistant, mock_config_service, mock_integration_setup
):
    """Alle Partheland-Gerätegruppen werden getrennt angeboten und gespeichert."""
    mock_integration_setup(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "all_devices"}
    )

    schema_fields = {
        key.schema: selector for key, selector in result["data_schema"].schema.items()
    }
    assert set(schema_fields) == {
        "stations",
        "water_level",
        "temperature_moisture",
        CONF_SELECTED_MEDIAN_ENTITIES,
    }

    await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            "stations": ["Naunhof_Nr1"],
            "water_level": ["PEGEL_001"],
            "temperature_moisture": ["TEMP_001", "MOIST_001"],
            CONF_SELECTED_MEDIAN_ENTITIES: ["median_Naunhof"],
        },
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "finish"}
    )

    assert result["options"][CONF_SELECTED_DEVICES] == [
        "MOIST_001",
        "Naunhof_Nr1",
        "PEGEL_001",
        "TEMP_001",
    ]
    metadata = result["data"][CONF_DEVICE_METADATA]
    assert set(metadata) == set(result["options"][CONF_SELECTED_DEVICES])
    assert metadata["PEGEL_001"]["type"] == "WaterLevel"
    assert metadata["PEGEL_001"]["sensor_metadata"] == {"water_level": {"unit": "m"}}
    assert metadata["PEGEL_001"]["topic_pattern"] == "sensoren/PEGEL_001"
    mock_config_service.snapshot_devices.assert_awaited_once_with(
        result["options"][CONF_SELECTED_DEVICES]
    )


async def test_user_flow_groups_unknown_types_as_other_measurement_sources(
    hass: HomeAssistant, mock_config_service, mock_integration_setup
):
    mock_integration_setup(hass)
    mock_config_service.get_selection_candidates.return_value["Unknown"] = [
        {
            "id": "unknown_measurement_source",
            "name": "Unbekannte Messquelle",
            "type": "Unknown",
            "sensors": ["temperature"],
        }
    ]

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "all_devices"}
    )
    schema_fields = {
        key.schema: selector for key, selector in result["data_schema"].schema.items()
    }

    assert "other" in schema_fields
    station_values = {
        option["value"] for option in schema_fields["stations"].config["options"]
    }
    other_values = {
        option["value"] for option in schema_fields["other"].config["options"]
    }
    assert "unknown_measurement_source" not in station_values
    assert other_values == {"unknown_measurement_source"}


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        ({"id": "Ammelshain_Nr1", "name": "Ammelshain", "sensors": ["a", "b"]},
         "Ammelshain (2 Sensoren)"),
        ({"id": "LDDS75_Naunhof_1", "name": "Parthe 1", "sensors": ["water_level"]},
         "Parthe 1 (1 Sensor)"),
        ({"id": "station_ohne_namen", "sensors": []}, "station_ohne_namen (0 Sensoren)"),
    ],
)
def test_option_labels_show_one_name_and_the_sensor_count(item, expected):
    assert _option_label(item, "Sensor", "Sensoren") == expected


async def test_reconfigure_keeps_entry_and_existing_settings_after_retry(
    hass: HomeAssistant, mock_config_service, mock_integration_setup, mocker,
):
    from pytest_homeassistant.common import MockConfigEntry

    from custom_components.sensorbridge_partheland.config_flow import ConfigFlow

    mock_integration_setup(hass)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=NAME,
        data={CONF_SELECTED_DEVICES: ["Naunhof_Nr1"], "other_data": "keep"},
        options={
            CONF_SELECTED_MEDIAN_ENTITIES: ["median_Naunhof"],
            CONF_INCLUDE_GEOBOX_BRANDIS: True,
            "other_option": "keep",
        },
        unique_id="existing-sensorbridge",
    )
    entry.add_to_hass(hass)
    mqtt_check = mocker.patch.object(
        ConfigFlow, "_async_check_mqtt", side_effect=["mqtt_connection_failed", None]
    )
    flow = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    flow_id = flow["flow_id"]
    assert flow["type"] == FlowResultType.MENU
    assert flow["step_id"] == "reconfigure"
    refreshed = await hass.config_entries.flow.async_configure(flow_id)
    assert refreshed["type"] == FlowResultType.MENU
    assert refreshed["step_id"] == "reconfigure"
    mock_config_service.get_selection_candidates.assert_awaited_once_with(["Naunhof_Nr1"])

    form = await hass.config_entries.flow.async_configure(
        flow_id, {"next_step_id": "all_devices"}
    )
    selection = {
        key.schema: key.default()
        for key in form["data_schema"].schema
        if key.schema in {"stations", CONF_SELECTED_MEDIAN_ENTITIES}
    }
    assert selection == {
        "stations": ["Naunhof_Nr1"],
        CONF_SELECTED_MEDIAN_ENTITIES: ["median_Naunhof"],
    }
    selection["stations"].append("Naunhof_Nr2")
    await hass.config_entries.flow.async_configure(flow_id, selection)
    failure = await hass.config_entries.flow.async_configure(
        flow_id, {"next_step_id": "finish"}
    )
    assert failure["errors"] == {"base": "mqtt_connection_failed"}
    assert entry.data == {CONF_SELECTED_DEVICES: ["Naunhof_Nr1"], "other_data": "keep"}
    hass.config_entries.async_reload.assert_not_awaited()

    await hass.config_entries.flow.async_configure(flow_id, selection)
    result = await hass.config_entries.flow.async_configure(
        flow_id, {"next_step_id": "finish"}
    )
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()

    assert hass.config_entries.async_entries(DOMAIN) == [entry]
    assert entry.unique_id == "existing-sensorbridge"
    assert entry.options[CONF_SELECTED_DEVICES] == selection["stations"]
    assert entry.options[CONF_SELECTED_MEDIAN_ENTITIES] == ["median_Naunhof"]
    assert entry.options[CONF_INCLUDE_GEOBOX_BRANDIS] is True
    assert entry.options["other_option"] == "keep"
    assert set(entry.data[CONF_DEVICE_METADATA]) == set(selection["stations"])
    assert entry.data["other_data"] == "keep"
    assert CONF_SELECTED_DEVICES not in entry.data
    assert mqtt_check.await_count == 2
    hass.config_entries.async_reload.assert_awaited_once_with(entry.entry_id)


@pytest.mark.parametrize("selected_station", ["Naunhof_Nr1", "Naunhof_Nr2"])
async def test_options_flow_sync_entry(
    hass: HomeAssistant, mock_config_service, mock_integration_setup, selected_station
):
    """Optionsflow startet synchron (kein Coroutine) und aktualisiert den Eintrag."""
    mock_integration_setup(hass)

    from pytest_homeassistant.common import MockConfigEntry

    entry = MockConfigEntry(
        domain=DOMAIN,
        title=NAME,
        data={
            CONF_SELECTED_DEVICES: ["Naunhof_Nr2"],
            "other_data": "keep",
        },
        options={
            CONF_SELECTED_DEVICES: ["Naunhof_Nr1"],
            CONF_SELECTED_MEDIAN_ENTITIES: [],
            CONF_INCLUDE_DWD_POLLEN: False,
            CONF_INCLUDE_DWD_PRECIPITATION_BRANDIS: False,
            CONF_INCLUDE_DWD_PRECIPITATION_BELGERSHAIN: False,
            CONF_INCLUDE_GEOBOX_BRANDIS: True,
            CONF_DEVICE_METADATA: {"other_option": "keep"},
            "other_option": "keep",
        },
        unique_id="test2_unique_id",
        entry_id="test2",
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    confirmation = result
    assert confirmation["type"] == FlowResultType.FORM
    assert confirmation["step_id"] == "device_selection"
    assert confirmation["last_step"] is True
    assert entry.options[CONF_SELECTED_DEVICES] == ["Naunhof_Nr1"]

    result3 = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"stations": sorted({"Naunhof_Nr1", selected_station})},
    )
    assert result3["type"] == FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    updated = hass.config_entries.async_get_entry(entry.entry_id)
    expected_stations = sorted({"Naunhof_Nr1", selected_station})
    assert updated.options[CONF_SELECTED_DEVICES] == expected_stations
    assert updated.options[CONF_SELECTED_MEDIAN_ENTITIES] == []
    assert updated.options[CONF_INCLUDE_GEOBOX_BRANDIS] is True
    assert updated.options[CONF_DEVICE_METADATA] == {"other_option": "keep"}
    assert updated.options["other_option"] == "keep"
    assert set(updated.data[CONF_DEVICE_METADATA]) == set(expected_stations)
    assert updated.data["other_data"] == "keep"
    assert CONF_SELECTED_DEVICES not in updated.data
    hass.config_entries.async_reload.assert_awaited_once_with(entry.entry_id)


async def test_options_flow_adds_pollen_without_changing_existing_selection(
    hass: HomeAssistant, mock_config_service, mock_integration_setup
):
    """Ein Alt-Eintrag behält seine Auswahl und startet mit deaktivierter Quelle."""
    mock_integration_setup(hass)

    from pytest_homeassistant.common import MockConfigEntry

    original_metadata = {
        "Naunhof_Nr1": {
            "id": "Naunhof_Nr1",
            "name": "Station Naunhof Nr 1",
            "type": "senseBox",
            "sensors": ["temperature", "humidity"],
        }
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=NAME,
        data={
            CONF_SELECTED_DEVICES: ["Naunhof_Nr1"],
            CONF_SELECTED_MEDIAN_ENTITIES: [],
            CONF_DEVICE_METADATA: original_metadata,
        },
        entry_id="pollen-options",
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "device_selection"
    assert result["last_step"] is True
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "stations": ["Naunhof_Nr1"],
            CONF_INCLUDE_DWD_POLLEN: True,
        },
    )

    assert result["type"] == FlowResultType.CREATE_ENTRY
    updated = hass.config_entries.async_get_entry(entry.entry_id)
    assert updated.options[CONF_SELECTED_DEVICES] == ["Naunhof_Nr1"]
    assert updated.options[CONF_SELECTED_MEDIAN_ENTITIES] == []
    assert updated.options[CONF_INCLUDE_DWD_POLLEN] is True


async def test_http_config_flow_happy_path(
    hass: HomeAssistant, hass_client, mock_integration_setup
):
    """HTTP-API: Start des Config Flows funktioniert."""
    # Integration korrekt einrichten
    mock_integration_setup(hass)

    # Setup HTTP components
    await async_setup_component(hass, "http", {})
    await async_setup_component(hass, "config", {})
    await hass.async_block_till_done()

    client = await hass_client()

    # Init Flow (POST /api/config/config_entries/flow)
    resp = await client.post(
        "/api/config/config_entries/flow",
        json={"handler": DOMAIN, "show_advanced_options": False},
    )
    assert resp.status == 200
    data = await resp.json()
    assert data["type"].lower() == "menu"
    assert data["step_id"] == "user"
    assert data["menu_options"] == ["search", "all_devices"]

    resp = await client.post(
        f"/api/config/config_entries/flow/{data['flow_id']}",
        json={"next_step_id": "all_devices"},
    )
    assert resp.status == 200
    data = await resp.json()
    assert data["type"].lower() == "form"
    assert data["step_id"] == "device_selection"
    fields = {field["name"]: field for field in data["data_schema"]}
    assert set(fields) == {
        "stations",
        "water_level",
        "temperature_moisture",
        CONF_SELECTED_MEDIAN_ENTITIES,
    }
    assert all(field["selector"]["select"]["multiple"] for field in fields.values())
    options = fields["water_level"]["selector"]["select"]["options"]
    assert options == [{"value": "PEGEL_001", "label": "Pegel Kleinpösna (1 Sensor)"}]
    expected_count = sum(
        len(field["selector"]["select"]["options"]) for field in fields.values()
    )
    assert data["description_placeholders"]["result_count"] == str(expected_count)



async def test_http_parallel_config_dialogs_can_only_create_one_entry(
    hass: HomeAssistant, hass_client, mock_integration_setup
):
    mock_integration_setup(hass)
    await async_setup_component(hass, "http", {})
    await async_setup_component(hass, "config", {})
    await hass.async_block_till_done()
    client = await hass_client()
    flow_url = "/api/config/config_entries/flow"
    dialogs = []

    for selected_device in ("Naunhof_Nr1", "Naunhof_Nr2"):
        response = await client.post(
            flow_url, json={"handler": DOMAIN, "show_advanced_options": False}
        )
        assert response.status == 200
        dialog = f"{flow_url}/{(await response.json())['flow_id']}"
        response = await client.post(dialog, json={"next_step_id": "all_devices"})
        assert response.status == 200
        response = await client.post(dialog, json={"stations": [selected_device]})
        assert response.status == 200
        assert (await response.json())["step_id"] == "selection_menu"
        dialogs.append(dialog)

    first = await client.post(dialogs[0], json={"next_step_id": "finish"})
    assert first.status == 200
    assert (await first.json())["type"] == FlowResultType.CREATE_ENTRY
    second = await client.post(dialogs[1], json={"next_step_id": "finish"})
    assert second.status == 404

    (entry,) = hass.config_entries.async_entries(DOMAIN)
    assert entry.unique_id is None
    assert entry.options[CONF_SELECTED_DEVICES] == ["Naunhof_Nr1"]


async def test_http_config_flow_validation_no_selection(
    hass: HomeAssistant, hass_client, mock_integration_setup
):
    """HTTP-API: Config Flow Init funktioniert."""
    # Integration korrekt einrichten
    mock_integration_setup(hass)

    # Setup HTTP components
    await async_setup_component(hass, "http", {})
    await async_setup_component(hass, "config", {})
    await hass.async_block_till_done()

    client = await hass_client()

    resp = await client.post(
        "/api/config/config_entries/flow",
        json={"handler": DOMAIN, "show_advanced_options": False},
    )
    assert resp.status == 200
    data = await resp.json()
    assert data["type"].lower() == "menu"


async def test_service_integration_functionality(
    hass: HomeAssistant, mock_config_service, mock_integration_setup
):
    """Test that the integration services work correctly together."""
    mock_integration_setup(hass)

    # Verify services are properly set up
    assert DOMAIN in hass.data
    assert "config_service" in hass.data[DOMAIN]
    assert "mqtt_service" in hass.data[DOMAIN]
    assert "parser_service" in hass.data[DOMAIN]
    assert "entity_factory" in hass.data[DOMAIN]
    assert "error_handler" in hass.data[DOMAIN]
    assert "translation_helper" in hass.data[DOMAIN]

    # Test config service functionality
    config_service = hass.data[DOMAIN]["config_service"]
    assert await config_service.validate_config() is True

    devices = await config_service.get_devices()
    assert "sensebox" in devices
    assert len(devices["sensebox"]) == 2
    assert devices["sensebox"][0]["id"] == "Naunhof_Nr1"

    median_entities = await config_service.get_median_entities()
    assert len(median_entities) == 1
    assert median_entities[0]["id"] == "median_Naunhof"

    # Test MQTT service functionality
    mqtt_service = hass.data[DOMAIN]["mqtt_service"]
    assert await mqtt_service.connect() is True
    assert await mqtt_service.is_connected() is True

    # Test parser service functionality
    parser_service = hass.data[DOMAIN]["parser_service"]
    parsed_data = await parser_service.parse_message(
        "test/topic", '{"temperature": 23.5}'
    )
    assert parsed_data is not None
    assert "temperature" in parsed_data

    # Test entity factory functionality
    entity_factory = hass.data[DOMAIN]["entity_factory"]
    entities = await entity_factory.create_sensor_entities()
    assert len(entities) == 1
    assert "entity_id" in entities[0]


async def test_config_flow_device_validation(
    hass: HomeAssistant, mock_config_service, mock_integration_setup
):
    """Test config flow validates device selection with actual device data."""
    mock_integration_setup(hass)

    # Start config flow
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] == FlowResultType.MENU
    await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "all_devices"}
    )

    # Test with empty selection - should show error
    result_empty = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            "stations": [],
            CONF_SELECTED_MEDIAN_ENTITIES: [],
        },
    )
    assert result_empty["type"] == FlowResultType.MENU
    result_empty = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "finish"}
    )
    assert result_empty["type"] == FlowResultType.FORM
    assert result_empty["errors"]["base"] == "mindestens_eine_auswahl"

    # Test with valid device selection
    result_valid = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            "stations": ["Naunhof_Nr1"],
            CONF_SELECTED_MEDIAN_ENTITIES: ["median_Naunhof"],
        },
    )
    assert result_valid["type"] == FlowResultType.MENU
    result_valid = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "finish"}
    )
    assert result_valid["type"] == FlowResultType.CREATE_ENTRY
    assert result_valid["result"].unique_id is None

    # Verify the data contains our selections
    assert result_valid["options"][CONF_SELECTED_DEVICES] == ["Naunhof_Nr1"]
    assert result_valid["options"][CONF_SELECTED_MEDIAN_ENTITIES] == ["median_Naunhof"]


async def test_integration_services_interaction(
    hass: HomeAssistant, mock_config_service, mock_integration_setup
):
    """Test that integration services work together properly."""
    mock_integration_setup(hass)

    # Test that all services are available
    assert DOMAIN in hass.data
    services = hass.data[DOMAIN]

    required_services = [
        "config_service",
        "mqtt_service",
        "parser_service",
        "entity_factory",
        "error_handler",
        "translation_helper",
    ]

    for service_name in required_services:
        assert service_name in services, f"Missing service: {service_name}"
        assert services[service_name] is not None, f"Service {service_name} is None"

    # Test config service returns valid device data
    config_service = services["config_service"]
    devices = await config_service.get_devices()
    assert isinstance(devices, dict)
    assert "sensebox" in devices
    assert len(devices["sensebox"]) >= 1

    median_entities = await config_service.get_median_entities()
    assert isinstance(median_entities, list)
    assert len(median_entities) >= 1

    # Test MQTT service basic functionality
    mqtt_service = services["mqtt_service"]
    assert await mqtt_service.connect() is True
    assert await mqtt_service.is_connected() is True

    # Test parser service basic functionality
    parser_service = services["parser_service"]
    test_data = await parser_service.parse_message("test/topic", '{"temp": 25.0}')
    assert test_data is not None
    assert isinstance(test_data, dict)


def _recovered_station():
    return {
        "id": "test_recovered_station",
        "name": "Wieder erreichbare Testmessstelle",
        "type": "senseBox",
        "api_type": "SenseBoxDevice",
        "status": "online",
        "last_seen": datetime.now(UTC).isoformat(),
        "sensors": ["temperature"],
        "topic_pattern": "senseBox:home/test_recovered_station",
    }


async def _finish_recovered_station_setup(hass, flow_id, device_id):
    result = await hass.config_entries.flow.async_configure(
        flow_id, {"next_step_id": "all_devices"}
    )
    assert result["step_id"] == "device_selection"
    result = await hass.config_entries.flow.async_configure(
        flow_id, {"stations": [device_id]}
    )
    assert result["step_id"] == "selection_menu"
    result = await hass.config_entries.flow.async_configure(
        flow_id, {"next_step_id": "finish"}
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id is None
    assert result["options"][CONF_SELECTED_DEVICES] == [device_id]
    assert device_id in result["data"][CONF_DEVICE_METADATA]


async def test_user_flow_can_restart_after_invalid_local_configuration(
    hass, mocker, mock_integration_setup
):
    mock_integration_setup(hass, mock_config_service_factory=False)
    station = _recovered_station()
    request_catalog = mocker.patch.object(
        DeviceCatalogClient, "async_get_devices", return_value=[station]
    )
    read_config = ConfigService._read_config_file
    fail_once = True

    def read_local_config(service):
        nonlocal fail_once
        if fail_once:
            fail_once = False
            return "{}"
        return read_config(service)

    mocker.patch.object(
        ConfigService, "_read_config_file", autospec=True, side_effect=read_local_config
    )
    failed = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert failed["type"] == FlowResultType.ABORT
    assert failed["reason"] == "no_devices_available"
    assert not hass.config_entries.async_entries(DOMAIN)
    request_catalog.assert_not_awaited()

    retry = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert retry["type"] == FlowResultType.MENU
    await _finish_recovered_station_setup(hass, retry["flow_id"], station["id"])
    request_catalog.assert_awaited_once()


async def test_user_flow_recovers_in_same_dialog_when_catalog_returns(
    hass, mocker, mock_integration_setup
):
    mock_integration_setup(hass, mock_config_service_factory=False)
    station = _recovered_station()
    request_catalog = mocker.patch.object(
        DeviceCatalogClient,
        "async_get_devices",
        side_effect=[
            DeviceCatalogError("Katalog vorübergehend nicht erreichbar"),
            DeviceCatalogError("Katalog weiterhin nicht erreichbar"),
            [station],
        ],
    )
    failed = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert failed["type"] == FlowResultType.MENU
    assert failed["step_id"] == "catalog_unavailable"
    assert failed["menu_options"] == ["retry_catalog", "all_devices"]
    flow_id = failed["flow_id"]
    request_catalog.assert_awaited_once()

    retry = await hass.config_entries.flow.async_configure(
        flow_id, {"next_step_id": "retry_catalog"}
    )
    assert retry["flow_id"] == flow_id
    assert retry["step_id"] == "catalog_unavailable"
    assert request_catalog.await_count == 2
    assert not hass.config_entries.async_entries(DOMAIN)

    recovered = await hass.config_entries.flow.async_configure(
        flow_id, {"next_step_id": "retry_catalog"}
    )
    assert recovered["flow_id"] == flow_id
    assert recovered["step_id"] == "user"
    await _finish_recovered_station_setup(hass, flow_id, station["id"])
    assert request_catalog.await_count == 3


async def test_user_flow_can_select_local_median_during_catalog_outage(
    hass, mocker, mock_integration_setup
):
    mock_integration_setup(hass, mock_config_service_factory=False)
    request_catalog = mocker.patch.object(
        DeviceCatalogClient, "async_get_devices", side_effect=DeviceCatalogError("offline")
    )
    flow = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    flow_id = flow["flow_id"]
    assert flow["step_id"] == "catalog_unavailable"
    configure = hass.config_entries.flow.async_configure
    available = await configure(flow_id, {"next_step_id": "all_devices"})
    assert {key.schema for key in available["data_schema"].schema} == {
        CONF_SELECTED_MEDIAN_ENTITIES
    }
    await configure(flow_id, {CONF_SELECTED_MEDIAN_ENTITIES: ["median_Naunhof"]})
    result = await configure(flow_id, {"next_step_id": "finish"})
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id is None
    assert result["result"].options[CONF_SELECTED_MEDIAN_ENTITIES] == ["median_Naunhof"]
    assert not result["result"].options[CONF_SELECTED_DEVICES]
    request_catalog.assert_awaited_once()


async def test_user_flow_preserves_selection_after_snapshot_failure(
    hass, mock_config_service, mock_integration_setup
):
    mock_integration_setup(hass)
    flow_id = await _select_sources_for_mqtt_probe(hass)
    snapshot_devices = mock_config_service.snapshot_devices
    build_snapshot = snapshot_devices.side_effect
    snapshot_devices.side_effect = [
        DeviceCatalogError("Gerätemetadaten vorübergehend nicht verfügbar"),
        build_snapshot(["Naunhof_Nr1"]),
    ]

    failed = await hass.config_entries.flow.async_configure(
        flow_id, {"next_step_id": "finish"}
    )
    assert failed["step_id"] == "device_selection"
    assert failed["errors"] == {"base": "cannot_connect"}
    assert not hass.config_entries.async_entries(DOMAIN)
    selected = {
        "stations": ["Naunhof_Nr1"],
        CONF_SELECTED_MEDIAN_ENTITIES: ["median_Naunhof"],
    }
    assert {
        key.schema: key.default()
        for key in failed["data_schema"].schema
        if key.schema in selected
    } == selected

    result = await hass.config_entries.flow.async_configure(flow_id, selected)
    assert result["step_id"] == "selection_menu"
    result = await hass.config_entries.flow.async_configure(
        flow_id, {"next_step_id": "finish"}
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id is None
    (entry,) = hass.config_entries.async_entries(DOMAIN)
    assert entry.options[CONF_SELECTED_DEVICES] == selected["stations"]
    assert entry.options[CONF_SELECTED_MEDIAN_ENTITIES] == selected[CONF_SELECTED_MEDIAN_ENTITIES]
    assert set(entry.data[CONF_DEVICE_METADATA]) == {"Naunhof_Nr1"}
    assert snapshot_devices.await_count == 2


async def test_options_flow_keeps_filtered_existing_device(
    hass: HomeAssistant, mock_config_service, mock_integration_setup
):
    mock_integration_setup(hass)
    from pytest_homeassistant.common import MockConfigEntry

    mock_config_service.get_selection_candidates.return_value = {
        "senseBox": [
            {
                "id": "planned_existing",
                "name": "Bestehende Station",
                "type": "senseBox",
                "sensors": ["temperature"],
                "operationalstatus": "planned",
            }
        ]
    }
    mock_config_service.snapshot_devices.side_effect = lambda device_ids: {
        device_id: {
            "id": device_id,
            "name": "Bestehende Station",
            "type": "senseBox",
            "sensors": ["temperature"],
        }
        for device_id in device_ids
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=NAME,
        data={
            CONF_SELECTED_DEVICES: ["planned_existing"],
            CONF_SELECTED_MEDIAN_ENTITIES: ["median_removed"],
        },
        entry_id="planned-entry",
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "stations": ["planned_existing"],
            CONF_SELECTED_MEDIAN_ENTITIES: ["median_removed"],
        },
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_SELECTED_DEVICES] == ["planned_existing"]
    assert entry.options[CONF_SELECTED_MEDIAN_ENTITIES] == ["median_removed"]
    mock_config_service.get_selection_candidates.assert_awaited_with(
        ["planned_existing"]
    )


async def test_options_flow_existing_offline_uses_stored_sensor_counts(
    hass: HomeAssistant,
    mock_integration_setup,
    mocker,
):
    mock_integration_setup(hass)
    from pytest_homeassistant.common import MockConfigEntry

    from custom_components.sensorbridge_partheland.config_service import ConfigService

    expected_sensors = {
        "offline_eight": [f"sensor_{index}" for index in range(8)],
        "offline_twelve": [f"sensor_{index}" for index in range(12)],
    }
    expected_sensor_metadata = {
        device_id: {
            sensor: {"unit": f"unit_{index}"}
            for index, sensor in enumerate(sensors)
        }
        for device_id, sensors in expected_sensors.items()
    }
    stored_metadata = {
        "offline_eight": {
            "id": "offline_eight",
            "name": "Offline Station Acht",
            "type": "senseBox",
            "status": "offline",
            "sensors": list(expected_sensors["offline_eight"]),
            "sensor_metadata": {
                sensor: dict(metadata)
                for sensor, metadata in expected_sensor_metadata[
                    "offline_eight"
                ].items()
            },
            "topic_pattern": "senseBox:home/offline_eight",
        },
        "offline_twelve": {
            "id": "offline_twelve",
            "name": "Offline Station Zwölf",
            "type": "senseBox",
            "status": "offline",
            "sensors": list(expected_sensors["offline_twelve"]),
            "sensor_metadata": {
                sensor: dict(metadata)
                for sensor, metadata in expected_sensor_metadata[
                    "offline_twelve"
                ].items()
            },
            "topic_pattern": "senseBox:home/offline_twelve",
        },
    }
    live_catalog = [
        {
            "id": device_id,
            "name": metadata["name"],
            "type": "senseBox",
            "status": "offline",
            "last_seen": "2026-07-20T00:00:00Z",
            "operationalstatus": None,
            "sensors": [],
            "sensor_metadata": {},
            "topic_pattern": f"senseBox:home/{device_id}",
        }
        for device_id, metadata in stored_metadata.items()
    ]
    real_config_service = ConfigService(hass)
    real_config_service._catalog = live_catalog
    real_config_service.get_ui_text = mocker.AsyncMock(
        return_value={"sensor": "Sensor", "sensors": "Sensoren"}
    )
    real_config_service.get_median_entities = mocker.AsyncMock(return_value=[])

    mocker.patch(
        "custom_components.sensorbridge_partheland.config_flow.ConfigService",
        return_value=real_config_service,
    )
    hass.data[DOMAIN]["config_service"] = real_config_service
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=NAME,
        data={
            CONF_SELECTED_DEVICES: list(stored_metadata),
            CONF_SELECTED_MEDIAN_ENTITIES: [],
            CONF_DEVICE_METADATA: {
                device_id: {
                    **metadata,
                    "sensors": list(metadata["sensors"]),
                    "sensor_metadata": {
                        sensor: dict(sensor_metadata)
                        for sensor, sensor_metadata in metadata[
                            "sensor_metadata"
                        ].items()
                    },
                }
                for device_id, metadata in stored_metadata.items()
            },
        },
        entry_id="offline-sensor-count-entry",
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    station_key, station_selector = next(
        (key, selector)
        for key, selector in result["data_schema"].schema.items()
        if key.schema == "stations"
    )
    labels = {
        option["value"]: option["label"]
        for option in station_selector.config["options"]
    }

    assert set(labels) == set(stored_metadata)
    assert station_key.default() == sorted(stored_metadata)
    assert labels["offline_eight"].endswith("(8 Sensoren)")
    assert labels["offline_twelve"].endswith("(12 Sensoren)")
    assert all("(0 Sensoren)" not in label for label in labels.values())

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"stations": list(stored_metadata)}
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_SELECTED_DEVICES] == sorted(stored_metadata)
    for device_id in expected_sensors:
        assert entry.data[CONF_DEVICE_METADATA][device_id]["sensors"] == (
            expected_sensors[device_id]
        )
        assert entry.data[CONF_DEVICE_METADATA][device_id]["sensor_metadata"] == (
            expected_sensor_metadata[device_id]
        )
        assert entry.data[CONF_DEVICE_METADATA][device_id]["status"] == "offline"
        assert entry.data[CONF_DEVICE_METADATA][device_id]["topic_pattern"] == (
            f"senseBox:home/{device_id}"
        )
        assert real_config_service._entry_device_metadata[device_id]["sensors"] == (
            expected_sensors[device_id]
        )
    await hass.async_block_till_done()
    hass.config_entries.async_reload.assert_awaited_once_with(entry.entry_id)


async def test_options_flow_removes_only_intentionally_deselected_device(
    hass: HomeAssistant, mock_config_service, mock_integration_setup
):
    """Die Gesamtansicht kann ein bestehendes Gerät bewusst entfernen."""
    mock_integration_setup(hass)
    from pytest_homeassistant.common import MockConfigEntry

    entry = MockConfigEntry(
        domain=DOMAIN,
        title=NAME,
        data={
            CONF_SELECTED_DEVICES: ["Naunhof_Nr1", "Naunhof_Nr2"],
            CONF_SELECTED_MEDIAN_ENTITIES: ["median_removed"],
        },
        entry_id="remove-entry",
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "stations": ["Naunhof_Nr2"],
            CONF_SELECTED_MEDIAN_ENTITIES: [],
        },
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_SELECTED_DEVICES] == ["Naunhof_Nr2"]
    assert entry.options[CONF_SELECTED_MEDIAN_ENTITIES] == []
    assert set(entry.data[CONF_DEVICE_METADATA]) == {"Naunhof_Nr2"}


async def test_options_flow_api_failure_does_not_change_entry(
    hass: HomeAssistant, mock_config_service, mock_integration_setup
):
    """Ein Katalogfehler verändert den bestehenden Config Entry nicht."""
    mock_integration_setup(hass)
    from pytest_homeassistant.common import MockConfigEntry

    original_data = {
        CONF_DEVICE_METADATA: {
            "Naunhof_Nr1": {
                "id": "Naunhof_Nr1",
                "name": "Station Naunhof Nr 1",
                "type": "senseBox",
                "sensors": ["temperature", "humidity"],
            }
        },
    }
    original_options = {
        CONF_SELECTED_DEVICES: ["Naunhof_Nr1"],
        CONF_SELECTED_MEDIAN_ENTITIES: ["median_Naunhof"],
        CONF_INCLUDE_DWD_POLLEN: False,
        CONF_INCLUDE_DWD_PRECIPITATION_BRANDIS: False,
        CONF_INCLUDE_DWD_PRECIPITATION_BELGERSHAIN: False,
        CONF_INCLUDE_GEOBOX_BRANDIS: False,
    }
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=NAME,
        data=original_data,
        options=original_options,
        entry_id="offline-options-entry",
    )
    entry.add_to_hass(hass)
    mock_config_service.get_selection_candidates.side_effect = DeviceCatalogError(
        "nicht erreichbar"
    )
    mock_config_service.get_device_by_id.side_effect = None
    mock_config_service.get_device_by_id.return_value = original_data[
        CONF_DEVICE_METADATA
    ]["Naunhof_Nr1"]

    mock_config_service.snapshot_devices.side_effect = lambda device_ids: {
        device_id: original_data[CONF_DEVICE_METADATA][device_id]
        for device_id in device_ids
    }

    result = await hass.config_entries.options.async_init(entry.entry_id)

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "device_selection"
    assert result["errors"] == {"base": "cannot_connect"}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "stations": ["Naunhof_Nr1"],
            CONF_SELECTED_MEDIAN_ENTITIES: ["median_Naunhof"],
        },
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.data == original_data
    assert entry.options == original_options
    await hass.async_block_till_done()
    hass.config_entries.async_reload.assert_not_awaited()


async def test_options_flow_recovers_after_deselecting_every_source(
    hass: HomeAssistant, mock_config_service, mock_integration_setup
):
    mock_integration_setup(hass)
    from pytest_homeassistant.common import MockConfigEntry

    original_data = {"other_data": "keep"}
    original_options = {
        CONF_SELECTED_DEVICES: ["Naunhof_Nr1"],
        CONF_SELECTED_MEDIAN_ENTITIES: ["median_Naunhof"],
        "other_option": "keep",
    }
    entry = MockConfigEntry(
        domain=DOMAIN, title=NAME, data=original_data, options=original_options
    )
    entry.add_to_hass(hass)
    options_flow = hass.config_entries.options

    result = await options_flow.async_init(entry.entry_id)
    flow_id = result["flow_id"]
    form = await options_flow.async_configure(flow_id)
    assert form["type"] is FlowResultType.FORM
    assert form["step_id"] == "device_selection"
    assert form["last_step"]
    result = await options_flow.async_configure(
        flow_id, {"stations": [], CONF_SELECTED_MEDIAN_ENTITIES: []}
    )
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "device_selection"
    assert result["errors"] == {"base": "mindestens_eine_auswahl"}
    await hass.async_block_till_done()
    assert entry.data == original_data
    assert entry.options == original_options
    mock_config_service.snapshot_devices.assert_not_awaited()
    hass.config_entries.async_reload.assert_not_awaited()

    result = await options_flow.async_configure(flow_id, {"stations": ["Naunhof_Nr2"]})
    assert result["type"] == FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options[CONF_SELECTED_DEVICES] == ["Naunhof_Nr2"]
    assert entry.options[CONF_SELECTED_MEDIAN_ENTITIES] == []
    assert entry.options["other_option"] == "keep"
    assert set(entry.data[CONF_DEVICE_METADATA]) == {"Naunhof_Nr2"}
    assert entry.data["other_data"] == "keep"
    mock_config_service.snapshot_devices.assert_awaited_once_with(["Naunhof_Nr2"])
    hass.config_entries.async_reload.assert_awaited_once_with(entry.entry_id)


async def test_options_flow_snapshot_failure_does_not_update_or_reload(
    hass: HomeAssistant, mock_config_service, mock_integration_setup
):
    """Ein Fehler beim finalen Snapshot lässt den Config Entry unangetastet."""
    mock_integration_setup(hass)
    from pytest_homeassistant.common import MockConfigEntry

    original_data = {
        CONF_SELECTED_DEVICES: ["Naunhof_Nr1"],
        CONF_SELECTED_MEDIAN_ENTITIES: [],
        CONF_DEVICE_METADATA: {
            "Naunhof_Nr1": {
                "id": "Naunhof_Nr1",
                "name": "Station Naunhof Nr 1",
                "type": "senseBox",
                "sensors": ["temperature", "humidity"],
            }
        },
    }
    original_options = {"other_option": "keep"}
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=NAME,
        data=original_data,
        options=original_options,
        entry_id="snapshot-error-entry",
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    snapshot_devices = mock_config_service.snapshot_devices
    snapshot_source = snapshot_devices.side_effect
    snapshot_devices.side_effect = DeviceCatalogError("nicht erreichbar")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"stations": ["Naunhof_Nr1", "Naunhof_Nr2"]}
    )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "device_selection"
    assert result["errors"] == {"base": "cannot_connect"}
    selection = next(
        field.default()
        for field in result["data_schema"].schema
        if field.schema == "stations"
    )
    assert selection == ["Naunhof_Nr1", "Naunhof_Nr2"]
    await hass.async_block_till_done()
    assert entry.data == original_data
    assert entry.options == original_options
    hass.config_entries.async_reload.assert_not_awaited()

    snapshot_devices.side_effect = snapshot_source
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"stations": selection}
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options[CONF_SELECTED_DEVICES] == ["Naunhof_Nr1", "Naunhof_Nr2"]
    assert entry.options["other_option"] == "keep"
    assert set(entry.data[CONF_DEVICE_METADATA]) == {"Naunhof_Nr1", "Naunhof_Nr2"}
    assert entry.data[CONF_DEVICE_METADATA]["Naunhof_Nr2"]["sensors"] == ["temperature"]
    assert snapshot_devices.await_count == 2
    hass.config_entries.async_reload.assert_awaited_once_with(entry.entry_id)


async def test_migration_snapshots_api_metadata_and_legacy_sensors(
    hass: HomeAssistant, mocker
):
    from homeassistant.helpers import entity_registry as er
    from pytest_homeassistant.common import MockConfigEntry

    entry = MockConfigEntry(
        domain=DOMAIN,
        title=NAME,
        data={
            CONF_SELECTED_DEVICES: ["station"],
            CONF_SELECTED_MEDIAN_ENTITIES: [],
        },
        version=1,
        entry_id="migration-entry",
    )
    entry.add_to_hass(hass)
    er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        "station_Temperatur",
        config_entry=entry,
    )
    mocker.patch(
        "custom_components.sensorbridge_partheland.config_service.DeviceCatalogClient.async_get_devices",
        new=mocker.AsyncMock(
            return_value=[
                {
                    "id": "station",
                    "name": "Station",
                    "type": "senseBox",
                    "sensors": [],
                    "sensor_metadata": {},
                    "topic_pattern": "senseBox:home/station",
                }
            ]
        ),
    )

    mocker.patch(
        "custom_components.sensorbridge_partheland.async_setup",
        new=mocker.AsyncMock(return_value=True),
    )
    setup_entry = mocker.patch(
        "custom_components.sensorbridge_partheland.async_setup_entry",
        new=mocker.AsyncMock(return_value=True),
    )
    loaded = await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert loaded is True
    setup_entry.assert_awaited_once_with(hass, entry)
    assert entry.version == 3
    assert entry.data[CONF_DEVICE_METADATA]["station"]["sensors"] == ["temperature"]
    assert entry.options[CONF_SELECTED_DEVICES] == ["station"]
    assert entry.options[CONF_SELECTED_MEDIAN_ENTITIES] == []
    assert CONF_SELECTED_DEVICES not in entry.data


async def test_legacy_migration_uses_longest_station_id_and_aliases(hass, mocker):
    from homeassistant.helpers import entity_registry as er
    from pytest_homeassistant.common import MockConfigEntry
    from custom_components.sensorbridge_partheland import _async_legacy_device_metadata
    from custom_components.sensorbridge_partheland.api_client import DeviceCatalogError

    entry = MockConfigEntry(domain=DOMAIN, data={}, version=1)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    for unique_id in ("a_b_Temperatur", "a_b___device_meta", "a_humidity", "unknown_pressure"):
        registry.async_get_or_create("sensor", DOMAIN, unique_id, config_entry=entry)
    mocker.patch(
        "custom_components.sensorbridge_partheland.config_service.ConfigService.async_get_catalog",
        side_effect=DeviceCatalogError("offline"),
    )
    result = await _async_legacy_device_metadata(hass, entry, ["a", "a_b"])
    assert result["a"]["sensors"] == ["humidity"]
    assert result["a_b"]["sensors"] == ["temperature"]
    assert set(result) == {"a", "a_b"}


async def test_migration_loads_existing_entry_without_api(hass: HomeAssistant, mocker):
    from homeassistant.helpers import entity_registry as er
    from pytest_homeassistant.common import MockConfigEntry

    entry = MockConfigEntry(
        domain=DOMAIN,
        title=NAME,
        data={
            CONF_SELECTED_DEVICES: ["legacy_station"],
            CONF_SELECTED_MEDIAN_ENTITIES: ["median_Naunhof"],
        },
        version=1,
        entry_id="offline-migration-entry",
    )
    entry.add_to_hass(hass)
    er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        "legacy_station_Temperatur",
        config_entry=entry,
    )
    mocker.patch(
        "custom_components.sensorbridge_partheland.config_service.DeviceCatalogClient.async_get_devices",
        new=mocker.AsyncMock(side_effect=DeviceCatalogError("offline")),
    )
    mocker.patch(
        "custom_components.sensorbridge_partheland.async_setup",
        new=mocker.AsyncMock(return_value=True),
    )
    setup_entry = mocker.patch(
        "custom_components.sensorbridge_partheland.async_setup_entry",
        new=mocker.AsyncMock(return_value=True),
    )

    loaded = await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert loaded is True
    setup_entry.assert_awaited_once_with(hass, entry)
    assert entry.version == 3
    assert entry.options[CONF_SELECTED_DEVICES] == ["legacy_station"]
    assert entry.options[CONF_SELECTED_MEDIAN_ENTITIES] == ["median_Naunhof"]
    assert entry.data[CONF_DEVICE_METADATA]["legacy_station"]["sensors"] == [
        "temperature"
    ]


async def test_migration_of_version_two_keeps_cached_metadata_and_existing_options(
    hass: HomeAssistant, mocker
):
    from pytest_homeassistant.common import MockConfigEntry

    metadata = {"station": {"id": "station", "sensors": ["temperature"]}}
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=NAME,
        version=2,
        data={
            CONF_DEVICE_METADATA: metadata,
            CONF_SELECTED_DEVICES: ["station"],
            CONF_SELECTED_MEDIAN_ENTITIES: ["median_Naunhof"],
            CONF_INCLUDE_DWD_POLLEN: True,
            "other_data": "keep",
        },
        options={CONF_INCLUDE_DWD_POLLEN: False, "other_option": "keep"},
    )
    entry.add_to_hass(hass)
    request_catalog = mocker.patch(
        "custom_components.sensorbridge_partheland.config_service.DeviceCatalogClient.async_get_devices",
        new=mocker.AsyncMock(),
    )
    mocker.patch(
        "custom_components.sensorbridge_partheland.async_setup",
        new=mocker.AsyncMock(return_value=True),
    )
    mocker.patch(
        "custom_components.sensorbridge_partheland.async_setup_entry",
        new=mocker.AsyncMock(return_value=True),
    )

    assert await hass.config_entries.async_setup(entry.entry_id)

    assert entry.version == 3
    assert entry.data == {CONF_DEVICE_METADATA: metadata, "other_data": "keep"}
    assert entry.options[CONF_SELECTED_DEVICES] == ["station"]
    assert entry.options[CONF_SELECTED_MEDIAN_ENTITIES] == ["median_Naunhof"]
    assert entry.options[CONF_INCLUDE_DWD_POLLEN] is False
    assert entry.options["other_option"] == "keep"
    request_catalog.assert_not_awaited()
