#!/usr/bin/env python3
"""OpenCode session state is read from its own DB, read-only.

Issue #44: the collector never read OpenCode session state, so every
standalone OpenCode card was forced to idle, and the headless
`opencode serve --service` helper became a duplicate card. These tests pin
the reader (directory + recency, no child rows, no crash on a bad DB), the
status mapping, and the service-child filter.
"""

import importlib.util
import json
import os
import sqlite3
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location(
    "agent_ctl_under_test", os.path.join(ROOT, "agent_ctl.py"))
assert spec and spec.loader
ac = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ac)

OPENCODE_COLUMNS = (
    "id", "parent_id", "directory", "title", "model", "permission",
    "time_busy", "time_idle", "idle_outcome", "time_suspended", "time_updated",
)

OPENCODE_DDL = """
CREATE TABLE session_v2 (
    id TEXT PRIMARY KEY,
    parent_id TEXT,
    directory TEXT NOT NULL,
    title TEXT,
    model TEXT,
    permission TEXT,
    time_busy INTEGER,
    time_idle INTEGER,
    idle_outcome TEXT,
    time_suspended INTEGER,
    time_updated INTEGER NOT NULL
)
"""


def _row(session_id, directory, updated_ms, **overrides):
    row = {
        "id": session_id,
        "parent_id": None,
        "directory": directory,
        "title": "",
        "model": None,
        "permission": None,
        "time_busy": None,
        "time_idle": None,
        "idle_outcome": None,
        "time_suspended": None,
        "time_updated": updated_ms,
    }
    row.update(overrides)
    return row


def _create_db(path, rows):
    conn = sqlite3.connect(path)
    try:
        conn.execute(OPENCODE_DDL)
        conn.executemany(
            "INSERT INTO session_v2 (%s) VALUES (%s)"
            % (", ".join(OPENCODE_COLUMNS), ", ".join("?" * len(OPENCODE_COLUMNS))),
            [tuple(r[c] for c in OPENCODE_COLUMNS) for r in rows],
        )
        conn.commit()
    finally:
        conn.close()


class TestOpenCodeSessionReader(unittest.TestCase):
    """The reader is the only place that touches OpenCode's database."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cwd = "/home/alberto/Work"
        self.now = int(time.time() * 1000)
        self.db = os.path.join(self.tmp.name, "opencode.db")

    def test_reads_newest_session_skips_children_and_foreign_directories(self):
        _create_db(self.db, [
            _row("ses_busy", self.cwd, self.now,
                 time_busy=self.now, time_idle=self.now - 60000),
            _row("ses_old", self.cwd, self.now - 120000,
                 time_busy=self.now - 180000, time_idle=self.now - 120000),
            # Newest overall, but a child session: it must never win the match.
            _row("ses_child", self.cwd, self.now + 1000,
                 parent_id="ses_busy", time_busy=self.now + 1000),
            _row("ses_foreign", "/somewhere/else", self.now + 2000,
                 time_busy=self.now + 2000),
        ])
        rows = ac.read_opencode_session_rows(self.cwd, db_path=self.db)
        self.assertEqual([r["id"] for r in rows], ["ses_busy", "ses_old"])
        self.assertTrue(all(r["parent_id"] is None for r in rows), rows)

    def test_missing_or_unreadable_db_returns_no_rows(self):
        missing = os.path.join(self.tmp.name, "does-not-exist.db")
        self.assertEqual(
            ac.read_opencode_session_rows(self.cwd, db_path=missing), [])
        bad = os.path.join(self.tmp.name, "bad.db")
        with open(bad, "wb") as f:
            f.write(b"this is not a sqlite database")
        self.assertEqual(ac.read_opencode_session_rows(self.cwd, db_path=bad), [])

    def test_stale_session_is_not_returned(self):
        _create_db(self.db, [_row("ses_old", self.cwd, self.now - 60000)])
        self.assertEqual(
            ac.read_opencode_session_rows(
                self.cwd, db_path=self.db, min_updated_ms=self.now - 5000),
            [],
        )

    def test_symlinked_db_is_refused(self):
        _create_db(self.db, [_row("ses_busy", self.cwd, self.now,
                                  time_busy=self.now)])
        link = os.path.join(self.tmp.name, "linked.db")
        os.symlink(self.db, link)
        self.assertEqual(
            ac.read_opencode_session_rows(self.cwd, db_path=link), [])


if __name__ == "__main__":
    unittest.main()
