import hashlib
import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from joseph_dal import CoverageCell, discover_batch_providers, select_preflight
from joseph_dal.contract_binding import ContractBinding, contract_binding_scope
from joseph_dal.row_provider import check_missing
from joseph_dal.row_registration import _fetch
from joseph_dal.schemas import default_registry

from joseph_dal_ifind import futures_v2, model
from joseph_dal_ifind.client import DAILY_ENDPOINT, IfindClient
from joseph_dal_ifind.contract_day import canonical_physical_symbol

CAT_NAME = "ifind_commodity_contract_catalog"
BAR_NAME = "ifind_commodity_contract_day"
CAT_CAP = "future-contract-catalog"
BAR_CAP = "future-bar"
FIXTURE = Path(__file__).parent / "fixtures" / "commodity_sector_blocks.json"
DAY = date(2021, 2, 19)

VALID_I2103 = {
    "open": 1220,
    "high": 1227.5,
    "low": 1180,
    "close": 1198,
    "volume": 1168,
    "amount": 14084.72,
    "openInterest": 4649,
    "settlement": 1205.5,
}
EXPIRED_I2102 = {
    "open": None,
    "high": None,
    "low": None,
    "close": 1160,
    "volume": 286,
    "amount": 3317.6,
    "openInterest": 0,
    "settlement": 1160,
}


def _pin(path=FIXTURE):
    return str(path), hashlib.sha256(Path(path).read_bytes()).hexdigest()


def discover_cat(path=None, sha=None):
    mapping_path, pin = _pin(path) if path is not None else (str(FIXTURE), _pin()[1])
    if sha is not None:
        pin = sha
    return discover_batch_providers(
        [futures_v2],
        schemas=default_registry(),
        provider_ids={CAT_NAME},
        provider_settings={CAT_NAME: {"mapping_path": mapping_path, "mapping_sha256": pin}},
        controlled=True,
    )[CAT_NAME]


def discover_bar():
    return discover_batch_providers(
        [futures_v2],
        schemas=default_registry(),
        provider_ids={BAR_NAME},
        provider_settings={BAR_NAME: {}},
        explicit={"refresh_token": "fake"},
        controlled=True,
    )[BAR_NAME]


def cat_spec():
    return discover_cat().provider.row_spec


def bar_spec():
    return discover_bar().provider.row_spec


def _tables_response(entries, day=DAY):
    tables = []
    for code, values in entries:
        tables.append(
            {
                "thscode": code,
                "time": [day.isoformat()],
                "table": {k: [v] for k, v in values.items()},
            }
        )
    return {"errorcode": 0, "errmsg": "", "tables": tables}


def _write_mapping(tmp_path, products, name="mapping.json", check_date="2026-12-24"):
    raw = {
        "version": 1,
        "check_date": check_date,
        "captured_at": "2026-12-25T06:31:56+00:00",
        "mixed_tokens": ["00", "01", "02", "03", "8888", "ZL", "ZL1", "ZL2"],
        "products": products,
    }
    path = tmp_path / name
    path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    return path


def test_commodity_v2_dal_sources_config_validates():
    from joseph_dal import validate_admission_config

    validate_admission_config(
        sources={
            BAR_CAP: [BAR_NAME],
            CAT_CAP: [CAT_NAME],
        }
    )


def test_commodity_v2_entry_points_registered(monkeypatch):
    from importlib.metadata import entry_points

    from joseph_dal import PROVIDER_ENTRY_POINT_GROUP
    from joseph_dal.ingest import discover as ingest_discover

    eps = {ep.name: ep for ep in entry_points(group=PROVIDER_ENTRY_POINT_GROUP)}
    with monkeypatch.context() as patch:
        patch.setattr("joseph_api.resolve_auth", lambda *a, **kw: pytest.fail("read credentials"))
        patch.setattr("joseph_dal_ifind.client._post", lambda *a, **kw: pytest.fail("vendor call"))
        for name, cap in ((CAT_NAME, CAT_CAP), (BAR_NAME, BAR_CAP)):
            ep = eps[name]
            assert ep.module == "joseph_dal_ifind.futures_v2"
            factory = ep.load()
            assert factory is futures_v2.DAL_PROVIDERS[name]
            assert getattr(futures_v2, name) is factory
            assert factory.capability_id == cap
            settings = (
                {CAT_NAME: dict(zip(("mapping_path", "mapping_sha256"), _pin()))}
                if name == CAT_NAME
                else {BAR_NAME: {}}
            )
            reg = ingest_discover(name, provider_settings=settings)
            assert reg.capabilities[cap].schema_version == "2"
            assert reg.provider.row_spec.fields == default_registry().for_capability(cap).fields


UNSUPPORTED_REASON = "缺 typed listing/maturity/multiplier/tick_size 证据"


def test_catalog_czce_v2_shape_typed_fields_and_completeness():
    spec = cat_spec()
    schema = default_registry().for_capability(CAT_CAP)
    assert tuple(spec.fields) == schema.fields
    assert tuple(spec.pit_fields) == schema.pit_fields
    cell = CoverageCell(CAT_CAP, date(2026, 12, 25), "CZCE.MA")
    result = spec.fetch({cell})
    after = datetime.now(UTC)
    assert result.covered_empty == frozenset()
    assert set(result.completeness) == {cell}
    clock = result.completeness[cell]
    assert clock.utcoffset() is not None and clock <= after
    assert clock == max(row["known_at"] for row in result.rows)
    assert len(result.rows) == 12
    symbols = {row["symbol"] for row in result.rows}
    assert symbols == {f"CZCE.MA27{m:02d}" for m in range(1, 13)}
    for row in result.rows:
        assert spec.cell_key(row) == cell
        assert type(row["day"]) is date and row["day"] == cell.day
        assert row["product"] == "CZCE.MA"
        assert type(row["listing_date"]) is date and type(row["maturity_date"]) is date
        assert row["listing_date"] <= cell.day <= row["maturity_date"]
        assert row["multiplier"] == 10.0 and row["tick_size"] == 1.0
        assert row["missing"] == []
        assert set(row["field_known_at"]) == {
            "product",
            "listing_date",
            "maturity_date",
            "multiplier",
            "tick_size",
        }
        assert row["timestamp"] == row["known_at"] == max(row["field_known_at"].values())
        assert all(c.utcoffset() is not None and c <= after for c in row["field_known_at"].values())
        assert check_missing(spec, cell, row) == ()
    pairs, empty, completeness = _fetch(
        spec, {cell}, None, schema_fields=spec.fields, schema_pit_fields=spec.pit_fields
    )
    assert len(pairs) == 12 and empty == frozenset() and completeness[cell] == clock


def test_catalog_czce_admitted_by_dal_v2_unchanged(tmp_path):
    reg = discover_cat()
    cat_cell = CoverageCell(CAT_CAP, date(2026, 12, 25), "CZCE.MA")
    pre_cell = CoverageCell(CAT_CAP, date(2026, 1, 16), "CZCE.MA")
    _, preflight = select_preflight(
        {cat_cell, pre_cell},
        [CAT_NAME],
        {CAT_NAME: reg},
        work_dir=tmp_path / "work-cat",
        cache_dir=tmp_path / "cache-cat",
    )
    assert preflight.manifest["status"] == "success"
    assert preflight.gaps == frozenset()
    events = [
        event
        for rev in preflight.revisions
        for event in reg.provider.iter_events(rev.revision, CAT_CAP)
    ]
    assert len(events) == 12
    assert {c for c, _, _ in events} == {cat_cell}
    assert all(row["multiplier"] == 10.0 and row["tick_size"] == 1.0 for _, _, row in events)
    assert any(
        f.path == "catalog-completeness.json"
        for rev in preflight.revisions
        for f in rev.revision.record.files
    )


def test_catalog_shfe_unsupported_by_product_with_reason_and_batch_continues(caplog):
    import logging

    from joseph_dal_ifind.commodity_v2 import (
        UNSUPPORTED_EVIDENCE_REASON,
        build_commodity_catalog,
        load_commodity_block_mapping,
    )

    path, pin = _pin()
    mapping = load_commodity_block_mapping(path, pin)
    czce_cell = CoverageCell(CAT_CAP, date(2026, 12, 25), "CZCE.MA")
    shfe_cell = CoverageCell(CAT_CAP, date(2026, 12, 25), "SHFE.rb")

    with caplog.at_level(logging.INFO, logger="joseph_dal_ifind.commodity_v2"):
        build = build_commodity_catalog(mapping, {czce_cell, shfe_cell}, mapping_sha256=pin)
    assert UNSUPPORTED_EVIDENCE_REASON == UNSUPPORTED_REASON
    assert build.covered_empty == frozenset()
    assert set(build.completeness) == {czce_cell}
    assert {row["product"] for row in build.rows} == {"CZCE.MA"}
    assert len(build.rows) == 12
    assert set(build.unsupported) == {"SHFE.rb"}
    rec = build.unsupported["SHFE.rb"]
    assert rec["status"] == "unsupported" and rec["product"] == "SHFE.rb"
    assert rec["reason"] == UNSUPPORTED_REASON
    assert rec["missing_fields"] == ["multiplier", "tick_size"]
    assert build.evidence[shfe_cell]["status"] == "unsupported"
    assert build.evidence[shfe_cell]["reason"] == UNSUPPORTED_REASON
    assert "empty_reason" not in build.evidence[shfe_cell]
    messages = [r.getMessage() for r in caplog.records]
    assert any("SHFE.rb" in m and "unsupported" in m and UNSUPPORTED_REASON in m for m in messages)

    caplog.clear()
    spec = cat_spec()
    with caplog.at_level(logging.INFO, logger="joseph_dal_ifind.commodity_v2"):
        result = spec.fetch({czce_cell, shfe_cell})
    assert {r["product"] for r in result.rows} == {"CZCE.MA"} and len(result.rows) == 12
    assert result.covered_empty == frozenset()
    assert set(result.completeness) == {czce_cell}
    assert any(UNSUPPORTED_REASON in r.getMessage() for r in caplog.records)
    pairs, empty, comp = _fetch(
        spec,
        {czce_cell, shfe_cell},
        None,
        schema_fields=spec.fields,
        schema_pit_fields=spec.pit_fields,
    )
    assert len(pairs) == 12 and empty == frozenset() and set(comp) == {czce_cell}

    only = spec.fetch({shfe_cell})
    assert only.rows == [] and only.covered_empty == frozenset() and only.completeness == {}


@pytest.mark.parametrize("field", ["listing_date", "maturity_date", "multiplier", "tick_size"])
def test_catalog_product_unsupported_for_each_missing_typed_field(tmp_path, field):
    from joseph_dal_ifind.commodity_v2 import build_commodity_catalog, load_commodity_block_mapping

    base = json.loads(FIXTURE.read_text())["products"]
    rb = json.loads(json.dumps(base["SHFE.rb"]))
    # Give SHFE.rb complete fixture terms first, then remove exactly one typed field.
    for c in rb["contracts"]:
        c["multiplier"] = 10.0
        c["tick_size"] = 1.0
    rb["contracts"][0][field] = None
    path = _write_mapping(tmp_path, {"SHFE.rb": rb, "CZCE.MA": base["CZCE.MA"]})
    pin = _pin(path)[1]
    mapping = load_commodity_block_mapping(path, pin)
    cells = {
        CoverageCell(CAT_CAP, date(2026, 12, 25), "SHFE.rb"),
        CoverageCell(CAT_CAP, date(2026, 12, 25), "CZCE.MA"),
    }
    build = build_commodity_catalog(mapping, cells, mapping_sha256=pin)
    rec = build.unsupported["SHFE.rb"]
    assert rec["reason"] == UNSUPPORTED_REASON
    assert rec["missing_fields"] == [field]
    assert {row["product"] for row in build.rows} == {"CZCE.MA"} and len(build.rows) == 12


def test_catalog_source_identity_and_pin_digest(tmp_path):
    default_id = cat_spec().source_identity
    raw = json.loads(FIXTURE.read_text())
    other = _write_mapping(tmp_path, raw["products"], name="other.json", check_date="2026-12-23")
    other_pin = hashlib.sha256(other.read_bytes()).hexdigest()
    assert other_pin != _pin()[1]
    assert discover_cat(other, other_pin).provider.row_spec.source_identity != default_id
    with pytest.raises(ValueError, match="digest"):
        cat_spec_with_bad_pin = discover_cat(FIXTURE, "0" * 64).provider.row_spec
        cat_spec_with_bad_pin.fetch({CoverageCell(CAT_CAP, date(2026, 12, 24), "CZCE.MA")})


def test_catalog_pre_listing_empty_cells_with_evidence():
    from joseph_dal_ifind.commodity_v2 import build_commodity_catalog, load_commodity_block_mapping

    path, pin = _pin()
    mapping = load_commodity_block_mapping(path, pin)
    pre = CoverageCell(CAT_CAP, date(2026, 1, 16), "CZCE.MA")
    build = build_commodity_catalog(mapping, {pre}, mapping_sha256=pin)
    assert build.rows == []
    assert build.covered_empty == frozenset({pre})
    assert set(build.completeness) == {pre}
    assert build.completeness[pre].utcoffset() is not None
    evidence = build.evidence[pre]
    assert evidence["empty_reason"] == "pre_listing"
    assert evidence["block_id"] == "091003008"
    assert evidence["mapping_sha256"] == pin
    assert len(evidence["excluded"]) == 12
    assert {reason for _, reason in evidence["excluded"]} == {"pre_listing"}

    result = cat_spec().fetch({pre})
    assert (
        result.rows == []
        and result.covered_empty == frozenset({pre})
        and pre in result.completeness
    )

    partial_day = CoverageCell(CAT_CAP, date(2026, 2, 20), "CZCE.MA")
    partial = build_commodity_catalog(mapping, {partial_day}, mapping_sha256=pin)
    assert partial.covered_empty == frozenset()
    symbols = {row["symbol"] for row in partial.rows}
    assert "CZCE.MA2701" in symbols and "CZCE.MA2702" not in symbols
    assert ("MA702.CZC", "pre_listing") in partial.evidence[partial_day]["excluded"]


def test_catalog_zhengzhou_year_anchored_to_vendor_maturity(tmp_path):
    mapping_path = _write_mapping(
        tmp_path,
        {
            "CZCE.MA": {
                "block_id": "091003008",
                "contracts": [
                    {
                        "vendor": "MA105.CZC",
                        "listing_date": "2020-05-15",
                        "maturity_date": "2021-05-18",
                        "multiplier": 10.0,
                        "tick_size": 1.0,
                    }
                ],
            }
        },
    )
    spec = discover_cat(mapping_path).provider.row_spec
    cell = CoverageCell(CAT_CAP, date(2021, 5, 10), "CZCE.MA")
    (row,) = spec.fetch({cell}).rows
    assert row["symbol"] == "CZCE.MA2105"

    bad_path = _write_mapping(
        tmp_path,
        {
            "CZCE.MA": {
                "block_id": "091003008",
                "contracts": [
                    {
                        "vendor": "MA105.CZC",
                        "listing_date": "2020-05-15",
                        "maturity_date": "2021-06-15",
                        "multiplier": None,
                        "tick_size": None,
                    }
                ],
            }
        },
        name="bad_maturity.json",
    )
    with pytest.raises(ValueError, match="maturity"):
        discover_cat(bad_path).provider.row_spec.fetch({cell})


@pytest.mark.parametrize(
    "bad_vendor,match",
    [
        ("SI2703.GFE", "GFE"),
        ("MA00.CZC", "physical|month|contract"),
        ("MA8888.CZC", "physical|month|contract"),
        ("TA701.CZC", "belong"),
    ],
)
def test_catalog_mapping_rejects_bad_codes(tmp_path, bad_vendor, match):
    path = _write_mapping(
        tmp_path,
        {
            "CZCE.MA": {
                "block_id": "091003008",
                "contracts": [
                    {
                        "vendor": bad_vendor,
                        "listing_date": None,
                        "maturity_date": None,
                        "multiplier": None,
                        "tick_size": None,
                    }
                ],
            }
        },
    )
    with pytest.raises(ValueError, match=match):
        discover_cat(path).provider.row_spec.fetch(
            {CoverageCell(CAT_CAP, date(2026, 12, 24), "CZCE.MA")}
        )


def test_catalog_rejects_gfex_ine_bare_and_wrong_capability():
    spec = cat_spec()
    for symbol, match in (
        ("GFEX.si", "(?i)GFEX|unregistered"),
        ("INE.sc", "INE\\.sc"),
        ("rb", "retired"),
    ):
        with pytest.raises(ValueError, match=match):
            spec.fetch({CoverageCell(CAT_CAP, date(2026, 12, 24), symbol)})
    with pytest.raises(ValueError, match="catalog"):
        spec.fetch({CoverageCell(BAR_CAP, date(2026, 12, 24), "SHFE.rb")})


def _vendor_row(code, values, day=DAY):
    return {"code": code, "day": day, **values}


def test_d1_expired_null_ohlc_and_invalid_cells_pure_parser():
    from joseph_dal_ifind.commodity_v2 import parse_commodity_daily_batch

    spec = bar_spec()
    stamp = datetime.now(UTC)
    rows = [
        _vendor_row("I2103.DCE", VALID_I2103),
        _vendor_row("I2102.DCE", EXPIRED_I2102),
        _vendor_row("I2104.DCE", {**VALID_I2103, "close": None}),
        _vendor_row("I2105.DCE", {**VALID_I2103, "settlement": "bad"}),
    ]
    batch = parse_commodity_daily_batch(rows, observed_at=stamp)
    good_cell = CoverageCell(BAR_CAP, DAY, "DCE.i2103")
    nt_cell = CoverageCell(BAR_CAP, DAY, "DCE.i2102")
    bad_close = CoverageCell(BAR_CAP, DAY, "DCE.i2104")
    bad_settle = CoverageCell(BAR_CAP, DAY, "DCE.i2105")

    emitted = {spec.cell_key(row): row for row in batch.rows}
    assert set(emitted) == {good_cell}
    for row in emitted.values():
        check_missing(spec, spec.cell_key(row), row)
    assert emitted[good_cell]["settle"] == 1205.5 and emitted[good_cell]["product"] == "DCE.i"

    assert set(batch.no_trading) == {nt_cell}
    assert (
        "no_trading" in batch.no_trading[nt_cell]["reason"]
        or "expired" in batch.no_trading[nt_cell]["reason"]
    )
    assert batch.fetch_result().covered_empty == frozenset()
    assert set(batch.rejected) == {bad_close, bad_settle}
    for cell, reason in batch.rejected.items():
        assert cell.symbol in reason and cell.day.isoformat() in reason
    assert "close" in batch.rejected[bad_close]
    assert "settlement" in batch.rejected[bad_settle]


@pytest.mark.parametrize(
    "patch,reason_part",
    [
        ({"close": None}, "close"),
        ({"close": "1198"}, "close"),
        ({"close": float("nan")}, "close"),
        ({"close": 0}, "close"),
        ({"settlement": None}, "settlement"),
        ({"settlement": "x"}, "settlement"),
        ({"settlement": float("inf")}, "settlement"),
        ({"volume": -1}, "volume"),
        ({"openInterest": -5}, "open_interest"),
        ({"openInterest": "bad"}, "open_interest"),
    ],
)
def test_d1_invalid_close_settle_variants(patch, reason_part):
    from joseph_dal_ifind.commodity_v2 import parse_commodity_daily_batch

    batch = parse_commodity_daily_batch([_vendor_row("I2103.DCE", {**VALID_I2103, **patch})])
    cell = CoverageCell(BAR_CAP, DAY, "DCE.i2103")
    assert batch.rows == [] and batch.no_trading == {}
    assert reason_part in batch.rejected[cell]

    shell = dict(EXPIRED_I2102, **patch) if "close" in patch or "settlement" in patch else None
    if shell is not None:
        batch2 = parse_commodity_daily_batch([_vendor_row("I2102.DCE", shell)])
        cell2 = CoverageCell(BAR_CAP, DAY, "DCE.i2102")
        assert batch2.rows == [] and batch2.no_trading == {}
        assert reason_part in batch2.rejected[cell2]


def test_d1_provider_fetch_and_preflight_offline(monkeypatch, tmp_path, caplog):
    import logging

    entries = [
        ("I2103.DCE", VALID_I2103),
        ("I2102.DCE", EXPIRED_I2102),
        ("I2104.DCE", {**VALID_I2103, "close": None}),
    ]
    calls = []

    def query(self, endpoint, payload):
        calls.append((endpoint, payload))
        assert endpoint == DAILY_ENDPOINT
        assert "openInterest" in payload["indicators"] and "settlement" in payload["indicators"]
        return _tables_response(entries, date.fromisoformat(payload["startdate"]))

    monkeypatch.setattr(IfindClient, "_query", query)
    monkeypatch.setattr("joseph_dal_ifind.client._post", lambda *a, **kw: pytest.fail("raw post"))
    spec = discover_bar().provider.row_spec
    good = CoverageCell(BAR_CAP, DAY, "DCE.i2103")
    notrading = CoverageCell(BAR_CAP, DAY, "DCE.i2102")
    bad = CoverageCell(BAR_CAP, DAY, "DCE.i2104")

    with caplog.at_level(logging.INFO, logger="joseph_dal_ifind.commodity_v2"):
        result = spec.fetch({good, notrading, bad})
    messages = [r.getMessage() for r in caplog.records]
    assert any("DCE.i2102" in m and "no-trading" in m for m in messages)
    assert any("DCE.i2104" in m and "rejected" in m and "close" in m for m in messages)
    assert {spec.cell_key(r) for r in result.rows} == {good}
    assert result.covered_empty == frozenset()
    assert notrading not in result.covered_empty and bad not in result.covered_empty
    pairs, empty, comp = _fetch(
        spec,
        {good, notrading, bad},
        None,
        schema_fields=spec.fields,
        schema_pit_fields=spec.pit_fields,
    )
    assert {c for c, _ in pairs} == {good} and empty == frozenset() and comp == {}

    reg = discover_bar()
    monkeypatch.setattr(IfindClient, "_query", query)
    ok, preflight = select_preflight(
        {good},
        [BAR_NAME],
        {BAR_NAME: reg},
        work_dir=tmp_path / "work-ok",
        cache_dir=tmp_path / "cache-ok",
    )
    assert ok == BAR_NAME and preflight.manifest["status"] == "success"
    assert preflight.gaps == frozenset()
    assert {
        spec.cell_key(r)
        for rev in preflight.revisions
        for _, _, r in reg.provider.iter_events(rev.revision, BAR_CAP)
    } == {good}

    from joseph_dal.preflight import GapError

    with pytest.raises(GapError) as nt_gap:
        select_preflight(
            {good, notrading},
            [BAR_NAME],
            {BAR_NAME: reg},
            work_dir=tmp_path / "work-nt-gap",
            cache_dir=tmp_path / "cache-nt-gap",
        )
    assert nt_gap.value.gaps == frozenset({notrading})

    with pytest.raises(GapError) as exc_info:
        select_preflight(
            {good, notrading, bad},
            [BAR_NAME],
            {BAR_NAME: reg},
            work_dir=tmp_path / "work-partial",
            cache_dir=tmp_path / "cache-partial",
        )
    assert exc_info.value.gaps == frozenset({notrading, bad})


def test_d1_zhengzhou_and_bound_product_identity(monkeypatch):
    seen_payloads = []

    def query(self, endpoint, payload):
        seen_payloads.append(payload)
        code = payload["codes"]
        if code == "MA105.CZC":
            values = dict(VALID_I2103)
        else:
            values = {
                "open": 3469.0,
                "high": 3469.0,
                "low": 3388.0,
                "close": 3394.0,
                "volume": 88168.0,
                "amount": 302282.62,
                "openInterest": 110132.0,
                "settlement": 3428.0,
            }
        day = date.fromisoformat(payload["startdate"])
        return _tables_response([(code, values)], day)

    monkeypatch.setattr(IfindClient, "_query", query)
    monkeypatch.setattr("joseph_dal_ifind.client._post", lambda *a, **kw: pytest.fail("raw post"))
    spec = bar_spec()

    physical = CoverageCell(BAR_CAP, date(2021, 5, 10), "CZCE.MA2105")
    (row,) = spec.fetch({physical}).rows
    assert row["symbol"] == "CZCE.MA2105" and spec.cell_key(row) == physical
    assert seen_payloads[-1]["codes"] == "MA105.CZC"

    from joseph_dal_ifind.commodity_v2 import parse_commodity_daily_batch

    parsed = parse_commodity_daily_batch(
        [
            {
                "code": "MA105.CZC",
                "day": date(2021, 5, 10),
                "maturity_date": date(2021, 5, 18),
                **VALID_I2103,
            }
        ]
    ).rows
    assert parsed[0]["symbol"] == "CZCE.MA2105" and parsed[0]["product"] == "CZCE.MA"

    day = date(2026, 12, 23)
    bound_cell = CoverageCell(BAR_CAP, day, "CZCE.MA")
    binding = ContractBinding(by_product_day={("CZCE.MA", day): ("CZCE.MA2701",)})
    with contract_binding_scope(binding):
        (bound_row,) = spec.fetch({bound_cell}).rows
    assert bound_row["symbol"] == "CZCE.MA2701" and bound_row["product"] == "CZCE.MA"
    assert spec.cell_key(bound_row) == bound_cell


def test_gfex_unregistered_suffix_and_ine_product_boundary(monkeypatch):
    calls = []
    monkeypatch.setattr(IfindClient, "_query", lambda *a, **kw: calls.append(a) or {})
    with pytest.raises(ValueError, match="suffix 'GFE'"):
        canonical_physical_symbol("SI2703.GFE", reference_date=DAY)
    assert "INE" in model.SUFFIX_EXCHANGE and "GFE" not in model.SUFFIX_EXCHANGE

    spec = bar_spec()
    for symbol in ("GFEX.si2703", "SI2703.GFE"):
        with pytest.raises(ValueError, match="(?i)GFEX|GFE|unregistered|suffix"):
            spec.fetch({CoverageCell(BAR_CAP, DAY, symbol)})
    with pytest.raises(ValueError, match="INE"):
        spec.fetch({CoverageCell(BAR_CAP, DAY, "INE.sc2703")})
    assert calls == []
