-- Differences planted in the new database, to be found as the two are held against each other. The
-- line above each is what has to be named.
SELECT relname AS compressed FROM pg_class WHERE relname ~ '^_hyper_1_.*_chunk_compressed$' AND relkind = 'r' ORDER BY 1 LIMIT 1 \gset
SELECT c.relname AS aggregate FROM pg_class c JOIN pg_inherits ON inhrelid = c.oid JOIN timescaledb_information.continuous_aggregates ON inhparent = to_regclass(format('%I.%I', materialization_hypertable_schema, materialization_hypertable_name)) WHERE view_name = 'check_results_hourly' AND c.relkind = 'r' LIMIT 1 \gset
SELECT job_id AS retention FROM timescaledb_information.jobs WHERE proc_name = 'policy_retention' AND hypertable_name = 'check_results' \gset
-- finds: luxswirl: rows of public.checks
UPDATE checks SET display_name = 'other' WHERE display_name = 'filled 1';
-- finds: luxswirl: rows of own.many
UPDATE own.many SET f = NULL WHERE id > 10;
-- finds: luxswirl: rows of own.pairs
DELETE FROM own.pairs;
-- finds: luxswirl: stored in _timescaledb_internal._hyper_
UPDATE check_results SET latency_ms = 0 WHERE timestamp > now() - interval '3 days';
-- finds: luxswirl: stored in _timescaledb_internal._hyper_1_
SELECT format('UPDATE _timescaledb_internal.%I SET latency_ms = NULL', :'compressed') \gexec
-- finds: luxswirl: stored in _timescaledb_internal._hyper_5_
SELECT format('DELETE FROM _timescaledb_internal.%I', :'aggregate') \gexec
-- finds: luxswirl: materialized view own.mv
REFRESH MATERIALIZED VIEW own.mv WITH NO DATA;
-- finds: luxswirl: large object 4242
SELECT lo_unlink(4242);
-- finds: luxswirl: large object 4243
SELECT lo_put(4243, 9000, 'AFTER a hole');
-- finds: luxswirl: sequence public.counted
SELECT setval('counted', 1);
-- finds: luxswirl: defined: SEQUENCE public.counted
ALTER SEQUENCE counted INCREMENT 5;
-- finds: luxswirl: defined: VIEW own.v
CREATE OR REPLACE VIEW own.v AS SELECT * FROM own.t WHERE id < 11;
-- finds: luxswirl: defined: INDEX own.t_n
DROP INDEX own.t_n;
CREATE INDEX t_n ON own.t (n) WHERE id > 5;
-- finds: luxswirl: defined: ROW SECURITY own.t
ALTER TABLE own.t DISABLE ROW LEVEL SECURITY;
-- finds: luxswirl: defined: POLICY own.t mine
DROP POLICY mine ON own.t;
-- finds: luxswirl: defined: FUNCTION own.job
CREATE OR REPLACE FUNCTION own.job(int, jsonb) RETURNS void LANGUAGE sql AS 'SELECT 2';
-- finds: luxswirl: defined: TRIGGER own.t touched
ALTER TABLE own.t DISABLE TRIGGER touched;
-- finds: luxswirl: defined: TABLE own.kid
ALTER TABLE own.kid DROP CONSTRAINT named, ADD CONSTRAINT named CHECK (extra > 1) NOT VALID;
-- finds: luxswirl: defined: TYPE own.mood
ALTER TYPE own.mood RENAME VALUE 'c' TO 'z';
-- finds: luxswirl: defined: COMMENT own.TABLE t
COMMENT ON TABLE own.t IS NULL;
-- finds: luxswirl: defined: STATISTICS own.st
DROP STATISTICS own.st;
-- finds: luxswirl: defined: ACL SCHEMA own
REVOKE USAGE ON SCHEMA own FROM grp;
-- finds: luxswirl: defined: ACL own.COLUMN t.n
REVOKE SELECT (n) ON own.t FROM grp;
-- finds: luxswirl: defined: ACL public.TABLE checks
REVOKE SELECT ON checks FROM reader;
-- finds: luxswirl: defined: ACL _timescaledb_catalog.TABLE hypertable
GRANT INSERT ON _timescaledb_catalog.hypertable TO reader;
-- finds: luxswirl: defined: ACL SCHEMA _timescaledb_config
REVOKE USAGE ON SCHEMA _timescaledb_config FROM PUBLIC;
-- finds: luxswirl: defined: DEFAULT ACL own.DEFAULT PRIVILEGES FOR TABLES
ALTER DEFAULT PRIVILEGES IN SCHEMA own REVOKE SELECT ON TABLES FROM grp;
-- finds: luxswirl: defined: USER MAPPING USER MAPPING reader SERVER away
ALTER USER MAPPING FOR reader SERVER away OPTIONS (SET password 'another secret');
-- finds: luxswirl: defined: TABLE own.t:
ALTER TABLE own.t ALTER COLUMN p SET DEFAULT 2;
-- finds: luxswirl: defined: TABLE own.pairs
ALTER TABLE own.pairs OWNER TO reader;
-- finds: luxswirl: right to pg_stat_statements_reset
REVOKE EXECUTE ON FUNCTION pg_stat_statements_reset(oid, oid, bigint) FROM reader;
-- finds: luxswirl: job 1
SELECT alter_job(:retention, config => jsonb_set(config, '{drop_after}', '"1 day"')) FROM timescaledb_information.jobs WHERE job_id = :retention;
-- finds: role reader
ALTER ROLE reader PASSWORD 'other';
-- finds: setting statement_timeout of reader in luxswirl
ALTER ROLE reader IN DATABASE luxswirl RESET statement_timeout;
-- finds: member "O'dd role" of grp
REVOKE grp FROM "O'dd role";
-- finds: right on the setting log_min_duration_statement
REVOKE SET ON PARAMETER log_min_duration_statement FROM reader;
-- finds: comment on the role reader
COMMENT ON ROLE reader IS NULL;
-- finds: database icu
ALTER DATABASE icu OWNER TO reader;
-- finds: tpl: rows of public.precious
\c tpl
DELETE FROM precious WHERE n = 7;
-- finds: latin: rows of public.w
\c latin
UPDATE w SET t = 'x';
-- finds: aged: defined: ACL _timescaledb_catalog.SEQUENCE chunk_id_seq
\c aged
GRANT USAGE ON SEQUENCE _timescaledb_catalog.chunk_id_seq TO reader;
-- finds: aged: defined: ACL public.FUNCTION pgstattuple(relname text,
REVOKE EXECUTE ON FUNCTION pgstattuple(text) FROM reader;
-- finds: aged: defined: ACL public.FUNCTION dblink_connect_u(text)
GRANT EXECUTE ON FUNCTION dblink_connect_u(text) TO reader;
-- finds: left_over: defined: ACL _timescaledb_internal.TABLE bgw_job_stat_history
\c left_over
GRANT INSERT ON _timescaledb_internal.bgw_job_stat_history TO reader;
