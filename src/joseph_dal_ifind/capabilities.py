"""Receipt-bound iFinD capabilities; unsupported evidence is never invented."""

import json
from datetime import UTC, date, datetime, timedelta

from joseph_dal import CapabilityDeclaration, Window, locate
from joseph_dal.coverage import CatalogCompleteness, Coverage, CoverageCell
from joseph_dal.republication import publish_files, revision_identity

from .authority import CAPABILITY as AUTHORITY_CAPABILITY
from .authority import SCHEMA as AUTHORITY_SCHEMA
from .authority import SOURCE as AUTHORITY_SOURCE
from .authority import validate_lineage_payload
from .calendar import CAPABILITY as CALENDAR_CAPABILITY
from .calendar import SCHEMA as CALENDAR_SCHEMA
from .calendar import SOURCE as CALENDAR_SOURCE
from .calendar import CalendarArchive, CalendarRow, CalendarSample
from .catalog import CatalogEnumeration
from .contract_day import (
    CONTRACT_DAY,
    CONTRACT_DAY_SCHEMA,
    ContractDaySample,
    contract_product,
    post_eod_clock,
)
from .model import CONTRACT_BARS, INDEX_BARS, SCHEMAS, SOURCE, Bars, IndexBars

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


def _normalized_symbol(contract: str) -> str:
    return f"CFFEX.{contract.removesuffix('.CFE')}"


class ContractBarProvider(_FileProvider):
    provider_id = "ifind_contract_bars"
    capability = CONTRACT_BARS
    schema = SCHEMAS[CONTRACT_BARS]
    source = SOURCE
    supported = True
    capabilities = (
        CapabilityDeclaration(
            capability_id=capability,
            schema_version=schema,
            source=source,
            history_mode="by_date",
        ),
    )

    @classmethod
    def closed_week_before_for_revision(cls, revision):
        if not cls.compatible(revision) or revision.record.window is None:
            raise ValueError("incompatible bar revision")
        return revision.record.window.end + timedelta(days=1)

    @classmethod
    def _sample(cls, revision):
        if not cls.compatible(revision):
            raise ValueError("incompatible bar revision")
        return Bars.model_validate_json(revision.read_bytes("data.json"), strict=True)

    @classmethod
    def coverage(cls, revision):
        sample = cls._sample(revision)
        if sample.availability_convention != ("historical-viewpoint-bar-end-not-real-time-arrival"):
            raise ValueError("bar availability convention is not declared")
        cell = CoverageCell(cls.capability, sample.trade_date, contract_product(sample.contract))
        return Coverage(cls.source, cls.schema, frozenset({cell}), True)

    @classmethod
    def iter_events(cls, revision, capability):
        return cls.iter_events_scoped(revision, capability, cells=cls.coverage(revision).cells)

    @classmethod
    def iter_events_scoped(cls, revision, capability, *, cells):
        if capability != cls.capability:
            raise ValueError("unsupported capability")
        sample = cls._sample(revision)
        if sample.availability_convention != ("historical-viewpoint-bar-end-not-real-time-arrival"):
            raise ValueError("bar availability convention is not declared")
        covered = cls.coverage(revision).cells
        cells = frozenset(cells)
        if not cells <= covered:
            raise ValueError("uncovered bar cells")
        product = contract_product(sample.contract)
        cell = CoverageCell(cls.capability, sample.trade_date, product)
        if cell not in cells:
            return
        for bar in sample.rows:
            yield (
                cell,
                bar.timestamp.astimezone(UTC),
                {
                    "day": sample.trade_date.isoformat(),
                    "subject": product,
                    "symbol": _normalized_symbol(sample.contract),
                    "timestamp": bar.timestamp.astimezone(UTC).isoformat(),
                    "known_at": bar.timestamp.astimezone(UTC).isoformat(),
                    "observed_at": (
                        sample.observed_at.isoformat() if sample.observed_at is not None else None
                    ),
                    "availability_convention": sample.availability_convention,
                    "open": bar.open,
                    "high": bar.high,
                    "low": bar.low,
                    "close": bar.close,
                    "volume": bar.volume,
                },
            )


class IndexBarProvider(_FileProvider):
    provider_id = "ifind_index_bars"
    capability = INDEX_BARS
    schema = SCHEMAS[INDEX_BARS]
    source = SOURCE
    supported = True
    capabilities = (
        CapabilityDeclaration(
            capability_id=capability,
            schema_version=schema,
            source=source,
            history_mode="by_date",
        ),
    )

    @classmethod
    def closed_week_before_for_revision(cls, revision):
        if not cls.compatible(revision) or revision.record.window is None:
            raise ValueError("incompatible index-bar revision")
        return revision.record.window.end + timedelta(days=1)

    @classmethod
    def _sample(cls, revision):
        if not cls.compatible(revision):
            raise ValueError("incompatible index-bar revision")
        return IndexBars.model_validate_json(revision.read_bytes("data.json"), strict=True)

    @classmethod
    def coverage(cls, revision):
        sample = cls._sample(revision)
        if sample.availability_convention != ("historical-viewpoint-bar-end-not-real-time-arrival"):
            raise ValueError("index-bar availability convention is not declared")
        cell = CoverageCell(cls.capability, sample.trade_date, sample.product)
        return Coverage(cls.source, cls.schema, frozenset({cell}), True)

    @classmethod
    def iter_events(cls, revision, capability):
        return cls.iter_events_scoped(revision, capability, cells=cls.coverage(revision).cells)

    @classmethod
    def iter_events_scoped(cls, revision, capability, *, cells):
        if capability != cls.capability:
            raise ValueError("unsupported capability")
        sample = cls._sample(revision)
        if sample.availability_convention != ("historical-viewpoint-bar-end-not-real-time-arrival"):
            raise ValueError("index-bar availability convention is not declared")
        covered = cls.coverage(revision).cells
        cells = frozenset(cells)
        if not cells <= covered:
            raise ValueError("uncovered index-bar cells")
        cell = CoverageCell(cls.capability, sample.trade_date, sample.product)
        if cell not in cells:
            return
        for bar in sample.rows:
            yield (
                cell,
                bar.timestamp.astimezone(UTC),
                {
                    "day": sample.trade_date.isoformat(),
                    "subject": sample.product,
                    "symbol": sample.index,
                    "timestamp": bar.timestamp.astimezone(UTC).isoformat(),
                    "known_at": bar.timestamp.astimezone(UTC).isoformat(),
                    "observed_at": (
                        sample.observed_at.isoformat() if sample.observed_at is not None else None
                    ),
                    "availability_convention": sample.availability_convention,
                    "open": bar.open,
                    "high": bar.high,
                    "low": bar.low,
                    "close": bar.close,
                    "volume": bar.volume,
                },
            )


class ContractDayProvider(_FileProvider):
    provider_id = "ifind_contract_day"
    capability = CONTRACT_DAY
    schema = CONTRACT_DAY_SCHEMA
    source = SOURCE
    supported = True
    capabilities = (
        CapabilityDeclaration(
            capability_id=capability,
            schema_version=schema,
            source=source,
            history_mode="by_date",
        ),
    )

    @classmethod
    def closed_week_before_for_revision(cls, revision):
        if not cls.compatible(revision) or revision.record.window is None:
            raise ValueError("incompatible contract-day revision")
        return revision.record.window.end + timedelta(days=1)

    @classmethod
    def _sample(cls, revision):
        if not cls.compatible(revision):
            raise ValueError("incompatible contract-day revision")
        return ContractDaySample.model_validate_json(revision.read_bytes("data.json"), strict=True)

    @classmethod
    def _empty_metadata(cls, revision):
        paths = {item.path for item in revision.record.files}
        if "empty.json" not in paths:
            return None
        if "data.json" in paths:
            raise ValueError("empty contract-day cannot also carry rows")
        metadata = json.loads(revision.read_bytes("empty.json"))
        identity = metadata["source"]
        identity_keys = {
            "capability_id",
            "schema_version",
            "source",
            "revision_id",
            "content_digest",
            "record_digest",
        }
        if (
            not isinstance(identity, dict)
            or set(identity) != identity_keys
            or any(not isinstance(value, str) or not value for value in identity.values())
            or identity["capability_id"] != "contract-catalog"
            or identity["source"] != "ifind-contract-catalog-window"
            or metadata["day"] != revision.record.window.start.isoformat()
            or metadata["day"] != revision.record.window.end.isoformat()
            or metadata["reason"] != "no-listed-contract-in-official-enumeration"
            or datetime.fromisoformat(metadata["known_at"]).utcoffset() is None
        ):
            raise ValueError("invalid empty contract-day evidence")
        return metadata

    @classmethod
    def coverage(cls, revision):
        empty = cls._empty_metadata(revision)
        if empty is not None:
            cell = CoverageCell(
                cls.capability,
                date.fromisoformat(empty["day"]),
                empty["product"].removeprefix("CFFEX."),
            )
            return Coverage(cls.source, cls.schema, frozenset({cell}), True)
        sample = cls._sample(revision)
        row = sample.rows[0]
        cell = CoverageCell(cls.capability, row.day, row.product)
        return Coverage(cls.source, cls.schema, frozenset({cell}), True)

    @classmethod
    def iter_events(cls, revision, capability):
        return cls.iter_events_scoped(revision, capability, cells=cls.coverage(revision).cells)

    @classmethod
    def iter_events_scoped(cls, revision, capability, *, cells):
        if capability != cls.capability:
            raise ValueError("unsupported capability")
        if cls._empty_metadata(revision) is not None:
            return iter(())
        sample = cls._sample(revision)
        row = sample.rows[0]
        product = row.product
        cell = CoverageCell(cls.capability, row.day, product)
        cells = frozenset(cells)
        if cell not in cells:
            return
        if sample.availability_convention is not None:
            if sample.availability_convention != "database-post-eod-not-real-time-arrival":
                raise ValueError("unsupported contract-day availability convention")
            clock = post_eod_clock(row.day)
            for name in row.active_fields():
                value = row.availability[name]
                if getattr(row, name) is not None and (value is None or value < clock):
                    raise ValueError(
                        f"contract-day {name} availability must be at or after {clock.isoformat()}; "
                        f"got {value.isoformat() if value is not None else value}"
                    )
        clocks = [value for value in row.availability.values() if value is not None]
        if not clocks:
            raise ValueError("contract-day visibility is unavailable")
        timestamp = max(clocks)
        result = {
            "day": row.day.isoformat(),
            "subject": product,
            "product": product,
            "symbol": _normalized_symbol(row.symbol),
            "timestamp": timestamp.isoformat(),
            "known_at": timestamp.isoformat(),
            "observed_at": (
                sample.observed_at.isoformat() if sample.observed_at is not None else None
            ),
            "availability": {
                name: value.isoformat() if value is not None else None
                for name, value in row.availability.items()
            },
            "provenance": {
                name: value.model_dump(mode="json") for name, value in row.provenance.items()
            },
            "missing": dict(row.missing),
        }
        for name in row.active_fields():
            value = getattr(row, name)
            result[name] = value.isoformat() if isinstance(value, date) else value
        yield cell, timestamp.astimezone(UTC), result


class ContractAuthorityProvider(_FileProvider):
    provider_id = "ifind_contract_authority"
    capability = AUTHORITY_CAPABILITY
    schema = AUTHORITY_SCHEMA
    source = AUTHORITY_SOURCE
    supported = True
    capabilities = (
        CapabilityDeclaration(
            capability_id=capability,
            schema_version=schema,
            source=source,
            history_mode="by_date",
        ),
    )

    @classmethod
    def closed_week_before_for_revision(cls, revision):
        cls.coverage(revision)
        return revision.record.window.end + timedelta(days=1)

    @classmethod
    def coverage(cls, revision):
        if not cls.compatible(revision) or revision.record.window is None:
            raise ValueError("incompatible contract-authority revision")
        validate_lineage_payload(revision.read_bytes("lineage.json"))
        metadata = json.loads(revision.read_bytes("authority-window.json"))
        start, end = (date.fromisoformat(metadata[key]) for key in ("start", "end"))
        window = revision.record.window
        if (start, end) != (window.start, window.end):
            raise ValueError("authority coverage disagrees with revision window")
        days = [date.fromisoformat(day) for day in metadata["days"]]
        if not days or len(set(days)) != len(days) or any(not start <= day <= end for day in days):
            raise ValueError("invalid authority coverage")
        if min(days) != start or max(days) != end:
            raise ValueError("authority window endpoints differ from its days")
        return Coverage(
            cls.source,
            cls.schema,
            frozenset(CoverageCell(cls.capability, day, None) for day in days),
            True,
        )

    @classmethod
    def iter_events(cls, revision, capability):
        if capability != cls.capability or not cls.compatible(revision):
            raise ValueError("unsupported authority capability")
        return iter(())


class CalendarProvider(_FileProvider):
    provider_id = "ifind_calendar"
    capability = CALENDAR_CAPABILITY
    schema = CALENDAR_SCHEMA
    source = CALENDAR_SOURCE
    supported = True
    capabilities = (
        CapabilityDeclaration(
            capability_id=capability,
            schema_version=schema,
            source=source,
            history_mode="by_date",
        ),
    )

    @classmethod
    def _sample(cls, revision):
        if not cls.compatible(revision):
            raise ValueError("incompatible calendar revision")
        publication = json.loads(revision.read_bytes("publication.json"))
        return CalendarSample(
            rows=tuple(
                CalendarRow.model_validate(row)
                for row in json.loads(revision.read_bytes("calendar.json"))
            ),
            archives=tuple(
                CalendarArchive.model_validate(
                    {
                        **item,
                        "zip_bytes": revision.read_bytes(
                            f"archives/{date.fromisoformat(item['month']):%Y%m}.zip"
                        ),
                    }
                )
                for item in json.loads(revision.read_bytes("archives.json"))
            ),
            observed_at=publication["observed_at"],
            availability_convention=publication["availability_convention"],
        )

    @classmethod
    def coverage(cls, revision):
        rows = cls._sample(revision).rows
        cells = frozenset(CoverageCell(cls.capability, row.day, None) for row in rows)
        if len(cells) != len(rows):
            raise ValueError("duplicate calendar day")
        return Coverage(cls.source, cls.schema, cells, True)

    @classmethod
    def iter_events(cls, revision, capability):
        if capability != cls.capability:
            raise ValueError("unsupported capability")
        sample = cls._sample(revision)
        for row in sample.rows:
            yield (
                CoverageCell(cls.capability, row.day, None),
                row.timestamp.astimezone(UTC),
                {
                    **row.model_dump(mode="json"),
                    "observed_at": sample.observed_at.isoformat(),
                    "availability_convention": sample.availability_convention,
                },
            )


class ExecutionCostProvider(_FileProvider):
    provider_id = "ifind_execution_costs"
    capability = "execution-costs"
    schema = "1"
    source = "ifind-execution-costs-window"
    supported = True
    capabilities = (
        CapabilityDeclaration(
            capability_id=capability, schema_version=schema, source=source, history_mode="by_date"
        ),
    )

    @classmethod
    def coverage(cls, revision):
        if not cls.compatible(revision) or revision.record.window is None:
            raise ValueError("incompatible cost revision")
        data = json.loads(revision.read_bytes("coverage.json"))
        cells = frozenset(
            CoverageCell(cls.capability, date.fromisoformat(day), None) for day in data["days"]
        )
        window = revision.record.window
        paths = {item.path for item in revision.record.files}
        if (
            len(cells) != len(data["days"])
            or "execution-costs.json" not in paths
            or "acquisition-provenance.json" not in paths
            or any(
                not window.start <= cell.day <= window.end
                or f"days/{cell.day.isoformat()}.json" not in paths
                for cell in cells
            )
        ):
            raise ValueError("invalid cost coverage")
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
            raise ValueError("uncovered cost cells")
        for day in sorted({cell.day for cell in cells}):
            cell = CoverageCell(cls.capability, day, None)
            for row in json.loads(revision.read_bytes(f"days/{day.isoformat()}.json")):
                clock = datetime.fromisoformat(row["known_at"])
                if clock.utcoffset() is None:
                    raise ValueError("invalid cost visibility")
                yield cell, clock.astimezone(UTC), row


class ContractCatalogProvider(_FileProvider):
    provider_id = "ifind_contract_catalog"
    capability = "contract-catalog"
    schema = "ifind-contract-catalog-1"
    source = "ifind-contract-catalog-window"
    supported = True
    capabilities = (
        CapabilityDeclaration(
            capability_id=capability, schema_version=schema, source=source, history_mode="by_date"
        ),
    )

    @classmethod
    def coverage(cls, revision):
        if not cls.compatible(revision) or revision.record.window is None:
            raise ValueError("incompatible catalog revision")
        data = json.loads(revision.read_bytes("coverage.json"))
        evidence = tuple(
            CatalogCompleteness(
                CoverageCell(cls.capability, date.fromisoformat(item["day"]), item["product"]),
                revision.record.revision_id,
                revision.record.content_digest,
                datetime.fromisoformat(item["known_at"]),
            )
            for item in data["completeness"]
        )
        window = revision.record.window
        paths = {item.path for item in revision.record.files}
        enumerations = json.loads(revision.read_bytes("enumeration.json"))
        enumerated_cells = set()
        for item in enumerations:
            enumeration = CatalogEnumeration(
                source=item["source"],
                day=item["day"],
                product=item["product"],
                source_modified_at=item["source_modified_at"],
                observed_at=item["observed_at"],
                document=revision.read_bytes(item["path"]).decode(
                    item.get("document_encoding", "utf-8")
                ),
                content_length=item["content_length"],
                transport_security=item["transport_security"],
                document_format=item.get("document_format", "current-quote"),
                document_encoding=item.get("document_encoding", "utf-8"),
                archive_url=item.get("archive_url"),
                archive_sha256=item.get("archive_sha256"),
                csv_name=item.get("csv_name"),
            )
            if (
                item["path"] not in paths
                or enumeration.content_digest != item["content_digest"]
                or enumeration.contracts != tuple(item["contracts"])
            ):
                raise ValueError("invalid catalog enumeration evidence")
            enumerated_cells.add((enumeration.day, enumeration.product))
        if (
            enumerated_cells != {(item.cell.day, item.cell.symbol) for item in evidence}
            or len({item.cell for item in evidence}) != len(evidence)
            or any(
                item.cell.day is None
                or item.known_at.utcoffset() is None
                or not window.start <= item.cell.day <= window.end
                or f"days/{item.cell.day.isoformat()}.json" not in paths
                for item in evidence
            )
        ):
            raise ValueError("invalid catalog coverage")
        return Coverage(
            cls.source,
            cls.schema,
            frozenset(item.cell for item in evidence),
            True,
            complete=True,
            catalog_completeness=evidence,
        )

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
            raise ValueError("uncovered catalog cells")
        events = []
        for day in sorted({cell.day for cell in cells}):
            for row in json.loads(revision.read_bytes(f"days/{day.isoformat()}.json")):
                cell = CoverageCell(cls.capability, day, row["product"])
                if cell not in cells:
                    continue
                row["listing_date"] = date.fromisoformat(row["listing_date"])
                row["maturity_date"] = date.fromisoformat(row["maturity_date"])
                row["known_at"] = datetime.fromisoformat(row["known_at"])
                row["field_known_at"] = {
                    key: datetime.fromisoformat(value)
                    for key, value in row["field_known_at"].items()
                }
                if row["known_at"].utcoffset() is None or any(
                    value.utcoffset() is None for value in row["field_known_at"].values()
                ):
                    raise ValueError("invalid catalog visibility")
                events.append((row["known_at"], cell, row))
        events.sort(key=lambda item: (item[0], item[1].day, item[1].symbol, item[2]["symbol"]))
        for clock, cell, row in events:
            yield cell, clock.astimezone(UTC), row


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
    ContractAuthorityProvider.provider_id: ContractAuthorityProvider,
    CalendarProvider.provider_id: CalendarProvider,
    ContractBarProvider.provider_id: ContractBarProvider,
    IndexBarProvider.provider_id: IndexBarProvider,
    ContractDayProvider.provider_id: ContractDayProvider,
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
