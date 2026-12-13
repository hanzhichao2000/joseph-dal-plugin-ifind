"""CFFEX calendar samples derived from official historical monthly archives."""

import hashlib
import json
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Annotated, Literal, Self

from joseph_api import RevisionFile, RevisionRecord, RevisionWindow
from joseph_dal import Window, publish_revision
from pydantic import AwareDatetime, Field, model_validator

from .contract_day import SHANGHAI
from .model import _Payload

CAPABILITY = "trading_calendar"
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
        expected = datetime.combine(self.day - timedelta(days=1), time(18, 0), SHANGHAI)
        if self.timestamp != expected or self.known_at != expected:
            raise ValueError("calendar clocks must be the prior-day post-EOD convention")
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
        if set(months) != {day.replace(day=1) for day in days}:
            raise ValueError("calendar archives must cover every month in the row window")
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
        files = []
        for path, data in sorted(payloads.items()):
            destination = out_dir / path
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
    sample = CalendarSample.model_validate_json(sample.model_dump_json(), strict=True)
    days = [row.day for row in sample.rows]
    return publish_revision(
        sample,
        CAPABILITY,
        Window(start=min(days), end=max(days)),
        destination,
        receipt_name="receipt.json",
    )
