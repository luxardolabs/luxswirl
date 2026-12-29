-- How many rows of each table are there more than once: "<name> <rows>", one line for each table
-- that has any, and none for a whole database. A result, a metric and an aggregate's bucket are
-- compared without their own id, so one written again under a new id counts too. The agent's late
-- results never do: each is of a moment of its own.
SELECT format('SELECT %L || count(*) - count(DISTINCT to_jsonb(t) - %L::text[]) FROM %I.%I t HAVING count(*) > count(DISTINCT to_jsonb(t) - %L::text[])',
              coalesce(a.view_name, c.relname) || ' ',
              CASE WHEN h.hypertable_name IS NULL THEN '{}' ELSE '{id}' END, n.nspname, c.relname,
              CASE WHEN h.hypertable_name IS NULL THEN '{}' ELSE '{id}' END)
  FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
  LEFT JOIN timescaledb_information.dimensions h
         ON h.hypertable_schema = n.nspname AND h.hypertable_name = c.relname AND h.dimension_number = 1
  LEFT JOIN timescaledb_information.continuous_aggregates a
         ON a.materialization_hypertable_schema = n.nspname AND a.materialization_hypertable_name = c.relname
 WHERE c.relkind = 'r' AND (n.nspname = 'public' OR a.view_name IS NOT NULL)
 ORDER BY 1
\gexec
