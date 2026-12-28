-- What TimescaleDB holds of this database, one line each, read from its own catalogue views: a
-- backup's restore must leave every line as it was. A table that is a plain one has none.
SELECT 'hypertable ' || (to_jsonb(h) - 'num_chunks')::text
  FROM timescaledb_information.hypertables h
UNION ALL
SELECT 'dimension ' || (to_jsonb(d) - 'num_chunks')::text
  FROM timescaledb_information.dimensions d
UNION ALL
SELECT 'chunk ' || to_jsonb(c)::text
  FROM timescaledb_information.chunks c
UNION ALL
SELECT 'aggregate ' || to_jsonb(a)::text
  FROM timescaledb_information.continuous_aggregates a
UNION ALL
SELECT 'compression ' || to_jsonb(s)::text
  FROM timescaledb_information.hypertable_compression_settings s
UNION ALL
-- Retention, compression, refresh. When each runs next is the scheduler's to move.
SELECT 'policy ' || (to_jsonb(j) - 'next_start')::text
  FROM timescaledb_information.jobs j
ORDER BY 1;
