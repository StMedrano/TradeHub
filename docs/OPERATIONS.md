# TradeHub production operations

TradeHub is intentionally safe-by-default. Production deployment does not imply live trading: keep `TRADING_MODE=dry_run`, `RISK_CAPITAL_MODE=simulation`, and live execution disabled unless the owner explicitly changes those controls separately.

## Persistent state

Docker Compose defines two named volumes that must survive container replacement and application upgrades:

- `tradehub-db` mounts `/var/lib/postgresql/data` in PostgreSQL and contains the TradeHub database.
- `tradehub-secrets` mounts `/data` in the application and contains Robinhood OAuth/account state written by the application. Treat this volume as sensitive credential material.

Do not remove either volume during routine upgrades. In particular, do not use `docker compose down -v` in production.

## Clean-clone deployment

1. Clone the repository and enter its directory.
2. Copy `.env.example` to `.env`.
3. Set a strong `POSTGRES_PASSWORD` and configure the required Robinhood MCP values. Do not commit `.env`.
4. Confirm the safety values remain `TRADING_MODE=dry_run`, `RISK_CAPITAL_MODE=simulation`, and live execution disabled.
5. Validate configuration with `docker compose config`.
6. Build with `docker compose build --pull`.
7. Start with `docker compose up -d`.
8. Check `docker compose ps`, then call `/health` and `/ready`. `/ready` must not report a degraded Robinhood connection when Robinhood MCP is expected to be available.
9. Run the smoke-test checklist below before considering the deployment healthy.

The Compose file requires `POSTGRES_PASSWORD`; deployment fails closed if it is absent.

## Upgrade and restart

Before an upgrade, take both backups described below. Then:

```bash
git fetch --all --prune
git pull --ff-only
docker compose config
docker compose build --pull
docker compose up -d --remove-orphans
docker compose ps
```

Do not add `-v` to `docker compose down`. A normal `docker compose restart app` or `docker compose up -d --force-recreate app` preserves named volumes.

After an upgrade, verify `/health`, `/ready`, scanner history, and dry-run/simulation safety settings.

## PostgreSQL backup and restore

Create a logical database backup outside the container/volume:

```bash
mkdir -p backups
docker compose exec -T db pg_dump -U tradehub -d tradehub -Fc > backups/tradehub-$(date +%Y%m%d-%H%M%S).dump
```

Verify the backup is non-empty and store a protected copy off-host.

Restore only during a maintenance window. Stop application writers, recreate/empty the target database as appropriate, and restore:

```bash
docker compose stop app
docker compose exec -T db pg_restore -U tradehub -d tradehub --clean --if-exists < backups/tradehub.dump
docker compose start app
```

For a new empty database, omit `--clean`. Always test restores in a non-production environment first.

## Robinhood auth/account-state backup and restore

The `tradehub-secrets` volume contains sensitive OAuth/account state. Back it up without printing its contents:

```bash
mkdir -p backups
docker run --rm \
  -v tradehub_tradehub-secrets:/source:ro \
  -v "$PWD/backups:/backup" \
  alpine:3.22 \
  sh -c 'tar -C /source -czf /backup/tradehub-secrets-$(date +%Y%m%d-%H%M%S).tgz .'
```

The Compose project prefix can change the actual Docker volume name. Confirm it first with `docker volume ls` or `docker compose volumes` where supported.

Restore with the application stopped:

```bash
docker compose stop app
docker run --rm \
  -v tradehub_tradehub-secrets:/target \
  -v "$PWD/backups:/backup:ro" \
  alpine:3.22 \
  sh -c 'rm -rf /target/* /target/.[!.]* /target/..?* 2>/dev/null || true; tar -C /target -xzf /backup/tradehub-secrets.tgz; chown -R 10001:10001 /target; chmod 700 /target'
docker compose start app
```

Protect these archives as credentials. Never commit them, attach them to issues, or paste their contents into logs. After restore, verify `/ready`; reauthenticate Robinhood if the restored OAuth state is expired or rejected.

## Smoke-test checklist

A release is healthy only after all applicable checks pass:

- `docker compose config` succeeds from the deployment checkout.
- `docker compose ps` shows PostgreSQL healthy and the application running.
- `/health` succeeds.
- `/ready` succeeds, or intentionally reports the documented Robinhood degraded/auth-required state when credentials need operator action.
- Scanner history can be read without server errors.
- A scanner run can be created and advances beyond discovery/prefilter when Robinhood MCP is connected.
- A per-symbol option/deep-scan failure is recorded without terminating the entire scan.
- Frontend scanner views render running, failed, empty, and successful results without exposing secrets or account numbers.
- `TRADING_MODE=dry_run` remains in effect.
- `RISK_CAPITAL_MODE=simulation` remains in effect.
- Live execution remains disabled and manual approval/risk-manager controls remain intact.
- A recent PostgreSQL backup and Robinhood-state backup exist, and the restore procedure has been exercised in a non-production environment.

## Coolify and self-hosted Supabase

Deploy this repository with Coolify's Dockerfile build pack, base directory
`/`, exposed port `8787`, and command health check
`python -m app.healthcheck`. The command probes `/api/health`. Check
`/ready` separately for brokerage readiness. Keep a single replica and use the
existing private or authenticated routing model. Use `/data` as a persistent
volume owned by UID/GID 10001 when storing Robinhood OAuth/account state. A
synthetic rehearsal can leave that volume empty and disable the Robinhood
integration, spreads, scanner, and alerts.

Use a private PostgreSQL schema named `tradehub` outside the Supabase Data
API's exposed schemas. Provision the tables under a maintenance owner. Grant
the runtime login only schema usage, table SELECT/INSERT/UPDATE/DELETE, and
sequence USAGE. Keep its credentials in Coolify as runtime secrets. The app
does not need a Supabase API key. Use verified TLS on the production connection
and set these runtime variables:

```dotenv
DATABASE_URL=postgresql+psycopg://tradehub_runtime:ENCODED_PASSWORD@PRIVATE_DATABASE_HOST:5432/postgres?sslmode=verify-full
DATABASE_SCHEMA=tradehub
DATABASE_AUTO_CREATE=false
TRADING_MODE=dry_run
RISK_CAPITAL_MODE=simulation
REQUIRE_APPROVAL=true
ROBINHOOD_SPREADS_ENABLED=false
```

With auto-creation disabled, startup verifies that the runtime role can read
every mapped table and fails before starting background services if the schema
is missing or incompatible. Apply schema changes with the maintenance role
before deploying new application code. On a fresh, empty rehearsal schema,
the maintenance role can initialize the tables using the same image and
`DATABASE_AUTO_CREATE=true python -c 'from app.db import init_db; init_db()'`.
Supply the PostgreSQL URL and schema setting to that one-shot process.

### Existing PostgreSQL data

1. Reconcile the deployed app build with the proposed release. Export the
   source TradeHub objects with `pg_dump -Fc --schema=public` and confirm the
   archive contains only TradeHub objects. Create a separate, empty temporary
   database and rename its initial `public` schema to `initial_public` so the
   archive can recreate `public`. Restore with `pg_restore --single-transaction
   --exit-on-error --no-owner --no-privileges`.
2. In the isolated restored database, rename `public` to `tradehub`.
   Export that schema with `pg_dump -Fc --schema=tradehub`, then import it
   into the target with `pg_restore --single-transaction --exit-on-error
   --no-owner --no-privileges` using the maintenance role. Start with an
   empty target namespace. Apply app grants after the import and verify
   browser-facing Supabase roles have no schema or table access.
3. Validate row counts and deterministic content checks for all tables.
   Verify sequence state, constraints, dashboard reads, simulation,
   audit/approval writes, and restart persistence on the isolated target.
4. For the final migration, stop old writers before taking the final backup
   and repeating the restore. Move the internal proxy only after target checks
   pass. Preserve the old database and app state for rollback. If the target
   has accepted writes, freeze it and reconcile those writes before routing
   back to the source.
