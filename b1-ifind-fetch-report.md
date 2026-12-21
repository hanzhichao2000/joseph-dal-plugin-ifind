# B1 iFinD fetch report

- Base: `17e8d3350e9dacc50137d85b98463921e139c5e3`.
- Head: the local commit containing this report (resolve with `git rev-parse HEAD`).
- Candidate DAL reference and editable overlay: `76ea3060e11ca5839720cbf0b15e9260454a33e9`.
- Status: partial; no capability is complete end-to-end or registered with ingest.

An experimental contract-day fetch requests the `amount` indicator separately,
then reuses the existing contract-day acquisition/parser. A fake proves the probe
precedes acquisition. A reported amount has conditional metadata set to None; an
absent amount is estimated using volume, multiplier and (high + low + close) / 3,
with the estimator identity, version, inputs and `amount_exact=False`. Missing
amount and margin are named; non-finite probe values fail. The probe treats request
and malformed-response errors as failures rather than as evidence of absence.
The indicator and its units have not been verified against the live vendor.

Focused tests: `.venv/bin/pytest -q tests/test_row_fetch.py tests/test_contract_day.py`
passed (49 tests). `.venv/bin/ruff check src tests` and `.venv/bin/ruff format
--check src tests` passed. The environment used the locked install, then a no-deps
editable overlay of the candidate; dependency pins were not changed. No live
acquisition or credentials were used. Ranked-window selection flip counts against
a vendor baseline are unavailable; no equality or zero flips is claimed.

Still required: scoped parity and complete fetch implementations for catalog,
bars, observations, resolved constituents, positions, execution costs, calendar,
authority and futures bars; contract-day end-to-end parity and admission; meaningful
ranking acceptance; and live vendor and unit verification. The candidate DAL's
row acquisition rejects multiple rows in one coverage cell, lacks several approved
schemas, and does not validate amount basis/estimator labels. B0 owns the shared
host fixes; unlabelled estimate refusal has not been demonstrated. Retaining all
legacy publish/acquire/read surfaces and deferring adapter binding and deletion is
intentional. No reingestion, lineage rebuild, external publication or push occurred.

## Continuation at DAL base 19f9b558cc1bb3e1cc9569e57a10780d46b4af82

The local editable DAL overlay resolves to the candidate checkout's `src/joseph_dal`;
its checked-out HEAD is the SHA above. Added caller-configured fetch functions for
calendar, contract/index five-minute bars, catalog rows, contract observations,
execution costs, daily index bars, resolved index constituents and member positions
from verified capture normalization. Added a generic DAL-schema row registration
factory using `RowFetchResult`; no unproven empty cells are attested. Contract-day
now supplies an explicit event timestamp. No futures-bars fetch was added.

The `legacy_registration` factory binds eleven existing reader classes to B0's
read-only `LegacyAdapter`; it still delegates to those legacy decoders. Tests admit
a pinned calendar revision, check adapter identity, scoped event parity and
read-only refusal; a separate pinned five-minute index-bar test compares adapter
and fetch values against the existing reader. A calendar fixture passes the actual
DAL `ingest` command and preflight, with discovery injected in the test. This does
not establish installed CLI provider discovery or end-to-end ingest for the other
capabilities. The DAL admission test refuses a contract-day estimate missing its
basis. A synthetic three-session example counts one near/far ranking flip; it is
not a live vendor acceptance result.

Remaining: production configuration and installed provider discovery, complete
scoped parity and DAL ingest tests for each other fetch, pin-container and all
legacy-layout adapter coverage, direct vendor probe/units validation, real ranked
window comparison, and removal of the old surfaces. No old surface was deleted:
the adapter still invokes existing readers and only two surface fixtures have
adapter parity evidence. Catalog completeness and metadata-only authority lineage
remain host/consumer boundaries; the row fetch does not claim either. The authority
fetch itself is not implemented. The resolved constituents function uses the
existing supported index mapping; absent weights remain named missing. Member
positions currently require existing local qualified capture evidence. Covered-empty
behavior has no iFinD attestation because no tested iFinD empty response establishes
it. The calendar ingest test uses injected discovery, not an installed entry point.
Live vendor acquisition remains unverified and no credentials were accessed.

Continuation verification: `.venv/bin/ruff check src tests` and
`.venv/bin/ruff format --check src tests` passed. Focused pytest across row fetch,
row migration, calendar, stream providers, contract day, constituents, execution
costs, daily index bars and member series passed: 136 tests.

## Continuation at DAL base db362de513a81261f223862d6104096d2e2985bf

The checked-out integration worktree initially matched the requested commit and
its editable binding. During verification its `batch.py`, README and tests became
uncommitted modifications from another worker; no DAL file was changed here. To
keep evidence bound to the exact committed base, tests used a read-only source
snapshot produced by `git archive db362de` under `/tmp/ifind-dal-db362de`, with
`PYTHONPATH=/tmp/ifind-dal-db362de/src`; Python's `joseph_dal.__file__` confirmed
that binding. The local editable install still points to the shared candidate.

The legacy adapter passes through the existing revision cutoff callback, and
contract-day exposes covered-empty only when its validated `empty.json` attests
it. Fixture-based pinned parity now covers contract day (including `empty.json`),
contract and index five-minute bars, calendar, catalog, observation, execution
costs, daily index bars, constituents, member positions and metadata-only
authority. Comparisons check original coverage and scoped decoded events; where
provided, cutoff callbacks also match. The authority comparison preserves its
metadata-only behavior and does not claim row-level lineage. A sample pin-container
fixture validates its independently recorded hash before adapting a nested revision
and rejects a changed pin container.

DAL `db362de` exposes the covered-empty callback but `_BatchSource.covered_empty`
requires every callback's result to occur in a partition manifest. Legacy iFinD
`empty.json` revisions do not have one. A real fixture test named
`test_legacy_empty_host_proof` is marked expected failure on that base for rerun
when the host fix lands; the callback itself is directly verified. The coordinator
confirmed the host owns the correction. Do not delete the associated old reader.

Added `register_constituents` for an already-constructed client and explicit
resolved index mapping, with the mapping included in its source identity. A fixture
exercises DAL ingest and admitted readback with injected discovery; it verifies
membership, unknown availability and named missing weights. This is a
preconstructed binding, not installed CLI entry-point discovery. Generic
`register_fetch` remains available for other explicitly configured fetches.

No legacy provider methods were removed: the adapter still delegates to those
readers, so deleting them would break replay. Remaining work includes production
installed discovery, complete fetch-to-legacy parity and ingest for other row
capabilities, independent decoder extraction before old reader deletion, and the
separate host/consumer boundaries for catalog completeness and metadata-only
authority. Live vendor amount indicator/units and real ranked-window acceptance
remain unverified; no credentials or live acquisition were used.

Verification against the committed-base snapshot: focused pytest across the
legacy, fetch, calendar, bars, contract-day, constituent, cost, daily-index,
member, catalog and authority tests passed 167 tests with one expected failure
for the DAL empty-host issue. `ruff check src tests` and `ruff format --check src
tests` passed. The continuation head is the local commit containing this report.

## Legacy empty-proof rerun at DAL cbb99bc63bb9482676be9d4c2263c6d9aab686b3

An exact-commit archive was extracted inside the worktree at
`.venv/dal-cbb99bc`; `PYTHONPATH` bound `joseph_dal` to its `src` directory and
its imported `__file__` was confirmed there. The existing real `empty.json`
fixture now passes the adapter callback, `_BatchSource.covered_empty`, and
pinned `preflight` with adapter provenance and zero decoded events. The former
expected-failure marker was removed. The affected legacy adapter, row migration,
stream provider, calendar and capability test set passed: 54 tests. Earlier
results at `db362de` are historical; the previously reported host empty-proof
blocker is resolved at this exact commit. Installed discovery, remaining fetch
parity and dependent legacy-reader removal remain as reported above.
