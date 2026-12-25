from __future__ import annotations

from datetime import UTC, datetime, timedelta
from json import dumps
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from aiohttp import ClientError
from freezegun import freeze_time
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant.common import MockConfigEntry

from custom_components.sensorbridge_partheland import (
    async_remove_config_entry_device,
)
from custom_components.sensorbridge_partheland.const import (
    CONF_INCLUDE_GEOBOX_BRANDIS,
    DOMAIN,
    GEOBOX_BRANDIS_DEVICE_ID,
    GEOBOX_BRANDIS_SOURCE,
)
from custom_components.sensorbridge_partheland.coordinator import GeoBoxBrandisCoordinator
from custom_components.sensorbridge_partheland.geobox import (
    GeoBoxDataError,
    create_geobox_entities,
    parse_geobox_brandis,
)


def _payload(**overrides) -> dict:
    attributes = {
        "de_id": "01038",
        "de_label": "Brandis (135 m)",
        "de_lng": 12.59551255,
        "de_lat": 51.3266489,
        "de_datetime": 1784808000000,
        "de_ta200": 15.4,
        "de_prec": 0.0,
        "de_prec_sum": 0.8,
        "de_rh200": 91.0,
        "de_gr200": 208.0,
        "de_wv200": 1.6,
    }
    attributes.update(overrides)
    return {"features": [{"attributes": attributes}]}


def test_parse_geobox_brandis_maps_current_public_values():
    parsed = parse_geobox_brandis(
        _payload(),
        now=datetime(2026, 7, 23, 12, 10, tzinfo=UTC),
    )

    assert parsed["station_id"] == "01038"
    assert parsed["label"] == "Brandis (135 m)"
    assert parsed["latitude"] == 51.3266489
    assert parsed["longitude"] == 12.59551255
    assert parsed["measurement_time"] == datetime(
        2026, 7, 23, 12, 0, tzinfo=UTC
    )
    assert parsed["values"] == {
        "air_temperature": 15.4,
        "precipitation_last_hour": 0.0,
        "precipitation_today": 0.8,
        "relative_humidity": 91.0,
        "solar_radiation_last_hour": 208.0,
        "wind_speed": 1.6,
    }
    assert parsed["last_reset"].isoformat() == "2026-07-23T00:00:00+02:00"


def test_parse_geobox_brandis_preserves_null_and_hides_yesterday_total():
    parsed = parse_geobox_brandis(
        _payload(
            de_datetime=1784757300000,
            de_gr200=None,
        ),
        now=datetime(2026, 7, 22, 22, 45, tzinfo=UTC),
    )

    assert parsed["values"]["solar_radiation_last_hour"] is None
    assert parsed["values"]["precipitation_today"] is None
    assert parsed["last_reset"].isoformat() == "2026-07-23T00:00:00+02:00"


@pytest.mark.parametrize(
    ("payload", "now", "message"),
    [
        (
            {"features": []},
            datetime(2026, 7, 23, 12, 10, tzinfo=UTC),
            "fehlt",
        ),
        (
            _payload(de_id="99999"),
            datetime(2026, 7, 23, 12, 10, tzinfo=UTC),
            "Station",
        ),
        (
            _payload(),
            datetime(2026, 7, 23, 15, 1, tzinfo=UTC),
            "veraltet",
        ),
        (
            _payload(de_datetime=1e300),
            datetime(2026, 7, 23, 12, 10, tzinfo=UTC),
            "Messzeit",
        ),
    ],
)
def test_parse_geobox_brandis_rejects_invalid_or_stale_data(
    payload, now, message
):
    with pytest.raises(GeoBoxDataError, match=message):
        parse_geobox_brandis(payload, now=now)


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ([], "GeoBox-Antwort ist ungültig"),
        ({**_payload(), "error": {"code": 503}}, "GeoBox-Antwort ist ungültig"),
        ({"features": _payload()["features"] * 2}, "nicht eindeutig"),
        ({"features": [{}]}, "Station 01038 fehlt"),
        (_payload(de_label="  "), "Stationsname fehlt"),
        (_payload(de_lat=-90.01), "Koordinaten sind ungültig"),
        (_payload(de_lng=180.01), "Koordinaten sind ungültig"),
        (_payload(de_lng=True), "Längengrad fehlt"),
    ],
)
def test_invalid_station_response_is_rejected(payload, message):
    with pytest.raises(GeoBoxDataError, match=message):
        parse_geobox_brandis(payload, now=datetime(2026, 7, 23, 12, 10, tzinfo=UTC))


@pytest.mark.parametrize(
    ("field", "message"),
    [
        ("de_label", "Stationsname fehlt"),
        ("de_lat", "Breitengrad fehlt"),
        ("de_lng", "Längengrad fehlt"),
        ("de_datetime", "Messzeit fehlt"),
    ],
)
def test_required_station_attribute_is_missing(field, message):
    payload = _payload()
    del payload["features"][0]["attributes"][field]
    with pytest.raises(GeoBoxDataError, match=message):
        parse_geobox_brandis(payload, now=datetime(2026, 7, 23, 12, 10, tzinfo=UTC))


def test_measurement_time_requires_aware_reference_and_respects_tolerance():
    measured = datetime(2026, 7, 23, 12, tzinfo=UTC)
    with pytest.raises(GeoBoxDataError, match="Zeitzone"):
        parse_geobox_brandis(_payload(), now=measured.replace(tzinfo=None))
    with pytest.raises(GeoBoxDataError, match="Zukunft"):
        parse_geobox_brandis(_payload(), now=measured - timedelta(minutes=15, seconds=1))
    for now in (measured - timedelta(minutes=15), measured + timedelta(hours=3)):
        assert parse_geobox_brandis(_payload(), now=now)["measurement_time"] == measured


def test_parse_geobox_brandis_marks_invalid_individual_values_unknown():
    parsed = parse_geobox_brandis(
        _payload(
            de_rh200=101, de_gr200="unbekannt", de_wv200=-1,
            de_prec=10**310, de_prec_sum=float("inf"),
        ),
        now=datetime(2026, 7, 23, 12, 10, tzinfo=UTC),
    )

    assert parsed["values"]["relative_humidity"] is None
    assert parsed["values"]["solar_radiation_last_hour"] is None
    assert parsed["values"]["wind_speed"] is None
    assert parsed["values"]["precipitation_last_hour"] is None
    assert parsed["values"]["precipitation_today"] is None
    assert parsed["values"]["air_temperature"] == 15.4


async def test_geobox_entities_have_stable_identity_and_semantics(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    coordinator = GeoBoxBrandisCoordinator(hass, entry)
    entities = create_geobox_entities(coordinator)
    assert all(entity.native_value is None for entity in entities)
    assert all(entity.last_reset is None for entity in entities)
    coordinator.async_set_updated_data(
        parse_geobox_brandis(
            _payload(),
            now=datetime(2026, 7, 23, 12, 10, tzinfo=UTC),
        )
    )

    assert [entity.unique_id for entity in entities] == [
        "geobox:01038:air_temperature",
        "geobox:01038:relative_humidity",
        "geobox:01038:precipitation_last_hour",
        "geobox:01038:precipitation_today",
        "geobox:01038:solar_radiation_last_hour",
        "geobox:01038:wind_speed",
        "geobox:01038:measurement_time",
    ]
    assert [entity.native_value for entity in entities] == [
        15.4, 91.0, 0.0, 0.8, 208.0, 1.6, datetime(2026, 7, 23, 12, tzinfo=UTC),
    ]
    temperature = entities[0]
    precipitation_last_hour = entities[2]
    precipitation_today = entities[3]
    solar_radiation_last_hour = entities[4]
    timestamp = entities[6]
    assert temperature.device_class == SensorDeviceClass.TEMPERATURE
    assert temperature.state_class == SensorStateClass.MEASUREMENT
    assert precipitation_last_hour.state_class == SensorStateClass.MEASUREMENT
    assert precipitation_today.state_class == SensorStateClass.TOTAL
    assert precipitation_today.last_reset.isoformat() == (
        "2026-07-23T00:00:00+02:00"
    )
    assert solar_radiation_last_hour.device_class is None
    assert solar_radiation_last_hour.state_class is None
    assert solar_radiation_last_hour.native_unit_of_measurement == "Wh/m²"
    assert timestamp.device_class == SensorDeviceClass.TIMESTAMP
    assert temperature.device_info.identifiers == {
        (DOMAIN, GEOBOX_BRANDIS_DEVICE_ID)
    }
    assert temperature.device_info.manufacturer == "LfULG Sachsen"

    coordinator.async_set_updated_data(
        {
            **coordinator.data,
            "values": {**coordinator.data["values"], "wind_speed": None},
        }
    )
    wind_speed = entities[5]
    assert wind_speed.available is True
    assert wind_speed.native_value is None

    coordinator.async_set_updated_data({"values": [], "measurement_time": "unbekannt"})
    assert temperature.native_value is None
    assert timestamp.native_value is None


async def test_geobox_coordinator_reuses_etag_payload_on_not_modified(
    hass, mocker
):
    class _Response:
        def __init__(self, status):
            self.status = status
            self.headers = {"ETag": '"brandis-test"'}
            self.content_length = None
            self.content = self

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        def raise_for_status(self):
            return None

        async def iter_chunked(self, size):
            assert self.status == 200
            yield dumps(_payload()).encode()

    class _Session:
        def __init__(self):
            self.responses = iter((_Response(200), _Response(304), _Response(304)))
            self.headers = []

        def get(self, *args, **kwargs):
            assert kwargs["allow_redirects"] is False
            assert kwargs["auto_decompress"] is False
            self.headers.append(kwargs["headers"])
            return next(self.responses)

    session = _Session()
    mocker.patch(
        "custom_components.sensorbridge_partheland.coordinator."
        "async_get_clientsession",
        return_value=session,
    )
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    coordinator = GeoBoxBrandisCoordinator(hass, entry)

    assert coordinator.update_interval == timedelta(minutes=15)
    with freeze_time("2026-07-23T12:10:00+00:00", real_asyncio=True):
        data = await coordinator._async_update_data()
        assert data["values"]["air_temperature"] == 15.4
        assert await coordinator._async_update_data() == data

    with freeze_time("2026-07-23T15:01:00+00:00", real_asyncio=True):
        with pytest.raises(UpdateFailed, match="veraltet"):
            await coordinator._async_update_data()

    assert session.headers == [
        {"Accept-Encoding": "identity"},
        {"Accept-Encoding": "identity", "If-None-Match": '"brandis-test"'},
        {"Accept-Encoding": "identity", "If-None-Match": '"brandis-test"'},
    ]


async def test_geobox_coordinator_rejects_not_modified_without_cache(
    hass, mocker
):
    class _Response:
        status = 304
        headers = {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

    class _Session:
        def get(self, *args, **kwargs):
            return _Response()

    mocker.patch(
        "custom_components.sensorbridge_partheland.coordinator."
        "async_get_clientsession",
        return_value=_Session(),
    )
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    coordinator = GeoBoxBrandisCoordinator(hass, entry)

    with pytest.raises(UpdateFailed, match="304 ohne"):
        await coordinator._async_update_data()


async def test_geobox_logs_one_unreachable_transition_and_recovery(
    hass, mocker, caplog
):
    response = MagicMock()
    response.__aenter__.return_value = response
    response.status = 200
    response.headers = {"ETag": '"brandis-test"'}
    response.content_length = None
    response.content.iter_chunked.return_value.__aiter__.return_value = [
        dumps(_payload()).encode()
    ]
    session = Mock()
    session.get.side_effect = [
        response,
        ClientError("GeoBox nicht erreichbar"),
        ClientError("GeoBox nicht erreichbar"),
        response,
        response,
    ]
    mocker.patch(
        "custom_components.sensorbridge_partheland.coordinator."
        "async_get_clientsession",
        return_value=session,
    )
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    coordinator = GeoBoxBrandisCoordinator(hass, entry)
    listener = Mock()
    unsubscribe = coordinator.async_add_listener(listener)

    with freeze_time("2026-07-23T12:10:00+00:00", real_asyncio=True), caplog.at_level(
        logging.INFO, logger=coordinator.logger.name
    ):
        await coordinator.async_refresh()
        initial_data = coordinator.data
        listener.reset_mock()
        for _ in range(2):
            await coordinator.async_refresh()
            assert coordinator.last_update_success is False
        for _ in range(2):
            await coordinator.async_refresh()
            assert coordinator.last_update_success is True
    unsubscribe()

    records = [
        record
        for record in caplog.records
        if record.name == coordinator.logger.name and record.levelno >= logging.INFO
    ]
    assert [record.getMessage() for record in records] == [
        "GeoBox Agrarwetter Brandis ist nicht erreichbar: GeoBox nicht erreichbar",
        "GeoBox Agrarwetter Brandis ist wieder erreichbar",
    ]
    assert coordinator.data == initial_data
    assert listener.call_count == 2


async def test_removing_geobox_device_disables_and_stops_only_source(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_INCLUDE_GEOBOX_BRANDIS: True},
    )
    entry.add_to_hass(hass)
    coordinator = AsyncMock()
    other_coordinator = AsyncMock()
    entry.runtime_data = SimpleNamespace(
        supplemental_coordinators={
            GEOBOX_BRANDIS_SOURCE: coordinator,
            "dwd_pollen": other_coordinator,
        }
    )

    device_registry = dr.async_get(hass)
    device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, GEOBOX_BRANDIS_DEVICE_ID)},
        name="GeoBox Agrarwetter Brandis",
    )
    entity_registry = er.async_get(hass)
    entity = entity_registry.async_get_or_create(
        "sensor",
        DOMAIN,
        "geobox:01038:air_temperature",
        config_entry=entry,
        device_id=device.id,
        suggested_object_id="geobox_brandis_lufttemperatur",
    )

    assert await async_remove_config_entry_device(hass, entry, device) is True

    assert entry.options[CONF_INCLUDE_GEOBOX_BRANDIS] is False
    coordinator.async_shutdown.assert_awaited_once_with()
    other_coordinator.async_shutdown.assert_not_awaited()
    assert (
        GEOBOX_BRANDIS_SOURCE
        not in entry.runtime_data.supplemental_coordinators
    )
    assert entity_registry.async_get(entity.entity_id) is None
