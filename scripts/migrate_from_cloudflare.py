#!/usr/bin/env python3
"""Import a TypeShift D1 snapshot and replay export into a migrated Postgres database."""

import argparse
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
from urllib.parse import parse_qsl, unquote, urlsplit
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
D1_SCHEMA = ROOT / "scripts/schema/d1.sql"
PG_SCHEMA = ROOT / "server/schema.sql"
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
REPLAY_ID = re.compile(r"[A-Za-z0-9_-]{1,80}\Z")
D1_METADATA = {"_cf_KV", "d1_migrations"}
BLOCK_SIZE = 1024 * 1024


class MigrationError(Exception):
    pass


@dataclass(frozen=True)
class Table:
    source: str
    target: str
    key: str = "id"
    rename: tuple = ()
    extra: tuple = ()


TABLES = (
    Table("gameplay_sessions", "sessions", rename=(("created_at", "issued_at"),)),
    Table("accounts", "accounts"),
    Table("account_sessions", "account_sessions"),
    Table("account_preferences", "account_preferences", "account_id",
          rename=(("preferences_json", "preferences"),)),
    Table("leaderboard_scores", "scores", rename=(("telemetry_json", "telemetry"),)),
    Table("challenge_scores", "challenge_scores"),
    Table("replay_shares", "shared_replays", rename=(("replay_json", "replay_key"),)),
    Table("account_friend_requests", "account_friend_requests"),
    Table("race_rooms", "race_rooms"),
    Table("race_players", "race_players", extra=("created_at",)),
    Table("tournaments", "tournaments"),
    Table("tournament_players", "tournament_players"),
    Table("tournament_matches", "tournament_matches"),
    Table("webhook_endpoints", "webhook_endpoints", rename=(("events_json", "events"),)),
    Table("analytics_daily_aggregates", "analytics_daily_aggregates", "dimension_key"),
)
BOOLEAN_COLUMNS = {"active", "certified", "finished", "is_public", "reduced_motion"}


def ident(name):
    return '"' + name.replace('"', '""') + '"'


def literal(value):
    return "'" + value.replace("'", "''") + "'"


def sqlite_authorizer(action, name, argument, _database, _trigger):
    if action in (sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH, sqlite3.SQLITE_CREATE_VTABLE):
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_PRAGMA:
        if name.lower() not in ("foreign_keys", "defer_foreign_keys") or argument is None:
            return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_FUNCTION and argument.lower() not in ("datetime", "strftime"):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


@contextmanager
def open_snapshot(path, work_dir):
    with path.open("rb") as source:
        is_sqlite = source.read(16) == b"SQLite format 3\x00"
    if is_sqlite:
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    else:
        db = sqlite3.connect(work_dir / "snapshot.sqlite")
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema = OFF")
        if not is_sqlite:
            db.set_authorizer(sqlite_authorizer)
            with path.open(encoding="utf-8-sig", newline="") as source:
                run_sql_batch(db, source)
            db.set_authorizer(None)
            db.commit()
        db.execute("PRAGMA query_only = ON")
        db.execute("BEGIN")
        yield db
    finally:
        db.close()


def run_sql_batch(db, lines):
    # execute() preserves BEGIN and deferred foreign keys across dump statements.
    statement = []
    for line in lines:
        for index, segment in enumerate(line.split(";")):
            if index:
                statement.append(";")
                sql = "".join(statement)
                if sqlite3.complete_statement(sql):
                    db.execute(sql)
                    statement.clear()
            statement.append(segment)
    tail = "".join(statement)
    if tail.strip():
        db.execute(tail)


def sqlite_tables(db):
    return {row[0] for row in db.execute(
        "SELECT name FROM main.sqlite_schema WHERE type = 'table' AND name NOT GLOB 'sqlite_*'"
    )}


def table_columns(db, table):
    return [tuple(row)[1:] for row in db.execute(f"PRAGMA main.table_xinfo({ident(table)})")]


def foreign_keys(db, table):
    return sorted(tuple(row)[2:] for row in db.execute(f"PRAGMA main.foreign_key_list({ident(table)})"))


def validate_snapshot(db):
    mapped = {table.source for table in TABLES}
    actual = sqlite_tables(db) - D1_METADATA
    if actual != mapped:
        raise MigrationError(f"D1 tables differ from the migration map (missing {sorted(mapped - actual)}, unexpected {sorted(actual - mapped)})")
    if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        raise MigrationError("D1 integrity check failed")
    violation = db.execute("PRAGMA foreign_key_check").fetchone()
    if violation:
        raise MigrationError(f"D1 foreign key check failed in {violation[0]}")
    columns = {}
    with closing(sqlite3.connect(":memory:")) as reference:
        reference.executescript(D1_SCHEMA.read_text(encoding="utf-8"))
        if sqlite_tables(reference) != mapped:
            raise MigrationError("Migration map does not cover the D1 schema")
        for table in TABLES:
            source = table.source
            shape = table_columns(db, source)
            expected = table_columns(reference, source)
            # D1 exports may normalize CREATE TABLE defaults and column ordering.
            contract = lambda fields: {row[0]: (row[1].upper(), row[2], row[4:]) for row in fields}
            if contract(shape) != contract(expected) or foreign_keys(db, source) != foreign_keys(reference, source):
                raise MigrationError(f"D1 schema mismatch in {source}")
            columns[source] = [row[0] for row in expected]
    return columns


def file_digest(stream):
    digest = hashlib.sha256()
    size = 0
    for block in iter(lambda: stream.read(BLOCK_SIZE), b""):
        digest.update(block)
        size += len(block)
    return digest.hexdigest(), size


def open_regular(path):
    if path.is_symlink() or not stat.S_ISREG(path.stat().st_mode):
        raise MigrationError(f"Expected a regular replay file: {path.name}")
    return path.open("rb")


def ensure_directory(path):
    if path.is_symlink():
        raise MigrationError(f"Symlink in replay directory: {path.name}")
    path.mkdir(exist_ok=True)


class Replays:
    def __init__(self, source, destination):
        if source.is_symlink() or destination.is_symlink():
            raise MigrationError("Replay roots must be real directories")
        self.source = source.resolve(strict=True)
        self.destination = destination.resolve()
        if (not self.source.is_dir() or self.source == self.destination
                or self.source in self.destination.parents or self.destination in self.source.parents):
            raise MigrationError("Replay input and output must be separate directories")
        self.destination.mkdir(parents=True, exist_ok=True)
        self.entries = {}

    def copy_export(self):
        for directory, dirs, names in os.walk(self.source, onerror=self.raise_walk_error):
            parent = Path(directory)
            for name in sorted(dirs):
                if (parent / name).is_symlink():
                    raise MigrationError(f"Symlink in replay export: {name}")
            for name in sorted(names):
                path = parent / name
                key = path.relative_to(self.source).as_posix()
                with open_regular(path) as source:
                    expected = file_digest(source)
                    source.seek(0)
                    self.publish(key, iter(lambda: source.read(BLOCK_SIZE), b""), expected, "r2")

    @staticmethod
    def raise_walk_error(error):
        raise error

    def copy_inline(self, replay_id, value):
        if not isinstance(replay_id, str) or not REPLAY_ID.fullmatch(replay_id):
            raise MigrationError("Invalid D1 replay ID")
        if not isinstance(load_json(value), dict):
            raise MigrationError("Expected a JSON object in D1 replay")
        key = f"shared/{replay_id}.json"
        data = value.encode("utf-8")
        self.publish(key, (data,), (hashlib.sha256(data).hexdigest(), len(data)), "d1")
        return key

    def publish(self, key, blocks, expected, origin):
        parts = key.split("/")
        if any(part in ("", ".", "..") or "\\" in part or ":" in part for part in parts):
            raise MigrationError(f"Invalid replay key: {key!r}")
        parent = self.destination
        for part in parts[:-1]:
            parent /= part
            ensure_directory(parent)
        destination = parent / parts[-1]
        previous = self.entries.get(key)
        if previous and (previous["sha256"], previous["bytes"]) != expected:
            raise MigrationError(f"Replay key has conflicting contents: {key}")
        if not destination.exists() and not destination.is_symlink():
            # Publish a verified file atomically without overwriting an existing key.
            with tempfile.NamedTemporaryFile(dir=parent, delete=False) as temporary:
                try:
                    for block in blocks:
                        temporary.write(block)
                    temporary.flush()
                    os.fsync(temporary.fileno())
                    temporary.seek(0)
                    if file_digest(temporary) != expected:
                        raise MigrationError(f"Replay copy failed SHA-256 verification: {key}")
                    temporary.close()
                    try:
                        os.link(temporary.name, destination)
                    except FileExistsError:
                        pass
                finally:
                    temporary.close()
                    Path(temporary.name).unlink(missing_ok=True)
        with open_regular(destination) as installed:
            if file_digest(installed) != expected:
                raise MigrationError(f"Replay destination has conflicting contents: {key}")
        self.entries[key] = {"key": key, "sha256": expected[0], "bytes": expected[1],
                             "sources": sorted(set(previous["sources"] if previous else ()) | {origin})}

    def receipt(self):
        return [self.entries[key] for key in sorted(self.entries)]


def reject_json_constant(value):
    raise MigrationError(f"Invalid JSON number: {value}")


def load_json(value):
    if not isinstance(value, str):
        raise MigrationError("Expected D1 JSON text")
    return json.loads(value, parse_constant=reject_json_constant)


def convert(row, name, replays):
    value = row[name]
    if value is None:
        return None
    if name.endswith("_at"):
        if type(value) is not int:
            raise MigrationError(f"Expected epoch milliseconds in {name}")
        return (EPOCH + timedelta(milliseconds=value)).isoformat(timespec="milliseconds")
    if name in BOOLEAN_COLUMNS:
        if type(value) is not int or value not in (0, 1):
            raise MigrationError(f"Expected a SQLite boolean in {name}")
        return "true" if value else "false"
    if name == "replay_json":
        return replays.copy_inline(row["id"], value)
    if name == "events_json":
        events = load_json(value)
        if not isinstance(events, list) or not all(isinstance(item, str) for item in events):
            raise MigrationError("Expected a JSON string array in events_json")
        escaped = ['"' + item.replace("\\", "\\\\").replace('"', '\\"') + '"' for item in events]
        return "{" + ",".join(escaped) + "}"
    if name.endswith("_json"):
        load_json(value)
    return value


def copy_value(value):
    if value is None:
        return r"\N"
    if isinstance(value, bytes) or "\0" in str(value):
        raise MigrationError("Postgres text cannot represent this D1 value")
    return str(value).replace("\\", "\\\\").replace("\t", "\\t").replace("\r", "\\r").replace("\n", "\\n")


def table_signature_sql():
    return """
CREATE FUNCTION pg_temp.table_signature(target regclass) RETURNS jsonb
LANGUAGE SQL STABLE AS $signature$
  SELECT jsonb_build_array(
    (SELECT jsonb_object_agg(attname, jsonb_build_array(format_type(atttypid, atttypmod), attnotnull))
       FROM pg_attribute WHERE attrelid = target AND attnum > 0 AND NOT attisdropped),
    (SELECT jsonb_agg(definition ORDER BY definition)
       FROM (SELECT jsonb_build_array(pg_get_constraintdef(oid), convalidated) AS definition
               FROM pg_constraint WHERE conrelid = target) AS constraints),
    (SELECT COALESCE(bool_and(tgenabled IN ('O', 'A')), true)
       FROM pg_trigger WHERE tgrelid = target AND tgisinternal)
  )
$signature$;
"""


def write_import(db, columns, replays, sql):
    expected_schema = "typeshift_migration_" + uuid4().hex
    targets = [f"public.{ident(table.target)}" for table in TABLES]
    sql.write(f"""\\set VERBOSITY terse
BEGIN;
SET LOCAL lock_timeout = '15s';
SET LOCAL TIME ZONE 'UTC';
SET LOCAL client_min_messages = warning;
SET LOCAL row_security = off;
DO $verify$
BEGIN
  IF current_setting('session_replication_role') <> 'origin' THEN
    RAISE EXCEPTION 'Postgres must enforce foreign-key triggers';
  END IF;
END
$verify$;
SET LOCAL search_path = public, pg_catalog;
LOCK TABLE {", ".join(targets)} IN SHARE ROW EXCLUSIVE MODE;
CREATE SCHEMA {expected_schema};
SET LOCAL search_path = {expected_schema}, pg_catalog;
""")
    sql.write(PG_SCHEMA.read_text(encoding="utf-8"))
    sql.write("CREATE TEMP TABLE migration_schema (name text PRIMARY KEY, signature jsonb);\n")
    sql.write(table_signature_sql())
    for table_name in [table.target for table in TABLES] + ['replay_file_deletions', 'webhook_deliveries']:
        name = literal(table_name)
        sql.write(f"INSERT INTO pg_temp.migration_schema VALUES ({name}, pg_temp.table_signature({name}));\n")
    sql.write("SET LOCAL search_path = public, pg_catalog;\n")
    sql.write("""
DO $verify$
DECLARE
  item record;
BEGIN
  FOR item IN SELECT * FROM pg_temp.migration_schema LOOP
    IF pg_temp.table_signature(('public.' || quote_ident(item.name))::regclass)
       IS DISTINCT FROM item.signature THEN
      RAISE EXCEPTION 'Postgres schema mismatch in %', item.name;
    END IF;
  END LOOP;
END
$verify$;
""")
    counts = {}
    for table in TABLES:
        names = columns[table.source]
        renamed = dict(table.rename)
        target_names = [renamed.get(name, name) for name in names] + list(table.extra)
        projection = ", ".join(map(ident, target_names))
        target = f"public.{ident(table.target)}"
        stage = "pg_temp." + ident("stage_" + table.target)
        key = ident(table.key)
        sql.write(f"CREATE TEMP TABLE {stage} AS SELECT {projection} FROM {target} WITH NO DATA;\n")
        sql.write(f"ALTER TABLE {stage} ADD PRIMARY KEY ({key});\n")
        sql.write(f"COPY {stage} ({projection}) FROM STDIN;\n")
        count = 0
        for row in db.execute(f"SELECT * FROM main.{ident(table.source)}"):
            try:
                values = [convert(row, name, replays) for name in names]
                if table.extra == ("created_at",):
                    values.append(convert(row, "last_seen_at", replays))
                sql.write("\t".join(map(copy_value, values)) + "\n")
            except (MigrationError, ValueError, OverflowError) as error:
                raise MigrationError(f"Invalid row {count + 1} in {table.source}: {error}") from error
            count += 1
        counts[table.target] = count
        sql.write("\\.\n")
        sql.write(f"""
WITH inserted AS (
  INSERT INTO {target} ({projection}) SELECT {projection} FROM {stage}
  ON CONFLICT ({key}) DO NOTHING
  RETURNING 1
)
SELECT json_build_object('table', {literal(table.target)}, 'source_rows', {count},
                         'verified_rows', (SELECT count(*) FROM {stage}), 'inserted_rows', count(*))
FROM inserted;
DO $verify$
BEGIN
  IF (SELECT count(*) FROM {stage}) <> {count} OR EXISTS (
    SELECT {projection} FROM {stage}
    EXCEPT ALL
    SELECT {projection} FROM {target} WHERE {key} IN (SELECT {key} FROM {stage})
  ) THEN
    RAISE EXCEPTION 'Imported row count or content mismatch in {table.target}';
  END IF;
END
$verify$;
""")
    sql.write(f"SET CONSTRAINTS ALL IMMEDIATE;\nDROP SCHEMA {expected_schema} CASCADE;\nCOMMIT;\n")
    return counts


def pg_environment(url):
    parsed = urlsplit(url)
    if (parsed.scheme not in ("postgres", "postgresql") or not parsed.hostname
            or not parsed.path.startswith("/") or not parsed.path[1:] or parsed.fragment):
        raise MigrationError("DATABASE_URL must be a PostgreSQL connection URI with a host and database")
    env = dict(os.environ, PGHOST=unquote(parsed.hostname), PGPORT=str(parsed.port or 5432),
               PGDATABASE=unquote(parsed.path[1:]), PGCONNECT_TIMEOUT="10", PGCLIENTENCODING="UTF8")
    if parsed.username is not None:
        env["PGUSER"] = unquote(parsed.username)
    if parsed.password is not None:
        env["PGPASSWORD"] = unquote(parsed.password)
    allowed_options = {"sslmode", "sslrootcert", "sslcert", "sslkey", "connect_timeout"}
    for key, value in parse_qsl(parsed.query, keep_blank_values=True, strict_parsing=True):
        if key not in allowed_options:
            raise MigrationError(f"Unsupported DATABASE_URL parameter: {key}")
        env["PG" + key.upper()] = value
    for setting in ("PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE", "PGOPTIONS"):
        env.pop(setting, None)
    if "=" in env["PGDATABASE"] or "\0" in "".join(env.values()):
        raise MigrationError("Invalid PostgreSQL connection settings")
    return env


def run_import(sql, env, counts):
    sql.seek(0)
    result = subprocess.run(
        ["psql", "-X", "--no-password", "--quiet", "--tuples-only", "--no-align", "-v", "ON_ERROR_STOP=1"],
        stdin=sql, capture_output=True, env=env, encoding="utf-8", check=False,
    )
    if result.returncode:
        # COPY diagnostics may include personal data. Only print our own fixed messages.
        safe = re.search(
            r"ERROR:  ((?:Postgres schema mismatch|Imported row count or content mismatch) in [a-z_]+)",
            result.stderr,
        )
        detail = f": {safe[1]}" if safe else ""
        raise MigrationError(f"Postgres import failed (psql status {result.returncode}){detail}")
    tables = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    if ({item["table"]: item["verified_rows"] for item in tables} != counts
            or len(tables) != len(counts)):
        raise MigrationError("Postgres returned an incomplete verification receipt")
    return tables


def migrate(snapshot, source, destination, database_url):
    env = pg_environment(database_url)
    with tempfile.TemporaryDirectory(prefix="typeshift-migration-") as directory:
        with open_snapshot(snapshot, Path(directory)) as db, tempfile.TemporaryFile(mode="w+", encoding="utf-8", newline="\n") as sql:
            columns = validate_snapshot(db)
            replays = Replays(source, destination)
            replays.copy_export()
            counts = write_import(db, columns, replays, sql)
            tables = run_import(sql, env, counts)
            entries = replays.receipt()
    return {
        "status": "verified",
        "postgres_schema_verified": True,
        "foreign_keys_verified": True,
        "tables": tables,
        "replays": {"files": len(entries), "bytes": sum(item["bytes"] for item in entries), "objects": entries},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--d1", type=Path, required=True, help="D1 .sql or SQLite file")
    parser.add_argument("--r2", type=Path, required=True, help="Directory containing exported replay object keys")
    parser.add_argument("--replay-dir", type=Path, default=Path(os.environ.get("REPLAY_STORAGE_DIR") or "/data/replays"))
    args = parser.parse_args()
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        parser.error("set DATABASE_URL to the migrated Postgres database URI")
    try:
        receipt = migrate(args.d1, args.r2, args.replay_dir, database_url)
    except (MigrationError, OSError, sqlite3.Error, ValueError) as error:
        print(f"Migration failed: {error}", file=sys.stderr)
        return 1
    print(json.dumps(receipt, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
