# Integrity

Integrity files a report, counts velocity, and asks another service to carry out a decision. Case Club can call it. This repository does not contain Case Club source.

Claiming a club and the admin panel are out of scope. This prototype does not scan keywords and it does not run an LLM listener.

## What Compose starts

`docker-compose up` starts this project.

Osprey comes from its published compose:

https://github.com/roostorg/osprey/blob/main/docker-compose.yaml

That file is included, not copied. It starts Kafka, the worker, the UI API, the UI on port 5002, Postgres database `osprey` for labels, RustFS, the snowflake-id worker, Druid, and Zookeeper. Copying it here would spell a Druid node name this file is not allowed to contain. The optional overlay beside that file is not included. That overlay is the one that adds Osprey's coordinator and etcd. This project does not start either of them. The published worker image still sets a peer address for etcd. This file does not override that variable, because the name is not allowed in `compose.yaml`, and the included compose does not start the service.

The included worker is the published build. This file replaces its entrypoint so the [osprey-velocity-counter](https://github.com/ZachTheZebra/osprey-velocity-counter) plugin is installed, then runs the same rules sink with the image's virtualenv. `PYTHONPATH` is the two source trees, because the image value `/osprey` does not contain the packages the sink imports. `uv run` would remove that extra package. The counter uses its own Redis (`velocity-redis`) and a Postgres database named `velocity` (`VELOCITY_DB_PASSWORD` overrides the local password `velocity`). It does not use Coop's Postgres or Redis, and it does not use the Osprey labels database.

The plugin records ticks only when it owns the input stream. That happens when `VELOCITY_EVENTS_FILE` is set. This file does not set it, and the worker keeps the published Kafka source. `VelocityCount` is still registered. `capture` and `purge_due` take a Postgres connection from their caller. This compose does not open that connection, and the bridge does not run a purge timer. The `velocity` database is there for that caller.

`VELOCITY_HOLD_GRACE` and `VELOCITY_SNAPSHOT_RETENTION` are `7d`. The published plugin reads those two values with `int` and treats them as seconds, and it does not read them when the process starts. `7d` is the value this design sets. `VELOCITY_RETENTION` is `86400` seconds so a tick can still be inside a one-day window. The default `0` would drop it immediately.

`VELOCITY_COUNTERS` records `user_id` as `message_sent`. The plugin writes every configured behavior when that field is present, so listing the other behaviors on the same field would count one event as all of them. `rules/velocity.sml` stays in this repository. The worker keeps Osprey's published rules path, because that file is not the layout Osprey's example rules use, and it calls `DistinctCount`, `capture`, and `OpenCoopJob`, which this plugin does not register.

Coop follows the published image compose:

https://github.com/roostorg/coop/blob/main/docker-compose.images.yaml

The server is `ghcr.io/roostorg/coop-server:latest` on port 8080. The client is `ghcr.io/roostorg/coop-client:latest` on port 3000, and it proxies to a service named `server`. Postgres is `postgres:15.18`, Redis is `redis:8.6.1-trixie`, Scylla is `scylladb/scylla:5.2` with the published 4 GB limit, and ClickHouse is `clickhouse/clickhouse-server:24.3`. The database service is named `coop-postgres` instead of `postgres`, because an include of both published files keeps only one service of that name. Host environment variables point at `coop-postgres`. Database passwords and `SESSION_SECRET` are the published local placeholders (`COOP_SESSION_SECRET` overrides the session placeholder). Replace them before any non-local use. Migrations and the seed command are the published ones.

The bridge listens on port 8000. It runs `create_app`. A new report is submitted with `submit_report`. Jobs are kept in that process. This repository has no job database. Stream credentials on the bridge are for reading message text. The bridge does not delete messages.

No Stream key, Coop API key, action token, or webhook key is committed. Pass them in the environment:

- `INTEGRITY_REPORT_TOKEN`
- `ACTION_SERVICE_URL` and `ACTION_SERVICE_TOKEN` (reachable from the bridge container)
- `COOP_API_KEY`
- `COOP_ACTION_ALLOW`, `COOP_ACTION_REMOVE`, `COOP_ACTION_SUSPEND`, `COOP_ACTION_SUSPEND_REMOVE`
- `COOP_WEBHOOK_PUBLIC_KEY` (Coop's RSA public key, PEM)
- `STREAM_API_KEY` and `STREAM_API_SECRET`

`ACTION_SERVICE_URL` is the action service origin. The bridge posts to `/actions` unless the value already ends in `/actions`.

## Demo

With the stack up and the variables above set on the host:

```bash
STREAM_CHANNEL_ID=... STREAM_AUTHOR_ID=... python scripts/demo_report.py
```

`STREAM_CHANNEL_TYPE` defaults to `club`. `STREAM_REPORTER_ID` defaults to `demo-reporter`. `INTEGRITY_URL` defaults to `http://127.0.0.1:8000`. The script creates one message in the configured Stream app, posts it to `/reports`, and prints the `job_id`. That create is the only Stream write. The bridge then reads the message back.
