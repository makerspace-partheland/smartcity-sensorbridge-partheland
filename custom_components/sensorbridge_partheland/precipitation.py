"""DWD-Niederschlagsmessungen fester Stationen im Partheland."""

from __future__ import annotations

import csv
from datetime import UTC, datetime, timedelta
from io import BytesIO, TextIOWrapper
import math
from typing import TYPE_CHECKING, Any
from zipfile import BadZipFile, ZipFile
from zoneinfo import ZoneInfo

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import UnitOfPrecipitationDepth
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, DWD_PRECIPITATION_STATIONS

if TYPE_CHECKING:
    from .coordinator import DwdPrecipitationCoordinator

_BERLIN = ZoneInfo("Europe/Berlin")
_MAX_DOWNLOAD_BYTES = 5 * 1024 * 1024
_MAX_UNCOMPRESSED_BYTES = 10 * 1024 * 1024
_STALE_AFTER = timedelta(hours=2)
_INTERVAL = timedelta(minutes=5)


class PrecipitationDataError(ValueError):
    """Die DWD-Datei entspricht nicht dem erwarteten Datenvertrag."""


def parse_dwd_precipitation(
    archive: bytes,
    station_id: str,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Validiere und aggregiere eine DWD-5-Minuten-Niederschlagsdatei."""
    if station_id not in DWD_PRECIPITATION_STATIONS:
        raise PrecipitationDataError("Unbekannte DWD-Station")
    if not archive or len(archive) > _MAX_DOWNLOAD_BYTES:
        raise PrecipitationDataError("DWD-Niederschlagsdatei hat eine ungültige Größe")

    try:
        with ZipFile(BytesIO(archive)) as zipped:
            files = [item for item in zipped.infolist() if not item.is_dir()]
            if len(files) != 1:
                raise PrecipitationDataError(
                    "DWD-Niederschlagsarchiv enthält nicht genau eine Datei"
                )
            member = files[0]
            if (
                member.file_size > _MAX_UNCOMPRESSED_BYTES
                or member.flag_bits & 0x1
                or "/" in member.filename
                or "\\" in member.filename
                or not member.filename.startswith("produkt_5min_now_rr_")
                or not member.filename.endswith(".txt")
            ):
                raise PrecipitationDataError(
                    "DWD-Niederschlagsarchiv enthält eine unerwartete Datei"
                )
            with zipped.open(member) as raw:
                member_data = raw.read(_MAX_UNCOMPRESSED_BYTES + 1)
                if len(member_data) > _MAX_UNCOMPRESSED_BYTES:
                    raise PrecipitationDataError(
                        "DWD-Niederschlagsdatei ist entpackt zu groß"
                    )
                rows, invalid_timestamps = _read_rows(member_data, station_id)
    except (BadZipFile, OSError, UnicodeError, csv.Error) as err:
        raise PrecipitationDataError(
            "DWD-Niederschlagsarchiv konnte nicht gelesen werden"
        ) from err

    if not rows:
        raise PrecipitationDataError("DWD-Niederschlagsdatei enthält keine Messwerte")

    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        raise PrecipitationDataError("Aktuelle Zeit benötigt eine Zeitzone")
    latest_time = rows[-1][0]
    if invalid_timestamps:
        latest_time = max(latest_time, max(invalid_timestamps))
    if current.astimezone(UTC) - latest_time > _STALE_AFTER:
        raise PrecipitationDataError("DWD-Niederschlagsdaten sind veraltet")
    if latest_time > current.astimezone(UTC):
        raise PrecipitationDataError("DWD-Niederschlagsdaten liegen in der Zukunft")

    last_hour_start = latest_time - timedelta(minutes=55)
    last_hour_rows = [
        row for row in rows if last_hour_start <= row[0] <= latest_time
    ]
    last_hour = (
        round(sum(value for _, value in last_hour_rows), 2)
        if (
            len(last_hour_rows) == 12
            and _is_contiguous(last_hour_rows)
            and not any(
                last_hour_start <= timestamp <= latest_time
                for timestamp in invalid_timestamps
            )
        )
        else None
    )

    local_now = current.astimezone(_BERLIN)
    local_midnight = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    midnight_utc = local_midnight.astimezone(UTC)
    today_rows = [row for row in rows if midnight_utc < row[0] <= latest_time]
    today = (
        round(sum(value for _, value in today_rows), 2)
        if (
            today_rows
            and today_rows[0][0] == midnight_utc + _INTERVAL
            and _is_contiguous(today_rows)
            and not any(timestamp > midnight_utc for timestamp in invalid_timestamps)
        )
        else None
    )

    return {
        "last_hour": last_hour,
        "today": today,
        "last_measurement": latest_time,
        "last_reset": local_midnight,
    }


def _read_rows(
    raw: bytes, station_id: str
) -> tuple[list[tuple[datetime, float]], set[datetime]]:
    text = TextIOWrapper(BytesIO(raw), encoding="utf-8-sig", newline="")
    reader = csv.DictReader(text, delimiter=";")
    expected = {
        "STATIONS_ID",
        "MESS_DATUM",
        "QN_5min",
        "RS_COUNT_05",
        "RS_IND_05",
        "RS_05",
        "eor",
    }
    if not reader.fieldnames or set(reader.fieldnames) != expected:
        raise PrecipitationDataError("DWD-Niederschlagsdatei hat unerwartete Spalten")

    rows: list[tuple[datetime, float]] = []
    invalid_timestamps: set[datetime] = set()
    for row in reader:
        station = row.get("STATIONS_ID")
        if (
            not isinstance(station, str)
            or station.strip().lstrip("0") != station_id.lstrip("0")
        ):
            continue
        try:
            timestamp = datetime.strptime(
                str(row["MESS_DATUM"]).strip(), "%Y%m%d%H%M"
            ).replace(tzinfo=UTC)
        except (KeyError, TypeError, ValueError):
            continue
        try:
            count = int(row["RS_COUNT_05"])
            value = float(row["RS_05"])
        except (KeyError, TypeError, ValueError):
            invalid_timestamps.add(timestamp)
            continue
        if count != 5 or value == -999:
            invalid_timestamps.add(timestamp)
            continue
        if value < 0 or not math.isfinite(value):
            invalid_timestamps.add(timestamp)
            continue
        rows.append((timestamp, value))

    rows.sort(key=lambda item: item[0])
    if len({timestamp for timestamp, _ in rows}) != len(rows):
        raise PrecipitationDataError(
            "DWD-Niederschlagsdatei enthält doppelte Zeitstempel"
        )
    return rows, invalid_timestamps


def _is_contiguous(rows: list[tuple[datetime, float]]) -> bool:
    return all(
        current[0] - previous[0] == _INTERVAL
        for previous, current in zip(rows, rows[1:], strict=False)
    )


async def async_read_precipitation_archive(response: Any) -> bytes:
    content_length = response.content_length
    if content_length is not None and content_length > _MAX_DOWNLOAD_BYTES:
        raise PrecipitationDataError("DWD-Niederschlagsdatei ist zu groß")
    chunks = bytearray()
    async for chunk in response.content.iter_chunked(64 * 1024):
        chunks.extend(chunk)
        if len(chunks) > _MAX_DOWNLOAD_BYTES:
            raise PrecipitationDataError("DWD-Niederschlagsdatei ist zu groß")
    return bytes(chunks)


def create_precipitation_entities(
    coordinator: DwdPrecipitationCoordinator,
) -> list[DwdPrecipitationSensor]:
    """Erzeuge Stunden- und Tagessumme einer DWD-Station."""
    return [
        DwdPrecipitationSensor(coordinator, "last_hour"),
        DwdPrecipitationSensor(coordinator, "today"),
    ]


class DwdPrecipitationSensor(
    CoordinatorEntity["DwdPrecipitationCoordinator"],
    SensorEntity,
):
    """Niederschlagssumme einer festen DWD-Station."""

    _attr_attribution = "Datenbasis: Deutscher Wetterdienst"
    _attr_device_class = SensorDeviceClass.PRECIPITATION
    _attr_has_entity_name = True
    _attr_native_unit_of_measurement = UnitOfPrecipitationDepth.MILLIMETERS
    _attr_suggested_display_precision = 1

    def __init__(
        self,
        coordinator: DwdPrecipitationCoordinator,
        period: str,
    ) -> None:
        super().__init__(coordinator)
        station = DWD_PRECIPITATION_STATIONS[coordinator.station_id]
        self._period = period
        self._attr_unique_id = (
            f"dwd_precipitation:{coordinator.station_id}:{period}"
        )
        self._attr_translation_key = f"precipitation_{period}"
        self._attr_state_class = (
            SensorStateClass.TOTAL if period == "today" else None
        )
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, station["device_id"])},
            name=f"DWD Niederschlag {station['name']}",
            manufacturer="Deutscher Wetterdienst",
            model="5-Minuten-Niederschlag",
            entry_type=DeviceEntryType.SERVICE,
            configuration_url=station["url"],
        )

    @property
    def native_value(self) -> float | None:
        data = self.coordinator.data
        return data.get(self._period) if data else None

    @property
    def available(self) -> bool:
        return super().available and bool(self.coordinator.data)

    @property
    def last_reset(self) -> datetime | None:
        if self._period != "today" or not self.coordinator.data:
            return None
        last_reset = self.coordinator.data.get("last_reset")
        return last_reset if isinstance(last_reset, datetime) else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data
        if not data:
            return {}
        return {"last_measurement": data["last_measurement"]}
