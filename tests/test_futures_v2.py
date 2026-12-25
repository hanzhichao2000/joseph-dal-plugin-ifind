import hashlib
import json
from datetime import timedelta

import pytest
from joseph_dal import CoverageCell, discover_batch_providers, schemas, select_preflight
from joseph_dal.contract_binding import ContractBinding, contract_binding_scope
from joseph_dal.schemas import default_registry
from test_client_economics import DAY, catalog_response, enumeration
from test_physical_cells_without_plan import RecordingVendor

from joseph_dal_ifind.client import MARGIN_RATE_FIELDS, IfindClient

pytestmark = pytest.mark.skipif(not hasattr(schemas, "EXECUTION_TERMS"), reason="requires v2 DAL")
A, B = "CFFEX.IF2612", "CFFEX.IF2701"
BIND = ContractBinding(by_product_day={("CFFEX.IF", DAY): (A, B)})
BAR = "ifind_contract_day"
CAT = "ifind_contract_catalog"
TERMS = "ifind_execution_terms"


def discover(name, **settings):
    from joseph_dal_ifind import futures_v2

    return discover_batch_providers(
        [futures_v2],
        schemas=default_registry(futures_v2=True),
        provider_ids={name},
        provider_settings={name: settings},
    )[name]


@pytest.fixture
def vendor(monkeypatch):
    vendor = RecordingVendor()

    def query(self, endpoint, payload):
        data = vendor.query(endpoint, payload)
        if "amount" in payload.get("indicators", "").split(","):
            for item in data["tables"]:
                item["table"]["amount"] = [1234]
        return data

    monkeypatch.setattr(IfindClient, "_query", query)
    monkeypatch.setattr(
        "joseph_dal_ifind.client._post", lambda *a, **kw: pytest.fail("live transport")
    )
    return vendor


def test_sparse_union_warm_and_replay(tmp_path, vendor):
    reg = discover(BAR)
    cells = {CoverageCell("future-bar", DAY, s) for s in ("CFFEX.IF", A)}
    cells.add(CoverageCell("future-bar", DAY - timedelta(days=1), B))

    def prepare():
        return select_preflight(
            cells,
            [BAR],
            {BAR: reg},
            work_dir=tmp_path / "work",
            cache_dir=tmp_path / "cache",
            contract_binding=BIND,
        )[1]

    result = prepare()
    assert len(vendor.calls) == 4
    assert [p["codes"] for _, p in vendor.calls if "indicators" in p] == [
        "IF2701.CFE",
        "IF2612.CFE,IF2701.CFE",
    ]
    rows = [
        r
        for rev in result.revisions
        for _, _, r in reg.provider.iter_events(rev.revision, "future-bar")
    ]
    assert len(rows) == 4
    assert all(
        "multiplier" not in row and "margin_rate_long" not in row and row["amount"] == 1234
        for row in rows
    )
    assert all(row["known_at"].date() > DAY and row["field_known_at"]["close"] for row in rows)
    vendor.calls.clear()
    prepare()
    _, replay = select_preflight(
        cells,
        [BAR],
        {BAR: reg},
        work_dir=tmp_path / "replay",
        manifest=result.manifest,
        read_policy="strict_local",
        contract_binding=BIND,
    )
    assert replay.manifest["status"] == "success"
    assert not vendor.calls


def test_terms_no_quotes_or_null_defaults(tmp_path, monkeypatch, vendor):
    reg = discover(TERMS)

    unknown = True

    def query(self, endpoint, payload):
        data = vendor.query(endpoint, payload)
        for item in data["tables"]:
            item["table"].update(
                {field: [0.12 * scale] for field, scale in MARGIN_RATE_FIELDS.values()}
            )
        if unknown:
            data["tables"][0]["table"]["ths_transaction_procedure_fee_future"] = [None]
        return data

    monkeypatch.setattr(IfindClient, "_query", query)
    with contract_binding_scope(BIND):
        rows = list(reg.provider.row_spec.fetch({CoverageCell("execution-terms", DAY, None)}).rows)
    assert len(vendor.calls) == 1 and vendor.calls[0][0] == "basic_data_service"
    assert all(
        row["rate"] == pytest.approx(0.000023)
        and row["margin_rate_long"] == row["hedge_margin_rate_short"] == 0.12
        and "multiplier" not in row
        for row in rows
    )
    assert rows[0]["fixed_per_lot"] == 0 and rows[1]["fixed_per_lot"] is None
    assert "fixed_per_lot" in rows[1]["missing"]
    unknown = False
    result = select_preflight(
        {CoverageCell("execution-terms", DAY, None)},
        [TERMS],
        {TERMS: reg},
        work_dir=tmp_path / "work",
        cache_dir=tmp_path / "cache",
        contract_binding=BIND,
    )[1]
    assert result.manifest["status"] == "success"


def test_catalog_pinned_tick(tmp_path, monkeypatch, vendor):
    path = tmp_path / "ticks.json"
    data = [
        {"day": DAY.isoformat(), "symbol": s, "tick_size": 0.2, "known_at": "2026-12-10T03:00:00Z"}
        for s in (A, B)
    ]
    path.write_text(json.dumps(data))
    pin = hashlib.sha256(path.read_bytes()).hexdigest()
    reg = discover(CAT, tick_path=str(path), tick_sha256=pin)
    monkeypatch.setattr(IfindClient, "_fetch_exchange_enumeration", lambda *args: enumeration())

    def query(self, endpoint, payload):
        if len(payload["indipara"]) == 2:
            return catalog_response()
        return vendor.query(endpoint, payload)

    monkeypatch.setattr(IfindClient, "_query", query)
    cell = CoverageCell("future-contract-catalog", DAY, "CFFEX.IF")
    result = reg.provider.row_spec.fetch({cell})
    assert cell in result.completeness
    assert all(
        row["tick_size"] == 0.2 and row["multiplier"] == 300 and row["tick_sha256"] == pin
        for row in result.rows
    )
    prepared = select_preflight(
        {cell}, [CAT], {CAT: reg}, work_dir=tmp_path / "work", cache_dir=tmp_path / "cache"
    )[1]
    assert prepared.manifest["status"] == "success"
    vendor.calls.clear()
    path.write_text("[]")
    with pytest.raises(ValueError, match="digest"):
        reg.provider.row_spec.fetch({cell})
    assert not vendor.calls


def test_failed_day_retried_without_refetch_of_prepared_day(tmp_path, monkeypatch, vendor):
    reg = discover(BAR)
    first = CoverageCell("future-bar", DAY - timedelta(days=1), B)
    second = CoverageCell("future-bar", DAY, A)

    def prepare(cells):
        return select_preflight(
            cells, [BAR], {BAR: reg}, work_dir=tmp_path / "work", cache_dir=tmp_path / "cache"
        )[1]

    prepare({first})

    def fail(self, endpoint, payload):
        assert payload["codes"] == "IF2612.CFE"
        raise RuntimeError("fixture failure")

    with monkeypatch.context() as patch:
        patch.setattr(IfindClient, "_query", fail)
        from joseph_dal.exceptions import DalHostError

        with pytest.raises(DalHostError):
            prepare({first, second})
    vendor.calls.clear()
    assert prepare({first, second}).manifest["status"] == "success"
    assert [p["codes"] for _, p in vendor.calls] == ["IF2612.CFE"] * 2


def test_bare_product_rejected_before_binding_or_io(monkeypatch):
    from joseph_dal_ifind import futures_v2

    def refuse(*args, **kwargs):
        pytest.fail("bare product reached binding, credentials or vendor")

    monkeypatch.setattr(futures_v2, "bound_vendor_contracts", refuse)
    monkeypatch.setattr(futures_v2, "current_contract_binding", refuse)
    monkeypatch.setattr("joseph_api.resolve_auth", refuse)
    monkeypatch.setattr(futures_v2, "IfindClient", refuse)
    reg = discover(BAR)
    with pytest.raises(ValueError, match=r"bare product 'IF'.*'CFFEX\.IF'"):
        reg.provider.row_spec.fetch({CoverageCell("future-bar", DAY, "IF")})
