import hashlib
import io
import zipfile
from datetime import UTC, date, datetime, time, timedelta, timezone

import pytest
from joseph_dal import discover_batch_providers, select_preflight
from joseph_dal.coverage import CoverageCell

from joseph_dal_ifind import capabilities, client
from joseph_dal_ifind.calendar import (
    CalendarArchive,
    CalendarArchiveEntry,
    CalendarRow,
    CalendarSample,
    _directory_digest,
    publish_calendar,
)

DAY = date(2022, 7, 20)
END = date(2022, 7, 26)
SHANGHAI = timezone(timedelta(hours=8))


def archive(month=date(2022, 7, 1), days=None):
    if days is None:
        days = (
            date(2022, 7, 19),
            date(2022, 7, 20),
            date(2022, 7, 21),
            date(2022, 7, 22),
            date(2022, 7, 25),
            END,
        )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for day in days:
            info = zipfile.ZipInfo(f"{day:%Y%m%d}_1.csv", date_time=(2022, 7, 29, 16, 19, 0))
            archive.writestr(info, "header\n")
    body = buffer.getvalue()
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        entries = tuple(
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
                    for info in archive.infolist()
                ),
                key=lambda entry: entry.path,
            )
        )
    return CalendarArchive(
        month=month,
        url=f"http://www.cffex.com.cn/sj/historysj/{month:%Y%m}/zip/{month:%Y%m}.zip",
        sha256=hashlib.sha256(body).hexdigest(),
        source_modified_at=max(entry.source_modified_at for entry in entries),
        trading_days=days,
        entries=entries,
        directory_sha256=_directory_digest(entries),
        zip_bytes=body,
    )


def sample():
    value = archive()

    def previous_session(day):
        sessions = [session for session in value.trading_days if session < day]
        if not sessions:
            raise ValueError("calendar lacks previous-session evidence")
        return max(sessions)

    rows = tuple(
        CalendarRow(
            day=day,
            is_trading=day in value.trading_days,
            timestamp=datetime.combine(previous_session(day), time(18, 0), SHANGHAI),
            known_at=datetime.combine(previous_session(day), time(18, 0), SHANGHAI),
        )
        for day in (DAY + timedelta(days=offset) for offset in range(7))
    )
    return CalendarSample(
        rows=rows,
        archives=(value,),
        observed_at=datetime(2026, 12, 13, tzinfo=UTC),
    )


def select(tmp_path, day=DAY):
    return select_preflight(
        [CoverageCell("trading_calendar", day, None)],
        ["ifind_calendar"],
        discover_batch_providers([capabilities], provider_ids={"ifind_calendar"}),
        work_dir=tmp_path / "work",
        revisions=(tmp_path / "calendar",),
    )


def test_calendar_publishes_all_civil_days_and_offline_events(tmp_path):
    publish_calendar(sample(), tmp_path / "calendar")

    provider_id, result = select(tmp_path, END)

    assert provider_id == "ifind_calendar"
    events = list(
        capabilities.CalendarProvider.iter_events(result.revisions[0].revision, "trading_calendar")
    )
    assert len(events) == 7
    assert [row["is_trading"] for _, _, row in events] == [
        True,
        True,
        True,
        False,
        False,
        True,
        True,
    ]
    assert all(row["observed_at"] == "2026-12-13T00:00:00+00:00" for _, _, row in events)


def test_calendar_trading_day_mismatch_fails_closed():
    value = sample()
    changed = value.model_copy(
        update={
            "archives": (
                value.archives[0].model_copy(
                    update={"trading_days": value.archives[0].trading_days[1:]}
                ),
            )
        }
    )
    with pytest.raises(ValueError, match="previous-session evidence"):
        changed.validate_sample()


def test_calendar_missing_month_archive_fails_closed():
    value = sample()
    extra = tuple(
        CalendarRow(
            day=day,
            is_trading=False,
            timestamp=datetime.combine(day - timedelta(days=1), time(18, 0), SHANGHAI),
            known_at=datetime.combine(day - timedelta(days=1), time(18, 0), SHANGHAI),
        )
        for day in (END + timedelta(days=offset) for offset in range(1, 8))
    )
    with pytest.raises(ValueError, match="every month"):
        value.model_copy(update={"rows": value.rows + extra}).validate_sample()


def test_previous_session_can_cross_month_boundary():
    july = archive()
    august = archive(date(2022, 8, 1), (date(2022, 8, 1),))
    day = date(2022, 8, 1)
    clock = datetime(2022, 7, 26, 18, 0, tzinfo=SHANGHAI)
    value = CalendarSample(
        rows=(CalendarRow(day=day, is_trading=True, timestamp=clock, known_at=clock),),
        archives=(july, august),
        observed_at=datetime(2026, 12, 13, tzinfo=UTC),
    )
    assert value.rows[0].timestamp == clock


def test_calendar_missing_intervening_month_fails_closed():
    july = archive()
    september = archive(date(2022, 9, 1), (date(2022, 9, 1),))
    day = date(2022, 9, 1)
    clock = datetime(2022, 7, 26, 18, 0, tzinfo=SHANGHAI)
    with pytest.raises(ValueError, match="continuous"):
        CalendarSample(
            rows=(CalendarRow(day=day, is_trading=True, timestamp=clock, known_at=clock),),
            archives=(july, september),
            observed_at=datetime(2026, 12, 13, tzinfo=UTC),
        )


def test_calendar_archive_directory_tamper_fails_closed():
    value = archive()
    entries = value.entries[:-1]
    changed = value.model_copy(
        update={
            "entries": entries,
            "trading_days": value.trading_days[:-1],
            "directory_sha256": _directory_digest(entries),
        }
    )
    with pytest.raises(ValueError, match="retained ZIP"):
        changed.validate_archive()


def test_client_calendar_uses_archive_filenames(monkeypatch):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name in ("20220719_1.csv", "20220720_1.csv", "20220721_1.csv"):
            info = zipfile.ZipInfo(name, date_time=(2022, 7, 29, 16, 19, 0))
            archive.writestr(info, "header\n")

    class Response:
        status = 200

        def read(self, limit):
            return buffer.getvalue()[:limit]

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class Opener:
        def open(self, *args, **kwargs):
            return Response()

    monkeypatch.setattr(client, "build_opener", lambda *args: Opener())
    result = client.IfindClient("unused", trusted_cffex_http=True).fetch_calendar(
        DAY, date(2022, 7, 22)
    )
    assert [row.is_trading for row in result.rows] == [True, True, False]
    assert result.archives[0].sha256 == hashlib.sha256(buffer.getvalue()).hexdigest()


def test_client_calendar_rejects_unclosed_month():
    with pytest.raises(client.IfindError):
        client.IfindClient("unused", trusted_cffex_http=True).fetch_calendar(
            date.today().replace(day=1), date.today()
        )
