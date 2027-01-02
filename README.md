# joseph-dal-ifind

iFinD provider plugin for the Joseph DAL row-provider contract. The plugin supplies
canonical rows, field clocks, units, mappings, missing diagnostics and source evidence
from vendor responses or explicitly authorized retained raw files. DAL owns revision
directories, partition manifests, receipts, expected records, lineage, version writes
and migration; this package does not publish, pin or replay revisions and registers no
legacy adapters.

## BREAKING — daily and catalog entry points serve the V2 schemas

`ifind_contract_day` and `ifind_contract_catalog` now resolve to the `futures_v2`
factories (`joseph_dal_ifind.futures_v2.DAL_PROVIDERS`). `future-bar` rows follow the
v2 schema: no `multiplier`, `listing_date`, `maturity_date` or margin rates — take
`multiplier`/`tick_size` and the listing dates from the v2 `future-contract-catalog`,
and rates and directional margins from `execution-terms`. The catalog factory requires
pinned tick evidence (`tick_path`, `tick_sha256`). `ifind_contract_observation` is
removed; V2 has no `contract-observation` capability. The CFFEX daily and catalog factories reject commodity cells before any vendor call with "commodity acquisition
is not available on the V2 path (CFFEX only); use the originally locked plugin version
for the previous behavior". V2 commodity scope uses separate provider IDs
(`ifind_commodity_contract_catalog` and `ifind_commodity_contract_day`, below) rather
than the retired `source="ifind_sector"` catalog mode, which remains retired. Installations that still
need the previous commodity, sector-catalog or observation rows stay on their locked
plugin version. Sections below that describe those paths are historical.

## Scope

Production DAL acquisition on this line serves CFFEX futures inputs through the V2
schemas: `future-bar` (daily bars without multiplier, lifecycle dates or margin rates),
`future-contract-catalog` (with `multiplier` from the vendor and `tick_size` from pinned tick evidence)
and `execution-terms`. For execution terms, a bound physical symbol only needs a
round trip through the iFinD code mapping. No sector block is required.
On `ifind_contract_day` and `ifind_contract_catalog`, commodity
cells, the iFinD sector catalog mode and `contract-observation` remain rejected; see the
BREAKING note above. The separate V2 commodity providers below cover non-CFFEX daily
and catalog reads under their own contracts. Installations that still need the legacy
commodity slice, sector catalog or observation rows stay on their locked plugin
version. INE supports bound execution terms but has no enabled sector products. GFEX
is unregistered (no `GFE` suffix): `.GFE` codes are rejected as an unregistered suffix.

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

The client caches one access token per instance. When the vendor rejects it (HTTP 401 or
provider status `-1302`), the client refreshes the token once and resends the request
once; a second rejection raises `IfindAuthError`. A request that times out (20 s) is
retried up to two more times with a short backoff and then raises `IfindTimeout`; other
transport failures are not retried and raise `IfindError`. Both errors subclass
`IfindError`, their messages never include tokens, and retries apply per request only.

## Provider inventory

Provider objects are exposed in `joseph_dal_ifind.providers.DAL_PROVIDERS` — or, for the
v2 futures factories, in `joseph_dal_ifind.futures_v2.DAL_PROVIDERS` — and through
matching `joseph_dal.providers` entry points that resolve the same objects. All use DAL
`RowProviderFactory`/`RowProviderSpec` discovery and canonical capability IDs from
`joseph_dal.capability_ids`.

| Provider ID | Capability | Transport | Optional settings |
| --- | --- | --- | --- |
| `ifind_calendar` | `trading-calendar` | live, file | `marketcode` |
| `ifind_contract_day` | `future-bar` (v2) | live, file | `historical_database` |
| `ifind_contract_catalog` | `future-contract-catalog` (v2) | live, file | `tick_path` and `tick_sha256` (required), `trusted_cffex_http`, `historical_enumeration`, `historical_database` |
| `ifind_commodity_contract_catalog` | `future-contract-catalog` (v2) | live, file | `mapping_path` and `mapping_sha256` (required; evidence-only, no vendor calls) |
| `ifind_commodity_contract_day` | `future-bar` (v2) | live, file | none (host-managed credentials) |
| `ifind_execution_costs` | `execution-costs` | live, file | `historical_database` |
| `ifind_contract_bars` | `future-bar-minute` | live, file | `session_start`, `session_end`, `historical_database` |
| `ifind_index_bars` | `spot-bar-minute` | live, file | `session_start`, `session_end`, `historical_database` |
| `ifind_contract_authority` | `future-contract-authority` | file | none |
| `ifind_index_daily_bars` | `spot-bar` | live, file | none |
| `ifind_index_constituents` | `index-constituents` | live, file | `index_codes` |
| `ifind_member_positions` | `future-member-positions` | file | `paths`, `mapping`, `qualification_digest` |

`ifind_contract_bars` declares `supported_intervals=(1, 5)` and `ifind_index_bars` declares
`supported_intervals=(5,)`. Minute cells carry an explicit interval. Missing intervals are
rejected by DAL's cell validation, and unsupported intervals (for example 3 minutes) are
rejected by DAL preflight before any fetch; the contract-bar fetch path also rejects them
before any vendor call, naming the interval. For `ifind_contract_bars` the cell interval
selects the vendor `Interval` parameter, the session-bound grid and the row `interval`;
one-minute and five-minute cells of the same product are separate cells with separate
revisions and cache entries, and the five-minute source identity and rows are unchanged.

### V2 commodity catalog and D1 daily contracts

Both factories live in `joseph_dal_ifind.commodity_v2`, are exported in
`joseph_dal_ifind.futures_v2.DAL_PROVIDERS` and load through
`joseph_dal_ifind.futures_v2` entry points.

- `ifind_commodity_contract_catalog` builds v2 `future-contract-catalog` rows from a
  pinned JSON sector block mapping (`mapping_path`, `mapping_sha256` verified before
  use, folded into `source_identity`) with no credential lookup and no vendor call.
  Demand cells are `(day, canonical product)` for non-CFFEX products present in both
  `SECTOR_BLOCKS` and the mapping. `contracts` entries in the mapping name the physical
  vendor codes and carry optional typed `listing_date`, `maturity_date`, `multiplier`
  and `tick_size` alongside `block_id`, optional `block_path` (`商品与期货->...` three
  segments), `mixed_tokens` and `mixed_observed` as enumeration evidence. Canonical
  physical `symbol` uses joseph-api normalizers; a three-digit CZCE code is anchored to
  its vendor `maturity_date` when known, never the cell day.
- **Per-product typed-evidence gate (no missing admission):** a product is supported
  only when every contract entry in its mapping carries non-null typed `listing_date`,
  `maturity_date`, `multiplier` and `tick_size`. If any of those four typed fields is
  absent, the producer reports that product as `unsupported` before building rows —
  `reason` is `"缺 typed listing/maturity/multiplier/tick_size 证据"`, `missing_fields`
  lists the absent fields, and the report is recorded in
  `CommodityCatalogBuild.unsupported[product]`, `.evidence[cell]` and a warning log.
  Unsupported products emit zero rows, are **not** placed in `covered_empty` or
  `completeness` (so they are never counted as covered or attested empty), and do not
  fail the batch: products with complete typed evidence continue and emit rows with
  `missing == []`, `field_known_at` on all five v2 catalog PIT fields, and
  `timestamp == known_at == completeness_at` (evidence capture clock). Supported rows
  pass DAL's existing `validate_trading_row`, `check_missing` and `select_preflight`
  unchanged; DAL validation rules and missing-field admission are not modified.
- **Pre-listing empty cells (supported products):** supported product-days before every
  known contract `listing_date` (or a product-level `listing_date`) emit no rows and are
  returned in `covered_empty` with a completeness clock and `empty_reason="pre_listing"`
  plus per-contract `pre_listing`/`matured` exclusions in `.evidence[cell]`. Mixed
  shapes, foreign product codes, non-`0910` block IDs and unregistered suffixes in the
  mapping fail closed. Once mapping evidence with typed values is supplied (or the
  mapping pin is swapped after the vendor typed-value backfill), only the pin changes;
  the contract is unchanged.
- `ifind_commodity_contract_day` implements the D1 daily rule on commodity `future-bar`
  v2 rows. Demand cells are canonical physical contracts or canonical product cells
  with a DAL contract binding (bare products rejected; CFFEX rejected). It queries
  `cmd_history_quotation` for `open,high,low,close,volume,amount,openInterest,settlement`
  (`Interval=D`, `CPS=1`, `Fill=Omit`). D1 is a row-validity rule with no clock or
  evidence-type exemption: close and settlement (`settlement`) must be finite numbers
  greater than zero and volume and open interest (`openInterest`) must be non-negative
  finite numbers when present. A row with null `open`/`high`/`low` and zero open interest
  but valid close and settlement is an expired/no-trading shell: it is excluded from
  daily inputs and recorded with reason `expired_null_ohlc_no_trading`, and its cell is
  **not** counted as covered — it is not placed in `covered_empty` (which is reserved
  for evidenced empty cells) and remains an uncovered gap for DAL (preflight reports
  that cell in its gaps without the parser aborting other cells). Rows with invalid
  close/settlement or inconsistent volume/open interest are likewise rejected by cell
  (no bar row, not `covered_empty`, logged with cell and reason), and other cells
  continue; `parse_commodity_daily_batch` exposes `.rows`, `.no_trading` (reason per
  cell) and `.rejected` (reason naming cell and day), and its `fetch_result()` also
  leaves `covered_empty` empty. Canonical cell identity is preserved — Zhengzhou
  three-digit vendor codes are never re-expanded from the cell day. `INE` is registered
  as a suffix with no enabled product (`INE` product codes fail product validation);
  `GFEX` is unregistered and `.GFE` symbols are rejected as an unregistered suffix
  before credentials or vendor calls.

Current fixture support scope: `CZCE.MA` is usable (block ID, physical codes and typed
`listing_date`/`maturity_date` from retained sector-mapping evidence; `multiplier=10.0`
and `tick_size=1.0` pinned as offline fixture contract-spec constants pending vendor
typed-value confirmation). `SHFE.rb` is temporarily `unsupported` in the committed
fixture because its `multiplier`/`tick_size` typed values are absent (`None`) from that
evidence and fixture, so its product cells are reported `unsupported` with the reason
above rather than emitted with missing terms.

Daily demand generation limited to main/far months (`%1` and far-rule selectors) belongs
to the strategy-state package (D2) and is not generated by these providers. Vendor
backfill of typed `multiplier`/`tick_size` (and other missing typed fields) requires
separate Owner authorization and is not in this delivery; fixed-fee coverage and
remaining product coverage are separate follow-ups.

### Entry-point inventory

Kept row providers are the twelve IDs in the table above. The `ifind_futures`
entry point keeps existing configurations working. It inherits contract selection,
symbol normalization and window explanations from the DAL futures filter. Activate
either `futures` or `ifind_futures` in a given run. Both own the same selectors.

Dropped provider entry points: `ifind` (legacy DataProvider), `ifind_futures_replay`,
`ifind_index_constituents_live` and `ifind_stock_bars`. There is no replacement
stock-daily provider. `ifind_contract_observation` was removed with the V2 switch: V2
registers no `contract-observation` capability, and the locked version keeps the
previous rows. The console script `joseph-ifind` was also removed. Plugin-side
pinned revision modules and legacy-adapter registration are absent; DAL owns revisions,
receipts and lineage.

### Minute request batching

Set `minute_batch_size` separately on `ifind_contract_bars` (1 or 5 minutes)
and `ifind_index_bars` (5 minutes). The default of 1 keeps the original
single-cell transport. Values 2 through 16 cap the number of distinct
instrument/date pairs per request. The cap is a local guard, not a vendor
quota. For example, a value of 4 can fetch two contracts over two adjacent
dates in one call when DAL supplies all four cells together.

The provider separates periods and combines matching rosters on consecutive
calendar dates only for 09:30–15:00 equity index and equity index futures
sessions. Short windows and other futures stay within one date. Physical
and product requests share a fetch while keeping their own coverage.
A missing day, mismatched code, invalid field or duplicate timestamp fails
the fetch without an automatic retry. A nonempty day does not prove that
every expected minute traded. Batching does not change source identity,
visibility rules or the fields requested. Fewer HTTP requests do not imply
fewer billed data points. Multi-code responses have been tested offline only.

### Settings contracts

Commodity daily, sector-catalog (`source`) and observation settings described below are
retired on this line (see BREAKING above); the minute, index, calendar, authority and
execution-cost settings still apply.

Settings are JSON-friendly and optional during discovery. Source identity includes
row-affecting semantic settings such as session bounds, `historical_database`, product
identity version and commodity mapping. For `ifind_execution_costs` and
`ifind_contract_bars`, source identity also carries a fixed `"contracts_by_day": null`
placeholder so existing no-plan source identities are unchanged; see the migration
section below. The re-pointed `ifind_contract_day` and `ifind_contract_catalog` carry the
V2 identities defined in `joseph_dal_ifind.futures_v2`.

- `contracts_by_day` is retired. `ifind_execution_costs` and `ifind_contract_bars` accept
  it as an argument name only to diagnose old configurations; any non-`None` value,
  including an empty mapping `{}`, fails with `ValueError` during provider creation
  before credentials or vendor calls. The re-pointed `ifind_contract_day` and
  `ifind_contract_catalog` do not accept the name at all: discovery fails with
  `ProviderDiscoveryError` (`unexpected keyword argument`). The legacy diagnostic read:
  `contracts_by_day is retired; use DAL catalog binding for product/day-only cost cells or canonical physical cells for direct daily/minute acquisition`.
  Omit the setting entirely after migrating. There is no plan parsing and no plan
  fallback.
- Contract selection uses DAL's request-scoped catalog binding
  (`joseph_dal.current_contract_binding()`) for product cells and day-only cost cells:
  product-batch cells on `ifind_contract_day` and `ifind_contract_bars` (`CFFEX.IF`)
  and day-only `ifind_execution_costs` cells require a binding with a nonempty entry
  for that cell. Without a binding or without a cell entry they fail before
  credentials. Physical daily and minute cells map directly to their single vendor
  contract via `vendor_contract_from_canonical` and `validate_daily_contract` with no
  binding and no plan lookup, including on a contract's listing day. Minute bars,
  execution costs, daily bars and catalog cells are CFFEX-only; cells for any other
  exchange are rejected before credentials with the locked-version guidance (see
  BREAKING). Raw vendor codes such as `IF2501.CFE` are never accepted as cell identities.
- `session_start` and `session_end`: whole-minute `HH:MM` or `HH:MM:SS` local times in
  `Asia/Shanghai` for minute bars; seconds or microseconds are rejected. Defaults are
  `09:30` and `15:00`; both must align to the grid of the requested cell interval (whole
  minutes for interval 1, the five-minute grid for interval 5) with start before end. For
  `ifind_contract_bars` a bound off the requested grid fails before any vendor call.
  Contract-bar responses with missing OHLC or volume columns or null values fail with the
  missing field names, and a bar outside the requested bounds fails naming the bar; no
  partial rows are returned.
- `historical_database`: boolean selecting the vendor historical-database request mode and
  its declared clock convention where that mode is supported. On the re-pointed
  `ifind_contract_day` and `ifind_contract_catalog` it selects the V2 research-clock mode
  described under "V2 futures schemas"; the catalog additionally requires
  `trusted_cffex_http=true`. Commodity daily, observation and sector-catalog rules below
  belong to the locked version.
- `source`: retired on this line — the V2 catalog factory accepts neither `exchange` nor
  `ifind_sector` (`unexpected keyword argument`). The locked version's behavior:
  `exchange` (default) preserves the explicit CFFEX exchange catalog. Only an
  explicit `ifind_sector` selection uses iFinD `data_pool` `p03291` with
  `iv_type=allcontract`, request date `YYYYMMDD`, and fields `p03291_f001` (date
  `YYYY/MM/DD`) through `p03291_f004` without colon aliases; `p03291_f002` must be an
  uppercase product plus a four-digit year-month with a `.SHF`, `.DCE` or `.CFE`
  suffix, or a three-digit year-month with a `.CZC` suffix (`MA707.CZC` for July 2027;
  the year is anchored to the contract's own vendor maturity date, falling back to the
  reference date's decade only when the lifecycle is unknown). Supported products are
  `CFFEX.IF` (`091004001`), `CFFEX.IH` (`091004003`), `CFFEX.IC` (`091004004`),
  `CFFEX.IM` (`091004007`), `CFFEX.T` (`091004011`), `CFFEX.TF` (`091004012`),
  `CFFEX.TS` (`091004013`), `CFFEX.TL` (`091004014`), `SHFE.rb` (`091002006`),
  `SHFE.ag` (`091002010`), `SHFE.al` (`091002001`), `SHFE.au` (`091002024`),
  `SHFE.cu` (`091002003`), `SHFE.zn` (`091002009`), `DCE.m` (`091001006`),
  `DCE.cs` (`091001016`), `DCE.i` (`091001011`), `DCE.p` (`091001007`),
  `DCE.y` (`091001009`), `CZCE.MA` (`091003008`) and `CZCE.TA` (`091003005`) only. Each
  block was resolved through the vendor skill's `get_blocks` search, accepted only on a
  `商品与期货-><交易所>->` path with a `0910` prefix, and verified with a `p03291`
  membership check. Other commodity sector mappings are
  not guessed. A well-formed product without a verified block is rejected naming the
  product. There is no
  implicit fallback. Recognized same-product/same-suffix mixed items with tokens `00`,
  `01`, `02`, `03`, `8888`, `ZL`, `ZL1` or `ZL2` are omitted; foreign products, unknown
  codes, empty lists or mismatched dates fail closed. The lifecycle read then keeps only
  contracts with `listing_date <= day <= maturity_date`; the vendor also answers a date
  before a listing (a product's launch, or the next contract on an expiry day) with rows
  that are not listed yet, and those codes are excluded with a `pre_listing` or `expired`
  reason instead of failing the cell. When every returned contract is excluded, the cell
  is returned as covered-empty on that lifecycle evidence; a vendor "no data" error before
  a listing (for example TL before 2023-04) stays a provider error and is not a
  covered-empty claim. Sector rows are partial sector constituents, not a complete
  exchange historical catalog; they use no exchange enumeration credentials and claim
  no exchange completeness. Sector source identity includes the source selector and
  block mapping and is cache-isolated from exchange mode. Sector mode accepts only
  historical trade dates; `historical_database=true` is rejected to prevent backdating
  clocks.
- `index_codes`: object mapping a requested snapshot cell symbol to a supported iFinD
  data-pool index code for constituent acquisition. Unmapped cells fail at fetch before
  credentials are resolved.
- `paths`, `mapping` and `qualification_digest`: retained local raw member-series response
  paths, a canonical ISO-date-to-physical-contract mapping (for example
  `{"2025-01-02": "IH2501"}`), and the independently verified qualification manifest
  digest. Member-position decoding reads only those retained files and never contacts the
  vendor.
- `trusted_cffex_http`: explicit transport trust for the CFFEX contract catalog; the V2
  catalog factory still accepts it and requires it with `historical_enumeration` or
  `historical_database`. `reuse_history_archive` is retired: the V2 catalog factory does
  not accept it. The calendar provider accepts only `marketcode`, not these settings.

For a Batch request with catalog bindings, omit `contracts_by_day`. DAL derives the
contracts for the requested trading day. The plugin maps those contracts to vendor
codes. This acquisition step does not select a main contract.

Standalone `joseph-dal ingest` supports physical daily and minute cells (and other
non-binding cells such as index bars) with no plan setting. Product cells and day-only
cost cells require a DAL catalog binding, which standalone `joseph-dal ingest` does not
supply; acquire those through DAL preflight or admission with a binding. The following
standalone ingest configuration has no `contracts_by_day`:

```json
{"dal":{"providers":{
  "ifind_contract_day":{"historical_database":true},
  "ifind_contract_bars":{"session_start":"09:30","session_end":"15:00"},
  "ifind_index_bars":{"session_start":"09:30","session_end":"15:00"},
  "ifind_index_constituents":{"index_codes":{"000016.SH":"000016.SH"}},
  "ifind_member_positions":{"paths":["retained/member.json"],"mapping":{"2025-01-02":"IH2501"},"qualification_digest":"0000000000000000000000000000000000000000000000000000000000000000"}
}}}
```

DAL ingest publishes physical rows through its standard layout:

```sh
joseph-dal ingest --provider ifind_contract_day --capability future-bar \
  --source-data source.json --cells '[{"day":"2025-01-02","symbol":"CFFEX.IF2612"}]'

joseph-dal ingest --provider ifind_contract_bars --capability future-bar-minute \
  --source-data source.json --cells '[{"day":"2025-01-02","symbol":"CFFEX.IF2612","interval":5}]'
```

Minute cells require the explicit interval:
`'[{"day":"2025-01-02","symbol":"CFFEX.IF2612","interval":5}]'` for direct physical contract
bars (interval `1` requests one-minute contract bars), or `'[{"day":"2025-01-02","symbol":"000300.SH","interval":5}]'` for
index bars. A product minute cell such as `CFFEX.IF` uses the same interval field but
must be fetched with a DAL catalog binding rather than standalone plan-less ingest.

To migrate an old plan to a DAL catalog binding with existing DAL APIs, build a
`ContractBinding` from the product/day contract roster (or let DAL catalog admission
derive it from `future-contract-catalog`) and pass it to `select_preflight`:

```python
from datetime import date
from pathlib import Path

from joseph_dal import CoverageCell, discover_batch_providers, select_preflight
from joseph_dal.contract_binding import ContractBinding
from joseph_dal.schemas import default_registry

from joseph_dal_ifind import futures_v2

day = date(2025, 1, 2)
registrations = discover_batch_providers(
    [futures_v2],
    provider_ids={"ifind_contract_day"},
    schemas=default_registry(),
    provider_settings={"ifind_contract_day": {"historical_database": True}},
    controlled=True,
)
# Canonical physical contracts bound for this product/day (no vendor plan codes).
binding = ContractBinding(by_product_day={("CFFEX.IF", day): ("CFFEX.IF2501",)})
_, result = select_preflight(
    {CoverageCell("future-bar", day, "CFFEX.IF")},
    ["ifind_contract_day"],
    registrations,
    work_dir=Path("dal-binding-work"),
    contract_binding=binding,
    persist_manifest=False,
)
day_reg = registrations["ifind_contract_day"]
rows = [
    row
    for rev in result.revisions
    for _, _, row in day_reg.provider.iter_events(rev.revision, "future-bar")
]
```

For day-only execution costs, bind by day instead, for example
`ContractBinding(by_day={day: ("CFFEX.IF2501",)})` with a day cell
`CoverageCell("execution-costs", day, None)` and provider `ifind_execution_costs`.
Explicit DAL revision pins read existing revisions offline via `strict_local` without
calling a vendor or resolving credentials.

## Row semantics

The legacy `future-bar`, sector-catalog and `contract-observation` semantics below
describe the locked version (see BREAKING above). V2 `future-bar`, catalog and
execution-terms rows are described under "V2 futures schemas".

- `future-bar`: daily rows carry the canonical exchange-qualified contract symbol
  (`CFFEX.IF2612`), canonical exchange-qualified `product` (`CFFEX.IF`, or `SHFE.rb` for
  restricted commodity rows), OHLC, volume, open interest, settlement, lifecycle dates,
  multiplier and directional margin rates (below). A canonical product-batch cell (`CFFEX.IF`) returns
  rows for every DAL-bound contract of that product/day, with `subject` and `product`
  both equal to `CFFEX.IF` and `row.symbol` set to the canonical physical identity;
  multiple rows per product cell are supported by DAL row storage. A canonical physical
  cell (`CFFEX.IF2612`) returns exactly one row with `row.symbol == cell.symbol`, canonical
  `product` (`CFFEX.IF`) and no `subject` marker, so `cell_key` maps it to the physical
  cell while product rows map to the product cell. Physical cells fetch their one mapped
  vendor contract directly from the cell symbol, including on a contract's listing
  day; the provider performs no catalog read, selection or look-ahead filtering. Raw
  vendor symbols (`IF2612.CFE`) are
  not accepted as demand identities. Turnover is probed separately: a positive vendor amount is
  `vendor_reported`; an absent amount is estimated only from volume, multiplier and
  typical price with explicit estimator metadata, otherwise named in `missing`.
  Historical-database mode uses the declared post-EOD convention; live mode uses the
  local acquisition clock.
- CFFEX `future-bar` margin rates are exact per position direction and account class, as a
  ratio of notional (`0.12` = 12%), from the same basic-data request as the other fields
  (no extra calls). The vendor unit differs by indicator family: speculative indicators
  report percent, hedging indicators already report a ratio. Hedging is independent vendor
  data, not the speculative rate divided by 100.

  | DAL field | iFinD indicator | Vendor unit | Conversion |
  | --- | --- | --- | --- |
  | `margin_rate_long` | `ths_contract_long_deposit_future` | percent | / 100 |
  | `margin_rate_short` | `ths_contract_short_deposit_future` | percent | / 100 |
  | `hedge_margin_rate_long` | `ths_hedging_contract_long_deposit_future` | ratio | none |
  | `hedge_margin_rate_short` | `ths_hedging_contract_short_deposit_future` | ratio | none |

  Day-level samples (2026-11-06, speculative vs hedging): IF/IC/IH/IM `12.0` vs `0.12`;
  T2612 `2.0` vs `0.02`; TS2612 `0.5` vs `0.005`; and on other exchanges RB2701 `7.0` vs
  `0.06`, CU2612 `11.0` vs `0.1`, AU2612 `16.0` vs `0.15`, SC2612 `20.0` vs `0.19`.
  Each field carries the same post-EOD clock as the other basic fields. A null or absent
  vendor value keeps the row and names only that field in `missing`; no direction or account
  class is copied from another. `margin_rate` is not supplied by iFinD and is reported
  missing. Restricted commodity rows supply none of these fields and report them missing.
- Restricted commodity `future-bar` and `contract-observation` rows use the same canonical
  physical cell identity and actual acquisition clocks. Daily provenance includes all eight
  source fields, including `amount` when present; observations require valid close, volume
  and open interest and retain their source indicators, acquisition timestamp and response
  SHA-256. Response substitution, duplicates, wrong dates, invalid values and unsupported
  coordinates fail without partial output, including later failures in a multi-cell request.
- `future-contract-catalog`: rows carry product (`CFFEX.IF`), canonical physical
  `symbol` (`CFFEX.IF2612`) and lifecycle dates with independent field clocks. The
  canonical row symbol lets DAL catalog-to-future-bar and catalog-to-contract-observation
  admission project directly to canonical physical cells. A complete empty product cell is
  attested as covered-empty rather than missing in exchange mode. Exchange mode also passes
  each requested cell's validated completeness `known_at` to DAL so catalog admission can
  accept the revision; sector mode passes none. Explicit
  `source="ifind_sector"` rows use p03291 sector constituents for the supported products,
  keep only contracts whose per-contract listing/maturity dates (queried for the requested
  target day) contain that day, use canonical physical symbols and the observed
  acquisition clock after both vendor responses, and attest a cell as covered-empty only
  when every returned contract was excluded by that lifecycle evidence; they do not attest
  exchange completeness, and unsupported sector cells or responses fail closed without
  fallback.
- `contract-observation`: cells require the canonical physical identity (`CFFEX.IF2612`);
  raw vendor `.CFE` cells are rejected before credentials. The provider maps the canonical
  cell to the vendor contract only for the internal vendor call, verifies returned
  contract/day identity, and emits `open_interest`, `volume` and `close` with source field
  clocks and canonical `symbol`; missing values fail closed.
- `execution-costs`: rows carry fee components, raw acquisition provenance and either the
  observed clock or the historical effective-day pre-open convention. Rows are compatible
  with DAL `ExecutionCostInputs`.
- `future-bar-minute`: rows carry bar-end `bar_timestamp`, `instrument` (canonical
  physical symbol such as `CFFEX.IF2612`), explicit `interval` (1 or 5, as requested) and OHLCV.
  One local UTC observation (`observed_at`) is recorded per response, including
  batched contracts and dates. Default `known_at` and `timestamp` use the later
  of that observation and the bar end. A 09:35 bar observed at 09:38 is unavailable
  at 09:36. Only explicit `historical_database=true` uses the bar end for replay,
  marked `historical-viewpoint-bar-end-not-real-time-arrival`, with the actual
  observation retained. The adapter rejects missing observations and research
  samples supplied to an observed request. A canonical
  CFFEX product cell (`CFFEX.IF`) fetches its DAL-bound contracts (interval 1 or 5) and emits rows
  with canonical `subject` and `product` (`CFFEX.IF`) and `cell_key` mapping to the
  canonical minute product cell. A canonical physical cell (`CFFEX.IF2612`) fetches that
  one vendor contract directly from the cell symbol and emits rows with `symbol`
  and `instrument` equal to the physical symbol, canonical `product` (`CFFEX.IF`) and no
  `subject` marker, so `cell_key` maps them to the physical minute cell. Minute transport
  is CFFEX-only; session bounds and `historical_database` clock conventions apply to both
  cell kinds, including listing-day physical cells, and the provider applies no
  selection or look-ahead filter.
- `spot-bar-minute`: index rows accept only the bounded verified exchange-qualified
  index identities (`000001.SH`, `000016.SH`, `000300.SH`, `000688.SH`, `000852.SH`,
  `000905.SH`, `399001.SZ`, `399006.SZ`); stocks, ETFs and unverified or malformed
  symbols fail closed before credential resolution or vendor calls. The set is not a
  complete index directory. Rows use the index symbol as both cell and instrument
  identity, with explicit interval 5 and `asset_type="INDEX"`, `tradable=False`; they
  are distinct from tradable spot identities.
- `spot-bar`: daily index observations accept only the same bounded verified
  exchange-qualified index identities and fail closed before credential or vendor
  access for unverified identities; rows keep exchange-qualified index identity,
  `asset_type="INDEX"`, `tradable=False`, `price_basis="ifind-CPS-1"`, an
  acquisition-time clock and named missing diagnostics for absent
  corporate-action/adjustment fields. Both index providers include an identity policy
  version in their source identity, so prior cached revisions are not reused
  automatically and historical revision files are not rewritten.
- `index-constituents`: snapshot cells use the day and canonical index identity. Raw
  observations retain `membership.complete=False` and `membership.known_at=None`; `weights`
  is named in `missing`, and the row clock is the local acquisition time. No historical
  availability or completeness is invented.
- `future-member-positions`: snapshot cells use the trading date and canonical physical
  contract identity. Retained series decode long/short sides without fill or derived ranks;
  absent report/availability fields remain named missing diagnostics.
- `trading-calendar`: day cells without symbols carry the trading flag and the actual
  acquisition clock (`observed_at`/`known_at`); historical calendar dates are not
  backdated to a historical visibility time.

No synthetic fallback is produced when vendor data, retained evidence or a supported
setting is absent.

## Product identity migration and cache compatibility

The daily-path identities below belong to the locked version (see BREAKING above); the
v2 factories carry their own identities in `joseph_dal_ifind.futures_v2`.

Product cells for `future-bar`, `future-bar-minute` and exchange-mode
`future-contract-catalog` use exchange-qualified product identities such as `CFFEX.IF`
(exchange catalog and minute bars remain CFFEX-only). Restricted commodity
identities `SHFE.rb`, `SHFE.ag`, `SHFE.al`, `SHFE.au`, `SHFE.cu`, `SHFE.zn`, `DCE.m`,
`DCE.cs`, `DCE.i`, `DCE.p`, `DCE.y`, `CZCE.MA` and `CZCE.TA` are accepted as
`ifind_sector` catalog cells, DAL-bound daily product cells and canonical `product` values
on physical rows. A Zhengzhou physical identity always uses the four-digit form
(`CZCE.MA2707`); the three-digit vendor code (`MA707.CZC`) never appears as a row
identity. Because the sector source identity embeds the block table, adding a product
invalidates previously published sector catalog revisions; daily revisions are unaffected.

Bare product cells such as `IF` (and bare commodity codes such as `m` or `rb`) are retired
and rejected before credential resolution, client construction or vendor calls with a
migration `ValueError` naming the bare value as retired and the canonical replacement (for
example `IF` to `CFFEX.IF`). The host/plugin does not silently translate bare cells.

Row `product` and `subject` values on product-batch bars and `subject`/`product` on minute
product rows are canonical exchange-qualified strings. Physical daily rows keep their
physical `symbol` cell key and now carry canonical `product` (for example `CFFEX.IF` instead
of `IF` on CFFEX physical rows, and `SHFE.rb` instead of `RB` on SHFE physical rows).

`ifind_contract_day` and `ifind_contract_bars` fold `product_identity_version`
(`exchange-qualified-product-v1`), `cell_source_version`
(`direct-physical-cells-v1`), `historical_database` and the `COMMODITY_MAPPING_VERSION`-fed
commodity history identity (daily) or `session_start`/`session_end` (minute) into their
`source_identity` digests. Catalog and contract-observation rows use canonical
cell/product keys (or no product field). Legacy bare-product, legacy `product='IF'`
physical and plan-bound revisions written by earlier builds have a different `source`
and:

- never cover a no-plan demand under `local_first` discovery and are never merged with
  no-plan rows;
- are never rewritten, repaired or deleted by this plugin;
- stay readable only with the plugin build/source identity that wrote them (explicit
  legacy pins under this build are refused on revision identity mismatch). Named
  incompatibility diagnostics for legacy pins and `local_first` candidates belong to
  DAL's admission layer.

Bound contracts are mapped to vendor codes before any credential use or vendor call; a
bound contract that cannot be mapped, or that does not belong to the requested product,
fails the fetch and is named in the error. Product rows carry canonical `product` and
`subject` with the physical contract in `symbol`; minute product cells honor the cell
interval (1 or 5). Daily bars for a bound commodity product (`SHFE.rb`) pre-fetch their commodity pairs
through the batched `cmd_history_quotation` path described above. Bound minute bars and
execution costs stay CFFEX-only, and
a bound commodity contract there is refused before any call. A binding does not change
any source identity. Missing fields are reported only through `missing`; there is no
recovery loop in the plugin. In the locked version, `tests/test_shfe_rb_example.py`
was an offline `SHFE.rb` multi-contract example (cold, warm, partial, conflicting
binding, still-missing fields and offline `strict_local`) using synthetic fixtures; it
was removed on this line together with the commodity daily path.

### `contracts_by_day` retirement and cache/pin compatibility

The daily-path behavior below belongs to the locked version (see BREAKING above);
`ifind_execution_costs` and the minute bars still reject `contracts_by_day` on this line.

`contracts_by_day` is retired for `ifind_contract_day`, `ifind_contract_bars` and
`ifind_execution_costs`. Passing any non-`None` value (even `{}`) fails with one
migration diagnostic before credentials or vendor calls. Product cells and day-only
execution costs now require `current_contract_binding()` with a matching entry;
physical daily and minute cells map directly from their canonical symbol. The
plan parser and every plan fallback branch are removed.

The following identities describe the retirement release. For new observed
contract minutes, `observation_clock=minute-response-v1` separates revisions
that retain the response clock from those with missing observations. The new
default source is
`ifind_contract_bars:a2c048656cf0039cf777c41e32e39b7840c735ac6b65420cb43e9ca6f30447c6`.
Historical minute sources retain their identities. See the V2 section for
current daily sources. Keep old pins with the matching reader and source.

At retirement, the default no-plan identities were:

- `ifind_contract_day`:
  `ifind_contract_day:0f59d5d53c364f904c6ca667b1021211e6260f78af78318e2cf7fd1931df7944`
- `ifind_contract_bars`:
  `ifind_contract_bars:3a52fc43ba6e4c7062f71e094a3853ff829cb9106addf9baa20283fb5878dc2b`
- `ifind_execution_costs`:
  `ifind-execution-costs:728f1fa56e3e0bf51d480277c6113493126d71a050f1827bdfddabb6ba43b986`

Warm reuse requires the same source. Old plan-based source digests included
the non-null plan and differ from these no-plan digests:

- unpinned `local_first` no-plan demand never merges or reuses an old plan-source
  revision; it fetches once cold under the current no-plan source and then serves
  warm from it;
- old pin files, expected records, receipts and revision payloads are never rewritten
  or repaired by this build;
- explicit old plan-source pins are refused on revision identity mismatch under this
  build and remain readable only with the writing build's original source identity;
- `strict_local` pinned reads make no network or vendor calls and do not resolve
  credentials.

### Exchange conventions and vendor codes

Exchange-level rules live in joseph-api: `_EXCHANGE_SPECS` declares each exchange's
product case and digit pattern, and `normalize_exchange_symbol` expands a Zhengzhou
three-digit year using the reference date's decade (rolling forward ten years once the
month has passed). That date rule is only correct before a contract's delivery month
starts: on 2021-05-10 the live contract `MA105.CZC` would roll to `CZCE.MA3105`. Sector
catalog rows therefore anchor the three-digit year to the contract's own vendor maturity
date and reject a code that disagrees with it, and daily rows take their identity from the
canonical cell or the DAL catalog binding instead of re-expanding the vendor code. This
plugin imports those normalizers and keeps only iFinD-specific knowledge: the exchange-to-suffix table (`CFE`, `SHF`, `DCE`, `CZC`, `INE`), the product
allowlist for discovery and daily reads (`SECTOR_BLOCKS` keys) and the sector blocks themselves. A suffix may be
registered only for an exchange whose spec joseph-api declares; the module refuses to
import otherwise. Vendor codes are uppercase as iFinD returns them (`MA701.CZC`,
`AL2701.SHF`, `I2701.DCE`); canonical identity follows joseph-api case (`CZCE.MA2701`,
`SHFE.al2701`, `DCE.i2701`). Commodity daily rows for every exchange leave `multiplier`,
`listing_date`, `maturity_date` and margin fields explicitly `missing`; lifecycle comes
from the catalog binding and costs from the execution-costs path.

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
python3 -I .github/check_public.py
uv lock --check --offline
.venv/bin/ruff check src tests
.venv/bin/ruff format --check src tests
PYTHONPATH=src .venv/bin/pytest -q
```

`PYTHONPATH=src` binds verification to this checkout without replacing an existing
installed package. Tests use fake clients, monkeypatched vendor queries and synthetic
fixtures; they make no live vendor calls and write caches/temporary files under the
caller's configured workspace.

The calendar provider queries iFinD trading dates in bounded intervals and checks the
returned date count. Only historical dates are accepted. Empty intervals require
bounded, count-validated trading-date evidence on both sides; otherwise they fail closed.
It defaults to CFFEX (`212020001`) and accepts `212020003`,
`212020004`, or `212020008` as explicit single-market settings. Availability is the
actual observation time, so a newly acquired historical calendar is not known at its
historical dates. Calendar source identities include market and version; old calendar
revisions do not satisfy the new source. Matching counts do not prove upstream completeness.

## V2 futures schemas

The `joseph_dal_ifind.futures_v2` module owns the `ifind_contract_day`,
`ifind_contract_catalog` and `ifind_execution_terms` factories, and the installed
entry points for the first two resolve to them. Select this module in batch discovery
and do not also pass `joseph_dal_ifind.providers` for these IDs in the same call.

```python
from joseph_dal import discover_batch_providers
from joseph_dal.schemas import default_registry
from joseph_dal_ifind import futures_v2

providers = discover_batch_providers(
    [futures_v2],
    schemas=default_registry(),
    provider_ids={"ifind_contract_day", "ifind_contract_catalog", "ifind_execution_terms"},
    provider_settings={
        "ifind_contract_catalog": {
            "tick_path": str(tick_file),
            "tick_sha256": trusted_digest,
        }
    },
)
```

- Daily bars group exactly the requested physical contracts by date, including
  product bindings. One daily quote request includes amount. One basic-data
  batch requests open interest and settlement. All fields other than `amount`
  retain their native units and provenance. DAL owns preparation, coverage and
  replay.
- `ifind_contract_day` delivers `amount` normalized to `CNY` (`units=CNY`) in the
  plugin: the vendor native turnover is reported in `万元` (`source_units=万元`,
  10,000 CNY) and converted with `transform=amount * 10000` before delivery, so
  consumers read `amount` directly in CNY and must not multiply by 10,000 again.
  `provenance["amount"]` records `unit="CNY"`, `units="CNY"`, `source_units="万元"`,
  `transform="amount * 10000"` and `conversion_version="cffex-amount-cny-v1"`.
  `amount_basis` remains `"vendor_reported"` (DAL admission accepts only
  `vendor_reported` or `estimated` for a present `amount`) with
  `amount_exact=None`. A null vendor `amount` stays `None` without raising,
  remains named in `missing`, and keeps `amount_basis=None`.
- Daily `observed_at` records the later local observation of the quote and
  basic-data responses, even when both settlement and open interest are null.
  Missing values get no field clock. In observed mode, `known_at` remains the
  maximum clock of supplied values. For the 17:00 Shanghai research convention,
  each supplied field must have been observed at or after 17:00.
- `ifind_contract_day` includes both `amount_unit` and
  `observation_clock=quote-and-basic-v1` in its observed and research source
  identities. The default is now
  `ifind_contract_day:6d6eef360531eeff20056c3436d2762186e131fef577a72d2a78ddf9b8ae9d2b`.
  Previous sources include the normalized
  `ifind_contract_day:6d38a411aad28fbb705cf724e9454d49b010b1c658b464e462cb6d51ba14604b`
  and the pre-normalization
  `ifind_contract_day:ba090f939bcc9f788f24047a4f3f18a25e58c750dc31622ede69e35e869bef9f`.
  Cached revisions and pins under the old source identity do not satisfy
  `local_first` demand under the new source and are never merged or rewritten;
  old pins remain readable with their original source identity. The
  `ifind_contract_catalog` and commodity V2 providers are unchanged. Execution
  terms have a separate fee mapping identity described below. DAL/Lake publication records
  publisher-supplied `units`/`source_units`/`transform` metadata without
  converting values, so existing Lake snapshots built from the old native source
  keep their old scale until republished from the new source.
- Catalog rows use the existing exchange enumeration and lifecycle checks
  plus a dated multiplier query. The existing plaintext CFFEX transport
  still requires explicit `trusted_cffex_http=True` when authorized.
  The default uses the exchange quote file. To enumerate past sessions, set
  `historical_enumeration=true` and `trusted_cffex_http=true` on the v2 catalog.
  This selects the dated CFFEX daily CSV with a distinct source identity.
  One fetch reuses the monthly archive across dates and products in that month.
  The historical reader checks the contract code before splitting a row into
  fields. Only rows for the requested product are split to check the width matching
  the exact 14-column or 15-column historical header (the latter includes
  `隐含波动率(%)` before `Delta`).
  Acquisition evidence still binds the complete, unmodified daily CSV.
  Missing archive entries fail without a quote fallback. Unlike the legacy
  `historical_database` option, this changes only the enumeration source.
  Lifecycle fields and completeness retain observation clocks.
  There is no verified vendor tick indicator. Supply an independently
  trusted SHA-256 and a JSON array of tick records with ISO `day`, canonical
  physical `symbol`, positive numeric `tick_size` in quoted price units and
  timezone-aware ISO `known_at`. The digest binds the exact file bytes.
  Missing contract days, duplicates, invalid values or digest changes fail.
  The caller is responsible for the source and authenticity of that evidence.
- Day-only execution terms require DAL contract bindings. One basic-data
  batch per day uses the existing procedure fee mapping for opening and
  ordinary closing, and separate same-day closing indicators. Rates are
  divided by 1000, fixed fees are per lot, speculative margin percentages
  are divided by 100 and hedge ratios retained.
  Three-digit CZCE codes must round-trip to the bound physical contract,
  including its delivery month. For example, a binding for `INE.sc2612` maps
  to `SC2612.INE` without a sector entry. Vendor coverage still depends on
  the actual response. Each opening, ordinary closing and
  same-day closing pair must have at least one positive component. Preserve
  explicit values. Convert an explicit null per-lot fee paired with a positive
  rate to zero, or an explicit null rate paired with a positive per-lot fee
  to zero. This is a plugin inference. Provenance retains the raw null,
  paired field, mapping version and `null-to-zero` label. An absent indicator,
  two nulls, two zeros or a zero paired with null cannot prove the charge
  or an exemption and fail closed. Margin handling is unchanged.
  The `paired-fees-v2` source identity applies only to execution terms, for
  both observed and research clocks. Rebuild terms caches including IF;
  existing pins retain their original identity. Use the original plugin
  version for historical receipts. No product-specific fee schedule is
  synthesized. Effective dates cover only the requested day. The
  adapter has no account-specific fee overrides.

Acquisition clocks cannot certify historical decision-time availability.
Only after the caller confirms the historical availability assumption for offline research, set `historical_database=true` on each applicable
v2 provider to assert that the requested data was available by the assumed
Shanghai time. Daily fields use 17:00 on the trading date. Trading terms,
catalog membership and multipliers use 09:00. The catalog then always uses
the historical CSV and requires `trusted_cffex_http=true`. Pinned tick
clocks stay unchanged and can delay row and completeness clocks.

This explicit assumption has a separate source identity. Research rows carry
`availability_basis=caller-attested-research`, `availability_convention`, actual `observed_at` and `source_field_known_at`.
Catalog rows also preserve `source_completeness_at`. Empty catalog cells retain their original completeness clock. These assumptions do not
establish actual publication times or authorize live use. Leave this option
off for observed clocks.

Offline fixtures exercise
the combined field requests, sparse batching and cached retries. Live
response compatibility, quotas and historical publication times remain
unverified. A failed batch returns no partial result. Retrying through DAL
can reuse already prepared days.

The root package exposes `DAL_PROVIDERS` for discovery, containing the V2 factories. `ifind_execution_terms` is also
available through the installed provider entry points and `futures_v2`. Existing
legacy provider entry points remain available; consumer migration has not been
established, so they are not retired. Discovery does not require credentials.

### US ETF daily bars

`ifind_spot_daily_bars` is a V2 `spot-bar` provider for `NYSE_ARCA.SPY`,
`NYSE_ARCA.VEU`, `NASDAQ.BND`, and `NYSE_ARCA.BIL`, mapped explicitly to
`SPY.P`, `VEU.P`, `BND.O`, and `BIL.P`. Before 2018-07-26 BND uses
`BND-1.P`; its adjusted close is scaled by the ratio of the two codes’ CPS=1
closes on 2018-07-26, acquired for each request requiring the old segment. It batches THS_HQ `history_data`
requests for raw OHLC and volume (shares), then separately requests
`CPS=1` close (dividend-reinvested, anchored at listing) as `adj_close`.
Missing requested prices, volume, or adjusted close fail; raw close never replaces adjusted close. Amount is not supplied.
Days represent New York exchange sessions; the caller supplies trading days. Actual
acquisition timestamps are retained as field availability, not historical PIT.
Corporate action events and payment dates are not supplied. Live coverage, including
VEU and BND identity and historical ranges, requires separate authorized verification.

### Offline index-minute coverage

`joseph_dal_ifind.providers.index_minute_coverage(symbol, interval, expected,
rows=rows, require_amount=False)` audits a caller-supplied grid of aware period ends
against the corresponding DAL-admitted index slice. Preserve the revision pin and
calendar with the result. The current adapter reports `unsupported` for 1-minute
index bars. Minute amount is absent from the adapter and vendor availability is
`unverified`. Neither request can proceed. No vendor entitlement is inferred.
Do not substitute futures bars or volume. Adding support requires the vendor
interval, amount field and units, bar-end and availability evidence and replay tests.

For 5-minute OHLCV, omitted rows mean `unverified`. A provided iterable returns
`gap` with missing period ends or `ready` for that exact grid only. The grid can
span months. Duplicates and unexpected bars fail. Check each instrument separately.
An observed window never certifies other windows or decision-time visibility.

### Explicit request budgets

A host that supports bounded acquisition may pass a single-source, single-scope
binding as `provider_settings["<provider_id>"]["transport_budget"]`. The binding must expose
`attempt(endpoint, payload)` as a context manager that checks the physical request
against its endpoint and JSON payload whitelist, durably reserves before entering,
records success or failure on exit, and fails closed if authorization, reservation
or its evidence cannot be established. Authentication has `payload=None`; headers
and tokens are never passed to the binding. A logical calendar request may expand
its physical date range to obtain neighboring-session evidence, so each expanded
request must be separately authorized by the host. The host owns authorization, binding identity and durable
cross-process accounting. The plugin does not discover a budget implicitly.
Each iFinD HTTPS attempt, including authentication, token refresh, pagination and
timeout retries, enters this context separately. An unresolved reservation must
remain charged by the host. Ordinary calls without this setting remain supported;
a host enforcing a limit must reject any execution path that cannot pass it.

Supported factories are `ifind_calendar`, `ifind_contract_bars`, `ifind_index_bars`,
`ifind_index_daily_bars`, `ifind_index_constituents`, `ifind_spot_daily_bars`,
`ifind_contract_day`, `ifind_execution_terms`, and `ifind_execution_costs`.
`ifind_contract_catalog` rejects the setting at factory creation because its
CFFEX enumeration uses a separate source. Other factories do not advertise the
setting and reject it at factory creation. Direct CFFEX enumeration also rejects
it before sending. A budget binding does not make an older host or plugin capable
of enforcing a limit; compatibility and enforcement must be checked by the host.

### Controlled CFFEX catalog scopes

`joseph_dal_ifind.futures_v2.prepare_catalog_scopes` provides an opt-in catalog
rule identity and a pinned product/day evidence manifest. Each scope supplies
`day`, `product`, a complete `contracts` list, `tick_path`, and `tick_sha256`.
The returned `manifest_bytes` must be persisted and independently pinned; pass
both `frozen_manifest` and `frozen_manifest_sha256` on subsequent calls.
Append accepts unchanged existing scopes and fetches only new scopes. Rebuild
requires a pinned parent and replaces only explicitly supplied existing scopes.
Set `trusted_cffex_http`, `historical_enumeration`, and `historical_database`
at preparation time. `prepared.create_provider(credentials=...)` returns a row
provider for the permitted scopes. Evidence is revalidated at fetch and the
actual roster must match the supplied members, including empty scopes.

This is a controlled production interface: callers must verify frozen scopes
before cache selection. For corrections they must isolate the row cache and
exclude superseded Lake coverage before building and pinning a new revision.
The new provider defaults to `cache_default=False`. Enable caching only in an
explicitly fresh, isolated cache root through the controlled production entry
point. The plugin cannot enforce those boundaries on arbitrary DAL calls. Existing
catalog settings and historical pins retain their prior identity and behavior.

Use canonical ISO dates and one of `CFFEX.IF`, `CFFEX.IH`, `CFFEX.IC` or
`CFFEX.IM`. An empty member list requires explicit covered-empty evidence and
a completeness clock. The projection version covers product mapping, membership,
units and completeness. Change that version when those rules change.

Keep the exact manifest bytes together with the selected DAL revision records
and the Lake snapshot pin. Retain the original evidence files. A move or JSON
reformat with identical selected members, ticks and instants keeps the original
pin on append. Request `mode="rebuild"` for a replacement receipt, even at the
same value, or for changes to a member, lifecycle, multiplier or field clock.
Submit only the affected product-days. Replace their complete exports in the
publication input, retain unaffected pinned exports and read by the returned
new pin. Never use an automatic backfill over the old coverage for a correction.
A fresh row cache alone leaves that coverage intact. The provider cannot detect
unreported upstream changes to frozen days.

The scoped catalog identity also binds its production layout: timezone
`Asia/Shanghai`, units `index-points/CNY-per-point`, transform `identity`,
and symbol mapping `canonical-cffex-v1`. A parent manifest with a different
layout is rejected; use a separate source sequence for changed rules.

For a Lake controlled production call, the caller can pass a `prepare(path,
digest)` callback to `joseph_dal_lake.backfill.produce_catalog`. The callback
passes the supplied path and digest as `frozen_manifest` and
`frozen_manifest_sha256` to `prepare_catalog_scopes`, using the declared scopes,
mode and rules, then returns the registered `prepared.create_provider(...)`
and `prepared.manifest_bytes`. The caller must supply the exact parent snapshot
and evidence digest, authorize the exact target leaf, and retain both pins. The
host checks the layout and owns publication, isolated caches, and rejection of
partial revision replacements. The callback does not discover corrections or
establish the authority of the supplied roster and tick evidence.

Scoped tick records accept exactly `day`, `symbol`, `tick_size` and `known_at`.
Unit or mapping overrides inside a record are rejected. The rule identity binds
the catalog schema, market, exchange and completeness convention. This optional
integration requires a Lake build exposing the controlled production function.

The scoped producer records the enumeration source, document digest, archive
digest when applicable, observation and source modification times with each
nonempty row. It retains the source completeness time and publishes completeness
no earlier than the latest dependent row under the selected clock convention.
For an empty scope also supply `enumeration_sha256` pinned independently to the
archive digest, or to the document digest for direct quotes. The acquired sample
must attest the empty set and match that digest. The original enumeration and
tick files remain the caller's archival responsibility. Use product-day tick
files to bound the bytes checked during preparation and each isolated fetch.
