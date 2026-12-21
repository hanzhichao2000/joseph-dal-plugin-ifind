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
