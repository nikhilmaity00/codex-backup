import json
import sqlite3
import tempfile
import unittest
import zipfile
from contextlib import closing
from pathlib import Path

from codex_backup import backup, inspect, restore, remap_rollout_paths


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.source = self.base / "source"
        session = self.source / "sessions" / "2026" / "12" / "09"
        session.mkdir(parents=True)
        (session / "rollout-test.jsonl").write_text('{"test":true}\n')
        (self.source / "auth.json").write_text("secret")
        (self.source / "session_index.jsonl").write_text('{"id":"test"}\n')
        db = sqlite3.connect(self.source / "state_5.sqlite")
        db.execute("create table threads (id text, rollout_path text)")
        db.execute("insert into threads values (?, ?)", ("test", str(session / "rollout-test.jsonl")))
        db.commit()
        db.close()
        self.archive = self.base / "backup.zip"

    def test_round_trip_excludes_credentials_and_preserves_database(self):
        backup(self.source, self.archive)
        _, files = inspect(self.archive)
        self.assertNotIn("auth.json", dict(files))
        target = self.base / "target"
        restore(self.archive, target, False, False)
        self.assertEqual((target / "sessions/2026/12/09/rollout-test.jsonl").read_text(), '{"test":true}\n')
        with closing(sqlite3.connect(target / "state_5.sqlite")) as conn:
            self.assertEqual(conn.execute("select id from threads").fetchone()[0], "test")
            self.assertEqual(conn.execute("select rollout_path from threads").fetchone()[0], str(target / "sessions/2026/12/09/rollout-test.jsonl"))

    def test_source_path_flavor_is_independent_of_restore_os(self):
        database = self.source / "state_5.sqlite"
        target = self.base / "target"
        for home, rollout in [
            ("/home/user/.codex", "/home/user/.codex/sessions/chat.jsonl"),
            (r"C:\Users\user\.codex", r"C:\Users\user\.codex\sessions\chat.jsonl"),
            (r"\\server\share\.codex", r"\\server\share\.codex\sessions\chat.jsonl"),
        ]:
            with self.subTest(home=home):
                with closing(sqlite3.connect(database)) as conn, conn:
                    conn.execute("UPDATE threads SET rollout_path=?", (rollout,))
                remap_rollout_paths(database, home, target)
                with closing(sqlite3.connect(database)) as conn:
                    self.assertEqual(conn.execute("SELECT rollout_path FROM threads").fetchone()[0],
                                     str(target / "sessions/chat.jsonl"))

    def test_remap_preserves_unrelated_and_traversal_paths(self):
        database = self.source / "state_5.sqlite"
        for rollout in ("/elsewhere/chat.jsonl", "/old/sessions/../../outside.jsonl"):
            with self.subTest(rollout=rollout):
                with closing(sqlite3.connect(database)) as conn, conn:
                    conn.execute("UPDATE threads SET rollout_path=?", (rollout,))
                remap_rollout_paths(database, "/old", self.base / "target")
                with closing(sqlite3.connect(database)) as conn:
                    self.assertEqual(conn.execute("SELECT rollout_path FROM threads").fetchone()[0], rollout)

    def test_occupied_target_requires_replace_and_preserves_old_home(self):
        backup(self.source, self.archive)
        target = self.base / "target"
        target.mkdir()
        (target / "existing.txt").write_text("old")
        with self.assertRaisesRegex(ValueError, "not empty"):
            restore(self.archive, target, False, False)
        restore(self.archive, target, True, True)
        self.assertEqual((target / "existing.txt").read_text(), "old")
        restore(self.archive, target, True, False)
        self.assertTrue(list(self.base.glob("target.before-restore-*/existing.txt")))

    def test_tampering_and_path_traversal_are_rejected(self):
        backup(self.source, self.archive)
        with zipfile.ZipFile(self.archive, "a") as out:
            out.writestr("../evil", "bad")
        with self.assertRaisesRegex(ValueError, "Unsafe"):
            inspect(self.archive)

    def test_checksum_mismatch_is_rejected(self):
        backup(self.source, self.archive)
        damaged = self.base / "damaged.zip"
        with zipfile.ZipFile(self.archive) as src, zipfile.ZipFile(damaged, "w") as dst:
            for item in src.infolist():
                data = src.read(item.filename)
                dst.writestr(item.filename, b"changed" if item.filename == "session_index.jsonl" else data)
        with self.assertRaisesRegex(ValueError, "Checksum mismatch"):
            inspect(damaged)


if __name__ == "__main__":
    unittest.main()
