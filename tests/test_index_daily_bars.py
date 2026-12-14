import hashlib
import json
from datetime import UTC, date, datetime

import pytest
from joseph_api import RevisionFile, RevisionRecord, RevisionWindow
from joseph_dal import Window, publish_revision
from joseph_dal.coverage import CoverageCell
from joseph_dal.preflight import GapError, SourceSpec, preflight

from joseph_dal_ifind import index_daily_bars as module


def _revision(tmp_path, *, missing_amount=False, acquired_at="2026-12-14T12:00:00+00:00"):
    day = date(2023, 1, 3)
    sample = {
        "symbol": "000016.SH",
        "start": "2023-01-03",
        "end": "2023-01-03",
        "dates": ["2023-01-03"],
        "source": "ifind",
        "endpoint": "cmd_history_quotation",
        "known_at": None,
        "functionpara": {"Interval": "D", "CPS": "1", "Fill": "Omit"},
        "acquired_at": acquired_at,
        "table": {
            field: [None if field == "amount" and missing_amount else 1] for field in module.FIELDS
        },
    }
    payload = json.dumps(sample).encode()
    window = Window(start=day, end=day)

    class Publisher:
        def export(self, capability, requested_window, staging):
            (staging / "data.json").write_bytes(payload)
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
                revision_id="ifind-index-" + digest,
                files=files,
                content_digest=digest,
                window=RevisionWindow(start=day, end=day),
            )

    root = tmp_path / "revision"
    publish_revision(Publisher(), module.CAPABILITY, window, root, receipt_name="receipt.json")
    return root


def test_daily_index_preflight_and_stream(tmp_path):
    root = _revision(tmp_path)
    provider = module.IndexDailyBarsProvider()
    cell = CoverageCell("index_bars", date(2023, 1, 3), "000016.SH")
    result = preflight({cell}, SourceSpec(provider, revisions=(root,)))
    stream = module.open_index_daily_stream(result.revisions)
    assert stream.peek() == datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
    row = stream.next()
    assert row["symbol"] == "000016.SH" and row["known_at"] is None
    assert row["amount"] == 1
    assert stream.peek() is None


def test_missing_field_is_not_covered(tmp_path):
    root = _revision(tmp_path, missing_amount=True)
    cell = CoverageCell("index_bars", date(2023, 1, 3), "000016.SH")
    with pytest.raises(GapError):
        preflight({cell}, SourceSpec(module.IndexDailyBarsProvider(), revisions=(root,)))


def test_capture_before_trading_close_is_rejected(tmp_path):
    root = _revision(tmp_path, acquired_at="2023-01-03T06:59:00+00:00")
    cell = CoverageCell("index_bars", date(2023, 1, 3), "000016.SH")
    with pytest.raises(ValueError, match="invalid iFinD stock observation"):
        preflight({cell}, SourceSpec(module.IndexDailyBarsProvider(), revisions=(root,)))
