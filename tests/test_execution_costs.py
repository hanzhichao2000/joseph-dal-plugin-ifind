import hashlib
import json
from datetime import UTC, date, datetime, timedelta

import pytest
from joseph_api import RevisionFile, RevisionRecord, RevisionWindow
from joseph_dal import Window, publish_revision, select_preflight
from joseph_dal.coverage import CoverageCell
from joseph_dal.exceptions import RevisionVerificationError
from joseph_dal.execution_costs import ExecutionCostInputs
from joseph_dal.republication import revision_identity
from joseph_dal.verify import admit_receipt_file

from joseph_dal_ifind.costs import (
    CAPABILITY,
    SCHEMA,
    SOURCE,
    ExecutionCostSample,
    _encode,
    daily_cost_rows,
)
from joseph_dal_ifind.legacy_adapter import legacy_registration

DAY = date(2026, 12, 11)
CLOCK = datetime(2026, 12, 11, 10, tzinfo=UTC)
CELL = CoverageCell("execution-costs", DAY, None)


def row(**changes):
    value = {
        "symbol": "IF2612.CFE",
        "trading_date": DAY.isoformat(),
        "known_at": CLOCK.isoformat(),
        "rate": 0.000023,
        "fixed_per_lot": 0.0,
        "multiplier": 300.0,
        "close_rate": 0.000023,
        "close_today_rate": 0.00023,
        "close_fixed_per_lot": 0.0,
        "close_today_fixed_per_lot": 0.0,
    }
    value.update(changes)
    return value


class _HistoricalSample(ExecutionCostSample):
    def export(self, capability, window, out_dir):
        self.validate_rows()
        days = {row.trading_date for row in self.rows}
        if capability != CAPABILITY or window != Window(start=min(days), end=max(days)):
            raise ValueError("export capability or window does not match the cost sample")
        ordered = sorted(
            (row.model_dump(mode="json") for row in self.rows),
            key=lambda row: (row["trading_date"], row["known_at"], row["symbol"]),
        )
        payloads = {
            "execution-costs.json": _encode(ordered),
            "acquisition-provenance.json": _encode(
                sorted(
                    (item.model_dump(mode="json") for item in self.provenance),
                    key=lambda item: (item["trading_date"], item["observed_at"], item["symbol"]),
                )
            ),
            "coverage.json": _encode({"days": sorted(day.isoformat() for day in days)}),
            "publication.json": _encode({"closed_through": max(days).isoformat()}),
        }
        for day in days:
            payloads[f"days/{day.isoformat()}.json"] = _encode(
                [row for row in ordered if row["trading_date"] == day.isoformat()]
            )
        files = []
        for path, data in sorted(payloads.items()):
            destination = out_dir / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(data)
            files.append(
                RevisionFile(path=path, size=len(data), digest=hashlib.sha256(data).hexdigest())
            )
        digest = RevisionRecord.compute_content_digest(capability, SCHEMA, SOURCE, files)
        return RevisionRecord(
            capability_id=capability,
            schema_version=SCHEMA,
            source=SOURCE,
            revision_id=digest,
            content_digest=digest,
            files=tuple(files),
            window=RevisionWindow(start=min(days), end=max(days)),
        )


def publish(tmp_path, rows=None, *, null_fixed=False):
    tmp_path.mkdir(exist_ok=True)
    rows = [row()] if rows is None else rows
    provenance = [
        {
            "symbol": value["symbol"],
            "trading_date": value["trading_date"],
            "observed_at": value["known_at"],
            "availability_convention": "observed-clock",
            "raw_rate": value["rate"] * 1000 if value["rate"] is not None else None,
            "raw_close_today_rate": (
                value["close_today_rate"] * 1000 if value["close_today_rate"] is not None else None
            ),
            "raw_multiplier": value["multiplier"],
            "raw_fixed_per_lot": None if null_fixed else value["fixed_per_lot"],
            "raw_close_today_fixed_per_lot": (
                None if null_fixed else value["close_today_fixed_per_lot"]
            ),
            "rate_mapping": "native/1000",
            "fixed_fee_mapping": (
                "null-to-zero" if null_fixed or value["fixed_per_lot"] is None else "native"
            ),
            "close_today_fixed_fee_mapping": (
                "null-to-zero"
                if null_fixed or value["close_today_fixed_per_lot"] is None
                else "native"
            ),
        }
        for value in rows
    ]
    sample = _HistoricalSample.model_validate_json(
        json.dumps({"rows": rows, "provenance": provenance}), strict=True
    )
    record = publish_revision(
        sample,
        CAPABILITY,
        Window(start=DAY, end=DAY),
        tmp_path / "costs",
        receipt_name="receipt.json",
    )
    return tmp_path / "costs", record


def select(tmp_path, root, record):
    return select_preflight(
        [CELL],
        ["ifind_execution_costs"],
        {"ifind_execution_costs": legacy_registration("ifind_execution_costs")},
        work_dir=tmp_path / "work",
        revisions=(root,),
        expected_record=record,
    )


def test_real_cost_consumer_reads_all_components_and_explicit_zero(tmp_path):
    root, record = publish(tmp_path)

    provider_id, result = select(tmp_path, root, record)

    assert provider_id == "ifind_execution_costs"
    assert result.revisions[0].revision.record.revision_id == record.revision_id
    provenance = json.loads(result.revisions[0].revision.read_bytes("acquisition-provenance.json"))
    assert len(provenance) == 1
    assert provenance[0]["fixed_fee_mapping"] == "native"
    assert provenance[0]["close_today_fixed_fee_mapping"] == "native"
    cost = ExecutionCostInputs(result.revisions[0].revision).fee("IF2612.CFE", DAY, CLOCK)
    assert (
        cost.rate,
        cost.fixed_per_lot,
        cost.multiplier,
        cost.close_rate,
        cost.close_today_rate,
        cost.close_fixed_per_lot,
        cost.close_today_fixed_per_lot,
    ) == (0.000023, 0.0, 300.0, 0.000023, 0.00023, 0.0, 0.0)
    with pytest.raises(ValueError, match="missing or unavailable"):
        ExecutionCostInputs(result.revisions[0].revision).fee(
            "IF2612.CFE", DAY, CLOCK - timedelta(microseconds=1)
        )


def test_null_fixed_fee_revision_preserves_raw_provenance(tmp_path):
    root, record = publish(tmp_path, null_fixed=True)

    _, result = select(tmp_path, root, record)

    provenance = json.loads(result.revisions[0].revision.read_bytes("acquisition-provenance.json"))
    assert provenance[0]["raw_fixed_per_lot"] is None
    assert provenance[0]["raw_close_today_fixed_per_lot"] is None
    assert provenance[0]["fixed_fee_mapping"] == "null-to-zero"
    assert provenance[0]["close_today_fixed_fee_mapping"] == "null-to-zero"
    cost = ExecutionCostInputs(result.revisions[0].revision).fee("IF2612.CFE", DAY, CLOCK)
    assert cost.fixed_per_lot == cost.close_fixed_per_lot == 0.0
    assert cost.close_today_fixed_per_lot == 0.0


def test_close_fixed_fee_must_match_open_fixed_provenance(tmp_path):
    with pytest.raises(ValueError, match="close fixed fee"):
        publish(tmp_path, [row(close_fixed_per_lot=5.0)])


@pytest.mark.parametrize(
    "field",
    [
        "known_at",
        "rate",
        "fixed_per_lot",
        "multiplier",
        "close_rate",
        "close_today_rate",
        "close_fixed_per_lot",
        "close_today_fixed_per_lot",
    ],
)
def test_missing_required_cost_value_or_clock_fails_closed(tmp_path, field):
    with pytest.raises(ValueError):
        publish(tmp_path, [row(**{field: None})])


def test_coverage_gap_does_not_fallback(tmp_path):
    root, record = publish(tmp_path)

    with pytest.raises(ValueError, match="uncovered cells"):
        select_preflight(
            [CoverageCell("execution-costs", DAY + timedelta(days=1), None)],
            ["ifind_execution_costs"],
            {"ifind_execution_costs": legacy_registration("ifind_execution_costs")},
            work_dir=tmp_path / "work",
            revisions=(root,),
            expected_record=record,
        )


def test_replaced_payload_is_rejected(tmp_path):
    root, record = publish(tmp_path)
    path = root / "days" / f"{DAY.isoformat()}.json"
    path.write_text(json.dumps([row(rate=0.000024)]))

    with pytest.raises(RevisionVerificationError, match="size|digest"):
        admit_receipt_file(root, "receipt.json", record)


PREOPEN = datetime(2026, 12, 11, 1, tzinfo=UTC)


def source(tmp_path, **changes):
    return publish(
        tmp_path, [row(**({"known_at": PREOPEN.isoformat()} | changes))], null_fixed=True
    )


def _admit_rows(tmp_path, spec):
    from joseph_dal.row_registration import register_row_provider
    from joseph_dal.schemas import default_registry

    registration = register_row_provider(spec, registry=default_registry())
    _, result = select_preflight(
        [CELL],
        [spec.provider_id],
        {spec.provider_id: registration},
        work_dir=tmp_path / "work",
        cache_dir=tmp_path / "cache",
    )
    [scoped] = result.revisions
    revision = scoped.revision
    events = list(registration.provider.iter_events(revision, "execution-costs"))
    return revision, [row for _, _, row in events]


def test_published_fee_resolves_consumer_symbol(tmp_path):
    raw, pin = source(tmp_path)
    spec = daily_cost_rows({raw: pin}, trading_day=DAY, expected_products={"IF"})
    revision, rows = _admit_rows(tmp_path, spec)
    costs = ExecutionCostInputs(revision)
    fee = costs.fee("CFFEX.IF2612", DAY, PREOPEN)
    assert fee.rate == fee.close_rate == 0.000023
    assert fee.close_today_rate == 0.00023
    assert fee.fixed_per_lot == fee.close_fixed_per_lot == fee.close_today_fixed_per_lot == 0
    assert fee.multiplier == 300.0
    with pytest.raises(ValueError, match="missing or unavailable"):
        costs.fee("CFFEX.IF2612", DAY, PREOPEN - timedelta(microseconds=1))
    assert [r["provenance"]["acquisition"] for r in rows] == json.loads(
        (raw / "acquisition-provenance.json").read_bytes()
    )
    original = ExecutionCostInputs(admit_receipt_file(raw, "receipt.json", pin))
    assert original.fee("IF2612.CFE", DAY, PREOPEN).rate == fee.rate


def test_same_day_if_ic_fees_survive_admission(tmp_path):
    first, pin1 = source(tmp_path / "first")
    second, pin2 = source(
        tmp_path / "second", symbol="IC2612.CFE", multiplier=200.0, rate=0.00003, close_rate=0.00003
    )
    sources = {first: pin1, second: pin2}
    spec = daily_cost_rows(sources, trading_day=DAY, expected_products={"IC", "IF"})
    reversed_spec = daily_cost_rows(
        dict(reversed(sources.items())), trading_day=DAY, expected_products={"IF", "IC"}
    )
    assert reversed_spec.source == spec.source
    revision, rows = _admit_rows(tmp_path, spec)
    costs = ExecutionCostInputs(revision)
    assert costs.fee("CFFEX.IF2612", DAY, PREOPEN).multiplier == 300
    ic = costs.fee("CFFEX.IC2612", DAY, PREOPEN)
    assert ic.multiplier == 200 and ic.rate == 0.00003
    assert "execution-costs.json" not in {f.path for f in revision.record.files}
    lineage = [
        {
            "original": r["provenance"]["original"],
            "symbol_map": {r["provenance"]["acquisition"]["symbol"]: r["symbol"]},
        }
        for r in rows
    ]
    assert lineage == [
        {"original": revision_identity(pin2), "symbol_map": {"IC2612.CFE": "CFFEX.IC2612"}},
        {"original": revision_identity(pin1), "symbol_map": {"IF2612.CFE": "CFFEX.IF2612"}},
    ]


@pytest.mark.parametrize("products", [set(), {"IC"}, {"IF", "IC"}])
def test_daily_costs_require_exact_product_set(tmp_path, products):
    root = tmp_path / "daily"
    with pytest.raises(ValueError, match="products"):
        daily_cost_rows(dict([source(tmp_path)]), trading_day=DAY, expected_products=products)
    assert not root.exists()


def test_daily_costs_reject_collisions_replaced_pins_and_wrong_day(tmp_path):
    first, pin1 = source(tmp_path / "first")
    second, pin2 = source(tmp_path / "second", multiplier=500.0)
    root = tmp_path / "daily"
    with pytest.raises(ValueError, match="duplicate"):
        daily_cost_rows({first: pin1, second: pin2}, trading_day=DAY, expected_products={"IF"})
    with pytest.raises(RevisionVerificationError):
        daily_cost_rows({first: pin2}, trading_day=DAY, expected_products={"IF"})
    with pytest.raises(ValueError, match="day"):
        daily_cost_rows(
            {first: pin1}, trading_day=DAY + timedelta(days=1), expected_products={"IF"}
        )
    assert not root.exists()


def test_daily_costs_do_not_backdate_late_observations(tmp_path):
    root, record = publish(tmp_path)
    with pytest.raises(ValueError, match="pre-open"):
        daily_cost_rows({root: record}, trading_day=DAY, expected_products={"IF"})


@pytest.mark.parametrize(
    "changes",
    [
        {"rate": 0.0, "close_rate": 0.0},
        {"close_today_rate": 0.0},
        {"rate": None, "close_rate": None},
        {"close_today_rate": None},
        {"fixed_per_lot": -0.01},
        {"multiplier": 0.0},
        {"rate": float("inf")},
        {"close_rate": float("nan")},
    ],
)
def test_invalid_fee_pair_or_economics_rejected(tmp_path, changes):
    with pytest.raises(ValueError):
        publish(tmp_path, [row(**changes)], null_fixed=True)


def test_cost_factory_preflight_and_offline_replay(tmp_path, monkeypatch):
    from unittest.mock import Mock

    import joseph_api
    from joseph_dal.batch import discover_batch_providers
    from joseph_dal.schemas import default_registry
    from test_client_economics import CODES, economic_response

    from joseph_dal_ifind import capabilities, client, costs

    resolver = Mock()
    resolver.return_value.auth_source.as_dict.return_value = {
        "kind": "explicit",
        "path": None,
        "keys_present": [],
    }
    monkeypatch.setattr(joseph_api, "resolve_auth", resolver)
    settings = {
        "ifind_execution_costs": {
            "contracts_by_day": {DAY.isoformat(): list(CODES)},
            "historical_database": True,
        }
    }
    providers = discover_batch_providers(
        [capabilities],
        provider_ids={"ifind_execution_costs"},
        schemas=default_registry(),
        provider_settings=settings,
        controlled=True,
        explicit={},
    )
    reg = providers["ifind_execution_costs"]
    with pytest.raises(ValueError, match="unconfigured"):
        reg.provider.row_spec.fetch(
            {CoverageCell("execution-costs", DAY + timedelta(days=1), None)}
        )
    resolver.assert_not_called()

    def query(self, endpoint, payload):
        assert payload["codes"] == ",".join(CODES)
        return economic_response(fixed=None)

    monkeypatch.setattr(client.IfindClient, "_query", query)
    _, result = select_preflight(
        [CELL], list(providers), providers, work_dir=tmp_path / "work", cache_dir=tmp_path / "cache"
    )
    [scoped] = result.revisions
    revision = scoped.revision
    assert "execution-costs.json" not in {f.path for f in revision.record.files}
    events = list(reg.provider.iter_events(revision, CAPABILITY))
    assert len(events) == 2
    for _, _, item in events:
        evidence = item["provenance"]["acquisition"]
        assert evidence["raw_fixed_per_lot"] is None
        assert evidence["fixed_fee_mapping"] == "null-to-zero"
        assert evidence["observed_at"] != item["known_at"]
    resolver.assert_called_once_with(costs.AUTH, registry=None, explicit={}, controlled=True)
    resolver.reset_mock()
    providers = discover_batch_providers(
        [capabilities],
        provider_ids={"ifind_execution_costs"},
        schemas=default_registry(),
        provider_settings=settings,
    )
    _, replay = select_preflight(
        [CELL],
        list(providers),
        providers,
        work_dir=tmp_path / "replay",
        revisions=(next((tmp_path / "cache").rglob("receipt.json")).parent,),
        expected_record=revision.record,
    )
    resolver.assert_not_called()
    inputs = ExecutionCostInputs(replay.revisions[0].revision)
    for symbol in ("CFFEX.IF2612", "CFFEX.IF2701"):
        assert inputs.fee(symbol, DAY, PREOPEN).rate == 0.000023
        with pytest.raises(ValueError, match="unavailable"):
            inputs.fee(symbol, DAY, PREOPEN - timedelta(microseconds=1))


def test_unconfigured_cost_source_stops_before_credentials(monkeypatch):
    import joseph_api
    from joseph_dal.batch import discover_batch_providers
    from joseph_dal.exceptions import ProviderDiscoveryError
    from joseph_dal.schemas import default_registry

    from joseph_dal_ifind import capabilities

    monkeypatch.setattr(
        joseph_api, "resolve_auth", lambda *a, **kw: pytest.fail("credential access")
    )
    with pytest.raises(ProviderDiscoveryError, match="ifind_execution_costs.*contracts_by_day"):
        discover_batch_providers(
            [capabilities], provider_ids={"ifind_execution_costs"}, schemas=default_registry()
        )
