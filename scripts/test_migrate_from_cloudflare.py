from contextlib import closing
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from scripts import migrate_from_cloudflare as migration

ACCOUNT = "3703baf3-7ae4-45a9-b587-82cb9984c7e1"
OTHER = "7e345427-ed14-4f90-bd66-013d908e9cc0"
SESSION = "66c99d5a-ef8c-4980-90ac-fdbddbfbdb45"
TOURNAMENT = "9ffffa8b-2d19-4dfb-90cd-c810e1956f13"
PLAYER = "e11601a1-9c90-48a5-b894-6d3fb33f519a"
STAMP = 1760012345678
REPLAY = '{"keystrokes":[{"key":"ø","time":7}],"finished":true}'


def fixture(path):
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(migration.D1_SCHEMA.read_text(encoding="utf-8"))
        db.execute("INSERT INTO gameplay_sessions VALUES (?, 'time', 'ip', 'agent', ?, ?, NULL)",
                   (SESSION, STAMP, STAMP + 1000))
        for account, handle in ((ACCOUNT, "Test'er\tø"), (OTHER, "Other")):
            db.execute("INSERT INTO accounts VALUES (?, ?, ?, ?, ?, 1000, 'en', 0, ?, ?, NULL)",
                       (account, handle, handle.lower(), "f" * 64, "e" * 32, STAMP, STAMP))
        db.execute("INSERT INTO account_sessions VALUES (?, ?, 'Test Browser', 'agent', 'ip', ?, ?, ?, NULL)",
                   (str(uuid4()), ACCOUNT, STAMP, STAMP, STAMP + 1000))
        db.execute("INSERT INTO account_preferences VALUES (?, ?, ?)", (ACCOUNT, '{"theme":"dark"}', STAMP))
        for score_id in ("seed-bot-nova-time", "other-score"):
            db.execute("""INSERT INTO leaderboard_scores
                          VALUES (?, 'missing-session', ?, 'Player', 'time', 120.125, 125.25, 99.5, 1, 4,
                                  60000, 0, NULL, ?, ?)""",
                       (score_id, ACCOUNT, '{"text":"quote\\tnewline\\nbackslash\\\\ø"}', STAMP))
        db.execute("""INSERT INTO challenge_scores
                      VALUES ('early-score', ?, ?, '2025-10-09', '2025-Q4', 'Player', 'time', 102,
                              60.125, 64.5, 95, 4, 10, 45000, ?)""", (SESSION, ACCOUNT, STAMP))
        db.execute("INSERT INTO replay_shares VALUES ('public-id', ?, 'time', 'Demo', ?, 1, ?)",
                   (ACCOUNT, REPLAY, STAMP))
        db.execute("INSERT INTO account_friend_requests VALUES (?, ?, ?, 'pending', ?, NULL)",
                   (str(uuid4()), ACCOUNT, OTHER, STAMP))
        db.execute("INSERT INTO race_rooms VALUES ('test-room', 'time', 'lobby', ?, ?, NULL)", (PLAYER, STAMP))
        db.execute("INSERT INTO race_players VALUES (?, 'test-room', 'Player', 0, 0, 100, 0, NULL, ?)",
                   (PLAYER, STAMP))
        db.execute("INSERT INTO tournaments VALUES (?, 'Test Cup', 'time', 'live', ?)", (TOURNAMENT, STAMP))
        db.execute("INSERT INTO tournament_players VALUES (?, ?, 'Player', 0)", (PLAYER, TOURNAMENT))
        db.execute("INSERT INTO tournament_matches VALUES (?, ?, 1, 0, ?, NULL, NULL)",
                   (str(uuid4()), TOURNAMENT, PLAYER))
        db.execute("INSERT INTO webhook_endpoints VALUES (?, ?, 'https://example.test', ?, 'value', 1, ?)",
                   (str(uuid4()), ACCOUNT, '["a,b","quote\\"","slash\\\\","NULL"]', STAMP))
        db.execute("INSERT INTO analytics_daily_aggregates VALUES ('key','2025-10-09','page_view',NULL,"
                   "NULL,'dark','md',0,1,7,?)", (STAMP,))
        db.execute("CREATE TABLE d1_migrations (id INTEGER PRIMARY KEY, name TEXT)")
        db.execute("INSERT INTO d1_migrations VALUES (1, '0001_initial.sql')")


class MigrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.snapshot = self.directory / "fixture.sqlite"
        self.r2 = self.directory / "r2"
        self.output = self.directory / "volume"
        self.r2.mkdir()
        (self.r2 / "prefix").mkdir()
        (self.r2 / "prefix/recording.bin").write_bytes(b"replay\x00data")
        fixture(self.snapshot)

    def test_sqlite_and_sql_dump_preserve_snapshot_content(self):
        dump = self.directory / "fixture.sql"
        with closing(sqlite3.connect(self.snapshot)) as db, db:
            db.execute("UPDATE accounts SET handle = ? WHERE id = ?", ("A;\r\nB", ACCOUNT))
            db.commit()
            dump.write_bytes(("\n".join(db.iterdump()) + "\n").encode())
        for path in (self.snapshot, dump):
            with self.subTest(path=path.suffix), migration.open_snapshot(path, self.directory) as db:
                columns = migration.validate_snapshot(db)
                self.assertEqual(len(columns), 15)
                row = db.execute("SELECT handle FROM accounts WHERE id = ?", (ACCOUNT,)).fetchone()
                self.assertEqual(row["handle"], "A;\r\nB")
                with self.assertRaises(sqlite3.OperationalError):
                    db.execute("DELETE FROM accounts")

    def test_sql_dump_cannot_attach_or_write_to_an_external_database(self):
        dump = self.directory / "invalid.sql"
        external = self.directory / "external.sqlite"
        dump.write_text(f"BEGIN; ATTACH DATABASE '{external.as_posix()}' AS side;\n", encoding="utf-8")
        with self.assertRaisesRegex(sqlite3.DatabaseError, "not authorized"):
            with migration.open_snapshot(dump, self.directory):
                self.fail("SQLite accepted ATTACH")
        self.assertFalse(external.exists())

    def test_schema_drift_and_missing_tables_fail_closed(self):
        for sql, diagnostic in (
            ("ALTER TABLE accounts ADD COLUMN unexpected TEXT", "schema mismatch in accounts"),
            ("CREATE TABLE extra_data (id TEXT)", "unexpected \\['extra_data'\\]"),
            ("DROP TABLE accounts", "missing \\['accounts'\\]"),
        ):
            with self.subTest(sql=sql):
                filename = self.directory / f"snapshot-{uuid4()}.sqlite"
                fixture(filename)
                with closing(sqlite3.connect(filename)) as db, db:
                    db.execute(sql)
                with migration.open_snapshot(filename, self.directory) as db:
                    with self.assertRaisesRegex(migration.MigrationError, diagnostic):
                        migration.validate_snapshot(db)

    def test_broken_d1_foreign_key_is_rejected(self):
        with closing(sqlite3.connect(self.snapshot)) as db, db:
            db.execute("UPDATE account_preferences SET account_id = 'orphan'")
        with migration.open_snapshot(self.snapshot, self.directory) as db:
            with self.assertRaisesRegex(migration.MigrationError, "foreign key check failed in account_preferences"):
                migration.validate_snapshot(db)

    def test_mapping_and_copy_escaping(self):
        with migration.open_snapshot(self.snapshot, self.directory) as db:
            columns = migration.validate_snapshot(db)
            replays = migration.Replays(self.r2, self.output)
            sql = io.StringIO()
            counts = migration.write_import(db, columns, replays, sql)
        self.assertEqual(len(counts), 15)
        self.assertEqual(counts["scores"], 2)
        self.assertEqual(counts["accounts"], 2)
        self.assertTrue(all(value >= 1 for value in counts.values()))
        text = sql.getvalue()
        self.assertIn("2025-10-09T12:19:05.678+00:00", text)
        self.assertIn("seed-bot-nova-time\tmissing-session", text)
        self.assertIn("120.125\t125.25\t99.5", text)
        self.assertIn("Test'er\\tø", text)
        self.assertIn("EXCEPT ALL", text)
        self.assertIn("SET CONSTRAINTS ALL IMMEDIATE;", text)
        self.assertIn("ON CONFLICT (\"account_id\") DO NOTHING", text)
        self.assertEqual(migration.copy_value(r"\N"), r"\\N")
        self.assertEqual(migration.copy_value("a\tb\r\n"), r"a\tb\r\n")
        self.assertEqual(migration.copy_value(None), r"\N")
        with self.assertRaises(migration.MigrationError):
            migration.copy_value("a\0b")

    def test_replays_copy_verify_and_resume_without_overwrite(self):
        before = None
        for _ in range(2):
            replays = migration.Replays(self.r2, self.output)
            replays.copy_export()
            key = replays.copy_inline("public-id", REPLAY)
            if before is None:
                before = (self.output / key).stat().st_mtime_ns
            self.assertEqual((self.output / key).stat().st_mtime_ns, before)
            self.assertEqual((self.output / key).read_bytes(), REPLAY.encode())
            self.assertEqual(replays.receipt(), [
                {"key": "prefix/recording.bin", "bytes": 11,
                 "sha256": hashlib.sha256(b"replay\x00data").hexdigest(), "sources": ["r2"]},
                {"key": key, "bytes": len(REPLAY.encode()),
                 "sha256": hashlib.sha256(REPLAY.encode()).hexdigest(), "sources": ["d1"]},
            ])

    def test_corrupt_existing_replay_fails_and_keeps_destination(self):
        existing = self.output / "prefix/recording.bin"
        existing.parent.mkdir(parents=True)
        existing.write_bytes(b"corrupt")
        with self.assertRaisesRegex(migration.MigrationError, "conflicting contents"):
            migration.Replays(self.r2, self.output).copy_export()
        self.assertEqual(existing.read_bytes(), b"corrupt")

    def test_cross_source_replay_conflict(self):
        r2_share = self.r2 / "shared/public-id.json"
        r2_share.parent.mkdir()
        r2_share.write_text("{}", encoding="utf-8")
        replays = migration.Replays(self.r2, self.output)
        replays.copy_export()
        with self.assertRaisesRegex(migration.MigrationError, "conflicting contents"):
            replays.copy_inline("public-id", REPLAY)
        self.assertEqual((self.output / "shared/public-id.json").read_text(), "{}")

    def test_identical_cross_source_replay_is_counted_once(self):
        r2_share = self.r2 / "shared/public-id.json"
        r2_share.parent.mkdir()
        r2_share.write_bytes(REPLAY.encode())
        replays = migration.Replays(self.r2, self.output)
        replays.copy_export()
        replays.copy_inline("public-id", REPLAY)
        self.assertEqual(replays.receipt()[-1]["sources"], ["d1", "r2"])

    def test_copy_failure_does_not_publish_partial_file(self):
        replays = migration.Replays(self.r2, self.output)
        with self.assertRaisesRegex(migration.MigrationError, "SHA-256"):
            replays.publish("broken.bin", (b"partial",), ("0" * 64, 10), "r2")
        self.assertEqual(list(self.output.iterdir()), [])

    def test_bad_inline_replays_and_identical_paths_are_rejected(self):
        replays = migration.Replays(self.r2, self.output)
        for id, payload in (("../escape", "{}"), ("id", "[]"), ("id", '{"nan":NaN}')):
            with self.subTest(payload=payload), self.assertRaises(migration.MigrationError):
                replays.copy_inline(id, payload)
        with self.assertRaisesRegex(migration.MigrationError, "separate directories"):
            migration.Replays(self.r2, self.r2 / "output")

    def test_export_symlink_is_rejected(self):
        try:
            (self.r2 / "linked").symlink_to(self.snapshot)
        except (NotImplementedError, OSError):
            self.skipTest("symlinks are unavailable")
        with self.assertRaisesRegex(migration.MigrationError, "regular replay file"):
            migration.Replays(self.r2, self.output).copy_export()

    def test_connection_uri_is_sent_in_environment_without_password_in_args(self):
        env = migration.pg_environment("postgres://name:s%40cret@[::1]:5433/typeshift?sslmode=verify-full")
        self.assertEqual([env[k] for k in ("PGUSER", "PGPASSWORD", "PGHOST", "PGPORT", "PGDATABASE", "PGSSLMODE")],
                         ["name", "s@cret", "::1", "5433", "typeshift", "verify-full"])
        with tempfile.TemporaryFile(mode="w+") as sql, patch.object(migration.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 3, "", "ERROR:  Raw private COPY payload")
            with self.assertRaisesRegex(migration.MigrationError, "^Postgres import failed \\(psql status 3\\)$"):
                migration.run_import(sql, env, {})
            self.assertNotIn("s@cret", " ".join(run.call_args.args[0]))
            self.assertIn("ON_ERROR_STOP=1", run.call_args.args[0])

    def test_incomplete_receipt_cannot_report_success(self):
        with tempfile.TemporaryFile(mode="w+") as sql, patch.object(migration.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, '{"table":"scores","verified_rows":0}\n', "")
            with self.assertRaisesRegex(migration.MigrationError, "incomplete verification receipt"):
                migration.run_import(sql, {}, {"scores": 1})


@unittest.skipUnless(os.environ.get("TYPESHIFT_TEST_DATABASE_URL"), "requires a disposable PostgreSQL service")
class PostgresMigrationTests(unittest.TestCase):
    def setUp(self):
        base_url = os.environ["TYPESHIFT_TEST_DATABASE_URL"]
        self.admin_env = migration.pg_environment(base_url)
        name = "typeshift_test_" + uuid4().hex
        self.psql(self.admin_env, f"CREATE DATABASE {name}")
        self.addCleanup(self.psql, self.admin_env, f"DROP DATABASE {name} WITH (FORCE)")
        self.env = dict(self.admin_env, PGDATABASE=name)
        parts = migration.urlsplit(base_url)._replace(path="/" + name)
        self.url = parts.geturl()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.snapshot = base / "fixture.sqlite"
        self.source = base / "r2"
        self.source.mkdir()
        (self.source / "object.bin").write_bytes(b"source")
        self.destination = base / "replays"
        fixture(self.snapshot)
        self.psql(self.env, migration.PG_SCHEMA.read_text(encoding="utf-8"))

    @staticmethod
    def psql(env, sql):
        return subprocess.run(
            ["psql", "-X", "-qAt", "-v", "ON_ERROR_STOP=1"], input=sql, env=env,
            capture_output=True, check=True, text=True, encoding="utf-8",
        ).stdout.strip()

    def import_snapshot(self):
        return migration.migrate(self.snapshot, self.source, self.destination, self.url)

    def test_all_tables_import_and_repeat_then_conflict_rolls_back(self):
        first = self.import_snapshot()
        self.assertEqual(first["status"], "verified")
        self.assertEqual(len(first["tables"]), 15)
        self.assertEqual(sum(row["inserted_rows"] for row in first["tables"]), 17)
        self.assertEqual(len(first["replays"]["objects"]), 2)
        self.assertEqual(self.psql(self.env, "select wpm from scores where id = 'seed-bot-nova-time'"), "120.125")
        self.assertEqual(self.psql(self.env, "select account_id from scores limit 1"), ACCOUNT)
        self.assertEqual(self.psql(self.env, "select replay_key from shared_replays"), "shared/public-id.json")
        self.assertEqual(json.loads((self.destination / "shared/public-id.json").read_text(encoding="utf-8")),
                         json.loads(REPLAY))
        self.assertEqual(self.psql(self.env, "select to_json(events) from webhook_endpoints"),
                         '["a,b","quote\\"","slash\\\\","NULL"]')
        second = self.import_snapshot()
        self.assertEqual(sum(row["inserted_rows"] for row in second["tables"]), 0)
        self.assertEqual(first["replays"], second["replays"])

        with closing(sqlite3.connect(self.snapshot)) as db, db:
            db.execute("INSERT INTO gameplay_sessions SELECT ?, mode, ip_hash, user_agent_hash, "
                       "created_at, expires_at, consumed_at FROM gameplay_sessions", (str(uuid4()),))
            db.execute("UPDATE leaderboard_scores SET wpm = 3 WHERE id = 'other-score'")
        with self.assertRaisesRegex(migration.MigrationError, "content mismatch in scores"):
            self.import_snapshot()
        self.assertEqual(self.psql(self.env, "select count(*) from sessions"), "1")
        self.assertEqual(self.psql(self.env, "select count(*) from scores"), "2")

    def test_postgres_schema_drift_blocks_import(self):
        self.psql(self.env, "ALTER TABLE account_preferences DROP CONSTRAINT account_preferences_account_id_fkey")
        with self.assertRaisesRegex(migration.MigrationError, "schema mismatch in account_preferences"):
            self.import_snapshot()
        self.assertEqual(self.psql(self.env, "select count(*) from sessions"), "0")


if __name__ == "__main__":
    unittest.main()
