"""CFFEX calendar samples derived from official historical monthly archives."""

import hashlib
import io
import json
import re
import zipfile
from datetime import date, datetime
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, Field, model_validator

from .contract_day import SHANGHAI
from .model import _Payload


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


MARKET_CODES = frozenset({"212020001", "212020003", "212020004", "212020008"})


def calendar_source(marketcode: str) -> str:
    if marketcode not in MARKET_CODES:
        raise ValueError("unsupported calendar market")
    return f"ifind-trading-calendar-v2:{marketcode}:observed"


class CalendarEvidence(_Payload):
    start: date
    end: date
    list_digest: str
    count_digest: str


class CalendarSample(_Payload):
    rows: Annotated[tuple[CalendarRow, ...], Field(min_length=1)]
    marketcode: str
    evidence: Annotated[tuple[CalendarEvidence, ...], Field(min_length=1)]
    observed_at: AwareDatetime
    availability_convention: Literal["observed"] = "observed"

    @model_validator(mode="after")
    def validate_sample(self) -> Self:
        calendar_source(self.marketcode)
        days = [row.day for row in self.rows]
        if days != sorted(set(days)) or (days[-1] - days[0]).days + 1 != len(days):
            raise ValueError("calendar rows must be continuous civil dates")
        if any(row.known_at != self.observed_at for row in self.rows):
            raise ValueError("calendar availability must match observation")
        return self
