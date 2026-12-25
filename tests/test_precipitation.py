from __future__ import annotations

from datetime import UTC, datetime, timedelta
from io import BytesIO
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock
from zipfile import ZIP_DEFLATED, ZipFile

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
    precipitation,
)
from custom_components.sensorbridge_partheland.const import (
    CONF_INCLUDE_DWD_PRECIPITATION_BRANDIS,
    DOMAIN,
    DWD_PRECIPITATION_STATIONS,
)
from custom_components.sensorbridge_partheland.coordinator import (
    DwdPrecipitationCoordinator,
)
from custom_components.sensorbridge_partheland.precipitation import (
    PrecipitationDataError,
    async_read_precipitation_archive,
    create_precipitation_entities,
    parse_dwd_precipitation,
)


_PRODUCT_FILE = "produkt_5min_now_rr_20260723_20260723_07362.txt"
_CSV_HEADER = "STATIONS_ID;MESS_DATUM;QN_5min;RS_COUNT_05;RS_IND_05;RS_05;eor"


def _zip_files(files: dict[str, bytes]) -> bytes:
    target = BytesIO()
    with ZipFile(target, "w", ZIP_DEFLATED) as zipped:
        for name, payload in files.items():
            zipped.writestr(name, payload)
    return target.getvalue()


def _archive(
    station_id: str = "07362",
    *,
    end: datetime = datetime(2026, 7, 23, 12, 0, tzinfo=UTC),
    count: int = 180,
    missing_index: int | None = None,
    invalid_index: int | None = None,
    malformed_index: int | None = None,
    filename: str = _PRODUCT_FILE,
) -> bytes:
    rows = [_CSV_HEADER]
    start = end - timedelta(minutes=5 * (count - 1))
    for index in range(count):
        if index == missing_index:
            continue
        timestamp = start + timedelta(minutes=5 * index)
        value = "-0.1" if index == invalid_index else "0.1"
        row = f"{station_id.lstrip('0')};{timestamp:%Y%m%d%H%M};1;5;-999;{value};eor"
        rows.append(row.rsplit(";", 2)[0] if index == malformed_index else row)
    return _zip_files({filename: "\n".join(rows).encode()})


def test_unknown_dwd_station_is_rejected():
    with pytest.raises(PrecipitationDataError, match="Unbekannte DWD-Station"):
        parse_dwd_precipitation(_archive(count=1), "99999")


@pytest.mark.parametrize(
    ("archive", "message"),
    [
        (b"", "ungültige Größe"),
        (b"kein ZIP-Archiv", "konnte nicht gelesen werden"),
        (_zip_files({}), "nicht genau eine Datei"),
        (_zip_files({_PRODUCT_FILE: b"", "zweite.txt": b""}), "nicht genau eine Datei"),
        (_zip_files({_PRODUCT_FILE: b"\xff"}), "konnte nicht gelesen werden"),
        (_zip_files({_PRODUCT_FILE: b"STATIONS_ID;MESS_DATUM;eor"}), "unerwartete Spalten"),
        (_zip_files({_PRODUCT_FILE: _CSV_HEADER.encode()}), "keine Messwerte"),
    ],
    ids=["empty-download", "invalid-zip", "empty-zip", "multiple-files",
         "invalid-encoding", "missing-columns", "header-only"],
)
def test_invalid_precipitation_archive_or_csv_is_rejected(archive, message):
    with pytest.raises(PrecipitationDataError, match=message):
        parse_dwd_precipitation(archive, "07362")


def test_archive_size_limits_apply_to_download_and_product_file(monkeypatch):
    archive = _archive(count=1)
    monkeypatch.setattr(precipitation, "_MAX_DOWNLOAD_BYTES", len(archive) - 1)
    with pytest.raises(PrecipitationDataError, match="ungültige Größe"):
        parse_dwd_precipitation(archive, "07362")

    monkeypatch.setattr(precipitation, "_MAX_DOWNLOAD_BYTES", len(archive))
    monkeypatch.setattr(precipitation, "_MAX_UNCOMPRESSED_BYTES", 16)
    with pytest.raises(PrecipitationDataError, match="unerwartete Datei"):
        parse_dwd_precipitation(archive, "07362")


@pytest.mark.parametrize("declared_length", [9, None], ids=["content-length", "stream"])
async def test_download_rejects_oversized_archive(monkeypatch, declared_length):
    monkeypatch.setattr(precipitation, "_MAX_DOWNLOAD_BYTES", 8)

    async def chunks():
        yield b"1234"
        yield b"56789"

    content = Mock()
    content.iter_chunked.return_value = chunks()
    response = SimpleNamespace(
        status=200, headers={}, content_length=declared_length, content=content
    )
    with pytest.raises(PrecipitationDataError, match="zu groß"):
        await async_read_precipitation_archive(response)
    if declared_length is not None:
        content.iter_chunked.assert_not_called()


async def test_download_rejects_transport_compression_before_reading():
    response = SimpleNamespace(
        status=200, headers={"Content-Encoding": "gzip"}, content=Mock()
    )
    with pytest.raises(PrecipitationDataError, match="Komprimierte HTTP-Antwort"):
        await async_read_precipitation_archive(response)
    response.content.iter_chunked.assert_not_called()


def test_csv_ignores_foreign_station_and_invalid_timestamp():
    csv = "\n".join([
        _CSV_HEADER,
        "7362;202607232205;1;5;1;0.4;eor",
        "7323;202607232210;1;5;1;2.0;eor",
        "7362;202602302210;1;5;1;3.0;eor",
    ])
    parsed = parse_dwd_precipitation(
        _zip_files({_PRODUCT_FILE: csv.encode()}), "07362",
        now=datetime(2026, 7, 23, 22, 10, tzinfo=UTC),
    )
    assert parsed["today"] == 0.4
    assert parsed["last_measurement"] == datetime(2026, 7, 23, 22, 5, tzinfo=UTC)


@pytest.mark.parametrize(
    ("count", "value"), [(4, "0.5"), (5, "-999"), (5, "NaN")],
    ids=["incomplete-interval", "missing-value", "nonfinite-value"],
)
def test_invalid_csv_measurement_leaves_a_gap_at_its_timestamp(count, value):
    csv = "\n".join([
        _CSV_HEADER,
        "7362;202607232205;1;5;1;0.4;eor",
        f"7362;202607232210;1;{count};1;{value};eor",
    ])
    latest = datetime(2026, 7, 23, 22, 10, tzinfo=UTC)
    parsed = parse_dwd_precipitation(_zip_files({_PRODUCT_FILE: csv.encode()}), "07362", now=latest)
    assert parsed["last_measurement"] == latest
    assert parsed["today"] is None


def test_csv_rejects_duplicate_station_timestamp():
    row = "7362;202607231200;1;5;1;0.4;eor"
    archive = _zip_files({_PRODUCT_FILE: "\n".join([_CSV_HEADER, row, row]).encode()})
    with pytest.raises(PrecipitationDataError, match="doppelte Zeitstempel"):
        parse_dwd_precipitation(archive, "07362", now=datetime(2026, 7, 23, 12, tzinfo=UTC))


@pytest.mark.parametrize(
    ("now", "message"),
    [(datetime(2026, 7, 23, 12), "Zeitzone"),
     (datetime(2026, 7, 23, 11, 59, tzinfo=UTC), "Zukunft")],
)
def test_precipitation_rejects_naive_reference_time_or_future_data(now, message):
    with pytest.raises(PrecipitationDataError, match=message):
        parse_dwd_precipitation(_archive(count=1), "07362", now=now)


def test_parse_dwd_precipitation_aggregates_hour_and_local_day():
    parsed = parse_dwd_precipitation(
        _archive(),
        "07362",
        now=datetime(2026, 7, 23, 12, 4, tzinfo=UTC),
    )

    assert parsed["last_hour"] == 1.2
    assert parsed["today"] == 16.8
    assert parsed["last_measurement"] == datetime(
        2026, 7, 23, 12, 0, tzinfo=UTC
    )
    assert parsed["last_reset"].isoformat() == "2026-07-23T00:00:00+02:00"


@pytest.mark.parametrize(
    ("missing_index", "missing_period"),
    [
        (175, "last_hour"),
        (100, "today"),
    ],
)
def test_parse_dwd_precipitation_marks_incomplete_aggregates_unknown(
    missing_index, missing_period
):
    parsed = parse_dwd_precipitation(
        _archive(missing_index=missing_index),
        "07362",
        now=datetime(2026, 7, 23, 12, 4, tzinfo=UTC),
    )
    assert parsed[missing_period] is None


def test_parse_dwd_precipitation_marks_only_the_affected_aggregate_unknown():
    parsed = parse_dwd_precipitation(
        _archive(invalid_index=175),
        "07362",
        now=datetime(2026, 7, 23, 12, 4, tzinfo=UTC),
    )

    assert parsed["last_hour"] is None
    assert parsed["today"] is None


@pytest.mark.parametrize("invalid_index", [179, 175])
def test_parse_dwd_precipitation_does_not_reuse_an_older_aggregate_after_bad_latest_data(
    invalid_index,
):
    parsed = parse_dwd_precipitation(
        _archive(invalid_index=invalid_index),
        "07362",
        now=datetime(2026, 7, 23, 12, 4, tzinfo=UTC),
    )

    assert parsed["last_hour"] is None


def test_parse_dwd_precipitation_treats_a_short_station_row_as_a_data_gap():
    parsed = parse_dwd_precipitation(
        _archive(malformed_index=179),
        "07362",
        now=datetime(2026, 7, 23, 12, 4, tzinfo=UTC),
    )

    assert parsed["last_hour"] is None


def test_parse_dwd_precipitation_does_not_publish_yesterday_as_today():
    parsed = parse_dwd_precipitation(
        _archive(end=datetime(2026, 7, 23, 21, 55, tzinfo=UTC)),
        "07362",
        now=datetime(2026, 7, 23, 22, 30, tzinfo=UTC),
    )

    assert parsed["today"] is None
    assert parsed["last_reset"].isoformat() == "2026-07-24T00:00:00+02:00"


def test_parse_dwd_precipitation_requires_first_interval_after_midnight():
    parsed = parse_dwd_precipitation(
        _archive(missing_index=12),
        "07362",
        now=datetime(2026, 7, 23, 12, 4, tzinfo=UTC),
    )

    assert parsed["today"] is None


@pytest.mark.parametrize(
    ("archive", "now", "message"),
    [
        (
            _archive(),
            datetime(2026, 7, 23, 15, 1, tzinfo=UTC),
            "veraltet",
        ),
        (
            _archive(filename="../messwerte.txt"),
            datetime(2026, 7, 23, 12, 4, tzinfo=UTC),
            "unerwartete Datei",
        ),
    ],
)
def test_parse_dwd_precipitation_rejects_stale_or_unsafe_data(
    archive, now, message
):
    with pytest.raises(PrecipitationDataError, match=message):
        parse_dwd_precipitation(archive, "07362", now=now)


async def test_precipitation_entities_have_stable_identity_and_semantics(hass):
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    coordinator = DwdPrecipitationCoordinator(hass, entry, "07362")
    last_hour, today = create_precipitation_entities(coordinator)
    assert today.last_reset is None
    assert today.extra_state_attributes == {}
    coordinator.async_set_updated_data(
        parse_dwd_precipitation(
            _archive(),
            "07362",
            now=datetime(2026, 7, 23, 12, 4, tzinfo=UTC),
        )
    )

    assert last_hour.last_reset is None
    assert last_hour.extra_state_attributes == today.extra_state_attributes == {
        "last_measurement": datetime(2026, 7, 23, 12, tzinfo=UTC),
    }
    assert last_hour.unique_id == "dwd_precipitation:07362:last_hour"
    assert today.unique_id == "dwd_precipitation:07362:today"
    assert last_hour.device_class == SensorDeviceClass.PRECIPITATION
    assert last_hour.state_class is None
    assert today.state_class == SensorStateClass.TOTAL
    assert today.last_reset.isoformat() == "2026-07-23T00:00:00+02:00"
    assert last_hour.device_info.identifiers == {
        (DOMAIN, "supplemental:dwd_precipitation:07362")
    }
    assert last_hour.device_info.manufacturer == "Deutscher Wetterdienst"

    coordinator.async_set_updated_data(
        {**coordinator.data, "last_hour": None}
    )
    assert last_hour.available is True
    assert last_hour.native_value is None


async def test_coordinator_reparses_cached_archive_after_not_modified(
    hass, mocker
):
    archive = _archive(end=datetime(2026, 7, 23, 21, 55, tzinfo=UTC), count=288)
    last_modified = "Thu, 23 Jul 2026 21:56:00 GMT"

    class _Content:
        async def iter_chunked(self, size):
            yield archive

    class _Response:
        def __init__(self, status):
            self.status = status
            self.content_length = len(archive) if status == 200 else 0
            self.content = _Content()
            self.headers = {"ETag": '"test"', "Last-Modified": last_modified}

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        def raise_for_status(self):
            return None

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
    coordinator = DwdPrecipitationCoordinator(hass, entry, "07362")

    assert coordinator.update_interval == timedelta(minutes=15)
    with freeze_time("2026-07-23T21:59:00+00:00", real_asyncio=True):
        first = await coordinator._async_update_data()
    with freeze_time("2026-07-23T22:01:00+00:00", real_asyncio=True):
        second = await coordinator._async_update_data()

    with freeze_time("2026-07-24T00:01:00+00:00", real_asyncio=True):
        with pytest.raises(UpdateFailed, match="DWD-Niederschlagsdaten sind veraltet"):
            await coordinator._async_update_data()

    assert first["today"] == 28.7
    assert second["today"] is None
    assert first["last_hour"] == second["last_hour"] == 1.2
    assert first["last_measurement"] == second["last_measurement"]
    identity = {"Accept-Encoding": "identity"}
    validators = {**identity, "If-None-Match": '"test"', "If-Modified-Since": last_modified}
    assert session.headers == [identity, validators, validators]


async def test_precipitation_logs_one_unreachable_transition_and_recovery(
    hass, mocker, caplog
):
    archive = _archive()

    async def archive_chunks():
        yield archive

    def response() -> MagicMock:
        result = MagicMock()
        result.__aenter__.return_value = result
        result.status = 200
        result.content_length = len(archive)
        result.content.iter_chunked.return_value = archive_chunks()
        result.headers = {}
        return result

    session = Mock()
    session.get.side_effect = [
        response(),
        ClientError("DWD nicht erreichbar"),
        ClientError("DWD nicht erreichbar"),
        response(),
        response(),
    ]
    mocker.patch(
        "custom_components.sensorbridge_partheland.coordinator."
        "async_get_clientsession",
        return_value=session,
    )
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    coordinator = DwdPrecipitationCoordinator(hass, entry, "07362")
    listener = Mock()
    unsubscribe = coordinator.async_add_listener(listener)

    with freeze_time("2026-07-23T12:04:00+00:00", real_asyncio=True), caplog.at_level(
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
        "DWD Niederschlag Brandis ist nicht erreichbar: DWD nicht erreichbar",
        "DWD Niederschlag Brandis ist wieder erreichbar",
    ]
    assert coordinator.data == initial_data
    assert listener.call_count == 2


async def test_removing_precipitation_device_disables_and_stops_only_source(hass):
    station = DWD_PRECIPITATION_STATIONS["07362"]
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_INCLUDE_DWD_PRECIPITATION_BRANDIS: True},
    )
    entry.add_to_hass(hass)
    coordinator = AsyncMock()
    other_coordinator = AsyncMock()
    entry.runtime_data = SimpleNamespace(
        supplemental_coordinators={
            station["source"]: coordinator,
            "dwd_pollen": other_coordinator,
        }
    )

    device_registry = dr.async_get(hass)
    device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, station["device_id"])},
        name="DWD Niederschlag Brandis",
    )
    entity_registry = er.async_get(hass)
    entity = entity_registry.async_get_or_create(
        "sensor",
        DOMAIN,
        "dwd_precipitation:07362:last_hour",
        config_entry=entry,
        device_id=device.id,
        suggested_object_id="dwd_niederschlag_brandis_letzte_stunde",
    )

    assert await async_remove_config_entry_device(hass, entry, device) is True

    assert entry.options[CONF_INCLUDE_DWD_PRECIPITATION_BRANDIS] is False
    coordinator.async_shutdown.assert_awaited_once_with()
    other_coordinator.async_shutdown.assert_not_awaited()
    assert station["source"] not in entry.runtime_data.supplemental_coordinators
    assert entity_registry.async_get(entity.entity_id) is None
