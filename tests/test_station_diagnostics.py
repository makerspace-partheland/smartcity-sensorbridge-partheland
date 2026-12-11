from __future__ import annotations

from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.sensorbridge_partheland.sensor import (
    create_device_entities,
)

def _device(device_id: str = "station") -> dict:
    return {
        "id": device_id,
        "name": "Station Brandis",
        "type": "senseBox",
        "api_id": "mspl-example",
        "api_type": "SenseBoxDevice",
        "status": "online",
        "last_seen": "2026-07-23T11:27:22.976Z",
        "active": "true",
        "location_type": "field",
        "operationalstatus": None,
        "latitude": 51.3268,
        "longitude": 12.5954,
        "external_urls": {
            "makerspace": "https://example.invalid/station",
            "openSenseMap": "https://example.invalid/opensensemap",
        },
    }


@pytest.mark.parametrize(
    ("latitude", "longitude", "valid"),
    [(51.3268, 12.5954, True), (0, 0, True), (None, 12, False),
     (91, 13, False), (10, -181, False), (True, 13, False),
     (51, False, False), (float("nan"), 12, False)],
)
async def test_station_diagnostics_expose_only_valid_coordinate_pairs(
    latitude, longitude, valid
):
    service = AsyncMock()
    service.get_device_by_id.return_value = {
        **_device(), "latitude": latitude, "longitude": longitude,
    }
    coordinator = Mock()
    coordinator.get_device_last_seen.return_value = None
    entities = await create_device_entities(coordinator, "station", service)
    assert [entity.unique_id for entity in entities] == [
        "station___device_meta"
    ]
    attrs = entities[0].extra_state_attributes
    assert attrs["api_id"] == "mspl-example"
    assert attrs["makerspace_url"] == "https://example.invalid/station"
    assert attrs["catalog_last_seen"] == "2026-07-23T11:27:22.976Z"
    assert ("latitude" in attrs) is valid
    assert ("longitude" in attrs) is valid
    if valid:
        assert (attrs["latitude"], attrs["longitude"]) == (latitude, longitude)
