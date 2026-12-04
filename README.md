# TypeShift Station

TypeShift is a Next.js typing game with an Express API, Postgres accounts and leaderboards, and replay files on a persistent volume. Play at [typeshift.elfeel.me](https://typeshift.elfeel.me/).

## Local development

Run `docker compose up --build --wait` and open `http://localhost:3000`. The development stack publishes Postgres on loopback and proxies the web app’s `/api` requests to Express.

For hot reload, run `npm ci` and `docker compose up -d postgres`, then run `npm run dev -w server` and `npm run dev` in separate terminals. The web app listens on port 5173 and uses the API on port 4000. Copy `server/.env.example` to `server/.env` and `client/.env.example` to `client/.env.local` to override defaults. Leave the Turnstile site key unset for local sign-in without a Turnstile service.

Run `npm test` for Node tests and client type checking, `python -m unittest` for migration tests, and `npm run build` for both applications. Set `TYPESHIFT_TEST_DATABASE_URL` to a disposable Postgres service where the test user can create and drop scratch databases to also run the migration integration tests.

## Hetzner deployment

Ops builds `deploy/Dockerfile.web` and `deploy/Dockerfile.api` from the repository root after CI passes. The web image listens on port 3000. The API listens on port 4000 and serves `/api/health` and `/api/health/ready`. Caddy routes `/api/*` directly to the API. Both images run as UID/GID 1000 on a read-only root with writable `/tmp`. The web image mounts its cache at `/app/.next/cache`.

- Supply the web build arguments listed in `deploy/Dockerfile.web`, including reviewed legal contact details, the public Turnstile site key, and any admin handles. Next.js freezes the public variables at build time.
- Set `DATABASE_URL`, `JWT_SESSION_SECRET`, `CORS_ORIGINS`, and `TURNSTILE_SECRET_KEY` for the API. Set `ADMIN_HANDLES`, `BOT_SEED_TOKEN`, and `METRICS_TOKEN` for the corresponding admin and metrics endpoints. Set `METRICS_ENABLED=false` when metrics are unused.
- Mount the `typeshift-replays` volume at `/data/replays` and make it writable by UID 1000. `REPLAY_STORAGE_DIR` defaults to this path in the API image.
- Configure trusted HTTPS forwarding and outbound access to Turnstile verification and any configured webhook destinations. Verify registration, login, and webhook delivery from the production network during cutover.
- Confirm the existing host Restic policy captures the Postgres logical dump and replay volume. Verify recovery from a snapshot before retiring the D1 and R2 rollback copies.

## D1 and R2 cutover

Take both exports during the same write freeze. Preserve the source exports and keep the JSON receipt private. Export R2 object keys as relative paths in a directory, with an empty directory for an empty bucket.

Apply `server/schema.sql` to the destination with `psql -X -v ON_ERROR_STOP=1 --single-transaction -f server/schema.sql` using the target connection settings. Keep the API stopped while importing and checking the receipt. The importer needs Python 3, `psql`, `DATABASE_URL`, and write access to the replay volume as UID 1000. Use a Postgres role with permission to create a schema and read, lock, and insert into the destination tables.

```bash
python3 scripts/migrate_from_cloudflare.py \
  --d1 /secure/export/typeshift.sql \
  --r2 /secure/export/replays \
  --replay-dir /data/replays > /secure/typeshift-migration-receipt.json
```

The importer accepts SQL dumps and SQLite database files. It checks all 15 application tables against the D1 reference and the deployed Postgres schema. It validates foreign keys and matches imported rows, including existing rows on retry. SQLite timestamps, booleans, JSON, and webhook event arrays become native Postgres values. Historical scores retain their textual IDs and session IDs, including sessions that expired before export.

D1 replay payloads become `shared/<id>.json` files, with the original replay IDs and visibility retained in Postgres. R2 objects keep their exported keys. The receipt includes Postgres row counts and a SHA-256 digest and byte count for every verified replay file. Equal rows and files are reused on retry. Conflicts abort the database transaction and leave previously verified files available for retry.

Start the API and check readiness, account login, the leaderboard, and a known public replay URL. Existing D1 password hashes work with the API. Existing Worker session tokens require sign-in again.

## Dictionaries

Custom dictionaries stay in the browser. The broad fallback dictionary is `client/public/data/english-2-12.txt`. The ranked list in `client/public/data/english-frequency-10k.txt` provides the top 1k, 5k, and 10k packs.
