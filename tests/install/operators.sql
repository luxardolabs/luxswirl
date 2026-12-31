-- What an operator can have beside LuxSwirl's own: a thing of every kind that a move to another
-- PostgreSQL could change, leave out, or take for a change where there is none.
SET client_min_messages = error;
SET client_encoding = 'UTF8';

-- Roles, and rights given, taken back and passed on.
CREATE ROLE "O'dd role" LOGIN PASSWORD 'p\w''d' VALID UNTIL '2030-01-01';
CREATE ROLE grp NOLOGIN;
GRANT grp TO reader WITH ADMIN OPTION;
GRANT grp TO "O'dd role" WITH INHERIT FALSE, SET FALSE;
ALTER ROLE reader SET work_mem = '5MB';
GRANT SET ON PARAMETER log_min_duration_statement TO reader;
COMMENT ON ROLE reader IS 'reads';
CREATE ROLE gone LOGIN PASSWORD 'x';
GRANT SELECT ON check_results, checks TO gone;
REVOKE ALL ON check_results, checks FROM gone;
DROP ROLE gone;
GRANT SELECT (id) ON agents TO reader;
REVOKE SELECT (id) ON agents FROM reader;
GRANT ALL ON alerts TO reader WITH GRANT OPTION;
GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO reader;
ALTER DEFAULT PRIVILEGES GRANT ALL ON TABLES TO grp;
GRANT CONNECT ON DATABASE luxswirl TO reader;
REVOKE CONNECT ON DATABASE luxswirl FROM PUBLIC;
COMMENT ON DATABASE luxswirl IS 'monitoring';

-- A schema with all kinds of things in it.
CREATE SCHEMA own AUTHORIZATION reader;
GRANT USAGE ON SCHEMA own TO grp;
CREATE TYPE own.mood AS ENUM ('a', 'b', 'c');
CREATE DOMAIN own.pos AS int NOT NULL CHECK (VALUE > 0);
CREATE TYPE own.pair AS (a int, b text);
CREATE COLLATION own.de (provider = icu, locale = 'de-DE', deterministic = false);
CREATE TABLE own.t (id int GENERATED ALWAYS AS IDENTITY PRIMARY KEY, m own.mood, p own.pos DEFAULT 1, g int GENERATED ALWAYS AS (length(n)) STORED, n text COLLATE "C" DEFAULT 'x' CHECK (n <> 'bad'));
INSERT INTO own.t (m, n) SELECT 'a', 'row ' || i FROM generate_series(1, 1000) i;
CREATE TABLE own.kid (extra int NOT NULL, CONSTRAINT named CHECK (extra > 0)) INHERITS (own.t);
INSERT INTO own.kid (id, m, n, extra) VALUES (5001, 'b', 'kid', 1);
CREATE UNLOGGED TABLE own.unlogged AS SELECT generate_series(1, 100) i;
CREATE TABLE own.parted (id int, k int NOT NULL, PRIMARY KEY (id, k)) PARTITION BY RANGE (k);
CREATE TABLE own.parted1 PARTITION OF own.parted FOR VALUES FROM (0) TO (10);
CREATE TABLE own.parted2 PARTITION OF own.parted FOR VALUES FROM (10) TO (20);
INSERT INTO own.parted SELECT i, i % 20 FROM generate_series(1, 100) i;
CREATE TABLE own.refers (id int, k int, FOREIGN KEY (id, k) REFERENCES own.parted) PARTITION BY RANGE (k);
CREATE TABLE own.refers1 PARTITION OF own.refers FOR VALUES FROM (0) TO (20);
INSERT INTO own.refers SELECT id, k FROM own.parted;
CREATE TABLE own.renamed (a int NOT NULL, b text NOT NULL, c int, EXCLUDE USING btree (a WITH =));
ALTER TABLE own.renamed RENAME TO after;
ALTER TABLE own.after RENAME a TO aa;
ALTER TABLE own.after DROP c;
INSERT INTO own.after VALUES (1, 'x');
CREATE TABLE own.many AS SELECT i AS id, i * 1.1::float8 AS f, i * 0.3::float4 AS r, now() + i * interval '1 hour' AS at, i * interval '1 day 1 hour' AS every,
  i::money AS cash, decode(md5(i::text), 'hex') AS b, ARRAY[i, NULL, 3] AS a, jsonb_build_object('i', i) AS j, NULL::text AS nothing, '192.0.2.1'::inet AS ip,
  int4range(i, i + 5) AS span, to_tsvector('english', 'cats and dogs') AS words FROM generate_series(1, 5000) i;
ALTER TABLE own.many ADD CONSTRAINT late CHECK (id > 10) NOT VALID;
CREATE TABLE own.words (w text COLLATE own.de PRIMARY KEY);
INSERT INTO own.words VALUES ('ä'), ('Z');
CREATE TABLE own.pairs (p own.pair, ps own.pair[]);
INSERT INTO own.pairs VALUES ((1, 'x,"y'), ARRAY[(2, NULL)::own.pair]);
CREATE STATISTICS own.st ON m, n FROM own.t;
COMMENT ON TABLE own.t IS 'a comment';
GRANT SELECT (n) ON own.t TO grp;
ALTER DEFAULT PRIVILEGES IN SCHEMA own GRANT SELECT ON TABLES TO grp;
ALTER TABLE own.t ENABLE ROW LEVEL SECURITY;
CREATE POLICY mine ON own.t USING (id < 100);

CREATE FUNCTION own.touched() RETURNS trigger LANGUAGE plpgsql AS 'BEGIN RETURN NEW; END';
CREATE TRIGGER touched BEFORE INSERT ON own.t FOR EACH ROW EXECUTE FUNCTION own.touched();
REVOKE EXECUTE ON FUNCTION own.touched() FROM PUBLIC;
CREATE FUNCTION own.big(a int DEFAULT 1, b text DEFAULT 'x (y)') RETURNS TABLE (x int, y text) LANGUAGE plpgsql AS $$
BEGIN
  -- a comment of its own

  RETURN QUERY SELECT (a + 1), b::text;
END $$;
CREATE FUNCTION own.modern(a int) RETURNS int LANGUAGE sql IMMUTABLE BEGIN ATOMIC SELECT (a + 1) * 2; END;
CREATE PROCEDURE own.proc() LANGUAGE sql AS 'SELECT 1';
CREATE AGGREGATE own.total(int) (SFUNC = int4pl, STYPE = int, INITCOND = '0');
CREATE OPERATOR own.=== (LEFTARG = int, RIGHTARG = int, FUNCTION = int4eq);
CREATE FUNCTION own.noted() RETURNS event_trigger LANGUAGE plpgsql AS 'BEGIN END';
CREATE EVENT TRIGGER noted ON ddl_command_end EXECUTE FUNCTION own.noted();
CREATE RULE kept AS ON DELETE TO own.after DO INSTEAD NOTHING;
CREATE INDEX t_n ON own.t (lower(n)) WHERE id > 5;
CREATE INDEX many_id ON own.many ((own.modern(id))) INCLUDE (f) WHERE (id = ANY (ARRAY[1, 2, 3]));
CREATE INDEX ON own.many USING gin (j);
CREATE INDEX ON own.many USING brin (at);

CREATE VIEW own.v AS SELECT * FROM own.t WHERE id < 10;
CREATE VIEW own.grouped AS SELECT m, p, count(*) AS n, max(length(n)) FROM own.t WHERE m IN ('a', 'b') AND n <> ALL (ARRAY['x', 'y']) GROUP BY m, p HAVING count(*) > 0 ORDER BY 1;
CREATE VIEW own.windowed AS WITH w AS (SELECT id, k, row_number() OVER (PARTITION BY k ORDER BY id) AS r FROM own.parted)
  SELECT DISTINCT a.id, b.k FROM w a JOIN w b USING (r) LEFT JOIN LATERAL (SELECT 1 AS one) x ON true WHERE a.k = 1 OR (b.k BETWEEN 2 AND 3 AND NOT a.id = ANY (ARRAY[1, 2]));
-- One of a graph's, over figures whose own view PostgreSQL 17 changed.
CREATE VIEW own.statements AS SELECT query, calls, blk_read_time FROM pg_stat_statements;
CREATE MATERIALIZED VIEW own.mv AS SELECT m, count(*) FROM own.t GROUP BY m;
CREATE MATERIALIZED VIEW own.clock AS SELECT now() AS at;
CREATE MATERIALIZED VIEW own.unfilled AS SELECT 1 AS n WITH NO DATA;

CREATE PUBLICATION pub FOR TABLE own.t;
CREATE EXTENSION postgres_fdw;
CREATE SERVER away FOREIGN DATA WRAPPER postgres_fdw OPTIONS (host 'x');
CREATE USER MAPPING FOR reader SERVER away OPTIONS (password 'fdw secret');
CREATE FOREIGN TABLE own.far (a int) SERVER away;
SELECT lo_from_bytea(4242, 'large object');
GRANT SELECT ON LARGE OBJECT 4242 TO reader;
SELECT lo_put(lo_create(4243), 9000, 'after a hole');

-- TimescaleDB's, with its own job for telemetry deleted.
CREATE TABLE own.metrics (t timestamptz NOT NULL, v float8, who text);
SELECT create_hypertable('own.metrics', 't', chunk_time_interval => interval '1 day');
INSERT INTO own.metrics SELECT now() - i * interval '1 hour', i, 'w' || i % 3 FROM generate_series(1, 200) i;
ALTER TABLE own.metrics SET (timescaledb.compress, timescaledb.compress_segmentby = 'who');
SELECT compress_chunk(c) FROM show_chunks('own.metrics', older_than => interval '3 days') c;
INSERT INTO own.metrics VALUES (now() - interval '5 days', 9, 'late');
CREATE MATERIALIZED VIEW own.daily WITH (timescaledb.continuous) AS SELECT time_bucket('1 day', t) AS d, who, avg(v) FROM own.metrics GROUP BY 1, 2 WITH NO DATA;
SELECT add_retention_policy('own.metrics', interval '1 year');
CREATE FUNCTION own.job(int, jsonb) RETURNS void LANGUAGE sql AS 'SELECT 1';
SELECT add_job('own.job', '1h', config => '{"a": 1}');
SELECT delete_job(1);

-- A login in a setting.
ALTER SYSTEM SET primary_conninfo = 'host=192.0.2.9 password=conninfo-secret';

-- Databases, a template with rows in it among them, and none by the name every server begins with.
CREATE DATABASE latin ENCODING 'LATIN1' LC_COLLATE 'C' LC_CTYPE 'C' TEMPLATE template0;
CREATE DATABASE icu TEMPLATE template0 LOCALE_PROVIDER icu ICU_LOCALE 'de-DE' ENCODING 'UTF8';
CREATE DATABASE "back\slash ""q"" sp ";
CREATE DATABASE tpl;
ALTER DATABASE tpl IS_TEMPLATE true CONNECTION LIMIT 5;
\c tpl
CREATE TABLE precious AS SELECT generate_series(1, 777) n;
\c template1
CREATE TABLE in_template1 AS SELECT 1 n;
CREATE EXTENSION pgcrypto;
\c latin
SET client_encoding = 'UTF8';
CREATE TABLE w (t text);
INSERT INTO w VALUES ('Zürich é');
\c luxswirl
DROP DATABASE postgres;

-- One that TimescaleDB was brought to its version in from an older one, as an install of years was.
CREATE DATABASE aged;
\c aged
DROP EXTENSION IF EXISTS timescaledb;
\c aged
-- And by another superuser, who handed it on, with others: the rights on what is theirs are then not
-- the ones they were made with.
CREATE ROLE first_admin SUPERUSER;
SET ROLE first_admin;
CREATE EXTENSION timescaledb VERSION '2.13.0';
CREATE EXTENSION dblink;
CREATE EXTENSION pgstattuple;
RESET ROLE;
REASSIGN OWNED BY first_admin TO luxswirl;
GRANT EXECUTE ON FUNCTION pgstattuple(text) TO reader;
CREATE TABLE old_readings (t timestamptz NOT NULL, who int, v float8);
SELECT create_hypertable('old_readings', 't');
INSERT INTO old_readings SELECT now() - i * interval '1 hour', i % 5, i FROM generate_series(1, 1000) i;
ALTER TABLE old_readings SET (timescaledb.compress, timescaledb.compress_segmentby = 'who');
SELECT compress_chunk(c) FROM show_chunks('old_readings', older_than => interval '10 days') c;
CREATE MATERIALIZED VIEW old_daily WITH (timescaledb.continuous) AS SELECT time_bucket('1 day', t) AS d, who, avg(v) FROM old_readings GROUP BY 1, 2;
SELECT add_continuous_aggregate_policy('old_daily', NULL, interval '1 hour', interval '1 hour'), add_compression_policy('old_readings', interval '20 days'), add_retention_policy('old_readings', interval '2 years');
\c aged
ALTER EXTENSION timescaledb UPDATE;
-- A function of the very form that a newer pg_stat_statements makes.
CREATE EXTENSION pg_stat_statements;
GRANT EXECUTE ON FUNCTION pg_stat_statements_reset TO reader;
CREATE FUNCTION public.pg_stat_statements_reset(oid, oid, bigint, boolean) RETURNS int LANGUAGE sql AS 'SELECT 1';

-- One whose extensions a superuser made who is gone since, and that has another owner now, to whom
-- TimescaleDB gives rights of its own.
CREATE DATABASE left_over OWNER reader;
\c left_over
DROP EXTENSION IF EXISTS timescaledb;
\c left_over
CREATE ROLE second_admin SUPERUSER;
SET ROLE second_admin;
CREATE EXTENSION timescaledb;
CREATE EXTENSION pgstattuple;
RESET ROLE;
REASSIGN OWNED BY second_admin TO luxswirl;
DROP ROLE second_admin;
ALTER DATABASE left_over OWNER TO grp;
-- And an extension that a role made which is no superuser.
GRANT CREATE ON DATABASE left_over TO reader;
SET ROLE reader;
CREATE EXTENSION hstore SCHEMA public;
RESET ROLE;
\c luxswirl
-- Of the name of one of pg_stat_statements' own, as the server's role can make one.
CREATE FUNCTION public.pg_stat_statements_reset(n int) RETURNS int LANGUAGE sql AS 'SELECT 1';
