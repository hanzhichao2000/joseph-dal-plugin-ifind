"""Receipt-bound iFinD capabilities; unsupported evidence is never invented."""

import json
from datetime import UTC, date, datetime, timedelta

from joseph_dal import CapabilityDeclaration, Window, locate
from joseph_dal.coverage import Coverage, CoverageCell
from joseph_dal.republication import publish_files, revision_identity

from .contract_day import CONTRACT_DAY, CONTRACT_DAY_SCHEMA, ContractDaySample
from .model import SOURCE

_FIELDS = ("open_interest", "volume", "close")


class _FileProvider:
    transports = ("file",)
    published_only = True
    replay_policy = "never_replay_dispatched"
    locate = staticmethod(locate)

    def export(self, capability, window, out_dir):
        raise NotImplementedError("published-only provider cannot acquire data")

    @classmethod
    def compatible(cls, revision):
        record = revision.record
        return (record.capability_id, record.schema_version, record.source) == (
            cls.capability,
            cls.schema,
            cls.source,
        )

    @classmethod
    def closed_week_before_for_revision(cls, revision):
        if not cls.compatible(revision) or revision.record.window is None:
            raise ValueError("incompatible revision")
        metadata = json.loads(revision.read_bytes("publication.json"))
        if metadata["closed_through"] != revision.record.window.end.isoformat():
            raise ValueError("invalid publication boundary")
        return revision.record.window.end + timedelta(days=1)


class ExecutionCostProvider(_FileProvider):
    provider_id = "ifind_execution_costs"
    capability = "execution-costs"
    schema = "1"
    source = "ifind-execution-costs-window"
    supported = False
    capabilities = (
        CapabilityDeclaration(
            capability_id=capability, schema_version=schema, source=source, history_mode="by_date"
        ),
    )

    @classmethod
    def coverage(cls, revision):
        return Coverage(cls.source, cls.schema, frozenset(), False)

    @classmethod
    def iter_events(cls, revision, capability):
        raise ValueError("iFinD execution costs unsupported: fee mapping and clocks unavailable")

    @classmethod
    def iter_events_scoped(cls, revision, capability, *, cells):
        return cls.iter_events(revision, capability)


class ContractCatalogProvider(_FileProvider):
    provider_id = "ifind_contract_catalog"
    capability = "contract-catalog"
    schema = "ifind-contract-catalog-1"
    source = "ifind-contract-catalog-window"
    supported = False
    capabilities = (
        CapabilityDeclaration(
            capability_id=capability, schema_version=schema, source=source, history_mode="by_date"
        ),
    )

    @classmethod
    def coverage(cls, revision):
        return Coverage(cls.source, cls.schema, frozenset(), False)

    @classmethod
    def iter_events(cls, revision, capability):
        raise ValueError("iFinD catalog unsupported: complete universe and clocks unavailable")

    @classmethod
    def iter_events_scoped(cls, revision, capability, *, cells):
        return cls.iter_events(revision, capability)


class ContractObservationProvider(_FileProvider):
    provider_id = "ifind_contract_observation"
    capability = "contract-observation"
    schema = "ifind-contract-observation-1"
    source = "ifind-contract-observation-window"
    supported = True
    capabilities = (
        CapabilityDeclaration(
            capability_id=capability, schema_version=schema, source=source, history_mode="by_date"
        ),
    )

    @classmethod
    def coverage(cls, revision):
        if not cls.compatible(revision) or revision.record.window is None:
            raise ValueError("incompatible observation revision")
        index = json.loads(revision.read_bytes("coverage.json"))
        cells = frozenset(
            CoverageCell(cls.capability, date.fromisoformat(day), symbol)
            for day, symbol in index["cells"]
        )
        paths = {item.path for item in revision.record.files}
        window = revision.record.window
        if len(cells) != len(index["cells"]) or any(
            not isinstance(cell.symbol, str)
            or not cell.symbol
            or not window.start <= cell.day <= window.end
            or f"days/{cell.day.isoformat()}.json" not in paths
            for cell in cells
        ):
            raise ValueError("invalid observation coverage")
        return Coverage(cls.source, cls.schema, cells, True)

    @classmethod
    def iter_events(cls, revision, capability):
        return cls.iter_events_scoped(revision, capability, cells=cls.coverage(revision).cells)

    @classmethod
    def iter_events_scoped(cls, revision, capability, *, cells):
        if capability != cls.capability or not cls.compatible(revision):
            raise ValueError("unsupported capability")
        covered = cls.coverage(revision).cells
        cells = frozenset(cells)
        if not cells <= covered:
            raise ValueError("uncovered observation cells")
        for day in sorted({cell.day for cell in cells}):
            for row in json.loads(revision.read_bytes(f"days/{day.isoformat()}.json")):
                cell = CoverageCell(cls.capability, day, row["symbol"])
                if cell not in cells:
                    continue
                for name in _FIELDS:
                    clock = datetime.fromisoformat(row[name]["known_at"])
                    if clock.utcoffset() is None or row[name]["value"] is None:
                        raise ValueError("invalid observation visibility")
                    row[name]["known_at"] = clock
                yield cell, max(row[name]["known_at"] for name in _FIELDS).astimezone(UTC), row


DAL_PROVIDERS = {
    ExecutionCostProvider.provider_id: ExecutionCostProvider,
    ContractCatalogProvider.provider_id: ContractCatalogProvider,
    ContractObservationProvider.provider_id: ContractObservationProvider,
}


def publish_observation(source, destination):
    record = source.record
    if (record.capability_id, record.schema_version, record.source) != (
        CONTRACT_DAY,
        CONTRACT_DAY_SCHEMA,
        SOURCE,
    ):
        raise ValueError("unexpected source revision")
    sample = ContractDaySample.model_validate_json(source.read_bytes("data.json"), strict=True)
    row = sample.rows[0]
    if record.window is None or (record.window.start, record.window.end) != (row.day, row.day):
        raise ValueError("source window mismatch")
    if any(getattr(row, name) is None or row.availability[name] is None for name in _FIELDS):
        raise ValueError("observation requires values and source visibility clocks")
    encode = lambda obj: json.dumps(
        obj, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()
    result = {"symbol": row.symbol, "trading_date": row.day.isoformat()}
    result.update(
        {
            name: {"value": getattr(row, name), "known_at": row.availability[name].isoformat()}
            for name in _FIELDS
        }
    )
    cls = ContractObservationProvider
    return publish_files(
        source,
        cls.capability,
        Window(start=row.day, end=row.day),
        destination,
        payload={"data.json": "source/data.json"},
        metadata={
            f"days/{row.day.isoformat()}.json": encode([result]),
            "coverage.json": encode({"cells": [[row.day.isoformat(), row.symbol]]}),
            "publication.json": encode(
                {"closed_through": row.day.isoformat(), "source": revision_identity(record)}
            ),
        },
        source_name=cls.source,
        schema_version=cls.schema,
        receipt_name="receipt.json",
    )
