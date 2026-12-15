# Contact search performance (`get_contact_infos`)

## Problem
`get_contact_infos()` used to sum `email_log` for **every** contact of the alias in an
inner query, join `email_log` a second time in the outer query, and only then apply the
`contact_id` and `ILIKE '%q%'` filters. For an alias with ~95k contacts every search
aggregated logs for all of them.

## Fix
Contacts are narrowed first (`alias_id`, optional `contact_id`, optional `ILIKE` on
`website_email`/`name`) in a `matched` subquery. A `stats` subquery sums `email_log`
only for those ids. The outer query joins the latest log with
`ON contact_id = Contact.id AND created_at = stats.max`, which returns the same rows as
the old `WHERE created_at = max OR max IS NULL` (ties give duplicate rows as before;
contacts without logs get one NULL log). `email_log.created_at` is NOT NULL (ModelMixin),
so NULL timestamps cannot make the two forms differ. The search condition now appears
once in the SQL.

**Not faster:** a page with no search, or a broad search (empty, or e.g. `a`), still
matches every contact, so logs are still summed for all ~95k contacts. Without an
`EmailLog.alias_id` condition the planner may still read all of `email_log` there.
Follow-up A below is the fix for that case (high priority).

## EmailLog.alias_id invariant (not relied upon)
- `email_log.alias_id` is nullable (`app/models.py`), added in 2021 without a backfill
  (`migrations/versions/2021_071112_f3f19998b755_.py`).
- The only backfill is the manual CLI `fill-up-email-log-alias`; nothing shows it ran in production.
- Current `EmailLog.create` callers set it, old rows may be NULL.

Check on a production replica first:

```sql
SELECT count(*) FROM email_log el JOIN contact c ON c.id = el.contact_id
WHERE el.alias_id IS DISTINCT FROM c.alias_id;
```

Follow-up A: if it returns 0 (or after backfill + NOT NULL), add `EmailLog.alias_id == alias.id`
to the joins.

## Count query
The template only uses `nb_contact > PAGE_LIMIT or page > 0`, so the count is capped:
`LIMIT PAGE_LIMIT + 1`. The UI is unchanged.

## EXPLAIN comparison
Run on an empty alias in the test Postgres 17 (`EXPLAIN (ANALYZE, BUFFERS, TIMING OFF)`,
both queries compiled with `literal_binds`, search `example`). **Tiny dataset: illustrative
only, no timings can be inferred.**
- Legacy: the `GroupAggregate` over `uq_contact` + `ix_email_log_contact_id` covers every
  contact of the alias (no `Filter`); the `ILIKE` is applied only in the outer scan.
- New: the same `ILIKE` filter is applied on the `uq_contact` scan feeding the
  `GroupAggregate`, so `email_log` is only visited for matching contacts.

To reproduce on representative data, compile both queries the same way and run EXPLAIN on a
copy of the data (`scripts/benchmark_contact_search.sql` builds a skewed dataset). Expect
`ix_email_log_contact_id` for narrow searches and a sequential scan when many contacts match.

## Trigram evaluation (optional, no migration added)
Candidates: B-tree only; `GIN (website_email gin_trgm_ops)`; `GIN (name gin_trgm_ops)`;
`btree_gin (alias_id, website_email gin_trgm_ops)`. Searches: full email, partial email,
common domain, partial name, short strings, no result, broad, small and huge alias.
Metrics: time, shared buffers hit/read, `pg_relation_size`, insert throughput and
latency, build time, WAL (LSN diff). Recommendation: no trigram migration until
benchmarked on representative data; if adopted, a separate concurrent,
non-transactional Alembic migration with downgrade.

## Remaining risks
- Broad/empty searches are not improved (see above).
- Duplicate rows for equal latest timestamps still affect pagination (existing behaviour).
- `ILIKE '%q%'` still scans the alias's contacts via `uq_contact`.
