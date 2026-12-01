# Integrity

Integrity files a report, counts velocity, and asks another service to carry out a decision. Case Club can call it. This repository does not contain Case Club source.

Claiming a club and the admin panel are out of scope. This prototype does not scan keywords and it does not run an LLM listener.

## What Compose starts

`docker-compose up` starts this project.

Osprey comes from its published compose:

https://github.com/roostorg/osprey/blob/main/docker-compose.yaml

That file is included, not copied. It starts Kafka, the worker, the UI API, the UI on port 5002, Postgres database `osprey` for labels, RustFS, the snowflake-id worker, Druid, and Zookeeper. Copying it here would spell a Druid node name this file is not allowed to contain. The optional overlay beside that file is not included. That overlay is the one that adds Osprey's coordinator and etcd. This project does not start either of them. The published worker image still sets a peer address for etcd. This file does not override that variable, because the name is not allowed in `compose.yaml`, and the included compose does not start the service.

The included worker is the published build. This file replaces its entrypoint so the [osprey-velocity-counter](https://github.com/ZachTheZebra/osprey-velocity-counter) plugin is installed, then runs the same rules sink with the image's virtualenv. `PYTHONPATH` is the two source trees, because the image value `/osprey` does not contain the packages the sink imports. `uv run` would remove that extra package. The install is commit `5c2159bcf47afc018c0f526d0a9fceaf627ae2e0`. It does not clone floating `main`. The counter uses its own Redis (`velocity-redis`) and a Postgres database named `velocity` (`VELOCITY_DB_PASSWORD` overrides the local password `velocity`). It does not use Coop's Postgres or Redis, and it does not use the Osprey labels database.

`POST /events` evaluates the caps in `rules/caps.toml` inside the bridge. The first time a cap is met, the bridge opens one Coop job for that user and behavior and writes one decision row with layer `our_rule`. It does not call the action service. A later event for that same user and behavior, while the job is open, updates that job and does not post a second Coop report. The worker stays on Osprey's example rules. `rules/velocity.sml` is not mounted. `DistinctCount`, `capture`, and `OpenCoopJob` are not registered as effects.

`VELOCITY_HOLD_GRACE` and `VELOCITY_SNAPSHOT_RETENTION` are `7d`. The bridge does not pass those strings through the plugin's `int` parser. The plugin does not read them when the process starts. `VELOCITY_RETENTION` is `86400` seconds. The `velocity` database is unused by this bridge path.

Coop follows the published image compose:

https://github.com/roostorg/coop/blob/main/docker-compose.images.yaml

The server is `ghcr.io/roostorg/coop-server:latest` on port 8080. The client is `ghcr.io/roostorg/coop-client:latest` on port 3000, and it proxies to a service named `server`. Postgres is `postgres:15.18`, Redis is `redis:8.6.1-trixie`, Scylla is `scylladb/scylla:5.2` with the published 4 GB limit, and ClickHouse is `clickhouse/clickhouse-server:24.3`. The database service is named `coop-postgres` instead of `postgres`, because an include of both published files keeps only one service of that name. Host environment variables point at `coop-postgres`. Database passwords and `SESSION_SECRET` are the published local placeholders (`COOP_SESSION_SECRET` overrides the session placeholder). Replace them before any non-local use. Migrations and the seed command are the published ones.

The bridge listens on port 8000. It runs `create_app`. A new report is submitted with `submit_report`. Jobs are kept in that process. This repository has no job database. Stream credentials on the bridge are for reading message text. The bridge does not delete messages.

No Stream key, Coop API key, action token, or webhook key is committed. Pass them in the environment:

- `INTEGRITY_REPORT_TOKEN`
- `ACTION_SERVICE_URL` and `ACTION_SERVICE_TOKEN` (reachable from the bridge container)
- `COOP_API_KEY`
- `COOP_ACTION_ALLOW`, `COOP_ACTION_REMOVE`, `COOP_ACTION_SUSPEND`, `COOP_ACTION_SUSPEND_REMOVE`
- `COOP_ITEM_TYPE_MESSAGE`, `COOP_ITEM_TYPE_PERSON`, `COOP_ITEM_TYPE_CLUB` (Coop's ids for those item types)
- `COOP_WEBHOOK_PUBLIC_KEY` (Coop's RSA public key, PEM)
- `STREAM_API_KEY` and `STREAM_API_SECRET`

`ACTION_SERVICE_URL` is the action service origin. The bridge posts to `/actions` unless the value already ends in `/actions`.

The Coop body keeps `reporterCount` from the first report. There is no item-update route. `POST /reports` returns the live count. A failed Coop POST returns 502 and leaves `coop_report_id` empty. The next report of that same open subject retries that one POST. It does not open a second Coop job. `POST /reports` returns 200 only after the id is stored.

## Coop setup

`docker compose up` runs Coop's seed. The seed log prints `Password:` for `admin@coop.local`. With the server up:

```bash
COOP_ADMIN_PASSWORD=... python scripts/setup_coop.py
```

`COOP_ADMIN_EMAIL` defaults to `admin@coop.local`. `COOP_URL` defaults to `http://127.0.0.1:8080`. The script creates item types `message`, `person`, and `club` with fields `text`, `authorId`, `note`, and `reporterCount`. It creates an API key and four actions. Each action callback is `http://bridge:8000/coop/actions`, which is the bridge as the Coop server can reach it. `COOP_CALLBACK_URL` overrides that URL. Do not use localhost inside the Coop container.

Export every printed line, then recreate the bridge so it sees them:

```bash
docker compose up -d bridge
```

## Demo

With the stack up, setup done, and the variables above set on the host:

```bash
STREAM_CHANNEL_ID=... STREAM_AUTHOR_ID=... python scripts/demo_report.py
```

`STREAM_CHANNEL_TYPE` defaults to `club`. `STREAM_REPORTER_ID` defaults to `demo-reporter`. `INTEGRITY_URL` defaults to `http://127.0.0.1:8000`. The script creates one message in the configured Stream app, posts it to `/reports`, and prints the `job_id`. That create is the only Stream write. The bridge then reads the message back.

`fixtures/events.jsonl` is a fixture of events. Twenty of them are `message_sent` for one user, which meets the untrusted cap. Post the file with the report token:

```bash
while IFS= read -r line; do
  curl -sS -X POST "${INTEGRITY_URL:-http://127.0.0.1:8000}/events" \
    -H "Authorization: Bearer $INTEGRITY_REPORT_TOKEN" \
    -H "Content-Type: application/json" \
    --data-binary "$line"
  echo
done < fixtures/events.jsonl
```
