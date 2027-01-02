# Database Reset Instructions

This guide describes how to wipe the LuxSwirl database and bring it back from a clean slate. The schema is owned by Alembic and TimescaleDB setup runs automatically on boot — **there is no manual schema-creation step.**

## How the schema actually gets built

You never run `CREATE EXTENSION`, `Base.metadata.create_all`, or a seed script by hand. A deploy migrates once, and the server sets up the rest every time it starts:

1. A deploy migrates once, in a one-off container of the new server image, before the server starts on it: `setup.sh` in the server's own service, a deploy without it in `luxswirl_migrate`. It makes the server's own database role, then applies the migrations in `apps/backend/alembic/versions/` (baseline `000_initial_schema.py` and onward) to create every table, index, and constraint. The server's own start never migrates.
1. The app's `init_db()` (`apps/backend/app/db/database.py`) then runs at startup. With the TimescaleDB extension, which the image of `compose.yml` makes in a new database, it converts the time-series tables, which are empty then, into hypertables, and configures compression, retention, and the continuous aggregates — all idempotently.
1. `init_db()` also seeds the default `settings` rows if that table is empty.

So **a reset is: drop the database's volume, then run `./setup.sh`.**

> A fresh database comes up **empty** — there is no seeded test data. On first run you create the admin account through the `/setup` first-run wizard, with the one-time setup token `setup.sh` prints.

## ⚠️ This is destructive: back up first

Dropping the volume **permanently deletes every check, result, user and setting.** There is no undo but a backup.

## Reset procedure

In the install's directory (`/opt/luxswirl` in these guides):

```bash
sudo ./backup.sh &&                        # skip only if you need none of it
  sudo docker compose down &&
  prefix=$(sudo sed -n 's/^VOLUME_PREFIX=//p' .env) &&
  sudo docker volume rm "luxswirl_${prefix}db_data" &&
  sudo ./setup.sh
```

Each step runs only if the one before it worked, so nothing is deleted without a backup, or when `.env` cannot be read.

The volume's name is made from this install's own `.env`, so another LuxSwirl on the machine (`--name`) keeps its database. `setup.sh` keeps `.env` as it is, makes and migrates an empty database, starts the server, and prints a one-time setup token. With `LOG__LEVEL=ERROR` in `.env` the server's log does not show the token, and `setup.sh` prints the command that does: `docker compose exec luxswirl_server sh -c 'cat /tmp/admin-setup-token; echo'`.

Then, as after a first install:

1. Open LuxSwirl and create the admin account with the token.
1. Create a registration key (**Settings → Registration Keys**): the old ones went with the database.
1. Give it to each agent. For the one that comes with the server, `./setup.sh agent <key>`. The new database has no record of the agents, so each registers again and waits for you to approve it.

## Inspecting the database

```bash
docker compose exec timescaledb psql -U luxswirl -d luxswirl
```

Useful one-liners once you're at the `psql` prompt:

```sql
\dt                                  -- list tables
SELECT * FROM alembic_version;       -- the migration the schema is at
SELECT COUNT(*) FROM check_results;  -- watch results arrive as checks run
SELECT hypertable_name FROM timescaledb_information.hypertables;
```
