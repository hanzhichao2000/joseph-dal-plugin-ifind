import hashlib
import io
import zipfile
from datetime import UTC, date, datetime, time, timedelta, timezone

import pytest
from joseph_dal import discover_batch_providers, select_preflight
from joseph_dal.coverage import CoverageCell

from joseph_dal_ifind import capabilities, client
from joseph_dal_ifind.calendar import CalendarArchive, CalendarRow, CalendarSample, publish_calendar

DAY = date(2022, 7, 20)
END = date(2022, 7, 26)
SHANGHAI = timezone(timedelta(hours=8))


def archive():
    return CalendarArchive(
        month=date(2022, 7, 1),
        url="http://www.cffex.com.cn/sj/historysj/202207/zip/202207.zip",
        sha256="a" * 64,
        source_modified_at=datetime(2022, 7, 29, 16, 19, tzinfo=SHANGHAI),
        trading_days=(
            date(2022, 7, 20),
            date(2022, 7, 21),
            date(2022, 7, 22),
            date(2022, 7, 25),
            END,
        ),
    )


def sample():
    value = archive()
    rows = tuple(
        CalendarRow(
            day=day,
            is_trading=day in value.trading_days,
            timestamp=datetime.combine(day, time.min, UTC),
            known_at=datetime.combine(day, time.min, UTC),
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
        discover_batch_providers([capabilities]),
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
    with pytest.raises(ValueError, match="archive trading days"):
        CalendarSample.model_validate(changed.model_dump())


def test_client_calendar_uses_archive_filenames(monkeypatch):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name in ("20220720_1.csv", "20220721_1.csv"):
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
