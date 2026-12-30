-- What weeks of use leave: results of 10 checks each minute for 20 days, the older chunks
-- compressed, the aggregates refreshed, and things of the operator's own beside them.
-- TimescaleDB's own jobs wait meanwhile: one that takes a chunk as it is being made is a deadlock.
SELECT _timescaledb_functions.stop_background_workers();
INSERT INTO agents (id, agent_name) VALUES (gen_random_uuid(), 'filled');
INSERT INTO checks (id, agent_id, display_name, check_type, target, enabled)
  SELECT gen_random_uuid(), (SELECT id FROM agents WHERE agent_name = 'filled'), 'filled ' || n, 'http', 'https://example.com/' || n, false FROM generate_series(1, 10) n;
INSERT INTO check_results (id, timestamp, agent_id, check_id, success, latency_ms, http_status_code, metrics)
  SELECT gen_random_uuid(), t, c.agent_id, c.id, random() > 0.01, random() * 300, 200, '{"response": {"size": ' || (random() * 100000)::int || '}}'
  FROM checks c, generate_series(date_trunc('minute', now()) - interval '20 days', now() - interval '1 hour', interval '1 minute') t WHERE c.display_name LIKE 'filled %';
INSERT INTO agent_metrics (agent_id, timestamp, cpu_percent)
  SELECT id, t, random() * 100 FROM agents, generate_series(now() - interval '20 days', now() - interval '1 hour', interval '10 minutes') t WHERE agent_name = 'filled';
SELECT count(compress_chunk(c)) FROM show_chunks('check_results', older_than => now() - interval '7 days') c;
SELECT format('CALL refresh_continuous_aggregate(%L, NULL, NULL)', format('%I.%I', view_schema, view_name)) FROM timescaledb_information.continuous_aggregates \gexec
ALTER SYSTEM SET work_mem = '33MB';
SELECT pg_reload_conf();
CREATE ROLE reader LOGIN PASSWORD 'it''s theirs' CONNECTION LIMIT 7;
GRANT pg_read_all_data TO reader;
GRANT SELECT ON checks TO reader;
ALTER ROLE reader IN DATABASE luxswirl SET statement_timeout = '5s';
CREATE DATABASE "an 'odd=name" OWNER reader;
ALTER DATABASE "an 'odd=name" SET search_path TO mine, "Yours too";
CREATE EXTENSION IF NOT EXISTS pg_stat_statements;
GRANT EXECUTE ON FUNCTION pg_stat_statements_reset TO reader;
CREATE SEQUENCE counted;
SELECT nextval('counted'), nextval('counted');
SELECT _timescaledb_functions.start_background_workers();
