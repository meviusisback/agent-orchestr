#!/usr/bin/env python3
"""OpenCode session state is read from its own DB, read-only.

Issue #44: the collector never read OpenCode session state, so every
standalone OpenCode card was forced to idle, and the headless
`opencode serve --service` helper became a duplicate card. These tests pin
the reader (directory + recency, no child rows, no crash on a bad DB), the
status mapping, and the service-child filter.
"""

import glob as glob_module
import importlib.util
import json
import os
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location(
    "agent_ctl_under_test", os.path.join(ROOT, "agent_ctl.py"))
assert spec and spec.loader
ac = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ac)

# Patching ac.glob.glob mutates the shared glob module, so keep the real
# function before any patch and delegate non-/proc patterns to it.
_REAL_GLOB = glob_module.glob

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
        conn.execute("DROP TABLE IF EXISTS session_v2")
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


class TestOpenCodeStatusMapping(unittest.TestCase):
    """The session row's own timestamps decide the card status."""

    NOW = 1_800_000_000_000

    def _row(self, **overrides):
        row = _row("ses_1", "/home/alberto/Work", self.NOW)
        row.update(overrides)
        return row

    def test_busy_row_maps_to_working(self):
        row = self._row(time_busy=self.NOW, time_idle=self.NOW - 60000)
        self.assertEqual(
            ac.opencode_status_from_row(row, now_ms=self.NOW),
            ("working", "Thinking…", False),
        )

    def test_recent_success_maps_to_completed(self):
        row = self._row(time_busy=self.NOW - 120000,
                        time_idle=self.NOW - 60000, idle_outcome="succeeded")
        self.assertEqual(
            ac.opencode_status_from_row(row, now_ms=self.NOW),
            ("completed", "Task completed", False),
        )

    def test_success_older_than_the_window_maps_to_idle(self):
        row = self._row(time_busy=self.NOW - 7200000,
                        time_idle=self.NOW - 3600000, idle_outcome="succeeded")
        self.assertEqual(
            ac.opencode_status_from_row(row, now_ms=self.NOW),
            ("idle", "Ready for prompt", False),
        )

    def test_recent_failure_maps_to_error(self):
        row = self._row(time_busy=self.NOW - 120000,
                        time_idle=self.NOW - 60000, idle_outcome="failed")
        self.assertEqual(
            ac.opencode_status_from_row(row, now_ms=self.NOW),
            ("error", "Last turn failed", False),
        )

    def test_interrupted_turn_maps_to_idle(self):
        row = self._row(time_busy=self.NOW - 120000,
                        time_idle=self.NOW - 60000, idle_outcome="interrupted")
        self.assertEqual(
            ac.opencode_status_from_row(row, now_ms=self.NOW),
            ("idle", "Last turn interrupted", False),
        )

    def test_pending_permission_object_maps_to_waiting(self):
        row = self._row(
            time_busy=self.NOW - 60000, time_idle=self.NOW - 120000,
            permission=json.dumps({"permission": "edit", "patterns": ["*.py"]}),
        )
        self.assertEqual(
            ac.opencode_status_from_row(row, now_ms=self.NOW),
            ("waiting", "Waiting for permission", True),
        )

    def test_permission_rule_array_is_not_a_pending_ask(self):
        row = self._row(
            time_busy=self.NOW, time_idle=self.NOW - 60000,
            permission=json.dumps([{"action": "*", "resource": "*",
                                    "effect": "allow"}]),
        )
        self.assertEqual(
            ac.opencode_status_from_row(row, now_ms=self.NOW)[0], "working")

    def test_suspended_session_maps_to_idle(self):
        row = self._row(time_busy=self.NOW - 120000,
                        time_idle=self.NOW - 60000, time_suspended=self.NOW)
        self.assertEqual(
            ac.opencode_status_from_row(row, now_ms=self.NOW),
            ("idle", "Session suspended", False),
        )


class TestOpenCodeStandaloneStatus(unittest.TestCase):
    """A standalone OpenCode TUI card carries the session's real status."""

    CWD = "/home/alberto/Work"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "opencode.db")
        self.now = int(time.time() * 1000)

    def _scan(self, argv, state, rows, process_age=60):
        _create_db(self.db, rows)
        procs = {
            400: {"pid": 400, "ppid": 1, "cmd": "/usr/bin/foot",
                  "argv": ["/usr/bin/foot"], "cwd": self.CWD, "state": "S"},
            500: {"pid": 500, "ppid": 400, "cmd": " ".join(argv),
                  "argv": argv, "cwd": self.CWD, "state": state},
        }

        def ancestors(pid):
            return [procs[400]] if int(pid) == 500 else []

        clients = [{"address": "0xabc", "class": "foot", "pid": 400,
                    "workspace": {"id": 1, "name": "1"}, "title": "opencode"}]
        with mock.patch.object(ac, "OPENCODE_DB_PATH", self.db), \
             mock.patch.object(ac.glob, "glob",
                               side_effect=lambda pat: [f"/proc/{p}" for p in procs]
                               if pat == "/proc/[0-9]*" else _REAL_GLOB(pat)), \
             mock.patch.object(ac, "get_process_info", side_effect=lambda pid: procs[int(pid)]), \
             mock.patch.object(ac, "get_process_ancestors", side_effect=ancestors), \
             mock.patch.object(ac, "get_hypr_clients", return_value=clients), \
             mock.patch.object(ac, "get_process_open_session", return_value=None), \
             mock.patch.object(ac, "get_process_start_time",
                               return_value=time.time() - process_age), \
             mock.patch.object(ac, "_proc_starttime", return_value=1234):
            return ac.scan_standalone_agents([], set(), set())

    def _opencode_cards(self, rows_cards):
        return [c for c in rows_cards if c["pid"] == 500]

    def test_busy_session_makes_the_card_working(self):
        model = json.dumps({"id": "deepseek-v4.1-flash",
                            "providerID": "opencode-go", "variant": "high"})
        cards = self._scan(["opencode"], "S", [
            _row("ses_busy", self.CWD, self.now, title="Fix the bug",
                 model=model, time_busy=self.now, time_idle=self.now - 60000),
        ])
        opencode_cards = self._opencode_cards(cards)
        self.assertEqual(len(opencode_cards), 1, cards)
        card = opencode_cards[0]
        self.assertEqual(card["status"], "working")
        self.assertEqual(card["detail"], "Thinking…")
        self.assertEqual(card["title"], "Fix the bug")
        self.assertEqual(card["model"], "deepseek-v4.1-flash")
        self.assertEqual(card["session_path"], "opencode://ses_busy")

    def test_idle_session_makes_the_card_idle(self):
        cards = self._scan(["opencode"], "S", [
            _row("ses_idle", self.CWD, self.now - 3600000, title="Read the docs",
                 time_busy=self.now - 7200000, time_idle=self.now - 3600000,
                 idle_outcome="succeeded"),
        ], process_age=7200)
        opencode_cards = self._opencode_cards(cards)
        self.assertEqual(len(opencode_cards), 1, cards)
        card = opencode_cards[0]
        self.assertEqual(card["status"], "idle")
        self.assertEqual(card["detail"], "Ready for prompt")
        self.assertEqual(card["title"], "Read the docs")

    def test_unenriched_process_uses_the_r_d_heuristic(self):
        running = self._opencode_cards(self._scan(["opencode"], "R", []))
        self.assertEqual(len(running), 1, running)
        self.assertEqual(running[0]["status"], "working")

        sleeping = self._opencode_cards(self._scan(["opencode"], "S", []))
        self.assertEqual(len(sleeping), 1, sleeping)
        self.assertEqual(sleeping[0]["status"], "idle")


if __name__ == "__main__":
    unittest.main()
