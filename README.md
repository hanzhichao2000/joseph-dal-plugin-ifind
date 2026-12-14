# joseph-dal-ifind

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
