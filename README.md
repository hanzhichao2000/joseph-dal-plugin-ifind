# joseph-dal-ifind

iFinD provider plugin for the Joseph DAL row-provider contract. The plugin supplies
canonical rows, field clocks, units, mappings, missing diagnostics and source evidence
from vendor responses or explicitly authorized retained raw files. DAL owns revision
directories, partition manifests, receipts, expected records, lineage, version writes
and migration; this package does not publish, pin or replay revisions and registers no
legacy adapters.

## Scope

This package supports CFFEX futures inputs only (vendor `.CFE` contracts normalized to
the canonical exchange-qualified daily identity such as `CFFEX.IF2612`). DCE, SHFE,
CZCE, INE and GFEX commodity daily/contract inputs are not supported by this migration;
DCE/SHFE commodity daily connectivity is a separate component gap and affected commodity
strategies remain stopped here.

## Installation and credentials

Use the repository lock with `uv` and the environment's Python. A normal locked sync
does not update `uv.lock`:

```sh
uv lock --check
uv sync --locked --no-editable --extra dev --reinstall-package joseph-dal-ifind
```

Live providers declare the `ifind` credential `refresh_token` through DAL's
`AuthDeclaration` and resolve it lazily at fetch time through DAL's standard credential
sources. Credentials never belong in provider settings, and discovery with empty provider
settings performs no credential lookup and no network access. Settings-dependent fetches
validate their settings and demand before credential resolution.

## Provider inventory

Provider objects are exposed in `joseph_dal_ifind.providers.DAL_PROVIDERS` and through
matching `joseph_dal.providers` entry points that resolve the same objects. All use DAL
`RowProviderFactory`/`RowProviderSpec` discovery and canonical capability IDs from
`joseph_dal.capability_ids`.

| Provider ID | Capability | Transport | Optional settings |
| --- | --- | --- | --- |
| `ifind_calendar` | `trading-calendar` | live, file | `trusted_cffex_http`, `reuse_history_archive` |
| `ifind_contract_day` | `future-bar` | live, file | `contracts_by_day`, `historical_database` |
| `ifind_contract_catalog` | `future-contract-catalog` | live, file | `historical_database`, `trusted_cffex_http`, `reuse_history_archive` |
| `ifind_contract_observation` | `contract-observation` | live, file | `historical_database` |
| `ifind_execution_costs` | `execution-costs` | live, file | `contracts_by_day`, `historical_database` |
| `ifind_contract_bars` | `future-bar-minute` | live, file | `contracts_by_day`, `session_start`, `session_end`, `historical_database` |
| `ifind_index_bars` | `spot-bar-minute` | live, file | `session_start`, `session_end`, `historical_database` |
| `ifind_contract_authority` | `future-contract-authority` | file | none |
| `ifind_index_daily_bars` | `spot-bar` | live, file | none |
| `ifind_index_constituents` | `index-constituents` | live, file | `index_codes` |
| `ifind_member_positions` | `future-member-positions` | file | `paths`, `mapping`, `qualification_digest` |

Minute providers declare `supported_intervals=(5,)` and emit cells with an explicit
`interval=5`. Missing intervals are rejected by DAL's cell validation, and unsupported
intervals (for example 3 minutes) are rejected by DAL preflight before any fetch.

### Entry-point inventory

Kept row providers are the eleven IDs in the table above. The independent
`ifind_futures` universe-filter entry point is unchanged.

Dropped provider entry points: `ifind` (legacy DataProvider), `ifind_futures_replay`,
`ifind_index_constituents_live` and `ifind_stock_bars`. There is no replacement
stock-daily provider. The console script `joseph-ifind` was also removed. Plugin-side
pinned revision modules and legacy-adapter registration are absent; DAL owns revisions,
receipts and lineage.

### Settings contracts

Settings are JSON-friendly and optional during discovery. Source identity includes every
row-affecting setting, so different contract plans, session bounds or mappings do not share
revisions.

- `contracts_by_day`: object mapping canonical ISO dates to nonempty unique lists of
  CFFEX vendor contract codes, for example
  `{"2025-01-02": ["IF2501.CFE"]}`. Contract bars select the contracts whose product
  matches the requested product cell. Daily rows accept either a product-batch cell
  (`IF`) or a canonical physical cell (`CFFEX.IF2501`); raw vendor symbols such as
  `IF2501.CFE` are rejected as cell identities before credentials are resolved. An absent
  or empty plan is accepted at discovery and fails at fetch with a readable error naming
  `contracts_by_day`.
- `session_start` and `session_end`: whole-minute `HH:MM` or `HH:MM:SS` local times in
  `Asia/Shanghai` for minute bars. Defaults are `09:30` and `15:00`; both must align to the
  five-minute grid with start before end.
- `historical_database`: boolean selecting the vendor historical-database request mode and
  its declared clock convention where that mode is supported.
- `index_codes`: object mapping a requested snapshot cell symbol to a supported iFinD
  data-pool index code for constituent acquisition. Unmapped cells fail at fetch before
  credentials are resolved.
- `paths`, `mapping` and `qualification_digest`: retained local raw member-series response
  paths, a canonical ISO-date-to-physical-contract mapping (for example
  `{"2025-01-02": "IH2501"}`), and the independently verified qualification manifest
  digest. Member-position decoding reads only those retained files and never contacts the
  vendor.
- `trusted_cffex_http` and `reuse_history_archive`: explicit transport trust and optional
  in-memory monthly archive reuse for CFFEX calendar and catalog reads.

For example, a DAL source-data file can configure rows for offline or authorized acquisition:

```json
{"dal":{"providers":{
  "ifind_contract_day":{"contracts_by_day":{"2025-01-02":["IF2501.CFE"]},"historical_database":true},
  "ifind_execution_costs":{"contracts_by_day":{"2025-01-02":["IF2501.CFE"]},"historical_database":true},
  "ifind_contract_bars":{"contracts_by_day":{"2025-01-02":["IF2501.CFE"]},"session_start":"09:30","session_end":"15:00"},
  "ifind_index_bars":{"session_start":"09:30","session_end":"15:00"},
  "ifind_index_constituents":{"index_codes":{"000016.SH":"000016.SH"}},
  "ifind_member_positions":{"paths":["retained/member.json"],"mapping":{"2025-01-02":"IH2501"},"qualification_digest":"0000000000000000000000000000000000000000000000000000000000000000"}
}}}
```

DAL ingest publishes the provider's rows through its standard layout:

```sh
joseph-dal ingest --provider ifind_execution_costs --capability execution-costs \
  --source-data source.json --cells '[{"day":"2025-01-02","symbol":null}]'
```

Minute cells require the explicit interval:
`'[{"day":"2025-01-02","symbol":"IF","interval":5}]'` for contract bars or
`'[{"day":"2025-01-02","symbol":"000300.SH","interval":5}]'` for index bars.

## Row semantics

- `future-bar`: daily rows carry the canonical exchange-qualified contract symbol
  (`CFFEX.IF2612`), product (`IF`), OHLC, volume, open interest, settlement, lifecycle
  dates, multiplier and optional margin rate. A product-batch cell (`IF`) returns rows
  for every configured contract of that product/day, with a `subject` marker equal to
  the product and `row.symbol` set to the canonical physical identity; multiple rows per
  product cell are supported by DAL row storage. A canonical physical cell
  (`CFFEX.IF2612`) returns exactly one row with `row.symbol == cell.symbol` and no
  product-batch marker. Raw vendor symbols (`IF2612.CFE`) are not accepted as demand
  identities. Turnover is probed separately: a positive vendor amount is
  `vendor_reported`; an absent amount is estimated only from volume, multiplier and
  typical price with explicit estimator metadata, otherwise named in `missing`.
  Historical-database mode uses the declared post-EOD convention; live mode uses the
  local acquisition clock.
- `future-contract-catalog`: rows carry product (`CFFEX.IF`), canonical physical
  `symbol` (`CFFEX.IF2612`) and lifecycle dates with independent field clocks. The
  canonical row symbol lets DAL catalog-to-future-bar and catalog-to-contract-observation
  admission project directly to canonical physical cells. A complete empty product cell is
  attested as covered-empty rather than missing.
- `contract-observation`: cells require the canonical physical identity (`CFFEX.IF2612`);
  raw vendor `.CFE` cells are rejected before credentials. The provider maps the canonical
  cell to the vendor contract only for the internal vendor call, verifies returned
  contract/day identity, and emits `open_interest`, `volume` and `close` with source field
  clocks and canonical `symbol`; missing values fail closed.
- `execution-costs`: rows carry fee components, raw acquisition provenance and either the
  observed clock or the historical effective-day pre-open convention. Rows are compatible
  with DAL `ExecutionCostInputs`.
- `future-bar-minute`: rows carry bar-end `bar_timestamp`, `instrument` and OHLCV for the
  product cell at explicit interval 5.
- `spot-bar-minute`: index rows use exchange-qualified index symbols as both cell and
  instrument identity, with explicit interval 5 and `asset_type="INDEX"`,
  `tradable=False`. They are distinct from tradable spot identities.
- `spot-bar`: daily index observations keep exchange-qualified index identity,
  `asset_type="INDEX"`, `tradable=False`, `price_basis="ifind-CPS-1"`, an acquisition-time
  clock and named missing diagnostics for absent corporate-action/adjustment fields.
- `index-constituents`: snapshot cells use the day and canonical index identity. Raw
  observations retain `membership.complete=False` and `membership.known_at=None`; `weights`
  is named in `missing`, and the row clock is the local acquisition time. No historical
  availability or completeness is invented.
- `future-member-positions`: snapshot cells use the trading date and canonical physical
  contract identity. Retained series decode long/short sides without fill or derived ranks;
  absent report/availability fields remain named missing diagnostics.
- `trading-calendar`: day cells without symbols carry the trading flag and the previous
  session post-EOD convention clock.

No synthetic fallback is produced when vendor data, retained evidence or a supported
setting is absent.

## Contract authority

`ifind_contract_authority` is a minimal file-only provider declaring canonical
`future-contract-authority` with source `ifind-contract-authority`. It performs no
publication and supplies no revision writer. DAL `resolve_authority` verifies the existing
DAL-format authority receipt and `lineage.json` before admission; matching
source/receipt/lineage passes, while mismatched source, capability or lineage fails.

Ordinary non-published row reads remain accepted with no authority when DAL rules do
not require one. When DAL admission explicitly requires authority (for example
`authority_binding="futures"` or an index instrument context), a missing authority source
is rejected, while a matching DAL-format authority source passes and source/capability/
lineage mismatches fail.

DAL currently exposes `authority_lineage` and `publish_revision` primitives but no
standard authority publication or host path driven by a provider. Consequently,
authority-bound strategy use remains dependent on a DAL-created authority revision and is
blocked on a DAL-owned authority publication path; this plugin does not create or
reverse-decode revisions and makes no business acceptance claim for those strategies.

## Development checks

```sh
.venv/bin/ruff check src tests
.venv/bin/ruff format --check src tests
.venv/bin/pytest -q
```

Tests use fake clients, monkeypatched vendor queries and synthetic fixtures; they make no
live vendor calls and write caches/temporary files under the caller's configured workspace.
