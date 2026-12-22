# joseph-dal-ifind

## Declared availability clocks

For daily post-EOD data with unknown source publication time, 17:00
Asia/Shanghai is a declared backtest assumption, not a measured arrival time.
Explicit later clocks, including existing 18:00 revisions, are preserved. The
fee convention remains 09:00 and bar availability remains at bar end. Label
outputs using this assumption: `database post-EOD convention; not historical real-time arrival proof.`

## Dated index constituents

The bounded `publish-index-constituents` command queries one index and trading date
through iFinD `data_pool` (`p03291`). It supports SSE 50 (`000016.SH`, block
`001005260`) and CSI 300 (`000300.SH`, block `001005290`). For CSI 300, the
observed 2023-12-11 list matches the 2023 year-end ETF holdings; that later
comparison does not establish historical availability or same-day completeness.
Other index mappings are not assumed to be supported.
Use a private destination only where the account terms allow storage:

```sh
joseph-ifind publish-index-constituents /private/path/sample \
  --index 000016.SH --trade-date 2023-12-11
```

`joseph_dal_ifind.index_constituents.read_published` verifies the stored revision
and returns its observation for a retrospective lookup. The installed
`ifind_index_constituents` DAL provider admits that same revision. The provider
has no verified historical availability clock or independent completeness
certification for arbitrary dates, so `known_at` is null and `complete` is false.
The point-in-time DAL reader therefore reports an incomplete-membership gap;
a retrospective list does not establish what was known at a past decision time.
No weights are supplied. Invalid, duplicate or empty responses fail rather than
being treated as a complete empty index. There is one source call per date and
no automatic retries. Use explicitly pinned revisions; closed-week cache
reuse is unsupported because the provider cannot establish that boundary.
Historical `index_constituents` receipts remain readable through the installed
read-only `ifind_pinned_index_constituents` provider.

## Published daily stock observations

The file-only `ifind_stock_bars` provider reads previously published
`ifind-stock-daily-1` revisions through the existing DAL `spot-bar` preflight
and stream interfaces. Use `open_stock_bars_stream(preflight_result.revisions)`
to order multiple revisions by acquisition time. Coverage contains only returned
stock/date rows with all seven fields; missing dates and incomplete rows remain
gaps. Rows include iFinD `preClose`, OHLC,
volume and amount, with the original `CPS=1` request labelled
`ifind-CPS-1`; the label does not assert a verified adjustment convention.
The stream timestamp is the UTC acquisition time, while each row's `known_at`
is null. A retained observation therefore does not assert that these values
were visible at an earlier historical decision time. This provider reads local
revisions only and does not acquire or retry data. Automatic closed-week cache
reuse is unsupported; supply explicit pinned revisions.
Historical `daily_bars` receipts remain readable through the installed
read-only `ifind_pinned_stock_bars` provider.

## Published daily index observations

The file-only `ifind_index_daily_bars` provider reads pinned `spot-bar`
revisions with schema `ifind-index-daily-1`. This is distinct from the existing
five-minute `ifind_index_bars` provider. Use `open_index_daily_stream` for
multi-revision reads. Coverage requires all six OHLC, volume and amount
fields. Rows preserve iFinD's `CPS=1` request label and `known_at=None`; the
stream time is a conservative local capture time, not proof of historical
availability. Automatic closed-week cache reuse is unsupported.
Historical `index_bars` receipts remain readable through the installed
read-only `ifind_pinned_index_daily_bars` provider.

## Daily contract and spot batch

For an authorized closed interval, call
`joseph_dal_ifind.daily_quotes.fetch_daily(client, symbols, start, end)`
with an existing `IfindClient`, physical CFFEX or SHFE codes or SH/SZ spot index codes,
and inclusive dates. One `cmd_history_quotation` query requests distinct
symbols with `Interval=D`, `CPS=1` and `Fill=Omit`. The caller sizes each
batch within the client response limit and checks exact expected coverage.
Omitted symbols and dates remain gaps. For CFFEX and spot indices, rows with null
fields remain gaps; SHFE rows with any null field are rejected. Invalid responses
fail without retries.

Each row contains symbol, ISO day, OHLC, volume, reported amount and
`known_at=None`. Values retain provider units. Confirm units, price basis,
listing evidence and publication times independently before using a historical
snapshot. The helper neither publishes data nor changes file-only providers.

`fetch_shfe_daily` is the strict physical SHFE adapter. The caller supplies the
complete, independently established `expected_days` calendar inside the requested
interval. Missing or unexpected dates, incomplete rows, duplicate dates and malformed
values fail; `Fill=Omit` does not turn a missing day into a zero. Raw values retain
unknown units by default. With `normalize=True`, the caller must explicitly supply a
verified `UnitProfile` covering the same contract, whole requested range and all six
fields, with nonempty evidence. The currently supported profile specifies price in
CNY/tonne, volume in lots and amount in CNY 10,000; only then is a separate
`normalized` amount in CNY calculated, preserving the original value. A profile is a
caller assertion, not supplier certification. No evidence or calendar is inferred from
code syntax, and the previously observed RB2505 sample does not establish units for
other contracts or dates. This helper does not publish observations.

## Offline SHFE daily replay

`joseph_dal_ifind.futures_daily_replay.publish_replay` publishes a private,
content-pinned `ifind` futures-bars revision with Parquet bars and metadata.
Supply an independent expected trading calendar, the six raw fields, a matching
unit profile, request and source SHA-256 hashes, and the actual UTC capture time.
The retained record is the independent pin for `read_replay`. The provider is
`ifind_futures_replay`. Missing rows and fields are errors; the source unit for
amount is CNY 10,000 and the stored value is not normalized.

The synthetic 09:00–15:00 Shanghai replay clock ends at 15:00 and assigns
`known_at` to that end solely for experiments. `pit.mode=not_applicable` means
this is **not** evidence that the historical data was available at that time;
`fetched_at` is retained separately. The clock is not an exchange session
schedule and must not be used as evidence of tradable opening observations.

## Optional monthly archive reuse

For a sequential historical batch, construct one `IfindClient` with
`reuse_history_archive=True`. Calendar and historical catalog reads can share
the last validated CFFEX monthly ZIP in memory. A hit checks the archive URL,
SHA-256 and the same explicit plaintext transport trust requirement. Each
catalog request still validates the requested daily CSV and product, and
retains the original ZIP observation time. This option does not cache iFinD
metadata requests. It defaults to off and writes nothing to disk.

## Explicit live constituent gaps

`ifind_index_constituents_live` is an opt-in DAL batch provider for a single
explicitly authorized index/date gap. It calls the same iFinD data-pool source
once and publishes a private revision. The existing file-only
`ifind_index_constituents` provider remains available. An exclusive claim in
the caller's target directory prevents a second dispatch of the same coordinate
in that directory, including after an uncertain failure; use pinned replay to
read the retained revision offline. The provider does not retry automatically.
The raw observation still has `complete=False` and `known_at=None`: acquisition
can fill a raw-source gap but does not certify a point-in-time constituent set.

## Execution costs

The installed `ifind_execution_costs` entry in `joseph_dal_ifind.capabilities`
supplies rows to DAL. For an authorized acquisition, configure the exact physical
contracts for each day in a JSON source-data file. For example,

```json
{"dal":{"providers":{"ifind_execution_costs":{
  "contracts_by_day":{"2026-12-11":["IF2612.CFE","IF2701.CFE"]},
  "historical_database":true
}}}}
```

Use DAL ingest with `--provider ifind_execution_costs --capability execution-costs`,
`--source-data source.json` and `--cells '[{"day":"2026-12-11","symbol":null}]'`.
This live request can incur vendor charges. DAL resolves credentials at acquisition.
Keep credentials out of source settings. The contract list and clock convention
determine the revision source. Supply all contracts needed for each day.

The default clock is the actual observation time. Historical database mode uses
09:00 Asia/Shanghai as a convention for effective-day fees. The row's
`provenance.acquisition` retains the observation time, original contract code,
fee units and null mappings. Read fees with
`ExecutionCostInputs(revision).fee("CFFEX.IF2612", day, at)`.

Offline runs require independently verified fee pins. Select only the needed
provider IDs during batch discovery. For existing JSON revisions use
the installed read-only `ifind_pinned_execution_costs` provider (or
`legacy_registration("ifind_pinned_execution_costs")`) with the expected cost
record. The installed `ifind_execution_costs` entry remains the row-capable
provider used by DAL ingest above; the pinned entry is a separate read-only
historical reader.
To combine historical raw receipts, pass
`daily_cost_rows({if_root: if_pin, ic_root: ic_pin}, trading_day=day,
expected_products={"IF", "IC"})` to DAL's `register_row_provider` with
`registry=default_registry()`. The projection verifies source pins, product
coverage, unique symbols and pre-open visibility. Each row retains its original
receipt identity and raw acquisition values. A contract-authority pin alone
cannot establish execution costs.

## Physical futures member positions

The file-only `ifind_member_positions` provider reads pinned schema 1
`future-member-positions` revisions. Historical `futures-member-positions`
receipts remain readable through the installed read-only
`ifind_pinned_member_positions` provider.
Publication and replay need a DAL build with `joseph_dal.futures_member_positions`
([upstream change](https://github.com/hanzhichao2000/joseph-dal/pull/85)).
The DAL dependency tracks upstream `main` during development. The lock records
the exact commit used for row discovery and execution-cost reads. DAL provides
the built-in `futures` filter. The iFinD adapter remains `ifind_futures`. Activate
only one of them in a configuration: they own the same selectors. New futures
receipts record the `joseph-dal` distribution version; earlier receipts may
record the retired provider version and are not rewritten by this migration.
To actively select the latest DAL main, refresh with:

```sh
uv lock --refresh --upgrade-package joseph-dal
```

Confirm the commit resolved in `uv.lock` matches the intended DAL main before
installing. Install the locked versions with `uv sync --locked --no-editable` and use the
environment's Python for the commands below. A normal locked sync does not
update the lock. Installing a wheel with pip does not read `uv.lock`, so a
`main` declaration alone does not identify the installed commit. Offline replay
requires no credential.

For the two qualified IH days use an authorized private capture directory
and the reviewed mapping CSV. Only `--acquire` loads the refresh token via
the standard credential provider and calls the data service. It sends at most
80 data requests with no automatic retry. Keep partial captures for diagnosis.

```sh
umask 077
python -m joseph_dal_ifind.member_sample "$mapping" "$capture" --acquire
python -m joseph_dal_ifind.member_sample "$mapping" "$capture" --publish "$revision" > "$pin"
```

For historical IH data, `member_series.publish_series` takes captured
`date_sequence` paths, a date-to-physical-contract mapping, the digest of
the independently verified qualification manifest and a fresh destination.
Preserve the returned pin separately. Each raw JSON has a sibling `.meta`
file binding its digest, request and acquisition clock. Use blank fill and
verify source ranks for each side independently. Keep the account-specific
mapping and raw evidence private. A partial list stays unproven. Neither path
establishes historical publication times.

## Experimental contract-day row fetch

`joseph_dal_ifind.row_fetch.fetch_contract_day` accepts explicitly resolved
contracts for each requested product/day cell and an existing client. It probes
`amount` separately before fetching the existing contract-day sample. A returned
amount is marked `vendor_reported`; an absent amount is estimated from volume,
multiplier and typical price with explicit estimator metadata. Missing inputs are
named in `missing`. Probe errors and non-finite amounts fail rather than silently
selecting an estimate. This experimental function is not yet bound to DAL ingest;
its vendor indicator, units, live behavior and ranking effects remain unverified.

The experimental row-fetch module also exposes caller-configured calendar,
five-minute bars, catalog rows, contract observations, daily
index bars, resolved constituents and captured member positions. These functions
accept explicit clients or evidence mappings; they do not supply credentials or
perform publication. `register_fetch` wraps a configured callback in the DAL row
provider contract, and `legacy_registration` binds existing pinned readers to
DAL's read-only legacy adapter. The calendar ingest test injects its registration;
installed CLI discovery is not yet configured for these experimental fetches.
Catalog rows alone do not establish catalog completeness. Historical clocks and
membership completeness retain the limitations described above.

For an existing client and explicit index-ID-to-iFinD-code mapping,
`register_constituents(client, index_codes=...)` creates a preconfigured DAL row
registration. The mapping is copied and included in the source identity so two
mappings do not share revisions. The caller supplies the client; the registration
does not retrieve credentials. Legacy adapter registrations retain supported
closed-week callbacks and expose the existing contract-day empty evidence through
the DAL legacy callback. DAL reads this evidence
through the legacy decoder without requiring a partition manifest.

## Pinned read-only historical providers

The canonical installed provider IDs (`ifind_calendar`,
`ifind_contract_authority`, `ifind_contract_bars`, `ifind_index_bars`,
`ifind_contract_day`, `ifind_contract_catalog`, `ifind_contract_observation`,
`ifind_execution_costs`, `ifind_stock_bars`, `ifind_index_daily_bars`,
`ifind_index_constituents`, and `ifind_member_positions`) read and admit
current canonical revisions. Retained revisions with retired capability
identities are exposed through distinct `ifind_pinned_*` read-only legacy
adapters, together with the research calendar, research contract catalog, and
study-window providers. Every pinned provider resolves the same object through
its module `DAL_PROVIDERS` declaration and its `joseph_dal.providers` entry
point, and reads retain the original receipt capability, schema, and source
without network access or credentials.

## Commodity daily archive providers

The file-only `ifind_archive_day`, `ifind_archive_catalog`,
`ifind_archive_calendar` and `ifind_archive_zero_cost_model` providers read
retained commodity archive revisions through DAL's read-only legacy adapter.
`ifind_archive_day` requires `IFIND_RESEARCH_DAY_ROOT` to verify turnover
lineage against the retained `research-futures-day` source; that capability is
read only as immutable lineage and is not registered or routed. Coverage
validation requires every requested day and index cell, exact per-day rows and
field-level visibility clocks. Consumer admission applies cutoff rules; the
providers never receive a consumer cutoff. The zero-fee execution-cost model is
identified explicitly by source `huatai_zero_cost_model` and schema `1`; it
rejects nonzero or missing fees rather than synthesizing a value. These
providers resolve the same object through module `DAL_PROVIDERS` declarations
and `joseph_dal.providers` entry points, without network access, credentials,
TSL, or synthetic rows.
