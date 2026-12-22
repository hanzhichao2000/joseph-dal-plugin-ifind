"""CFFEX calendar samples derived from official historical monthly archives."""

import hashlib
import io
import json
import re
import zipfile
from datetime import date, datetime, time
from pathlib import Path
from typing import Annotated, Literal, Self

from joseph_api import RevisionFile, RevisionRecord, RevisionWindow
from joseph_dal import Window, publish_revision
from pydantic import AwareDatetime, Field, model_validator

from .contract_day import SHANGHAI
from .model import _Payload

CAPABILITY = "trading-calendar"
SCHEMA = "ifind-calendar-1"
SOURCE = "ifind-calendar"


class CalendarRow(_Payload):
    day: date
    is_trading: bool
    subject: None = None
    timestamp: AwareDatetime
    known_at: AwareDatetime

    @model_validator(mode="after")
    def validate_clock(self) -> Self:
        if self.timestamp != self.known_at or self.timestamp.utcoffset() is None:
            raise ValueError("calendar event and availability clocks must be identical and aware")
        return self


class CalendarArchiveEntry(_Payload):
    path: Annotated[str, Field(pattern=r"^[0-9]{8}_1\.csv$")]
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    size: Annotated[int, Field(ge=0)]
    crc32: Annotated[str, Field(pattern=r"^[0-9a-f]{8}$")]
    compressed_size: Annotated[int, Field(ge=0)]
    header_offset: Annotated[int, Field(ge=0)]
    source_modified_at: AwareDatetime


class CalendarArchive(_Payload):
    month: date
    url: str
    sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    source_modified_at: AwareDatetime
    trading_days: tuple[date, ...]
    entries: tuple[CalendarArchiveEntry, ...]
    directory_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    zip_bytes: Annotated[bytes, Field(exclude=True, repr=False)]

    @model_validator(mode="after")
    def validate_archive(self) -> Self:
        if self.month.day != 1:
            raise ValueError("calendar archive month must start on day one")
        expected = (
            f"http://www.cffex.com.cn/sj/historysj/{self.month:%Y%m}/zip/{self.month:%Y%m}.zip"
        )
        if self.url != expected:
            raise ValueError("unexpected CFFEX calendar archive URL")
        if tuple(sorted(set(self.trading_days))) != self.trading_days or any(
            value.year != self.month.year or value.month != self.month.month
            for value in self.trading_days
        ):
            raise ValueError("calendar trading days must be sorted and inside the archive month")
        paths = [entry.path for entry in self.entries]
        if paths != sorted(set(paths)):
            raise ValueError("calendar archive entries must be sorted and unique")
        derived = tuple(
            sorted(date(int(path[:4]), int(path[4:6]), int(path[6:8])) for path in paths)
        )
        if derived != self.trading_days:
            raise ValueError("calendar trading days differ from archive entries")
        source_modified_at_max = max(
            (entry.source_modified_at for entry in self.entries), default=None
        )
        if source_modified_at_max is not None and self.source_modified_at != source_modified_at_max:
            raise ValueError("calendar archive timestamp differs from its entries")
        if self.directory_sha256 != _directory_digest(self.entries):
            raise ValueError("calendar archive directory digest mismatch")
        if hashlib.sha256(self.zip_bytes).hexdigest() != self.sha256:
            raise ValueError("calendar archive ZIP digest mismatch")
        with zipfile.ZipFile(io.BytesIO(self.zip_bytes)) as archive:
            infos = [
                info
                for info in archive.infolist()
                if re.fullmatch(r"[0-9]{8}_1\.csv", info.filename)
            ]
            actual_entries = tuple(
                sorted(
                    (
                        CalendarArchiveEntry(
                            path=info.filename,
                            sha256=hashlib.sha256(archive.read(info)).hexdigest(),
                            size=info.file_size,
                            crc32=f"{info.CRC:08x}",
                            compressed_size=info.compress_size,
                            header_offset=info.header_offset,
                            source_modified_at=datetime(*info.date_time, tzinfo=SHANGHAI),
                        )
                        for info in infos
                    ),
                    key=lambda entry: entry.path,
                )
            )
        if actual_entries != self.entries:
            raise ValueError("calendar archive entries differ from the retained ZIP")
        return self


def _directory_digest(entries: tuple[CalendarArchiveEntry, ...]) -> str:
    payload = json.dumps(
        [entry.model_dump(mode="json") for entry in entries],
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(payload).hexdigest()


class CalendarSample(_Payload):
    rows: Annotated[tuple[CalendarRow, ...], Field(min_length=1)]
    archives: Annotated[tuple[CalendarArchive, ...], Field(min_length=1)]
    observed_at: AwareDatetime
    availability_convention: Literal["database-calendar-known-not-real-time-arrival"] = (
        "database-calendar-known-not-real-time-arrival"
    )

    @model_validator(mode="after")
    def validate_sample(self) -> Self:
        days = [row.day for row in self.rows]
        if days != sorted(set(days)) or (days[-1] - days[0]).days + 1 != len(days):
            raise ValueError("calendar rows must be continuous civil dates")
        months = [value.month for value in self.archives]
        if len(set(months)) != len(months):
            raise ValueError("duplicate calendar archive month")
        if not {day.replace(day=1) for day in days} <= set(months):
            raise ValueError("calendar archives must cover every month in the row window")
        first_month, last_month = min(months), max(months)
        expected_months = []
        cursor = first_month
        while cursor <= last_month:
            expected_months.append(cursor)
            cursor = date(
                cursor.year + (cursor.month == 12),
                1 if cursor.month == 12 else cursor.month + 1,
                1,
            )
        if months != expected_months:
            raise ValueError("calendar archive months must be continuous")
        trading = {value for archive in self.archives for value in archive.trading_days}
        for archive in self.archives:
            actual = {
                row.day
                for row in self.rows
                if row.is_trading
                and row.day.year == archive.month.year
                and row.day.month == archive.month.month
            }
            if actual != {value for value in archive.trading_days if days[0] <= value <= days[-1]}:
                raise ValueError("calendar rows differ from archive trading days")
        for row in self.rows:
            if row.is_trading != (row.day in trading):
                raise ValueError("calendar trading flag differs from archive evidence")
            previous_sessions = [value for value in trading if value < row.day]
            if not previous_sessions:
                raise ValueError("calendar lacks previous-session evidence")
            previous_session = max(previous_sessions)
            if row.timestamp != datetime.combine(previous_session, time(18, 0), SHANGHAI):
                raise ValueError("calendar clock is not the previous-session post-EOD convention")
        if self.observed_at < max(value.source_modified_at for value in self.archives):
            raise ValueError("calendar observation precedes archive evidence")
        return self

    def export(self, capability, window, out_dir):
        self.validate_sample()
        days = [row.day for row in self.rows]
        if capability != CAPABILITY or window != Window(start=min(days), end=max(days)):
            raise ValueError("export capability or window does not match the calendar sample")
        encode = lambda value: json.dumps(
            value, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
        payloads = {
            "calendar.json": encode([row.model_dump(mode="json") for row in self.rows]),
            "archives.json": encode([item.model_dump(mode="json") for item in self.archives]),
            "publication.json": encode(
                {
                    "closed_through": max(days).isoformat(),
                    "observed_at": self.observed_at.isoformat(),
                    "availability_convention": self.availability_convention,
                }
            ),
        }
        for archive in self.archives:
            payloads[f"archives/{archive.month:%Y%m}.zip"] = archive.zip_bytes
        files = []
        for path, data in sorted(payloads.items()):
            destination = out_dir / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(data)
            files.append(
                RevisionFile(path=path, size=len(data), digest=hashlib.sha256(data).hexdigest())
            )
        digest = RevisionRecord.compute_content_digest(capability, SCHEMA, SOURCE, files)
        return RevisionRecord(
            capability_id=capability,
            schema_version=SCHEMA,
            source=SOURCE,
            revision_id=digest,
            content_digest=digest,
            files=tuple(files),
            window=RevisionWindow(start=min(days), end=max(days)),
        )


def publish_calendar(sample: CalendarSample, destination: Path) -> RevisionRecord:
    days = [row.day for row in sample.rows]
    return publish_revision(
        sample,
        CAPABILITY,
        Window(start=min(days), end=max(days)),
        destination,
        receipt_name="receipt.json",
    )
