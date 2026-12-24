"""Index-identity admission tests (lunch-break session checks are out of scope)."""

import hashlib
import json
from dataclasses import replace
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

import pytest
from joseph_dal import CoverageCell
from joseph_dal.batch import select_preflight
from joseph_dal.capability_ids import FUTURE_BAR_MINUTE, SPOT_BAR, SPOT_BAR_MINUTE
from joseph_dal.exceptions import DalHostError
from joseph_dal.row_registration import register_row_provider
from joseph_dal.schemas import default_registry
from test_providers import DAY, Vendor, discover, ingest_and_stream

from joseph_dal_ifind.client import IfindClient
from joseph_dal_ifind.index_identity import KNOWN_INDEX_SYMBOLS, validate_index_symbol
from joseph_dal_ifind.row_fetch import fetch_bars, fetch_index_daily

# Bounded verified exchange-qualified index identities; this is not a complete
# index directory.
KNOWN_INDEXES = (
    "000001.SH",
    "000016.SH",
    "000300.SH",
    "000688.SH",
    "000852.SH",
    "000905.SH",
    "399001.SZ",
    "399006.SZ",
)
UNVERIFIED_IDENTITIES = ("600000.SH", "000001.SZ", "510300.SH", "123456.SH")

INDEX_PROVIDERS = (
    ("ifind_index_daily_bars", SPOT_BAR, 1),
    ("ifind_index_bars", SPOT_BAR_MINUTE, 2),
)
INDEX_PROVIDER_IDS = tuple(provider_id for provider_id, _, _ in INDEX_PROVIDERS)
_BARS_SETTINGS = {
    "session_start": "09:30",
    "session_end": "15:00",
    "historical_database": True,
}
_POLICY = "verified-v1"


def _discover_index(provider_id):
    settings = (
        {"ifind_index_bars": {"historical_database": True}}
        if provider_id == "ifind_index_bars"
        else None
    )
    return discover(provider_id, settings)


def _cell(capability, symbol):
    if capability == SPOT_BAR_MINUTE:
        return CoverageCell(capability, DAY, symbol, 5)
    return CoverageCell(capability, DAY, symbol)


def _capability(provider_id):
    return SPOT_BAR if provider_id == "ifind_index_daily_bars" else SPOT_BAR_MINUTE


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _digest_source(prefix, settings):
    return f"{prefix}:{hashlib.sha256(_encode(settings)).hexdigest()}"


def _old_source(provider_id):
    if provider_id == "ifind_index_daily_bars":
        return "ifind-index-daily"
    return _digest_source("ifind_index_bars", _BARS_SETTINGS)


def _expected_source(provider_id):
    if provider_id == "ifind_index_daily_bars":
        return _digest_source("ifind_index_daily", {"index_identity_policy": _POLICY})
    return _digest_source("ifind_index_bars", {**_BARS_SETTINGS, "index_identity_policy": _POLICY})


def _bar_window():
    shanghai = timezone(timedelta(hours=8))
    start = datetime.combine(DAY, time(9, 30), shanghai)
    end = datetime.combine(DAY, time(11, 30), shanghai)
    return start, end


def _collect(generator):
    rows = []
    error = None
    try:
        for row in generator:
            rows += [row]
    except (ValueError, KeyError) as exc:
        error = exc
    return rows, error


def _revision_digest(root):
    receipt = (root / "receipt.json").read_bytes()
    record = json.loads(receipt)
    paths = ["receipt.json", *(item["path"] for item in record["files"])]
    return {path: hashlib.sha256((root / path).read_bytes()).hexdigest() for path in paths}


def _select(cells, provider_id, registration, work_dir, cache_dir, *, cache=True):
    settings = None if cache else {provider_id: {"cache": False}}
    return select_preflight(
        cells,
        [provider_id],
        {provider_id: registration},
        work_dir=work_dir,
        cache_dir=cache_dir,
        provider_settings=settings,
        read_policy="local_first",
    )


def test_index_identity_helper_accepts_known_symbols():
    assert KNOWN_INDEX_SYMBOLS == frozenset(KNOWN_INDEXES)
    for symbol in KNOWN_INDEXES:
        assert validate_index_symbol(symbol) == symbol


@pytest.mark.parametrize("symbol", UNVERIFIED_IDENTITIES)
def test_index_identity_helper_rejects_unverified(symbol):
    with pytest.raises(ValueError, match="unverified iFinD index"):
        validate_index_symbol(symbol)


@pytest.mark.parametrize("symbol", ["000300", "000300.HK", "SH000300", None])
def test_index_identity_helper_requires_qualified_symbol(symbol):
    with pytest.raises(ValueError, match="exchange-qualified"):
        validate_index_symbol(symbol)


@pytest.mark.parametrize(("provider_id", "capability", "expected_events"), INDEX_PROVIDERS)
@pytest.mark.parametrize("symbol", KNOWN_INDEXES)
def test_verified_indices_are_admitted(
    monkeypatch, tmp_path, provider_id, capability, expected_events, symbol
):
    vendor = Vendor()
    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    registration = _discover_index(provider_id)
    result, events = ingest_and_stream(
        registration,
        capability,
        {_cell(capability, symbol)},
        tmp_path,
        expected_events=expected_events,
    )
    assert result.manifest["status"] == "success"
    assert events
    assert all(
        row["symbol"] == symbol and row["asset_type"] == "INDEX" and row["tradable"] is False
        for row in events
    )


@pytest.mark.parametrize(("provider_id", "capability", "expected_events"), INDEX_PROVIDERS)
@pytest.mark.parametrize("symbol", UNVERIFIED_IDENTITIES)
def test_unverified_identities_fail_before_vendor(
    monkeypatch, tmp_path, provider_id, capability, expected_events, symbol
):
    vendor = Vendor()
    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    registration = _discover_index(provider_id)
    with pytest.raises((ValueError, DalHostError), match="ifind_index|unverified iFinD"):
        ingest_and_stream(
            registration,
            capability,
            {_cell(capability, symbol)},
            tmp_path,
            expected_events=expected_events,
        )
    assert vendor.calls == []


def test_unverified_identity_fails_before_credentials(monkeypatch):
    monkeypatch.setattr(
        "joseph_api.resolve_auth",
        lambda *args, **kwargs: pytest.fail("unverified index resolved credentials"),
    )
    registration = discover("ifind_index_daily_bars")
    with pytest.raises(ValueError, match="unverified iFinD index"):
        registration.provider.row_spec.fetch({CoverageCell(SPOT_BAR, DAY, "600000.SH")})


@pytest.mark.parametrize(("provider_id", "capability", "expected_events"), INDEX_PROVIDERS)
@pytest.mark.parametrize("symbols", [("000300.SH", "600000.SH"), ("000300.SH", "000001.SZ")])
def test_provider_mixed_batch_rejects_before_credentials(
    monkeypatch, provider_id, capability, expected_events, symbols
):
    vendor = Vendor()
    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    monkeypatch.setattr(
        "joseph_api.resolve_auth",
        lambda *args, **kwargs: pytest.fail("mixed index batch resolved credentials"),
    )
    registration = _discover_index(provider_id)
    cells = {_cell(capability, symbol) for symbol in symbols}
    with pytest.raises(ValueError, match="unverified iFinD index"):
        registration.provider.row_spec.fetch(cells)
    assert vendor.calls == []


@pytest.mark.parametrize("symbols", [("000300.SH", "600000.SH"), ("000300.SH", "000001.SZ")])
@pytest.mark.parametrize("daily", [True, False], ids=["daily", "bars"])
def test_row_fetch_mixed_batch_has_no_vendor_call_or_rows(monkeypatch, symbols, daily):
    vendor = Vendor()
    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    client = IfindClient("fake")
    if daily:
        cells = {CoverageCell(SPOT_BAR, DAY, symbol) for symbol in symbols}
        rows, error = _collect(fetch_index_daily(cells, client=client))
    else:
        cells = {CoverageCell(SPOT_BAR_MINUTE, DAY, symbol, 5) for symbol in symbols}
        start, end = _bar_window()
        rows, error = _collect(
            fetch_bars(
                cells,
                client=client,
                instruments={cell: cell.symbol for cell in cells},
                intervals={cell: (start, end) for cell in cells},
                historical_database=True,
            )
        )
    assert rows == []
    assert isinstance(error, ValueError)
    assert "unverified iFinD index" in str(error)
    assert vendor.calls == []


@pytest.mark.parametrize("defect", ["missing_instruments", "missing_intervals", "wrong_instrument"])
def test_row_fetch_bars_validates_complete_mappings_before_vendor(monkeypatch, defect):
    vendor = Vendor()
    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    cells = tuple(
        sorted(
            (
                CoverageCell(SPOT_BAR_MINUTE, DAY, symbol, 5)
                for symbol in ("000300.SH", "399001.SZ")
            ),
            key=lambda cell: cell.symbol,
        )
    )
    instruments = {cell: cell.symbol for cell in cells}
    start, end = _bar_window()
    intervals = {cell: (start, end) for cell in cells}
    if defect == "missing_instruments":
        instruments.pop(cells[1])
    elif defect == "missing_intervals":
        intervals.pop(cells[1])
    else:
        instruments[cells[1]] = "600000.SH"
    rows, error = _collect(
        fetch_bars(
            set(cells),
            client=IfindClient("fake"),
            instruments=instruments,
            intervals=intervals,
        )
    )
    assert rows == []
    assert isinstance(error, ValueError)
    assert "mapping" in str(error).lower()
    assert vendor.calls == []


@pytest.mark.parametrize("provider_id", INDEX_PROVIDER_IDS)
def test_index_provider_source_identity_is_versioned(provider_id):
    registration = _discover_index(provider_id)
    source = registration.provider.row_spec.source
    assert source == _expected_source(provider_id)
    assert source != _old_source(provider_id)


@pytest.mark.parametrize("provider_id", INDEX_PROVIDER_IDS)
def test_index_provider_cache_and_source_scenarios(monkeypatch, tmp_path, provider_id):
    vendor = Vendor()
    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    registration = _discover_index(provider_id)
    capability = _capability(provider_id)
    expected = _expected_source(provider_id)
    cell_a = _cell(capability, "000300.SH")
    cell_b = _cell(capability, "399001.SZ")
    cache_dir = tmp_path / "cache"
    _, cold = _select({cell_a}, provider_id, registration, tmp_path / "cold", cache_dir)
    assert len(vendor.calls) == 1
    assert cold.manifest["revisions"][0]["record"]["source"] == expected
    _, warm = _select({cell_a}, provider_id, registration, tmp_path / "warm", cache_dir)
    assert len(vendor.calls) == 1
    assert warm.manifest["revisions"][0]["record"]["source"] == expected
    _, expand = _select({cell_b}, provider_id, registration, tmp_path / "expand", cache_dir)
    assert len(vendor.calls) == 2
    assert expand.manifest["revisions"][0]["record"]["source"] == expected
    _, warm_both = _select(
        {cell_a, cell_b}, provider_id, registration, tmp_path / "both", cache_dir
    )
    assert len(vendor.calls) == 2
    assert {row["record"]["source"] for row in warm_both.manifest["revisions"]} == {expected}
    fresh_cache = tmp_path / "cache-false"
    _, memory = _select(
        {cell_a},
        provider_id,
        registration,
        tmp_path / "memory",
        fresh_cache,
        cache=False,
    )
    assert memory.manifest["cache"]["effective"] is False
    assert len(vendor.calls) == 3
    assert not list(fresh_cache.glob("provider-*"))


@pytest.mark.parametrize("provider_id", INDEX_PROVIDER_IDS)
def test_old_source_cache_is_not_reused_or_rewritten(monkeypatch, tmp_path, provider_id):
    vendor = Vendor()
    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    registration = _discover_index(provider_id)
    old_spec = replace(
        registration.provider.row_spec,
        source_identity=_old_source(provider_id),
    )
    old_registration = register_row_provider(old_spec, registry=default_registry(), controlled=True)
    capability = _capability(provider_id)
    cell = _cell(capability, "000300.SH")
    cache_dir = tmp_path / "cache"
    _, old_result = _select({cell}, provider_id, old_registration, tmp_path / "old", cache_dir)
    assert len(vendor.calls) == 1
    old_row = old_result.manifest["revisions"][0]
    old_root = Path(old_row["root"])
    assert old_row["record"]["source"] == _old_source(provider_id)
    before = _revision_digest(old_root)
    _, new_result = _select({cell}, provider_id, registration, tmp_path / "new", cache_dir)
    assert len(vendor.calls) == 2
    assert new_result.manifest["revisions"][0]["record"]["source"] == _expected_source(provider_id)
    assert _revision_digest(old_root) == before
    assert old_root.is_dir()


class _NoVendorClient:
    def fetch_index_bars(self, *args, **kwargs):
        pytest.fail("unverified identity reached vendor")

    def _query(self, *args, **kwargs):
        pytest.fail("unverified identity reached vendor")


def test_row_fetch_index_bars_rejects_unverified_identity():
    cell = CoverageCell(SPOT_BAR_MINUTE, DAY, "600000.SH", 5)
    shanghai = timezone(timedelta(hours=8))
    start = datetime.combine(DAY, time(9, 30), shanghai)
    end = datetime.combine(DAY, time(11, 30), shanghai)
    with pytest.raises(ValueError, match="unverified iFinD index"):
        next(
            fetch_bars(
                {cell},
                client=_NoVendorClient(),
                instruments={cell: cell.symbol},
                intervals={cell: (start, end)},
            )
        )


def test_row_fetch_index_daily_rejects_unverified_identity():
    cell = CoverageCell(SPOT_BAR, DAY, "600000.SH")
    with pytest.raises(ValueError, match="unverified iFinD index"):
        next(fetch_index_daily({cell}, client=_NoVendorClient()))


def test_row_fetch_bars_future_instrument_uses_contract_product(monkeypatch):
    vendor = Vendor()
    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    cell = CoverageCell(FUTURE_BAR_MINUTE, DAY, "CFFEX.IF", 5)
    start, end = _bar_window()
    rows = list(
        fetch_bars(
            {cell},
            client=IfindClient("fake"),
            instruments={cell: "IF2612.CFE"},
            intervals={cell: (start, end)},
            historical_database=True,
        )
    )
    assert len(rows) == 2
    assert all(row["subject"] == "CFFEX.IF" and row["symbol"] == "CFFEX.IF2612" for row in rows)
    assert any(call[0] == "high_frequency" for call in vendor.calls)


def test_row_fetch_bars_future_mismatch_rejects_before_vendor(monkeypatch):
    vendor = Vendor()
    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    cell = CoverageCell(FUTURE_BAR_MINUTE, DAY, "CFFEX.IF", 5)
    start, end = _bar_window()
    with pytest.raises(ValueError, match="contract does not match product"):
        next(
            fetch_bars(
                {cell},
                client=IfindClient("fake"),
                instruments={cell: "IC2612.CFE"},
                intervals={cell: (start, end)},
            )
        )
    assert vendor.calls == []
