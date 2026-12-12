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
        # The reader confines the DB to the validated home, so the fixture's
        # scratch dir is the home for every read in this class.
        home_env = mock.patch.dict(os.environ, {"HOME": self.tmp.name})
        home_env.start()
        self.addCleanup(home_env.stop)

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


class TestOpenCodeSessionPathConfinement(unittest.TestCase):
    """The DB path is resolved through validated_home()/confined_path()."""

    CWD = "/home/alberto/Work"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = os.path.join(self.tmp.name, "home")
        self.db = os.path.join(
            self.home, ".local", "share", "opencode", "opencode.db")
        os.makedirs(os.path.dirname(self.db), 0o700)
        self.now = int(time.time() * 1000)
        home_env = mock.patch.dict(os.environ, {"HOME": self.home})
        home_env.start()
        self.addCleanup(home_env.stop)

    def test_valid_db_inside_the_validated_home_is_read(self):
        _create_db(self.db, [_row("ses_ok", self.CWD, self.now)])
        rows = ac.read_opencode_session_rows(self.CWD, db_path=self.db)
        self.assertEqual([r["id"] for r in rows], ["ses_ok"])

    def test_ancestor_symlink_outside_the_home_is_refused(self):
        outside = os.path.join(self.tmp.name, "outside")
        os.makedirs(outside, 0o700)
        outside_db = os.path.join(outside, "opencode.db")
        _create_db(outside_db, [_row("ses_outside", self.CWD, self.now)])
        opencode_dir = os.path.dirname(self.db)
        os.rmdir(opencode_dir)
        os.symlink(outside, opencode_dir)
        self.assertEqual(
            ac.read_opencode_session_rows(self.CWD, db_path=self.db), [])

    def test_hard_linked_db_is_refused(self):
        _create_db(self.db, [_row("ses_hard", self.CWD, self.now)])
        os.link(self.db, os.path.join(self.home, "second-name.db"))
        self.assertEqual(
            ac.read_opencode_session_rows(self.CWD, db_path=self.db), [])

    def test_root_owned_db_is_refused(self):
        if os.getuid() == 0:
            self.skipTest("running as root: a root-owned fixture is ours")
        _create_db(self.db, [_row("ses_root", self.CWD, self.now)])
        real_fstat = os.fstat

        def root_owned(fd):
            info = real_fstat(fd)
            fields = list(info)
            fields[4] = 0
            return os.stat_result(fields)

        with mock.patch.object(ac.os, "fstat", side_effect=root_owned):
            self.assertEqual(
                ac.read_opencode_session_rows(self.CWD, db_path=self.db), [])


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
        with mock.patch.dict(os.environ, {"HOME": self.tmp.name}), \
             mock.patch.object(ac, "OPENCODE_DB_PATH", self.db), \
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
        cards = self._scan(["opencode", "--session", "ses_busy"], "S", [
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

    # Panel.qml renders card["model"] in its model chip unconditionally
    # (Panel.qml:830-844); privacyHidePrompts gates title/detail, not the chip,
    # so the card value below is exactly what reaches the panel.
    def test_model_control_bytes_are_cleaned_in_the_card(self):
        hostile = "deep\u001b[31mseek\u0000-v4\u0007"
        cards = self._scan(["opencode", "--session", "ses_ctl"], "S", [
            _row("ses_ctl", self.CWD, self.now, title="Fix the bug",
                 model=json.dumps({"id": hostile}),
                 time_busy=self.now, time_idle=self.now - 60000),
        ])
        self.assertEqual(self._opencode_cards(cards)[0]["model"],
                         "deepseek -v4")

    def test_huge_key_shaped_model_is_capped_in_the_card(self):
        # A JWT-shaped bearer key: redaction shortens its tail but the 100,000
        # character header is untouched without the display cap.
        token = "eyJ" + "a" * 100000 + "." + "b" * 12 + "." + "c" * 12
        cards = self._scan(["opencode", "--session", "ses_jwt"], "S", [
            _row("ses_jwt", self.CWD, self.now, title="Fix the bug",
                 model=json.dumps({"id": token}),
                 time_busy=self.now, time_idle=self.now - 60000),
        ])
        model = self._opencode_cards(cards)[0]["model"]
        self.assertLessEqual(len(model), 80)
        self.assertNotIn(token, model)

    def test_huge_model_id_is_capped_in_the_card(self):
        huge_id = "vendor/" + "m" * 100000
        cards = self._scan(["opencode", "--session", "ses_huge"], "S", [
            _row("ses_huge", self.CWD, self.now, title="Fix the bug",
                 model=json.dumps({"id": huge_id}),
                 time_busy=self.now, time_idle=self.now - 60000),
        ])
        self.assertEqual(len(self._opencode_cards(cards)[0]["model"]), 80)

    def test_idle_session_makes_the_card_idle(self):
        cards = self._scan(["opencode", "--session", "ses_idle"], "S", [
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


class TestOpenCodeServiceChild(unittest.TestCase):
    """`opencode serve --service` is a helper, never a second card."""

    CWD = "/home/alberto/Work"

    def test_service_child_is_not_classified_or_killable(self):
        service_argv = ["/home/u/.opencode/bin/opencode", "serve", "--service"]
        service_cmd = " ".join(service_argv)
        self.assertTrue(ac.is_opencode_service_process(service_cmd, service_argv))
        self.assertIsNone(ac.classify_standalone_agent(service_cmd, service_argv))

        # A prompt whose text is "serve --service" is ONE argv element, not
        # the subcommand + flag; it must stay a normal TUI session.
        prompt_argv = ["opencode", "--prompt", "serve --service"]
        prompt_cmd = "opencode --prompt serve --service"
        self.assertFalse(ac.is_opencode_service_process(prompt_cmd, prompt_argv))
        self.assertEqual(
            ac.classify_standalone_agent(prompt_cmd, prompt_argv), "opencode")

        # A headless server without --service is not the helper shape.
        self.assertFalse(ac.is_opencode_service_process("opencode serve", ["opencode", "serve"]))

    def test_service_child_is_not_killable(self):
        procs = {
            500: {"pid": 500, "ppid": 400, "cmd": "opencode",
                  "argv": ["opencode"], "cwd": self.CWD, "state": "S"},
            501: {"pid": 501, "ppid": 500,
                  "cmd": "opencode serve --service",
                  "argv": ["opencode", "serve", "--service"],
                  "cwd": self.CWD, "state": "S"},
        }
        with mock.patch.object(ac, "get_process_info",
                               side_effect=lambda pid: procs[int(pid)]):
            self.assertTrue(ac.is_valid_agent_process(500))
            self.assertFalse(ac.is_valid_agent_process(501))

    def test_service_child_produces_no_card_and_tui_produces_one(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = os.path.join(tmp.name, "opencode.db")
        now = int(time.time() * 1000)
        _create_db(db, [
            _row("ses_busy", self.CWD, now, title="Fix the bug",
                 time_busy=now, time_idle=now - 60000),
        ])
        procs = {
            400: {"pid": 400, "ppid": 1, "cmd": "/usr/bin/foot",
                  "argv": ["/usr/bin/foot"], "cwd": self.CWD, "state": "S"},
            500: {"pid": 500, "ppid": 400, "cmd": "opencode --session ses_busy",
                  "argv": ["opencode", "--session", "ses_busy"],
                  "cwd": self.CWD, "state": "S"},
            501: {"pid": 501, "ppid": 500,
                  "cmd": "opencode serve --service",
                  "argv": ["opencode", "serve", "--service"],
                  "cwd": self.CWD, "state": "S"},
        }

        def ancestors(pid):
            pid = int(pid)
            if pid == 500:
                return [procs[400]]
            if pid == 501:
                return [procs[500], procs[400]]
            return []

        clients = [{"address": "0xabc", "class": "foot", "pid": 400,
                    "workspace": {"id": 1, "name": "1"}, "title": "opencode"}]
        with mock.patch.dict(os.environ, {"HOME": tmp.name}), \
             mock.patch.object(ac, "OPENCODE_DB_PATH", db), \
             mock.patch.object(ac.glob, "glob",
                               side_effect=lambda pat: [f"/proc/{p}" for p in procs]
                               if pat == "/proc/[0-9]*" else _REAL_GLOB(pat)), \
             mock.patch.object(ac, "get_process_info", side_effect=lambda pid: procs[int(pid)]), \
             mock.patch.object(ac, "get_process_ancestors", side_effect=ancestors), \
             mock.patch.object(ac, "get_hypr_clients", return_value=clients), \
             mock.patch.object(ac, "get_process_open_session", return_value=None), \
             mock.patch.object(ac, "get_process_start_time",
                               return_value=time.time() - 60), \
             mock.patch.object(ac, "_proc_starttime", return_value=1234):
            cards = ac.scan_standalone_agents([], set(), set())

        opencode_cards = [c for c in cards if c["agent"] == "opencode"]
        self.assertEqual(len(opencode_cards), 1, cards)
        self.assertEqual(opencode_cards[0]["pid"], 500)
        self.assertEqual(opencode_cards[0]["status"], "working")


class TestOpenCodeSessionIdentity(unittest.TestCase):
    """Two TUIs in one directory must never wear each other's session.

    HANCORE Medium at d958e0d: the old matcher attached "the newest parent
    session for this cwd touched at or after the process started", so the
    first process the scan reached took the newest row no matter which process
    wrote it, and reversing the scan swapped the pairing. Identity now comes
    only from a session id the process itself named on its command line; a TUI
    that named none is refused, reads "Session unknown", and carries no Stop
    control (Panel.qml:895/916), so a mislabelled card cannot stop an unrelated
    session.
    """

    CWD = "/home/alberto/Work"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = os.path.join(self.tmp.name, "opencode.db")
        self.now = int(time.time() * 1000)
        home_env = mock.patch.dict(os.environ, {"HOME": self.tmp.name})
        home_env.start()
        self.addCleanup(home_env.stop)

    def _scan(self, order, argv_by_pid, rows):
        """Run the standalone scan over exactly `order` and return the cards.

        Process start times are fixed 60 s before `now`, so the old
        cwd+recency cutoff made BOTH rows eligible for BOTH processes: the
        pairing was decided by scan order alone.
        """
        procs = {
            400: {"pid": 400, "ppid": 1, "cmd": "/usr/bin/foot",
                  "argv": ["/usr/bin/foot"], "cwd": self.CWD, "state": "S"},
            401: {"pid": 401, "ppid": 1, "cmd": "/usr/bin/foot",
                  "argv": ["/usr/bin/foot"], "cwd": self.CWD, "state": "S"},
        }
        parent_of = {}
        for raw_pid, argv in argv_by_pid.items():
            pid = int(raw_pid)
            parent = 400 if pid == 500 else 401
            parent_of[pid] = parent
            procs[pid] = {"pid": pid, "ppid": parent, "cmd": " ".join(argv),
                          "argv": list(argv), "cwd": self.CWD, "state": "S"}
        _create_db(self.db, rows)

        def ancestors(pid):
            parent = parent_of.get(int(pid))
            return [procs[parent]] if parent else []

        clients = [
            {"address": "0xaaa", "class": "foot", "pid": 400,
             "workspace": {"id": 1, "name": "1"}, "title": "opencode one"},
            {"address": "0xbbb", "class": "foot", "pid": 401,
             "workspace": {"id": 1, "name": "1"}, "title": "opencode two"},
        ]
        claimed = set()
        with mock.patch.object(ac, "OPENCODE_DB_PATH", self.db), \
             mock.patch.object(ac.glob, "glob",
                               side_effect=lambda pat: [f"/proc/{pid}" for pid in order]
                               if pat == "/proc/[0-9]*" else _REAL_GLOB(pat)), \
             mock.patch.object(ac, "get_process_info", side_effect=lambda pid: procs[int(pid)]), \
             mock.patch.object(ac, "get_process_ancestors", side_effect=ancestors), \
             mock.patch.object(ac, "get_hypr_clients", return_value=clients), \
             mock.patch.object(ac, "get_process_open_session", return_value=None), \
             mock.patch.object(ac, "get_process_start_time", return_value=time.time() - 60), \
             mock.patch.object(ac, "_proc_starttime", return_value=1234):
            cards = ac.scan_standalone_agents([], set(), claimed)
        return [c for c in cards if c["agent"] == "opencode"], claimed

    def _pairing(self, order, argv_by_pid, rows):
        cards, claimed = self._scan(order, argv_by_pid, rows)
        return {c["pid"]: c["session_path"] for c in cards}, claimed

    def test_two_sessions_same_cwd_one_claimed_no_order_dependent_adoption(self):
        rows = [
            _row("ses_old", self.CWD, self.now - 30000, title="older session"),
            _row("ses_new", self.CWD, self.now - 10000, title="newer session"),
        ]
        argv_by_pid = {
            500: ["opencode", "--session", "ses_old"],
            501: ["opencode", "--session", "ses_new"],
        }
        expected = {500: "opencode://ses_old", 501: "opencode://ses_new"}
        forward, claimed_forward = self._pairing(
            [400, 401, 500, 501], argv_by_pid, rows)
        reverse, claimed_reverse = self._pairing(
            [400, 401, 501, 500], argv_by_pid, rows)
        # Each session is claimed once, by the process that named it.
        self.assertEqual(claimed_forward, set(expected.values()))
        self.assertEqual(claimed_reverse, set(expected.values()))
        self.assertEqual(forward, expected)
        self.assertEqual(
            reverse, expected,
            "scan order must not decide which process owns which session")

    def test_unnamed_tui_is_refused_and_carries_no_stop_control(self):
        rows = [_row("ses_neighbour", self.CWD, self.now - 10000,
                     title="not this process's session")]
        cards, claimed = self._scan([400, 500], {500: ["opencode"]}, rows)
        self.assertEqual(len(cards), 1, cards)
        card = cards[0]
        self.assertEqual(card["session_path"], "")
        self.assertEqual(card["detail"],
                         "Session unknown \u00b7 this process named no session")
        self.assertIs(card.get("can_control"), False,
                      "a refused binding must hide the \u2715 (Panel.qml:895/916)")
        self.assertEqual(claimed, set())

    def test_continue_is_not_identity_and_is_refused(self):
        rows = [_row("ses_last", self.CWD, self.now - 10000)]
        cards, claimed = self._scan(
            [400, 500], {500: ["opencode", "--continue"]}, rows)
        self.assertEqual(cards[0]["session_path"], "")
        self.assertIs(cards[0].get("can_control"), False)
        self.assertEqual(claimed, set())

    def test_named_session_missing_from_the_db_is_refused(self):
        rows = [_row("ses_other", self.CWD, self.now - 10000)]
        cards, _claimed = self._scan(
            [400, 500], {500: ["opencode", "--session", "ses_absent"]}, rows)
        self.assertEqual(cards[0]["session_path"], "")
        self.assertIs(cards[0].get("can_control"), False)

    def test_session_id_is_parsed_only_from_the_process_own_argv(self):
        parse = ac.opencode_session_id_from_argv
        self.assertEqual(parse(["opencode", "--session", "ses_a"]), "ses_a")
        self.assertEqual(parse(["opencode", "-s", "ses_a"]), "ses_a")
        self.assertEqual(parse(["opencode", "--session=ses_a"]), "ses_a")
        self.assertEqual(parse(["opencode", "run", "-s", "ses_a", "hi"]), "ses_a")
        self.assertIsNone(parse(["opencode"]))
        self.assertIsNone(parse(["opencode", "-c"]))
        self.assertIsNone(parse(["opencode", "--continue"]))
        # A prompt that reads like a flag is one argv element, not a binding.
        self.assertIsNone(parse(["opencode", "-p", "--session ses_x"]))
        self.assertIsNone(parse(["opencode", "--prompt", "-s ses_x"]))
        self.assertIsNone(parse(None))


if __name__ == "__main__":
    unittest.main()
