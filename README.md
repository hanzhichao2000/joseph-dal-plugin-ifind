# joseph-dal-ifind

iFinD provider plugin for the Joseph DAL row-provider contract. The plugin supplies
canonical rows, field clocks, units, mappings, missing diagnostics and source evidence
from vendor responses or explicitly authorized retained raw files. DAL owns revision
directories, partition manifests, receipts, expected records, lineage, version writes
and migration; this package does not publish, pin or replay revisions and registers no
legacy adapters.

## Scope

Production DAL acquisition supports CFFEX futures inputs and a restricted historical
single-day physical-contract slice for SHFE `rb`/`ag` and DCE `m`/`cs`. Commodity cells
use canonical identities such as `SHFE.rb2503` and `DCE.m2503`, mapped to uppercase vendor
codes with the correct suffix. The trade date must be strictly before the Shanghai current
date, `historical_database` must be false, and each physical cell maps and fetches only
its own contract directly from its canonical symbol (no `contracts_by_day` membership
requirement). Other products, product-batch commodity cells without a DAL binding, commodity catalog
  paths outside the explicit iFinD sector mode, execution costs and minute commodity paths
  remain rejected. CFFEX product-batch demands use the exchange-qualified product cell
  (`CFFEX.IF`), physical cells use canonical physical symbols, and commodity physical
  cells keep their canonical physical selection rules with canonical exchange-qualified
  `product` on rows.

The commodity path uses one `cmd_history_quotation` request with daily interval, `CPS=1`,
`Fill=Omit` and `open,high,low,close,volume,amount,openInterest,settlement`. It preserves
native values and the actual acquisition clock; `openInterest` maps to `open_interest` and
`settlement` to `settle` without claiming equivalence to CFFEX basic-data indicators.
Amount is reported from the same response without a turnover probe or estimation. Missing
amount and settlement remain missing, while listing/maturity dates, multiplier and margin
rate are explicitly unsupported in this slice. Native numeric units are not converted or
qualified as tonnes, lots or currency. Rows retain the parsed response content SHA-256 and
acquisition timestamp as evidence.

Production daily, observation and catalog providers validate the entire request before
credentials, real clients or transport. Unsupported or mixed-invalid requests fail without
  partial acquisition. Acquisition-time visibility does not prove historical publication,
  close time or replay visibility. Complete exchange catalog admission, lifecycle fields
  outside the explicit exchange or sector catalog modes, historical-database clocks and
  other exchanges/products remain unverified and fail closed. CZCE, INE and GFEX remain
  separate gaps.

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
| `ifind_calendar` | `trading-calendar` | live, file | `marketcode` |
| `ifind_contract_day` | `future-bar` | live, file | `contracts_by_day`, `historical_database` |
| `ifind_contract_catalog` | `future-contract-catalog` | live, file | `source`, `historical_database`, `trusted_cffex_http`, `reuse_history_archive` |
| `ifind_contract_observation` | `contract-observation` | live, file | `historical_database` |
| `ifind_execution_costs` | `execution-costs` | live, file | `contracts_by_day`, `historical_database` |
| `ifind_contract_bars` | `future-bar-minute` | live, file | `contracts_by_day`, `session_start`, `session_end`, `historical_database` |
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

### Entry-point inventory

Kept row providers are the eleven IDs in the table above. The `ifind_futures`
entry point keeps existing configurations working. It inherits contract selection,
symbol normalization and window explanations from the DAL futures filter. Activate
either `futures` or `ifind_futures` in a given run. Both own the same selectors.

Dropped provider entry points: `ifind` (legacy DataProvider), `ifind_futures_replay`,
`ifind_index_constituents_live` and `ifind_stock_bars`. There is no replacement
stock-daily provider. The console script `joseph-ifind` was also removed. Plugin-side
pinned revision modules and legacy-adapter registration are absent; DAL owns revisions,
receipts and lineage.

### Settings contracts

Settings are JSON-friendly and optional during discovery. Source identity includes
row-affecting semantic settings such as session bounds, `historical_database`, product
identity version and commodity mapping, and also `contracts_by_day` for
`ifind_execution_costs`, `ifind_contract_day` and `ifind_contract_bars`. Physical cells
do not read `contracts_by_day` at fetch time even though it is hashed into source
identity; see the migration section below.

- `contracts_by_day`: optional object mapping canonical ISO dates to nonempty unique
  lists of physical vendor contract codes, for example
  `{"2025-01-02": ["IF2501.CFE"]}`. When DAL supplies a request-scoped contract binding
  (`joseph_dal.current_contract_binding()`), product-batch cells on `ifind_contract_day`
  and `ifind_contract_bars` and day-only `ifind_execution_costs` cells fetch exactly the
  bound canonical contracts and ignore this plan. Without a binding entry for the cell,
  product-batch cells (`CFFEX.IF`) still require this plan: the plan must
  be nonempty, contain the cell day and list at least one matching CFFEX contract for
  the product. Physical daily and minute cells map directly to their single vendor
  contract via `vendor_contract_from_canonical` and `validate_daily_contract` without
  any `contracts_by_day` presence or membership lookup. Contract bars and execution
  costs remain CFFEX-only. Daily production rows accept a canonical CFFEX product-batch
  cell (`CFFEX.IF`) or a supported canonical physical cell (`CFFEX.IF2501`, `SHFE.rb2503`,
  `SHFE.ag2506`, `DCE.m2503`, `DCE.cs2503`); raw vendor symbols such as `IF2501.CFE` are
  rejected as cell identities before credentials are resolved. Other-market entries may
  remain unused in a CFFEX-only request. Commodity cells require a canonical physical
  symbol and reject product batches. An absent or empty plan is accepted at discovery and
  fails at fetch only when a product-batch bar or minute cell is requested, with a
  readable error naming `contracts_by_day`. `execution-costs` cells remain day-only and
  still require `contracts_by_day` for every requested day unless a binding supplies the
  contracts.
- `session_start` and `session_end`: whole-minute `HH:MM` or `HH:MM:SS` local times in
  `Asia/Shanghai` for minute bars; seconds or microseconds are rejected. Defaults are
  `09:30` and `15:00`; both must align to the grid of the requested cell interval (whole
  minutes for interval 1, the five-minute grid for interval 5) with start before end. For
  `ifind_contract_bars` a bound off the requested grid fails before any vendor call.
  Contract-bar responses with missing OHLC or volume columns or null values fail with the
  missing field names, and a bar outside the requested bounds fails naming the bar; no
  partial rows are returned.
- `historical_database`: boolean selecting the vendor historical-database request mode and
  its declared clock convention where that mode is supported. Commodity daily and
  observation cells require `false` and use actual acquisition clocks; sector catalog mode
  also requires `false` and uses observed acquisition clocks.
- `source`: `exchange` (default) preserves the explicit CFFEX exchange catalog. Only an
  explicit `ifind_sector` selection uses iFinD `data_pool` `p03291` with
  `iv_type=allcontract`, request date `YYYYMMDD`, and fields `p03291_f001` (date
  `YYYY/MM/DD`) through `p03291_f004` without colon aliases; `p03291_f002` must be an
  uppercase product plus year-month with a `.SHF`, `.DCE` or `.CFE` suffix. Supported
  products are `CFFEX.IF` (`091004001`), `CFFEX.IH` (`091004003`), `CFFEX.IC`
  (`091004004`), `CFFEX.IM` (`091004007`), `CFFEX.T` (`091004011`), `CFFEX.TF`
  (`091004012`), `CFFEX.TS` (`091004013`), `CFFEX.TL` (`091004014`), `SHFE.rb`
  (`091002006`), `SHFE.ag` (`091002010`), `DCE.m` (`091001006`) and `DCE.cs`
  (`091001016`) only. Other commodity sector mappings are not guessed. There is no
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
- `trusted_cffex_http` and `reuse_history_archive`: explicit transport trust and optional
  in-memory monthly archive reuse for CFFEX contract catalog reads only. The calendar
  provider accepts only `marketcode`, not these settings.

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
`'[{"day":"2025-01-02","symbol":"CFFEX.IF","interval":5}]'` for product contract bars,
`'[{"day":"2025-01-02","symbol":"CFFEX.IF2612","interval":5}]'` for direct physical contract
bars without a plan (interval `1` requests one-minute contract bars), or `'[{"day":"2025-01-02","symbol":"000300.SH","interval":5}]'` for
index bars.

## Row semantics

- `future-bar`: daily rows carry the canonical exchange-qualified contract symbol
  (`CFFEX.IF2612`), canonical exchange-qualified `product` (`CFFEX.IF`, or `SHFE.rb` for
  restricted commodity rows), OHLC, volume, open interest, settlement, lifecycle dates,
  multiplier and directional margin rates (below). A canonical product-batch cell (`CFFEX.IF`) returns
  rows for every configured contract of that product/day, with `subject` and `product`
  both equal to `CFFEX.IF` and `row.symbol` set to the canonical physical identity;
  multiple rows per product cell are supported by DAL row storage. A canonical physical
  cell (`CFFEX.IF2612`) returns exactly one row with `row.symbol == cell.symbol`, canonical
  `product` (`CFFEX.IF`) and no `subject` marker, so `cell_key` maps it to the physical
  cell while product rows map to the product cell. Physical cells fetch their one mapped
  vendor contract directly without `contracts_by_day`, including on a contract's listing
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
  physical symbol such as `CFFEX.IF2612`), explicit `interval` (1 or 5, as requested) and OHLCV. In `historical_database` mode
  one-minute rows keep the same bar-end clock convention as five-minute rows. A canonical
  CFFEX product cell (`CFFEX.IF`) fetches its configured plan contracts and emits rows
  with canonical `subject` and `product` (`CFFEX.IF`) and `cell_key` mapping to the
  canonical minute product cell. A canonical physical cell (`CFFEX.IF2612`) fetches that
  one vendor contract directly without `contracts_by_day` and emits rows with `symbol`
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

Product cells for `future-bar`, `future-bar-minute` and exchange-mode
`future-contract-catalog` use exchange-qualified product identities such as `CFFEX.IF`
(exchange catalog and product-batch bars remain CFFEX-only). Restricted commodity
identities `SHFE.rb`, `SHFE.ag`, `DCE.m` and `DCE.cs` are accepted as `ifind_sector`
catalog cells and as canonical `product` on commodity physical rows.

Bare product cells such as `IF` (and bare commodity codes such as `m` or `rb`) are retired
and rejected before credential resolution, client construction or vendor calls with a
migration `ValueError` naming the bare value as retired and the canonical replacement (for
example `IF` to `CFFEX.IF`). The host/plugin does not silently translate bare cells.

Row `product` and `subject` values on product-batch bars and `subject`/`product` on minute
product rows are canonical exchange-qualified strings. Physical daily rows keep their
physical `symbol` cell key and now carry canonical `product` (for example `CFFEX.IF` instead
of `IF` on CFFEX physical rows, and `SHFE.rb` instead of `RB` on SHFE physical rows).

For the canonical product-key migration, physical daily rows and minute rows changed
identity/content under their `contracts_by_day` source digest, so
`ifind_contract_day` and `ifind_contract_bars` also folded `product_identity_version`
(`exchange-qualified-product-v1`) into their `source_identity` digests (alongside the
`COMMODITY_MAPPING_VERSION`-fed commodity history identity).
Catalog and contract-observation rows already used canonical cell/product keys (or no
product field), so their source identities are unchanged. Legacy bare-product and legacy
`product='IF'` physical revisions written by earlier builds have a different `source` and:

- never cover a canonical demand under `local_first` discovery and are never merged with
  new-format rows;
- are never rewritten by this plugin;
- stay readable only with the earlier plugin build that wrote them (explicit legacy pins
  under the new build are refused on identity mismatch). Named incompatibility diagnostics
  for legacy pins and `local_first` candidates belong to DAL's admission layer.

Bound contracts are mapped to vendor codes before any credential use or vendor call; a
bound contract that cannot be mapped, or that does not belong to the requested product,
fails the fetch and is named in the error. Product rows carry canonical `product` and
`subject` with the physical contract in `symbol`; minute product cells honor the cell
interval (1 or 5). Daily bars for a bound commodity product (`SHFE.rb`) are fetched one
vendor request per contract. Bound minute bars and execution costs stay CFFEX-only, and
a bound commodity contract there is refused before any call. A binding does not change
any source identity, so plan-based and physical revisions are unaffected. Missing fields
are reported only through `missing`; there is no recovery loop in the plugin.
`tests/test_shfe_rb_example.py` is an offline `SHFE.rb` multi-contract example (cold, warm,
partial, conflicting binding, still-missing fields and offline `strict_local`) using
synthetic fixtures.

For direct physical-cell acquisition, physical daily and minute cells no longer read
`contracts_by_day` at fetch time: their vendor contract comes from the canonical cell
symbol, with no plan presence, day or membership lookup. Plan-based product-batch cells
still read `contracts_by_day` until catalog-derived binding replaces that lookup, so
`ifind_contract_day` and `ifind_contract_bars` keep `contracts_by_day` in their
`source_identity` digest and also fold in `cell_source_version`
(`direct-physical-cells-v1`) alongside `product_identity_version`
(`exchange-qualified-product-v1`), `historical_database`, `commodity_history` mapping
identity (daily) and `session_start`/`session_end` (minute). Keeping the plan in the
digest ensures different product plans never share a source identity, merge product
coverage or satisfy each other's pins in a shared cache.

Adding `cell_source_version` is a one-time source-identity invalidation for daily and
minute caches: every previously written daily or minute revision under an earlier
plan-bound or bare-product source digest (including canonical `product` rows and
physical rows fetched under a plan) fails source equality under this build. Consequently:

- legacy cached revisions are never read under or merged with the new source, and are
  never rewritten or deleted by this plugin;
- explicit legacy pins are refused on revision identity mismatch under this build and
  stay readable only with the plugin build that wrote them;
- unpinned `local_first` demand misses legacy plan-bound entries, fetches once cold under
  the new identity and then serves warm from the new revision;
- physical cells with unchanged plan and semantic settings reuse warm cache normally.
  Because `contracts_by_day` remains in the spec-level digest until binding lands,
  adding unrelated plan days also changes `source` and refetches physical rows once under
  the new identity rather than reusing the previous plan's cached revision.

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
