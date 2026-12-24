from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from joseph_dal import CoverageCell, select_preflight
from joseph_dal.batch import _BatchSource
from joseph_dal.capability_ids import (
    EXECUTION_COSTS,
    FUTURE_BAR,
    FUTURE_BAR_MINUTE,
)
from joseph_dal.preflight import SourceSpec, preflight
from joseph_dal.row_registration import register_row_provider
from joseph_dal.schemas import default_registry
from test_commodity_offline import response as commodity_response
from test_legacy_cache_not_merged import tree_digests
from test_providers import Vendor, discover, ingest_and_stream

from joseph_dal_ifind import client as client_module
from joseph_dal_ifind import providers
from joseph_dal_ifind.client import IfindClient
from joseph_dal_ifind.row_fetch import _cell_key as row_fetch_cell_key
from joseph_dal_ifind.row_fetch import fetch_bars, fetch_contract_day

DAY = date(2026, 12, 4)
OTHER_DAY = date(2026, 12, 7)
PLAN = {DAY.isoformat(): ["IF2612.CFE", "IF2701.CFE"]}


class RecordingVendor:
    def __init__(self):
        self.calls = []

    def query(self, endpoint, payload):
        self.calls.append((endpoint, payload))
        if endpoint == "high_frequency":
            day_text = payload["starttime"][:10]
            return {
                "tables": [
                    {
                        "thscode": payload["codes"],
                        "time": [f"{day_text} 10:00", f"{day_text} 10:05"],
                        "table": {
                            "open": [200, 201],
                            "high": [203, 204],
                            "low": [199, 200],
                            "close": [201, 202],
                            "volume": [400, 350],
                        },
                    }
                ]
            }
        if endpoint == "cmd_history_quotation":
            codes = payload["codes"].split(",")
            day_text = payload["startdate"]
            if payload["indicators"] == "amount":
                return {
                    "tables": [
                        {"thscode": c, "time": [day_text], "table": {"amount": [1234]}}
                        for c in codes
                    ]
                }
            return {
                "tables": [
                    {
                        "thscode": c,
                        "time": [day_text],
                        "table": {
                            "open": [200],
                            "high": [203],
                            "low": [199],
                            "close": [201],
                            "volume": [100],
                        },
                    }
                    for c in codes
                ]
            }
        if endpoint == "basic_data_service":
            codes = payload["codes"].split(",")
            return {
                "tables": [
                    {
                        "thscode": c,
                        "table": {
                            "ths_open_interest_future": [10],
                            "ths_settle_adj_future": [202],
                            "ths_contract_listed_date_future": ["2026-04-20"],
                            "ths_last_td_date_future": ["20261218"],
                            "ths_contract_multiplier": [300],
                        },
                    }
                    for c in codes
                ]
            }
        raise AssertionError((endpoint, payload))


@pytest.fixture
def recording_vendor(monkeypatch):
    vendor = RecordingVendor()

    def forbid_transport(*a, **k):
        raise AssertionError("offline test attempted vendor HTTP transport")

    def forbid_costs(*a, **k):
        raise AssertionError("physical bar fetch attempted execution-cost lookup")

    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    monkeypatch.setattr(IfindClient, "fetch_execution_costs", forbid_costs)
    monkeypatch.setattr(client_module, "_post", forbid_transport)
    return vendor


@pytest.mark.parametrize("historical_database", [True, False])
@pytest.mark.parametrize(
    "plan_setting",
    [
        {},
        {"ifind_contract_day": {"contracts_by_day": {}}},
        {"ifind_contract_day": {"contracts_by_day": {OTHER_DAY.isoformat(): ["IC2612.CFE"]}}},
        {"ifind_contract_day": {"contracts_by_day": {DAY.isoformat(): ["IF2701.CFE"]}}},
    ],
)
def test_daily_physical_cell_fetches_without_plan_membership(
    recording_vendor, tmp_path, historical_database, plan_setting
):
    settings = {
        k: {**v, "historical_database": historical_database} for k, v in plan_setting.items()
    }
    if not settings:
        settings = {"ifind_contract_day": {"historical_database": historical_database}}
    reg = discover("ifind_contract_day", settings)
    cell = CoverageCell(FUTURE_BAR, DAY, "CFFEX.IF2612")
    result, rows = ingest_and_stream(reg, FUTURE_BAR, {cell}, tmp_path, expected_events=1)
    assert reg.provider.coverage(result.revisions[0].revision).cells == {cell}
    (row,) = rows
    assert row["symbol"] == "CFFEX.IF2612"
    assert row["product"] == "CFFEX.IF"
    assert "subject" not in row
    assert reg.provider.row_spec.cell_key(row) == cell
    assert row_fetch_cell_key(FUTURE_BAR)(row) == cell
    assert row["known_at"].tzinfo is not None
    if historical_database:
        post_eod = datetime.fromisoformat("2026-12-04T17:00:00+08:00")
        assert row["known_at"] == post_eod
        assert row["availability_convention"] == "database-post-eod-not-real-time-arrival"
        assert all(v == post_eod for v in row["field_known_at"].values())
    else:
        assert row["availability_convention"] is None
    codes = {
        p["codes"]
        for ep, p in recording_vendor.calls
        if ep in ("cmd_history_quotation", "basic_data_service")
    }
    assert codes == {"IF2612.CFE"}
    assert all("CFFEX." not in str(p) for _, p in recording_vendor.calls)


@pytest.mark.parametrize("historical_database", [True, False])
@pytest.mark.parametrize(
    "plan",
    [
        None,
        {},
        {OTHER_DAY.isoformat(): ["IF2612.CFE"]},
        {DAY.isoformat(): ["IF2701.CFE"]},
    ],
)
def test_minute_physical_cell_fetches_without_plan_membership(
    recording_vendor, tmp_path, historical_database, plan
):
    provider_settings = {"historical_database": historical_database}
    if plan is not None:
        provider_settings["contracts_by_day"] = plan
    reg = discover("ifind_contract_bars", {"ifind_contract_bars": provider_settings})
    cell = CoverageCell(FUTURE_BAR_MINUTE, DAY, "CFFEX.IF2612", 5)
    result, rows = ingest_and_stream(reg, FUTURE_BAR_MINUTE, {cell}, tmp_path, expected_events=2)
    assert reg.provider.coverage(result.revisions[0].revision).cells == {cell}
    for row in rows:
        assert row["symbol"] == "CFFEX.IF2612"
        assert row["instrument"] == "CFFEX.IF2612"
        assert row["product"] == "CFFEX.IF"
        assert "subject" not in row
        assert row["interval"] == 5
        assert reg.provider.row_spec.cell_key(row) == cell
        assert row_fetch_cell_key(FUTURE_BAR_MINUTE)(row) == cell
        assert row["known_at"].tzinfo is not None
        if historical_database:
            assert row["known_at"] == row["bar_timestamp"]
            assert (
                row["availability_convention"]
                == "historical-viewpoint-bar-end-not-real-time-arrival"
            )
    hf_calls = [p for ep, p in recording_vendor.calls if ep == "high_frequency"]
    assert hf_calls and all(p["codes"] == "IF2612.CFE" for p in hf_calls)
    assert all(p["functionpara"]["Interval"] == "5" for p in hf_calls)
    assert all(
        p["starttime"].endswith("09:30:00") and p["endtime"].endswith("15:00:00") for p in hf_calls
    )


def test_minute_physical_cell_honours_custom_session_bounds(recording_vendor, tmp_path):
    settings = {
        "ifind_contract_bars": {
            "session_start": "10:00",
            "session_end": "10:10",
            "historical_database": True,
        }
    }
    reg = discover("ifind_contract_bars", settings)
    cell = CoverageCell(FUTURE_BAR_MINUTE, DAY, "CFFEX.IF2612", 5)
    _, rows = ingest_and_stream(reg, FUTURE_BAR_MINUTE, {cell}, tmp_path, expected_events=2)
    assert {row["bar_timestamp"].strftime("%H:%M") for row in rows} == {"10:00", "10:05"}
    hf_calls = [p for ep, p in recording_vendor.calls if ep == "high_frequency"]
    assert all(
        p["starttime"].endswith("10:00:00") and p["endtime"].endswith("10:10:00") for p in hf_calls
    )


@pytest.mark.parametrize(
    ("canonical", "vendor"),
    [
        ("SHFE.rb2503", "RB2503.SHF"),
        ("SHFE.ag2506", "AG2506.SHF"),
        ("DCE.m2503", "M2503.DCE"),
        ("DCE.cs2503", "CS2503.DCE"),
    ],
)
def test_restricted_commodity_physical_daily_without_plan(monkeypatch, tmp_path, canonical, vendor):
    calls = []
    acquisition = datetime(2026, 12, 4, 18, 0, tzinfo=UTC)

    def query(self, endpoint, payload):
        calls.append((endpoint, payload))
        assert endpoint == "cmd_history_quotation"
        return commodity_response(payload["codes"], day=date.fromisoformat(payload["startdate"]))

    parse = client_module._parse_commodity_day_response
    monkeypatch.setattr(
        client_module,
        "_parse_commodity_day_response",
        lambda r, d, c, observed: parse(r, d, c, acquisition),
    )
    monkeypatch.setattr(IfindClient, "_query", query)
    monkeypatch.setattr(
        client_module,
        "_post",
        lambda *a, **k: pytest.fail("offline test attempted vendor HTTP"),
    )
    reg = discover("ifind_contract_day", {"ifind_contract_day": {}})
    cell = CoverageCell(FUTURE_BAR, DAY, canonical)
    result, rows = ingest_and_stream(reg, FUTURE_BAR, {cell}, tmp_path, expected_events=1)
    assert reg.provider.coverage(result.revisions[0].revision).cells == {cell}
    (row,) = rows
    assert row["symbol"] == canonical
    assert row["product"] == canonical[: canonical.rfind(".") + 1] + canonical.split(".")[1][:-4]
    assert "subject" not in row
    assert reg.provider.row_spec.cell_key(row) == cell
    assert row["known_at"].tzinfo is not None
    assert calls
    assert all(p["codes"] == vendor for _, p in calls)


@pytest.fixture
def forbid_credentials_and_transport(monkeypatch):
    def fail(*a, **k):
        pytest.fail("validation failure touched credentials, client construction or transport")

    monkeypatch.setattr("joseph_api.resolve_auth", fail)
    monkeypatch.setattr(providers, "IfindClient", fail)
    monkeypatch.setattr(IfindClient, "_query", fail)
    monkeypatch.setattr(client_module, "_post", fail)


@pytest.mark.parametrize("configured", [False, True])
def test_product_cells_still_require_plan_before_credentials(
    forbid_credentials_and_transport, configured
):
    plan = {OTHER_DAY.isoformat(): ["IF2612.CFE"]} if configured else None
    day_settings = {"ifind_contract_day": {}}
    min_settings = {"ifind_contract_bars": {}}
    if plan is not None:
        day_settings["ifind_contract_day"]["contracts_by_day"] = plan
        min_settings["ifind_contract_bars"]["contracts_by_day"] = plan
    day_reg = discover("ifind_contract_day", day_settings)
    min_reg = discover("ifind_contract_bars", min_settings)

    with pytest.raises(ValueError, match="contracts_by_day|unconfigured"):
        day_reg.provider.row_spec.fetch({CoverageCell(FUTURE_BAR, DAY, "CFFEX.IF")})
    with pytest.raises(ValueError, match="contracts_by_day|unconfigured"):
        min_reg.provider.row_spec.fetch({CoverageCell(FUTURE_BAR_MINUTE, DAY, "CFFEX.IF", 5)})


def test_product_cells_without_plan_with_unconfigured_day_still_fail():
    reg = discover(
        "ifind_contract_day",
        {"ifind_contract_day": {"contracts_by_day": {DAY.isoformat(): ["IF2612.CFE"]}}},
    )
    with pytest.raises(ValueError, match="unconfigured"):
        reg.provider.row_spec.fetch({CoverageCell(FUTURE_BAR, OTHER_DAY, "CFFEX.IF")})
    min_reg = discover(
        "ifind_contract_bars",
        {"ifind_contract_bars": {"contracts_by_day": {DAY.isoformat(): ["IC2612.CFE"]}}},
    )
    with pytest.raises(ValueError, match="no configured contract"):
        min_reg.provider.row_spec.fetch({CoverageCell(FUTURE_BAR_MINUTE, DAY, "CFFEX.IF", 5)})


@pytest.mark.parametrize(
    ("provider_id", "capability", "symbol", "interval", "pattern"),
    [
        ("ifind_contract_day", FUTURE_BAR, "IF2612.CFE", None, "canonical physical|raw vendor"),
        ("ifind_contract_day", FUTURE_BAR, "IF", None, "retired"),
        ("ifind_contract_day", FUTURE_BAR, "SHFE.rb", None, "commodity product-batch"),
        ("ifind_contract_day", FUTURE_BAR, "DCE.i2503", None, "canonical|physical|unsupported"),
        (
            "ifind_contract_bars",
            FUTURE_BAR_MINUTE,
            "IF2612.CFE",
            5,
            "canonical physical|raw vendor",
        ),
        ("ifind_contract_bars", FUTURE_BAR_MINUTE, "IF", 5, "retired"),
        ("ifind_contract_bars", FUTURE_BAR_MINUTE, "SHFE.rb", 5, "commodity product-batch"),
        ("ifind_contract_bars", FUTURE_BAR_MINUTE, "CFFEX.IF2612", 3, "interval"),
    ],
)
def test_invalid_physical_and_bare_cells_fail_before_credentials_without_plan(
    forbid_credentials_and_transport, provider_id, capability, symbol, interval, pattern
):
    reg = discover(provider_id, {})
    cell = CoverageCell(capability, DAY, symbol, interval)
    with pytest.raises(ValueError, match=pattern):
        reg.provider.row_spec.fetch({cell})


def test_minute_commodity_physical_cell_and_commodity_clock_rules_fail_before_credentials(
    forbid_credentials_and_transport,
):
    min_reg = discover("ifind_contract_bars", {"ifind_contract_bars": {}})
    with pytest.raises(ValueError, match="CFFEX"):
        min_reg.provider.row_spec.fetch({CoverageCell(FUTURE_BAR_MINUTE, DAY, "SHFE.rb2503", 5)})

    day_reg = discover("ifind_contract_day", {"ifind_contract_day": {"historical_database": True}})
    with pytest.raises(ValueError, match="commodity historical-database"):
        day_reg.provider.row_spec.fetch({CoverageCell(FUTURE_BAR, DAY, "SHFE.rb2503")})

    today_reg = discover("ifind_contract_day", {"ifind_contract_day": {}})
    shanghai_today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    with pytest.raises(ValueError, match="before Shanghai today"):
        today_reg.provider.row_spec.fetch({CoverageCell(FUTURE_BAR, shanghai_today, "DCE.m2503")})


def test_configured_product_cells_and_mixed_batches_keep_canonical_behavior(monkeypatch, tmp_path):
    vendor = Vendor()
    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    day_settings = {"ifind_contract_day": {"contracts_by_day": PLAN, "historical_database": True}}
    min_settings = {"ifind_contract_bars": {"contracts_by_day": PLAN, "historical_database": True}}
    day_reg = discover("ifind_contract_day", day_settings)
    product_cell = CoverageCell(FUTURE_BAR, DAY, "CFFEX.IF")
    physical_cell = CoverageCell(FUTURE_BAR, DAY, "CFFEX.IF2612")
    _, daily_rows = ingest_and_stream(
        day_reg,
        FUTURE_BAR,
        {product_cell, physical_cell},
        tmp_path / "mixed-day",
        expected_events=3,
    )
    by_cell = {}
    for row in daily_rows:
        by_cell.setdefault(day_reg.provider.row_spec.cell_key(row), []).append(row)
    assert set(by_cell) == {product_cell, physical_cell}
    assert all(
        r["subject"] == "CFFEX.IF" and r["product"] == "CFFEX.IF" for r in by_cell[product_cell]
    )
    assert len(by_cell[physical_cell]) == 1 and "subject" not in by_cell[physical_cell][0]

    min_reg = discover("ifind_contract_bars", min_settings)
    min_product = CoverageCell(FUTURE_BAR_MINUTE, DAY, "CFFEX.IF", 5)
    min_physical = CoverageCell(FUTURE_BAR_MINUTE, DAY, "CFFEX.IF2612", 5)
    _, minute_rows = ingest_and_stream(
        min_reg,
        FUTURE_BAR_MINUTE,
        {min_product, min_physical},
        tmp_path / "mixed-minute",
        expected_events=6,
    )
    by_min_cell = {}
    for row in minute_rows:
        by_min_cell.setdefault(min_reg.provider.row_spec.cell_key(row), []).append(row)
    assert set(by_min_cell) == {min_product, min_physical}
    assert all(r["subject"] == "CFFEX.IF" for r in by_min_cell[min_product])
    assert all("subject" not in r and r["product"] == "CFFEX.IF" for r in by_min_cell[min_physical])


def test_execution_costs_keep_plan_binding_and_refusals():
    day_a = discover(
        "ifind_execution_costs",
        {"ifind_execution_costs": {"contracts_by_day": PLAN}},
    )
    day_b = discover(
        "ifind_execution_costs",
        {"ifind_execution_costs": {"contracts_by_day": {DAY.isoformat(): ["IF2612.CFE"]}}},
    )
    unconfigured = discover("ifind_execution_costs", {})
    assert day_a.provider.row_spec.source != day_b.provider.row_spec.source
    with pytest.raises(ValueError, match="contracts_by_day"):
        unconfigured.provider.row_spec.fetch({CoverageCell(EXECUTION_COSTS, DAY, None)})


@pytest.mark.parametrize("provider_id", ["ifind_contract_day", "ifind_contract_bars"])
def test_source_identity_binds_plan_and_keeps_semantic_inputs(monkeypatch, provider_id):
    def build(extra):
        base = {"historical_database": True}
        if provider_id == "ifind_contract_bars":
            base.update(session_start="09:30", session_end="15:00")
        base.update(extra)
        return discover(provider_id, {provider_id: base}).provider.row_spec.source_identity

    plan_a = {DAY.isoformat(): ["IF2612.CFE"]}
    plan_b = {DAY.isoformat(): ["IF2701.CFE"]}
    sources = {
        build({}),
        build({"contracts_by_day": {}}),
        build({"contracts_by_day": plan_a}),
        build({"contracts_by_day": plan_b}),
        build(
            {
                "contracts_by_day": {
                    DAY.isoformat(): ["IF2612.CFE"],
                    OTHER_DAY.isoformat(): ["IF2701.CFE"],
                }
            }
        ),
        build({"contracts_by_day": {OTHER_DAY.isoformat(): ["IC2612.CFE"]}}),
    }
    assert len(sources) == 6
    assert build({"contracts_by_day": plan_a}) in sources
    assert build({"historical_database": False}) not in sources
    if provider_id == "ifind_contract_bars":
        assert build({"session_start": "09:35", "contracts_by_day": plan_a}) not in sources
        assert build({"session_end": "14:55", "contracts_by_day": plan_a}) not in sources
    else:
        monkeypatch.setattr(providers, "COMMODITY_MAPPING_VERSION", "different-mapping-version")
        assert build({"contracts_by_day": plan_a}) not in sources


@pytest.mark.parametrize(
    ("provider_id", "capability", "symbol", "interval", "expected_rows"),
    [
        ("ifind_contract_day", FUTURE_BAR, "CFFEX.IF2612", None, 1),
        ("ifind_contract_bars", FUTURE_BAR_MINUTE, "CFFEX.IF2612", 5, 2),
    ],
)
def test_plan_day_additions_change_source_and_physical_cells_still_fetch_directly(
    monkeypatch, tmp_path, provider_id, capability, symbol, interval, expected_rows
):
    vendor = RecordingVendor()

    def forbid_costs(*a, **k):
        raise AssertionError("physical fetch attempted execution-cost lookup")

    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    monkeypatch.setattr(IfindClient, "fetch_execution_costs", forbid_costs)
    monkeypatch.setattr(
        client_module,
        "_post",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("vendor HTTP attempted")),
    )
    cell = CoverageCell(capability, DAY, symbol, interval)
    cache_dir = tmp_path / "cache"
    plan1 = {DAY.isoformat(): ["IF2701.CFE"]}
    reg1 = discover(provider_id, {provider_id: {"contracts_by_day": plan1}})
    first = select_preflight(
        {cell},
        [provider_id],
        {provider_id: reg1},
        work_dir=tmp_path / "first-work",
        cache_dir=cache_dir,
        persist_manifest=False,
    )[1]
    assert first.manifest["status"] == "success"
    calls_after_first = len(vendor.calls)
    assert calls_after_first > 0
    first_rows = [
        row
        for rev in first.revisions
        for _, _, row in reg1.provider.iter_events(rev.revision, capability)
    ]
    assert len(first_rows) == expected_rows
    assert all(row["symbol"] == symbol for row in first_rows)

    warm = select_preflight(
        {cell},
        [provider_id],
        {provider_id: reg1},
        work_dir=tmp_path / "warm-work",
        cache_dir=cache_dir,
        persist_manifest=False,
    )[1]
    assert len(vendor.calls) == calls_after_first
    assert [r.revision.record.revision_id for r in warm.revisions] == [
        r.revision.record.revision_id for r in first.revisions
    ]

    expanded_plan = {**plan1, OTHER_DAY.isoformat(): ["IF2701.CFE", "IH2612.CFE"]}
    reg2 = discover(provider_id, {provider_id: {"contracts_by_day": expanded_plan}})
    assert reg2.provider.row_spec.source != reg1.provider.row_spec.source
    second = select_preflight(
        {cell},
        [provider_id],
        {provider_id: reg2},
        work_dir=tmp_path / "second-work",
        cache_dir=cache_dir,
        persist_manifest=False,
    )[1]
    assert second.manifest["status"] == "success"
    assert len(vendor.calls) > calls_after_first
    assert all(r.revision.record.source == reg2.provider.row_spec.source for r in second.revisions)
    second_rows = [
        row
        for rev in second.revisions
        for _, _, row in reg2.provider.iter_events(rev.revision, capability)
    ]
    assert len(second_rows) == expected_rows
    assert all(row["symbol"] == symbol for row in second_rows)

    pinned_source = _BatchSource(
        reg2,
        reg2.capabilities[capability],
        "strict_local",
        tmp_path / "pin-work",
        tmp_path / "pin-target",
        on_gap="reject",
    )
    first_root = Path(first.revisions[0].revision._root)
    with pytest.raises(ValueError, match="revision identity mismatch"):
        preflight(
            {cell},
            SourceSpec(pinned_source, revisions=(first_root,)),
            persist_manifest=False,
        )


@pytest.mark.parametrize(
    ("provider_id", "capability", "interval"),
    [
        ("ifind_contract_day", FUTURE_BAR, None),
        ("ifind_contract_bars", FUTURE_BAR_MINUTE, 5),
    ],
)
def test_product_plans_never_share_or_merge_cache_coverage(
    monkeypatch, tmp_path, provider_id, capability, interval
):
    vendor = RecordingVendor()

    def forbid_transport(*a, **k):
        raise AssertionError("offline product plan test attempted vendor HTTP")

    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    monkeypatch.setattr(client_module, "_post", forbid_transport)
    cell = CoverageCell(capability, DAY, "CFFEX.IF", interval)
    plan_a = {DAY.isoformat(): ["IF2612.CFE"]}
    plan_b = {DAY.isoformat(): ["IF2701.CFE"]}
    reg_a = discover(
        provider_id,
        {provider_id: {"contracts_by_day": plan_a, "historical_database": True}},
    )
    reg_b = discover(
        provider_id,
        {provider_id: {"contracts_by_day": plan_b, "historical_database": True}},
    )
    assert reg_a.provider.row_spec.source != reg_b.provider.row_spec.source
    cache_dir = tmp_path / "shared-cache"

    result_a = select_preflight(
        {cell},
        [provider_id],
        {provider_id: reg_a},
        work_dir=tmp_path / "work-a1",
        cache_dir=cache_dir,
        persist_manifest=False,
    )[1]
    assert result_a.manifest["status"] == "success"
    rows_a = [
        row
        for rev in result_a.revisions
        for _, _, row in reg_a.provider.iter_events(rev.revision, capability)
    ]
    expected_field = "instrument" if interval else "symbol"
    assert rows_a and {r[expected_field] for r in rows_a} == {"CFFEX.IF2612"}
    assert all(r["subject"] == "CFFEX.IF" and r["product"] == "CFFEX.IF" for r in rows_a)
    assert all(reg_a.provider.row_spec.cell_key(r) == cell for r in rows_a)
    covered_a = set().union(
        *(reg_a.provider.coverage(r.revision).cells for r in result_a.revisions)
    )
    assert covered_a == {cell}

    vendor.calls.clear()
    result_b = select_preflight(
        {cell},
        [provider_id],
        {provider_id: reg_b},
        work_dir=tmp_path / "work-b",
        cache_dir=cache_dir,
        persist_manifest=False,
    )[1]
    assert result_b.manifest["status"] == "success"
    assert vendor.calls, "plan B must fetch its own contract rather than reuse plan A cache"
    codes_b = {
        code
        for ep, p in vendor.calls
        if ep in ("cmd_history_quotation", "basic_data_service", "high_frequency")
        for code in p["codes"].split(",")
    }
    assert codes_b == {"IF2701.CFE"}
    rows_b = [
        row
        for rev in result_b.revisions
        for _, _, row in reg_b.provider.iter_events(rev.revision, capability)
    ]
    assert rows_b and {r[expected_field] for r in rows_b} == {"CFFEX.IF2701"}
    assert "CFFEX.IF2612" not in {r[expected_field] for r in rows_b}
    assert all(r["subject"] == "CFFEX.IF" and r["product"] == "CFFEX.IF" for r in rows_b)
    assert all(reg_b.provider.row_spec.cell_key(r) == cell for r in rows_b)
    covered_b = set().union(
        *(reg_b.provider.coverage(r.revision).cells for r in result_b.revisions)
    )
    assert covered_b == {cell}
    assert all(
        rev.revision.record.source == reg_b.provider.row_spec.source for rev in result_b.revisions
    )
    ids_a = {r.revision.record.revision_id for r in result_a.revisions}
    ids_b = {r.revision.record.revision_id for r in result_b.revisions}
    assert ids_a.isdisjoint(ids_b)

    vendor.calls.clear()
    result_a2 = select_preflight(
        {cell},
        [provider_id],
        {provider_id: reg_a},
        work_dir=tmp_path / "work-a2",
        cache_dir=cache_dir,
        persist_manifest=False,
    )[1]
    assert not vendor.calls
    assert {r.revision.record.revision_id for r in result_a2.revisions} == ids_a
    rows_a2 = [
        row
        for rev in result_a2.revisions
        for _, _, row in reg_a.provider.iter_events(rev.revision, capability)
    ]
    assert rows_a2 and {r[expected_field] for r in rows_a2} == {"CFFEX.IF2612"}

    for reg, cell_spec, other_root in (
        (reg_b, cell, result_a.revisions[0].revision._root),
        (reg_a, cell, result_b.revisions[0].revision._root),
    ):
        pinned = _BatchSource(
            reg,
            reg.capabilities[capability],
            "strict_local",
            tmp_path / f"pin-work-{id(other_root)}",
            tmp_path / f"pin-target-{id(other_root)}",
            on_gap="reject",
        )
        with pytest.raises(ValueError, match="revision identity mismatch"):
            preflight(
                {cell_spec},
                SourceSpec(pinned, revisions=(other_root,)),
                persist_manifest=False,
            )


def _old_day_plan_bound_source(plan, historical_database):
    return providers._digest_identity(
        "ifind_contract_day",
        {
            "contracts_by_day": plan,
            "historical_database": historical_database,
            "commodity_history": providers._commodity_source_identity(),
            "product_identity_version": providers.PRODUCT_IDENTITY_VERSION,
        },
    )


def _old_minute_plan_bound_source(plan, historical_database):
    return providers._digest_identity(
        "ifind_contract_bars",
        {
            "contracts_by_day": plan,
            "session_start": "09:30",
            "session_end": "15:00",
            "historical_database": historical_database,
            "product_identity_version": providers.PRODUCT_IDENTITY_VERSION,
        },
    )


def _publish_plan_bound_revision(monkeypatch, tmp_path, cache_dir, *, minute):
    vendor = RecordingVendor()
    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    provider_id = "ifind_contract_bars" if minute else "ifind_contract_day"
    capability = FUTURE_BAR_MINUTE if minute else FUTURE_BAR
    settings = {"contracts_by_day": PLAN, "historical_database": True}
    new_reg = discover(provider_id, {provider_id: settings})
    spec = new_reg.provider.row_spec
    old_source = (
        _old_minute_plan_bound_source(PLAN, True)
        if minute
        else _old_day_plan_bound_source(PLAN, True)
    )
    assert spec.source != old_source
    cell = CoverageCell(capability, DAY, "CFFEX.IF2612", 5 if minute else None)
    if minute:
        tz = ZoneInfo("Asia/Shanghai")
        rows = list(
            fetch_bars(
                {cell},
                client=IfindClient("fake"),
                instruments={cell: "IF2612.CFE"},
                intervals={
                    cell: (
                        datetime(2026, 12, 4, 9, 30, tzinfo=tz),
                        datetime(2026, 12, 4, 15, 0, tzinfo=tz),
                    )
                },
                historical_database=True,
            )
        )
    else:
        rows = list(
            fetch_contract_day(
                {cell},
                client=IfindClient("fake"),
                contracts_by_cell={cell: ("IF2612.CFE",)},
                historical_database=True,
            )
        )

    def cell_key(row):
        day = row["day"]
        day = day.date() if isinstance(day, datetime) else day
        symbol = row.get("subject") if row.get("subject") is not None else row["symbol"]
        return CoverageCell(capability, day, symbol, row.get("interval"))

    legacy_spec = replace(
        spec,
        source_identity=old_source,
        fetch=lambda requested: [r for r in rows if cell_key(r) in set(requested)],
        cell_key=cell_key,
    )
    legacy_reg = register_row_provider(legacy_spec, registry=default_registry())
    result = select_preflight(
        {cell},
        [provider_id],
        {provider_id: legacy_reg},
        work_dir=tmp_path / f"legacy-work-{provider_id}",
        cache_dir=cache_dir,
        persist_manifest=False,
    )[1]
    legacy_root = Path(result.revisions[0].revision._root)
    assert legacy_root.is_dir()
    return legacy_root, new_reg, old_source


@pytest.mark.parametrize("minute", [False, True])
def test_legacy_plan_bound_revisions_not_silently_mixed(monkeypatch, tmp_path, minute):
    cache_dir = tmp_path / "cache"
    legacy_root, new_reg, old_source = _publish_plan_bound_revision(
        monkeypatch, tmp_path, cache_dir, minute=minute
    )
    before = tree_digests(legacy_root)
    capability = FUTURE_BAR_MINUTE if minute else FUTURE_BAR
    cell = CoverageCell(capability, DAY, "CFFEX.IF2612", 5 if minute else None)
    provider_id = new_reg.provider_id
    providers_map = {provider_id: new_reg}

    monkeypatch.setattr(IfindClient, "_query", RecordingVendor().query)
    local_first = select_preflight(
        {cell},
        [provider_id],
        providers_map,
        work_dir=tmp_path / "lf-work",
        cache_dir=cache_dir,
        persist_manifest=False,
    )[1]
    assert local_first.manifest["status"] == "success"
    assert all(r.revision._root != legacy_root for r in local_first.revisions)
    assert {r.revision.record.source for r in local_first.revisions} == {
        new_reg.provider.row_spec.source
    }
    assert new_reg.provider.row_spec.source != old_source
    assert tree_digests(legacy_root) == before

    source = _BatchSource(
        new_reg,
        new_reg.capabilities[capability],
        "strict_local",
        tmp_path / "pin-work",
        tmp_path / "pin-target",
        on_gap="reject",
    )
    with pytest.raises(ValueError, match="revision identity mismatch"):
        preflight(
            {cell},
            SourceSpec(source, revisions=(legacy_root,)),
            persist_manifest=False,
        )
    assert tree_digests(legacy_root) == before
