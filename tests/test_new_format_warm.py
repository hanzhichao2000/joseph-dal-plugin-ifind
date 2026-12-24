from datetime import date

import pytest
from joseph_dal import CoverageCell, select_preflight
from joseph_dal.capability_ids import FUTURE_BAR, FUTURE_BAR_MINUTE
from joseph_dal.contract_binding import ContractBinding
from test_providers import Vendor, discover

from joseph_dal_ifind import client as client_module
from joseph_dal_ifind.client import IfindClient

DAY = date(2026, 12, 4)
BINDING = ContractBinding(by_product_day={("CFFEX.IF", DAY): ("CFFEX.IF2612", "CFFEX.IF2701")})


@pytest.mark.parametrize(
    ("provider_id", "capability", "symbol", "interval"),
    [
        ("ifind_contract_day", FUTURE_BAR, "CFFEX.IF", None),
        ("ifind_contract_bars", FUTURE_BAR_MINUTE, "CFFEX.IF", 5),
    ],
)
def test_new_format_revisions_warm_serve_canonical_demand(
    monkeypatch, tmp_path, provider_id, capability, symbol, interval
):
    vendor = Vendor()
    monkeypatch.setattr(IfindClient, "_query", vendor.query)
    monkeypatch.setattr(
        client_module,
        "_post",
        lambda *a, **k: pytest.fail("offline warm test attempted vendor HTTP"),
    )
    settings = {provider_id: {"historical_database": True}}
    reg = discover(provider_id, settings)
    cell = CoverageCell(capability, DAY, symbol, interval)
    cache_dir = tmp_path / "cache"

    first = select_preflight(
        {cell},
        [provider_id],
        {provider_id: reg},
        work_dir=tmp_path / "first-work",
        cache_dir=cache_dir,
        persist_manifest=False,
        contract_binding=BINDING,
    )[1]
    assert first.manifest["status"] == "success"
    assert vendor.calls
    after_first = len(vendor.calls)

    monkeypatch.setattr(
        IfindClient,
        "_query",
        lambda *a, **k: pytest.fail("warm local_first run contacted vendor"),
    )
    second = select_preflight(
        {cell},
        [provider_id],
        {provider_id: reg},
        work_dir=tmp_path / "second-work",
        cache_dir=cache_dir,
        persist_manifest=False,
        contract_binding=BINDING,
    )[1]
    assert after_first > 0
    assert second.manifest["status"] == "success"
    assert [rev.revision.record.revision_id for rev in second.revisions] == [
        rev.revision.record.revision_id for rev in first.revisions
    ]
    rows = [
        row
        for rev in second.revisions
        for _, _, row in reg.provider.iter_events(rev.revision, capability)
    ]
    assert rows
    for row in rows:
        assert row["subject"] == "CFFEX.IF"
        assert reg.provider.row_spec.cell_key(row) == cell


def test_no_plan_day_expansion_fetches_only_uncovered_day(monkeypatch, tmp_path):
    day1 = date(2026, 12, 3)
    day2 = DAY
    calls = []

    def query(self, endpoint, payload):
        calls.append((endpoint, payload))
        if endpoint == "high_frequency":
            day_text = payload["starttime"][:10]
            return {
                "tables": [
                    {
                        "thscode": payload["codes"],
                        "time": [f"{day_text} 10:00"],
                        "table": {
                            "open": [200],
                            "high": [203],
                            "low": [199],
                            "close": [201],
                            "volume": [400],
                        },
                    }
                ]
            }
        if endpoint == "cmd_history_quotation" and payload["indicators"] == "amount":
            day_text = payload["startdate"]
            return {
                "tables": [
                    {
                        "thscode": c,
                        "time": [day_text],
                        "table": {"amount": [1234]},
                    }
                    for c in payload["codes"].split(",")
                ]
            }
        if endpoint == "cmd_history_quotation":
            day_text = payload["startdate"]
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
                    for c in payload["codes"].split(",")
                ]
            }
        if endpoint == "basic_data_service":
            day_text = payload["indipara"][0]["indiparams"][0]
            return {
                "tables": [
                    {
                        "thscode": c,
                        "table": {
                            "ths_open_interest_future": [30],
                            "ths_settle_adj_future": [202],
                            "ths_contract_listed_date_future": ["2026-04-20"],
                            "ths_last_td_date_future": ["20261218"],
                            "ths_contract_multiplier": [300],
                        },
                    }
                    for c in payload["codes"].split(",")
                ]
            }
        raise AssertionError((endpoint, payload))

    monkeypatch.setattr(IfindClient, "_query", query)
    reg = discover(
        "ifind_contract_day",
        {"ifind_contract_day": {"historical_database": True}},
    )
    cell1 = CoverageCell(FUTURE_BAR, day1, "CFFEX.IF2612")
    cell2 = CoverageCell(FUTURE_BAR, day2, "CFFEX.IF2612")
    cache_dir = tmp_path / "cache"
    first = select_preflight(
        {cell1},
        ["ifind_contract_day"],
        {"ifind_contract_day": reg},
        work_dir=tmp_path / "w1",
        cache_dir=cache_dir,
        persist_manifest=False,
    )[1]
    after_first = len(calls)
    assert after_first > 0
    warm = select_preflight(
        {cell1},
        ["ifind_contract_day"],
        {"ifind_contract_day": reg},
        work_dir=tmp_path / "w-warm",
        cache_dir=cache_dir,
        persist_manifest=False,
    )[1]
    assert len(calls) == after_first
    assert {r.revision.record.revision_id for r in warm.revisions} == {
        r.revision.record.revision_id for r in first.revisions
    }
    expanded = select_preflight(
        {cell1, cell2},
        ["ifind_contract_day"],
        {"ifind_contract_day": reg},
        work_dir=tmp_path / "w2",
        cache_dir=cache_dir,
        persist_manifest=False,
    )[1]
    assert expanded.manifest["status"] == "success"
    fetched_days = [
        p["startdate"]
        for ep, p in calls[after_first:]
        if ep == "cmd_history_quotation" and p["indicators"] != "amount"
    ]
    assert fetched_days == [day2.isoformat()]
    covered = set().union(
        *(reg.provider.coverage(rev.revision).cells for rev in expanded.revisions)
    )
    assert cell1 in covered and cell2 in covered
