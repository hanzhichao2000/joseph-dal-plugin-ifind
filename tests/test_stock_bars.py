import hashlib
import json
from datetime import UTC, date, datetime

import pytest
from joseph_api import RevisionFile, RevisionRecord, RevisionWindow
from joseph_dal import Window, publish_revision
from joseph_dal.coverage import CoverageCell
from joseph_dal.preflight import GapError, SourceSpec, preflight
from joseph_dal.streaming import open_stream

from joseph_dal_ifind import stock_bars as module


def _revision(tmp_path, *, known_at=None, acquired_at="2026-12-14T11:53:49+00:00", null_field=None):
    day = date(2021, 6, 9)
    sample = {
        "symbol": "600009.SH",
        "start": "2021-06-09",
        "end": "2021-06-10",
        "dates": ["2021-06-09"],
        "source": "ifind",
        "endpoint": "cmd_history_quotation",
        "functionpara": {"Interval": "D", "CPS": "1", "Fill": "Omit"},
        "known_at": known_at,
        "acquired_at": acquired_at,
        "table": {name: [1] for name in module.FIELDS},
    }
    if null_field is not None:
        sample["table"][null_field] = [None]
    payload = json.dumps(sample).encode()
    window = Window(start=day, end=date(2021, 6, 10))

    class Publisher:
        def export(self, capability, requested_window, root):
            (root / "data.json").write_bytes(payload)
            files = (
                RevisionFile(
                    path="data.json", size=len(payload), digest=hashlib.sha256(payload).hexdigest()
                ),
            )
            digest = RevisionRecord.compute_content_digest(
                module.CAPABILITY, module.SCHEMA, module.SOURCE, files
            )
            return RevisionRecord(
                capability_id=module.CAPABILITY,
                source=module.SOURCE,
                schema_version=module.SCHEMA,
                revision_id="ifind-stock-" + digest,
                files=files,
                content_digest=digest,
                window=RevisionWindow(start=window.start, end=window.end),
            )

    root = tmp_path / "revision"
    publish_revision(Publisher(), module.CAPABILITY, window, root, receipt_name="receipt.json")
    return root


def test_preflight_and_stream_retain_gap_and_unknown_clock(tmp_path):
    root = _revision(tmp_path)
    provider = module.StockBarsProvider()
    cell = CoverageCell("daily_bars", date(2021, 6, 9), "600009.SH")
    missing = CoverageCell("daily_bars", date(2021, 6, 10), "600009.SH")
    result = preflight({cell}, SourceSpec(provider, revisions=(root,)))
    stream = open_stream(result.revisions, "daily_bars", provider)
    assert stream.peek() == datetime(2026, 12, 14, 11, 53, 49, tzinfo=UTC)
    row = stream.next()
    assert row["symbol"] == "600009.SH"
    assert row["preClose"] == 1
    assert row["known_at"] is None
    assert stream.peek() is None
    with pytest.raises(GapError):
        preflight({missing}, SourceSpec(provider, revisions=(root,)))


def test_rejects_historical_availability_claim(tmp_path):
    root = _revision(tmp_path, known_at="2021-06-09T00:00:00Z")
    provider = module.StockBarsProvider()
    cell = CoverageCell("daily_bars", date(2021, 6, 9), "600009.SH")
    with pytest.raises(ValueError, match="invalid iFinD stock observation"):
        preflight({cell}, SourceSpec(provider, revisions=(root,)))


def test_null_field_is_an_explicit_gap(tmp_path):
    root = _revision(tmp_path, null_field="amount")
    cell = CoverageCell("daily_bars", date(2021, 6, 9), "600009.SH")
    with pytest.raises(GapError):
        preflight({cell}, SourceSpec(module.StockBarsProvider(), revisions=(root,)))


def test_stream_sorts_revisions_by_acquisition_time(tmp_path):
    from joseph_dal.streaming import ScopedRevision
    from joseph_dal.verify import admit_receipt_file

    (tmp_path / "early").mkdir()
    (tmp_path / "late").mkdir()
    early = _revision(tmp_path / "early", acquired_at="2026-12-14T10:00:00+00:00")
    late = _revision(tmp_path / "late", acquired_at="2026-12-14T12:00:00+00:00")
    cell = CoverageCell("daily_bars", date(2021, 6, 9), "600009.SH")
    scoped = [
        ScopedRevision(admit_receipt_file(late, "receipt.json"), frozenset({cell})),
        ScopedRevision(admit_receipt_file(early, "receipt.json"), frozenset({cell})),
    ]
    stream = module.open_stock_bars_stream(scoped)
    assert stream.peek() == datetime(2026, 12, 14, 10, 0, tzinfo=UTC)
    stream.next()
    assert stream.peek() == datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
    stream.next()
    assert stream.peek() is None
