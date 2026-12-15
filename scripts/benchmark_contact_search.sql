-- WARNING: NEVER RUN ON PRODUCTION. Non-production copies only; it creates and drops data/indexes.
-- Usage: psql -f scripts/benchmark_contact_search.sql <db>
-- Builds a skewed dataset, then runs the searches under EXPLAIN (ANALYZE, BUFFERS).
-- Adjust the user/alias ids to rows that exist in your copy. Record results by hand.
\set ON_ERROR_STOP on
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS btree_gin;

-- 1 alias with 100k contacts / 40k logs (alias id :big_alias), set before running
\set big_alias 1
INSERT INTO contact (user_id, alias_id, website_email, name, reply_email, created_at, updated_at)
SELECT u.id, :big_alias, 'c' || g || '@example' || (g % 50) || '.com',
       CASE WHEN g % 10 = 0 THEN 'Person ' || g END,
       'r' || g || '@bench.lan', now(), now()
FROM generate_series(1, 100000) g, (SELECT user_id AS id FROM alias WHERE id = :big_alias) u;

INSERT INTO email_log (user_id, contact_id, alias_id, mailbox_id, is_reply, blocked, created_at, updated_at)
SELECT c.user_id, c.id, c.alias_id, (SELECT mailbox_id FROM alias WHERE id = :big_alias),
       false, false, now() - (random() * interval '365 days'), now()
FROM contact c WHERE c.alias_id = :big_alias AND c.id % 5 < 2 AND (c.id % 5) IS NOT NULL
LIMIT 40000;
ANALYZE contact; ANALYZE email_log;

-- Paste the compiled SQL of get_contact_infos for each search below (literal_binds), e.g.:
-- EXPLAIN (ANALYZE, BUFFERS, TIMING OFF) <sql for query 'c1@example3.com'>;
-- Searches: full email, partial email, domain, partial name, 'a', no match, '' (broad).

-- Per candidate index: measure build time (\timing), size, WAL, then drop.
\timing on
SELECT pg_current_wal_lsn() AS lsn_before \gset
CREATE INDEX CONCURRENTLY bench_email_trgm ON contact USING gin (website_email gin_trgm_ops);
SELECT pg_size_pretty(pg_relation_size('bench_email_trgm')) AS size,
       pg_size_pretty(pg_wal_lsn_diff(pg_current_wal_lsn(), :'lsn_before')) AS wal;
-- re-run the EXPLAINs here
DROP INDEX CONCURRENTLY bench_email_trgm;

CREATE INDEX CONCURRENTLY bench_name_trgm ON contact USING gin (name gin_trgm_ops);
SELECT pg_size_pretty(pg_relation_size('bench_name_trgm'));
DROP INDEX CONCURRENTLY bench_name_trgm;

CREATE INDEX CONCURRENTLY bench_alias_email_trgm ON contact USING gin (alias_id, website_email gin_trgm_ops);
SELECT pg_size_pretty(pg_relation_size('bench_alias_email_trgm'));
DROP INDEX CONCURRENTLY bench_alias_email_trgm;

-- Insert throughput: run with and without each index (pgbench or \timing).
