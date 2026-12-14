# joseph-dal-ifind

## Dated index constituents

The bounded `publish-index-constituents` command queries one index and trading date
through iFinD `data_pool` (`p03291`). It currently supports only SSE 50
(`000016.SH`, block `001005260`), the mapping checked against an independently
retained dated list. Other mappings and dates are not assumed to be supported.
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
no automatic retries.
