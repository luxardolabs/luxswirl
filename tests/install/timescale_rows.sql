-- How many rows each hypertable and each continuous aggregate holds up to :moment, by its own time
-- column: "<name> <rows>", one line each. An aggregate is counted where it is kept, so its rows are
-- counted and not worked out again from the results. In this test every row is minutes old, so no
-- retention takes one between two counts, and a compression or a refresh changes no count.
SELECT format('SELECT %L || count(*) FROM %I.%I WHERE %I <= %L',
              coalesce(a.view_name, d.hypertable_name) || ' ',
              d.hypertable_schema, d.hypertable_name, d.column_name, :'moment')
  FROM timescaledb_information.dimensions d
  LEFT JOIN timescaledb_information.continuous_aggregates a
         ON a.materialization_hypertable_schema = d.hypertable_schema
        AND a.materialization_hypertable_name = d.hypertable_name
 WHERE d.dimension_number = 1
 ORDER BY 1
\gexec
