from __future__ import annotations

from datetime import UTC, datetime
from json import JSONDecodeError, dumps

import pytest
from aiohttp import ClientConnectionError

from custom_components.sensorbridge_partheland.api_client import (
    DeviceCatalogClient,
    DeviceCatalogError,
    filter_selection_candidates,
)
from custom_components.sensorbridge_partheland.const import DEVICE_API_URL


class FakeResponse:
    def __init__(self, payload, status=200):
        self.chunks = [dumps(payload).encode()]
        self.headers = {}
        self.content_length = None
        self.content = self
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    async def iter_chunked(self, size):
        for chunk in self.chunks:
            yield chunk


class FakeSession:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.response


@pytest.mark.asyncio
async def test_catalog_normalizes_device_and_sensor_metadata():
    payload = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "id": "mspl-example",
                "geometry": {
                    "type": "Point",
                    "coordinates": [12.5866, 51.2831],
                },
                "properties": {
                    "name": "sensebox-naunhof",
                    "type": "SenseBoxDevice",
                    "status": "online",
                    "last_seen": "2026-07-22T14:49:53.993Z",
                    "attributes": {
                        "measurement": "Naunhof_Nr1",
                        "displayname": "Naunhof Nr 1",
                        "active": "true",
                        "locationtype": "field",
                        "operationalstatus": "defective",
                        "osm": "https://opensensemap.org/example",
                        "mspl": "https://sensoren.makerspace-partheland.de/example",
                    },
                    "measurements": {
                        "temperature": {
                            "value": 20.8,
                            "unit": "CEL",
                        }
                    },
                },
            }
        ],
    }
    session = FakeSession(FakeResponse(payload))

    devices = await DeviceCatalogClient(session).async_get_devices()

    assert session.calls[0][0] == DEVICE_API_URL
    assert session.calls[0][1]["headers"] == {"Accept-Encoding": "identity"}
    assert session.calls[0][1]["allow_redirects"] is False
    assert session.calls[0][1]["auto_decompress"] is False
    assert devices == [
        {
            "id": "Naunhof_Nr1",
            "name": "Naunhof Nr 1",
            "type": "senseBox",
            "api_type": "SenseBoxDevice",
            "api_id": "mspl-example",
            "status": "online",
            "last_seen": "2026-07-22T14:49:53.993Z",
            "active": "true",
            "location_type": "field",
            "operationalstatus": "defective",
            "external_urls": {
                "openSenseMap": "https://opensensemap.org/example",
                "makerspace": "https://sensoren.makerspace-partheland.de/example",
            },
            "sensors": ["temperature"],
            "sensor_metadata": {"temperature": {"unit": "CEL"}},
            "topic_pattern": "senseBox:home/Naunhof_Nr1",
            "longitude": 12.5866,
            "latitude": 51.2831,
        }
    ]
    assert "measurements" not in devices[0]
    assert "value" not in devices[0]["sensor_metadata"]["temperature"]


@pytest.mark.asyncio
async def test_catalog_rejects_duplicate_measurement_ids():
    feature = {
        "type": "Feature",
        "properties": {
            "type": "SenseBoxDevice",
            "attributes": {
                "measurement": "Naunhof_Nr1",
                "displayname": "Naunhof Nr 1",
            },
        },
    }
    session = FakeSession(
        FakeResponse(
            {
                "type": "FeatureCollection",
                "features": [feature, feature],
            }
        )
    )

    with pytest.raises(DeviceCatalogError, match="Geräte-ID mehrfach"):
        await DeviceCatalogClient(session).async_get_devices()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [302, 503])
async def test_catalog_rejects_non_ok_responses(status):
    session = FakeSession(FakeResponse({}, status=status))

    with pytest.raises(DeviceCatalogError, match=f"HTTP {status}"):
        await DeviceCatalogClient(session).async_get_devices()


@pytest.mark.parametrize(
    "error",
    [ClientConnectionError("Verbindung unterbrochen"), TimeoutError()],
    ids=["connection", "timeout"],
)
async def test_catalog_preserves_cause_of_request_errors(mocker, error):
    session = FakeSession(FakeResponse({}))
    mocker.patch.object(session, "get", side_effect=error)

    with pytest.raises(DeviceCatalogError, match="konnte nicht geladen werden") as caught:
        await DeviceCatalogClient(session).async_get_devices()
    assert caught.value.__cause__ is error


async def test_catalog_preserves_json_decoding_error():
    response = FakeResponse({})
    response.chunks = [b"{"]
    with pytest.raises(DeviceCatalogError, match="konnte nicht geladen werden") as caught:
        await DeviceCatalogClient(FakeSession(response)).async_get_devices()
    assert isinstance(caught.value.__cause__, JSONDecodeError)


@pytest.mark.parametrize(
    ("declared_length", "chunks"),
    [(None, [b'{"x":', b'123}']), (9, [b"{}"])],
    ids=["stream", "header"],
)
async def test_catalog_rejects_responses_over_the_size_limit(
    monkeypatch, declared_length, chunks
):
    monkeypatch.setattr(
        "custom_components.sensorbridge_partheland.api_client._MAX_CATALOG_BYTES", 8
    )
    response = FakeResponse({})
    response.content_length = declared_length
    response.chunks = chunks

    with pytest.raises(DeviceCatalogError) as caught:
        await DeviceCatalogClient(FakeSession(response)).async_get_devices()
    assert str(caught.value.__cause__) == "HTTP-Antwort ist zu groß"


async def test_catalog_rejects_a_compressed_response():
    response = FakeResponse({})
    response.headers["Content-Encoding"] = "gzip"

    with pytest.raises(DeviceCatalogError) as caught:
        await DeviceCatalogClient(FakeSession(response)).async_get_devices()
    assert str(caught.value.__cause__) == "Komprimierte HTTP-Antwort wird nicht unterstützt"


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ([], "kein gültiges GeoJSON"),
        ({"type": "Feature", "features": []}, "kein gültiges GeoJSON"),
        ({"type": "FeatureCollection"}, "keine Feature-Liste"),
        ({"type": "FeatureCollection", "features": {}}, "keine Feature-Liste"),
        ({"type": "FeatureCollection", "features": []}, "keine nutzbaren Geräte"),
        ({"type": "FeatureCollection", "features": [{"properties": {}}]}, "keine nutzbaren Geräte"),
    ],
)
async def test_catalog_rejects_unusable_responses(payload, message):
    client = DeviceCatalogClient(FakeSession(FakeResponse(payload)))
    with pytest.raises(DeviceCatalogError, match=message):
        await client.async_get_devices()


async def test_catalog_keeps_valid_measurements_among_malformed_entries():
    payload = {
        "type": "FeatureCollection",
        "features": [
            None,
            {"properties": None},
            {"properties": {"type": "SenseBoxDevice", "attributes": None}},
            {"properties": {"type": "SenseBoxDevice", "attributes": {}}},
            {"properties": {"type": "UnknownDevice", "attributes": {"measurement": "unknown"}}},
            {
                "properties": {
                    "type": "WaterLevelDevice",
                    "attributes": {"measurement": "LDDS75_Naunhof_1"},
                    "measurements": {"": {"unit": "CEL"}, "water_level": {"unit": "MMT"}},
                }
            },
        ],
    }
    devices = await DeviceCatalogClient(FakeSession(FakeResponse(payload))).async_get_devices()

    assert [device["id"] for device in devices] == ["LDDS75_Naunhof_1"]
    assert devices[0]["sensors"] == ["water_level"]
    assert devices[0]["sensor_metadata"] == {"water_level": {"unit": "MMT"}}


def test_selection_filter_requires_timezone_for_reference_time():
    with pytest.raises(ValueError, match="Zeitzone"):
        filter_selection_candidates([], now_utc=datetime(2026, 7, 22, 15))


def test_selection_filter_keeps_naive_timestamp_only_for_existing_station():
    now = datetime(2026, 7, 22, 15, tzinfo=UTC)
    station = {"id": "station", "last_seen": "2026-07-22T14:00:00"}

    assert filter_selection_candidates([station], now_utc=now) == []
    assert filter_selection_candidates([station], existing_ids=["station"], now_utc=now) == [station]


def test_selection_filter_uses_raw_operationalstatus_and_recent_last_seen():
    now = datetime(2026, 7, 22, 15, 0, tzinfo=UTC)
    devices = [
        {
            "id": "recent",
            "last_seen": "2026-07-01T00:00:00Z",
            "operationalstatus": None,
        },
        {
            "id": "recent_defective",
            "last_seen": "2026-07-20T00:00:00Z",
            "operationalstatus": "defective",
        },
        {
            "id": "planned",
            "last_seen": "2026-07-20T00:00:00Z",
            "operationalstatus": "planned",
        },
        {
            "id": "old",
            "last_seen": "2026-06-01T00:00:00Z",
            "operationalstatus": None,
        },
        {
            "id": "invalid",
            "last_seen": "kein-zeitstempel",
            "operationalstatus": None,
        },
        {
            "id": "missing",
            "last_seen": None,
            "operationalstatus": None,
        },
    ]

    candidates = filter_selection_candidates(devices, now_utc=now)

    assert [device["id"] for device in candidates] == [
        "recent",
    ]


def test_selection_filter_excludes_new_offline_device():
    now = datetime(2026, 7, 22, 15, 0, tzinfo=UTC)
    devices = [
        {
            "id": "online",
            "status": "online",
            "last_seen": "2026-07-20T00:00:00Z",
            "operationalstatus": None,
        },
        {
            "id": "offline",
            "status": "offline",
            "last_seen": "2026-07-20T00:00:00Z",
            "operationalstatus": None,
        },
    ]

    candidates = filter_selection_candidates(devices, now_utc=now)

    assert [device["id"] for device in candidates] == ["online"]


def test_selection_filter_preserves_existing_ids_without_exposing_them_as_new():
    now = datetime(2026, 7, 22, 15, 0, tzinfo=UTC)
    devices = [
        {
            "id": "planned",
            "last_seen": "2024-11-15T16:53:45.592Z",
            "operationalstatus": "planned",
        },
        {
            "id": "missing_last_seen",
            "last_seen": None,
            "operationalstatus": None,
        },
        {
            "id": "defective",
            "last_seen": "2026-07-20T00:00:00Z",
            "operationalstatus": "defective",
        },
        {
            "id": "offline",
            "status": "offline",
            "last_seen": "2026-07-20T00:00:00Z",
            "operationalstatus": None,
        },
    ]

    candidates = filter_selection_candidates(
        devices,
        existing_ids={"planned", "missing_last_seen", "defective", "offline"},
        now_utc=now,
    )

    assert [device["id"] for device in candidates] == [
        "planned",
        "missing_last_seen",
        "defective",
        "offline",
    ]


async def test_catalog_reports_excessive_json_nesting(mocker):
    response = FakeResponse({})
    mocker.patch(
        "custom_components.sensorbridge_partheland.http_response.json.loads",
        side_effect=RecursionError,
    )

    with pytest.raises(DeviceCatalogError) as caught:
        await DeviceCatalogClient(FakeSession(response)).async_get_devices()
    assert str(caught.value.__cause__) == "JSON-Antwort ist zu tief verschachtelt"
