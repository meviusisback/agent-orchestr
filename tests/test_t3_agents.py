#!/usr/bin/env python3
"""Hermetic tests for T3 Code thread discovery, status inference, focus/kill, and confinement."""

import importlib.util
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("agent_ctl_t3_test", os.path.join(ROOT, "agent_ctl.py"))
assert spec and spec.loader
ac = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ac)


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _create_t3_db(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE projection_projects (
            project_id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            workspace_root TEXT NOT NULL,
            scripts_json TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT '',
            deleted_at TEXT
        );
        CREATE TABLE orchestration_v2_projection_threads (
            thread_id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            title TEXT NOT NULL,
            default_provider TEXT NOT NULL,
            runtime_mode TEXT NOT NULL DEFAULT 'full-access',
            interaction_mode TEXT NOT NULL DEFAULT 'default',
            active_provider_thread_id TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            archived_at TEXT,
            deleted_at TEXT,
            payload_json TEXT NOT NULL
        );
        CREATE TABLE orchestration_v2_projection_runs (
            run_id TEXT PRIMARY KEY,
            thread_id TEXT NOT NULL,
            ordinal INTEGER NOT NULL,
            provider TEXT NOT NULL,
            provider_thread_id TEXT,
            status TEXT NOT NULL,
            requested_at TEXT NOT NULL,
            completed_at TEXT,
            payload_json TEXT NOT NULL
        );
        CREATE TABLE orchestration_v2_projection_provider_sessions (
            provider_session_id TEXT PRIMARY KEY,
            thread_id TEXT,
            provider TEXT NOT NULL,
            status TEXT NOT NULL,
            model TEXT,
            updated_at TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            driver TEXT
        );
        CREATE TABLE orchestration_v2_projection_runtime_requests (
            runtime_request_id TEXT PRIMARY KEY,
            thread_id TEXT NOT NULL,
            node_id TEXT NOT NULL DEFAULT '',
            provider_turn_id TEXT,
            kind TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            resolved_at TEXT,
            payload_json TEXT NOT NULL
        );
        CREATE TABLE orchestration_v2_projection_turn_items (
            turn_item_id TEXT PRIMARY KEY,
            thread_id TEXT NOT NULL,
            run_id TEXT,
            node_id TEXT,
            provider_thread_id TEXT,
            provider_turn_id TEXT,
            parent_item_id TEXT,
            ordinal INTEGER NOT NULL,
            type TEXT NOT NULL,
            status TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            payload_json TEXT NOT NULL
        );
        """
    )
    os.chmod(path, 0o600)
    return conn


class TestT3StateReader(unittest.TestCase):
    def setUp(self):
        self.base = tempfile.mkdtemp(prefix="t3-agent-test-", dir=os.path.expanduser("~"))
        os.chmod(self.base, 0o700)
        self.addCleanup(shutil.rmtree, self.base, True)
        self.db_path = os.path.join(self.base, "statev2.sqlite")
        self.now = 1796133600.0
        self.t3_win = {
            "address": "0x555ea1d4bd60",
            "class": "com.t3tools.T3Code",
            "initialClass": "com.t3tools.T3Code",
            "initialTitle": "T3 Code (Beta)",
            "title": "agent-orchestr / Fix T3 status",
            "workspace": {"id": 2, "name": "2"},
            "pid": 4200,
            "focusHistoryID": 0,
        }

    def test_running_waiting_completed_idle_error_and_filtering(self):
        conn = _create_t3_db(self.db_path)
        conn.execute(
            "INSERT INTO projection_projects(project_id, title, workspace_root) VALUES (?, ?, ?)",
            ("p1", "agent-orchestr", "/home/alberto/repo/agent-orchestr"),
        )
        conn.execute(
            "INSERT INTO projection_projects(project_id, title, workspace_root) VALUES (?, ?, ?)",
            ("p2", "live-scores", "/home/alberto/repo/live-scores"),
        )

        # 1. Working thread with running command tool
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, default_provider, created_at, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "t-working", "p1", "Fix T3 status", "antigravity",
                _iso(self.now - 120), _iso(self.now - 2),
                json.dumps({
                    "branch": "main",
                    "modelSelection": {"instanceId": "antigravity", "model": "gemini-4-neon"},
                    "lineage": {"parentThreadId": None, "relationshipToParent": None},
                    "settledAt": None,
                }),
            ),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, provider, status, requested_at, completed_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "r-working", "t-working", 1, "antigravity", "running",
                _iso(self.now - 60), None,
                json.dumps({"modelSelection": {"model": "gemini-4-neon"}}),
            ),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_turn_items(turn_item_id, thread_id, run_id, ordinal, type, status, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "ti-1", "t-working", "r-working", 10, "command_execution", "running", _iso(self.now - 1),
                json.dumps({"title": "Ran command", "input": "pytest -q"}),
            ),
        )

        # 2. Waiting thread (run is running, pending user_input request + waiting item)
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, default_provider, created_at, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "t-waiting", "p2", "Add basketball scores", "opencode",
                _iso(self.now - 300), _iso(self.now - 5),
                json.dumps({
                    "branch": "feat/bball",
                    "modelSelection": {"instanceId": "opencode", "model": "opendesign/deepseek-v4.1-flash"},
                    "settledAt": None,
                }),
            ),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, provider, status, requested_at, completed_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "r-waiting", "t-waiting", 1, "opencode", "running",
                _iso(self.now - 200), None,
                json.dumps({"modelSelection": {"model": "opendesign/deepseek-v4.1-flash"}}),
            ),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_runtime_requests(runtime_request_id, thread_id, kind, status, created_at, resolved_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("req-1", "t-waiting", "user_input", "pending", _iso(self.now - 5), None, "{}"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_turn_items(turn_item_id, thread_id, run_id, ordinal, type, status, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "ti-2", "t-waiting", "r-waiting", 20, "user_input_request", "waiting", _iso(self.now - 5),
                json.dumps({"questions": [{"header": "League", "question": "Use ESPN or API-Sports?"}]}),
            ),
        )

        # 3. Recently completed unsettled thread
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, default_provider, created_at, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "t-done", "p1", "Refactor parser", "pi",
                _iso(self.now - 600), _iso(self.now - 120),
                json.dumps({"branch": "main", "settledAt": None}),
            ),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, provider, status, requested_at, completed_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("r-done", "t-done", 1, "pi", "completed", _iso(self.now - 300), _iso(self.now - 120), "{}"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_turn_items(turn_item_id, thread_id, run_id, ordinal, type, status, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "ti-3", "t-done", "r-done", 30, "assistant_message", "completed", _iso(self.now - 120),
                json.dumps({"text": "Updated parser and added 4 unit tests.\nAll green."}),
            ),
        )

        # 4. Warm dedicated session on settled thread -> idle
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, default_provider, created_at, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "t-warm-idle", "p1", "Settled warm thread", "claude",
                _iso(self.now - 900), _iso(self.now - 300),
                json.dumps({"settledAt": _iso(self.now - 250)}),
            ),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, provider, status, requested_at, completed_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("r-warm", "t-warm-idle", 1, "claude", "completed", _iso(self.now - 400), _iso(self.now - 300), "{}"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_provider_sessions(provider_session_id, thread_id, provider, status, updated_at, payload_json, driver) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("provider-session:claude:thread:t-warm-idle:1", "t-warm-idle", "claude", "ready", _iso(self.now - 300), "{}", "claude"),
        )

        # 5. Subagent thread (must be excluded even with active run)
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, default_provider, created_at, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "thread:subagent:abc", "p2", "Security review", "opencode",
                _iso(self.now - 10), _iso(self.now - 1),
                json.dumps({"lineage": {"parentThreadId": "t-waiting", "relationshipToParent": "subagent"}}),
            ),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, provider, status, requested_at, completed_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("r-sub", "thread:subagent:abc", 1, "opencode", "running", _iso(self.now - 10), None, "{}"),
        )

        # 6. Old completed unsettled thread (> 30 min, stopped session -> excluded)
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, default_provider, created_at, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "t-old", "p1", "Ancient thread", "codex",
                _iso(self.now - 7200), _iso(self.now - 3600),
                json.dumps({"settledAt": None}),
            ),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, provider, status, requested_at, completed_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("r-old", "t-old", 1, "codex", "completed", _iso(self.now - 4000), _iso(self.now - 3600), "{}"),
        )

        # 7. Archived running thread (must be excluded)
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, default_provider, created_at, updated_at, archived_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("t-arch", "p1", "Archived", "codex", _iso(self.now - 10), _iso(self.now - 5), _iso(self.now - 1), "{}"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, provider, status, requested_at, completed_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("r-arch", "t-arch", 1, "codex", "running", _iso(self.now - 10), None, "{}"),
        )

        # 8. Failed unsettled thread -> error
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, default_provider, created_at, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("t-err", "p1", "Broken build", "codex", _iso(self.now - 60), _iso(self.now - 30), json.dumps({"settledAt": None})),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, provider, status, requested_at, completed_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("r-err", "t-err", 1, "codex", "failed", _iso(self.now - 60), _iso(self.now - 30), "{}"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_turn_items(turn_item_id, thread_id, run_id, ordinal, type, status, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("ti-err", "t-err", "r-err", 1, "error", "failed", _iso(self.now - 30), json.dumps({"failure": {"message": "Rate limit exceeded"}})),
        )

        conn.commit()
        conn.close()

        ok, cards = ac.read_t3_agents(db_path=self.db_path, t3_win=self.t3_win, t3_pid=4200, now=self.now, trust_root=self.base)
        self.assertTrue(ok)
        by_id = {c["pane_id"]: c for c in cards}
        self.assertEqual(
            set(by_id.keys()),
            {"t3:t-working", "t3:t-waiting", "t3:t-done", "t3:t-warm-idle", "t3:t-err"},
        )

        working = by_id["t3:t-working"]
        self.assertEqual(working["status"], "working")
        self.assertEqual(working["agent"], "agy")
        self.assertEqual(working["agent_display"], "Agy")
        self.assertEqual(working["origin"], "t3")
        self.assertEqual(working["detail"], "Running: pytest -q")
        self.assertEqual(working["repo"], "agent-orchestr")
        self.assertEqual(working["model"], "gemini-4-neon")
        self.assertTrue(working["focused"])
        self.assertTrue(working["can_focus"])
        self.assertFalse(working["can_control"])

        waiting = by_id["t3:t-waiting"]
        self.assertEqual(waiting["status"], "waiting")
        self.assertTrue(waiting["has_question"])
        self.assertEqual(waiting["agent"], "opencode")
        self.assertEqual(waiting["detail"], "League: Use ESPN or API-Sports?")
        self.assertEqual(waiting["tab"], "feat/bball")
        self.assertEqual(waiting["repo"], "live-scores")

        done = by_id["t3:t-done"]
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["agent"], "pi")
        self.assertEqual(done["detail"], "Updated parser and added 4 unit tests.")

        idle = by_id["t3:t-warm-idle"]
        self.assertEqual(idle["status"], "idle")
        self.assertEqual(idle["agent"], "claude")

        err = by_id["t3:t-err"]
        self.assertEqual(err["status"], "error")
        self.assertEqual(err["detail"], "Rate limit exceeded")

    def test_secrets_are_redacted_in_t3_title_and_detail(self):
        conn = _create_t3_db(self.db_path)
        conn.execute(
            "INSERT INTO projection_projects(project_id, title, workspace_root) VALUES (?, ?, ?)",
            ("p1", "app", "/home/alberto/repo/app"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, default_provider, created_at, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("t-sec", "p1", "Debug key sk-ant-api03-secretvalue1234567890abcdef", "claude", _iso(self.now - 10), _iso(self.now - 1), "{}"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, provider, status, requested_at, completed_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("r-sec", "t-sec", 1, "claude", "running", _iso(self.now - 10), None, "{}"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_turn_items(turn_item_id, thread_id, run_id, ordinal, type, status, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("ti-sec", "t-sec", "r-sec", 1, "command_execution", "running", _iso(self.now - 1),
             json.dumps({"title": "Ran command", "input": "curl -H 'Authorization: Bearer ghp_1234567890abcdefghijklmnopqrstuvwxyz' https://example.com"})),
        )
        conn.commit()
        conn.close()

        ok, cards = ac.read_t3_agents(db_path=self.db_path, now=self.now, trust_root=self.base)
        self.assertTrue(ok)
        self.assertEqual(len(cards), 1)
        self.assertNotIn("secretvalue1234567890", cards[0]["title"])
        self.assertNotIn("ghp_1234567890", cards[0]["detail"])

    def test_detail_path_is_redacted_independently_of_extract_first_line(self):
        """A file-change detail is built from a raw payload field, not extract_first_line().

        That path is not redacted upstream, so this asserts the collector's own
        redact_secrets() on the way to the UI.
        """
        conn = _create_t3_db(self.db_path)
        conn.execute(
            "INSERT INTO projection_projects(project_id, title, workspace_root) VALUES (?, ?, ?)",
            ("p1", "app", "/home/alberto/repo/app"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, default_provider, created_at, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("t-sec2", "p1", "Debug token", "claude", _iso(self.now - 10), _iso(self.now - 1), "{}"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, provider, status, requested_at, completed_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("r-sec2", "t-sec2", 1, "claude", "running", _iso(self.now - 10), None, "{}"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_turn_items(turn_item_id, thread_id, run_id, ordinal, type, status, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("ti-sec2", "t-sec2", "r-sec2", 1, "file_change", "running", _iso(self.now - 1),
             json.dumps({"fileName": "sk-ant-api03-abcdefghijklmnopqrstuvwxyz.env"})),
        )
        conn.commit()
        conn.close()

        ok, cards = ac.read_t3_agents(db_path=self.db_path, now=self.now, trust_root=self.base)
        self.assertTrue(ok)
        self.assertEqual(len(cards), 1)
        self.assertIn("Editing", cards[0]["detail"])
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz", cards[0]["detail"])

    def test_env_root_outside_home_is_ignored(self):
        """$T3CODE_HOME must not widen to a sibling that merely shares a prefix.

        The sibling's DB is the ONLY one that exists, so if the guard is deleted
        the lookahead finds it and the test fails.
        """
        sibling = self.base + "-evil"
        os.makedirs(os.path.join(sibling, "userdata"), mode=0o700, exist_ok=True)
        self.addCleanup(shutil.rmtree, sibling, True)
        os.chmod(sibling, 0o700)
        conn = _create_t3_db(os.path.join(sibling, "userdata", "statev2.sqlite"))
        conn.close()

        with mock.patch.dict(os.environ, {"T3CODE_HOME": sibling}, clear=False):
            self.assertIsNone(ac.t3_state_db_path(home=self.base))

    def test_env_root_equal_to_home_is_ignored(self):
        """`real_decl != base` keeps $T3CODE_HOME from naming $HOME itself."""
        userdata = os.path.join(self.base, "userdata")
        os.makedirs(userdata, mode=0o700)
        conn = _create_t3_db(os.path.join(userdata, "statev2.sqlite"))
        conn.close()

        with mock.patch.dict(os.environ, {"T3CODE_HOME": self.base}, clear=False):
            # $HOME/userdata is not the declared layout; only the .t3 default is.
            self.assertIsNone(ac.t3_state_db_path(home=self.base))

    def test_env_root_inside_home_is_accepted(self):
        """The same env override, placed inside the home, is honoured."""
        userdata = os.path.join(self.base, "t3state", "userdata")
        os.makedirs(userdata, mode=0o700)
        conn = _create_t3_db(os.path.join(userdata, "statev2.sqlite"))
        conn.close()

        with mock.patch.dict(os.environ, {"T3CODE_HOME": os.path.join(self.base, "t3state")}, clear=False):
            found = ac.t3_state_db_path(home=self.base)
        self.assertEqual(found, os.path.realpath(os.path.join(userdata, "statev2.sqlite")))

    def test_db_must_be_owned_by_this_user(self):
        """A file owned by a foreign uid is refused even inside a trusted root.

        The ancestor trust list is pinned to OUR uid here so the chain walk
        passes and only the leaf-ownership guard can reject the file.
        """
        conn = _create_t3_db(self.db_path)
        conn.close()
        self.assertIsNone(
            ac._validate_t3_db_file(
                self.db_path, self.base, uid=os.getuid() + 1,
                ancestor_uids=(os.getuid(), 0),
            )
        )

    def test_group_writable_db_is_refused(self):
        """A group/other-writable DB can be swapped by a third party; refuse it."""
        conn = _create_t3_db(self.db_path)
        conn.close()
        os.chmod(self.db_path, 0o666)
        self.assertIsNone(ac._validate_t3_db_file(self.db_path, self.base))

    def test_path_outside_trust_root_is_refused(self):
        """realpath must land inside the trust root, even when the leaf is fine."""
        other = os.path.join(self.base, "other")
        os.makedirs(other, mode=0o700)
        outside = os.path.join(other, "statev2.sqlite")
        conn = _create_t3_db(outside)
        conn.close()
        os.chmod(other, 0o700)
        self.assertIsNone(ac._validate_t3_db_file(outside, os.path.join(self.base, "nowhere")))

    def test_writable_ancestor_directory_is_refused(self):
        """A group-writable ancestor could redirect the validated path; refuse it."""
        nested = os.path.join(self.base, "nested")
        os.makedirs(nested, mode=0o777)
        os.chmod(nested, 0o777)
        target = os.path.join(nested, "statev2.sqlite")
        conn = _create_t3_db(target)
        conn.close()
        os.chmod(target, 0o600)
        self.assertIsNone(ac._validate_t3_db_file(target, self.base))

    def test_lineage_subagent_thread_is_excluded(self):
        """A subagent thread is filtered by lineage even when its id has no prefix."""
        conn = _create_t3_db(self.db_path)
        conn.execute(
            "INSERT INTO projection_projects(project_id, title, workspace_root) VALUES (?, ?, ?)",
            ("p1", "app", "/home/alberto/repo/app"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, default_provider, created_at, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("t-child-1", "p1", "Child review", "claude", _iso(self.now - 10), _iso(self.now - 1),
             json.dumps({"lineage": {"parentThreadId": "t-parent", "relationshipToParent": "subagent"}})),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, provider, status, requested_at, completed_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("r-child", "t-child-1", 1, "claude", "running", _iso(self.now - 10), None, "{}"),
        )
        conn.commit()
        conn.close()

        ok, cards = ac.read_t3_agents(db_path=self.db_path, now=self.now, trust_root=self.base)
        self.assertTrue(ok)
        self.assertEqual([c["pane_id"] for c in cards], [])

    def test_symlink_and_fifo_db_are_refused(self):
        real = os.path.join(self.base, "real.sqlite")
        conn = _create_t3_db(real)
        conn.close()
        link = os.path.join(self.base, "link.sqlite")
        os.symlink(real, link)
        ok, cards = ac.read_t3_agents(db_path=link, now=self.now, trust_root=self.base)
        self.assertFalse(ok)
        self.assertEqual(cards, [])

        fifo = os.path.join(self.base, "fifo.sqlite")
        os.mkfifo(fifo)
        observed = []
        worker = threading.Thread(
            target=lambda: observed.append(ac.read_t3_agents(db_path=fifo, now=self.now, trust_root=self.base)),
            daemon=True,
        )
        worker.start()
        worker.join(2.0)
        self.assertFalse(worker.is_alive(), "FIFO DB path wedged the T3 reader")
        self.assertEqual(observed, [(False, [])])


class TestT3ProcessAndControl(unittest.TestCase):
    def test_process_classification(self):
        self.assertTrue(ac.is_t3_process("/tmp/.mount_T3-Codmccdai/t3code"))
        self.assertTrue(ac.is_t3_server_process("/tmp/.mount_T3-Codmccdai/t3code"))
        self.assertTrue(ac.is_t3_server_process("/home/alberto/.local/share/t3code/T3-Code.AppImage"))
        self.assertTrue(ac.is_t3_server_process(
            "/tmp/.mount_T3-Codmccdai/t3code --require /tmp/.mount_T3-Codmccdai/resources/app.asar/apps/desktop/dist-electron/compileCache.cjs "
            "/tmp/.mount_T3-Codmccdai/resources/app.asar/apps/server/dist/bin.mjs --bootstrap-fd 3"
        ))
        self.assertTrue(ac.is_t3_process("/tmp/.mount_T3-Codmccdai/t3code /tmp/.mount_T3-Codmccdai/resources/app.asar/apps/server/dist/process-launcher.mjs"))
        self.assertFalse(ac.is_t3_server_process("/tmp/.mount_T3-Codmccdai/t3code /tmp/.mount_T3-Codmccdai/resources/app.asar/apps/server/dist/process-launcher.mjs"))
        self.assertFalse(ac.is_t3_server_process("/tmp/.mount_T3-Codmccdai/t3code --type=renderer"))
        self.assertFalse(ac.is_t3_server_process("/tmp/.mount_T3-Codmccdai/t3code /tmp/.mount_T3-Codmccdai/resources/app.asar/apps/server/dist/bin.mjs acp-mcp-bridge"))
        self.assertFalse(ac.is_t3_process("/usr/bin/ghostty -e agy"))

    def test_t3_children_deduped_against_t3_cards_in_standalone_scan(self):
        t3_main = {"pid": 100, "ppid": 1, "cmd": "/tmp/.mount_T3-Codmccdai/t3code", "argv": ["/tmp/.mount_T3-Codmccdai/t3code"], "cwd": "/home/alberto", "state": "S"}
        t3_launcher = {"pid": 101, "ppid": 100, "cmd": "/tmp/.mount_T3-Codmccdai/t3code /tmp/.mount_T3-Codmccdai/resources/app.asar/apps/server/dist/process-launcher.mjs", "argv": ["/tmp/.mount_T3-Codmccdai/t3code"], "cwd": "/home/alberto", "state": "S"}
        t3_agy = {"pid": 102, "ppid": 101, "cmd": "/home/alberto/.local/bin/agy acp", "argv": ["/home/alberto/.local/bin/agy", "acp"], "cwd": "/home/alberto/repo/agent-orchestr", "state": "S"}
        ghostty = {"pid": 200, "ppid": 1, "cmd": "/usr/bin/ghostty", "argv": ["/usr/bin/ghostty"], "cwd": "/home/alberto", "state": "S"}
        term_claude = {"pid": 201, "ppid": 200, "cmd": "/usr/bin/claude", "argv": ["/usr/bin/claude"], "cwd": "/home/alberto/repo/other", "state": "S"}
        procs = {100: t3_main, 101: t3_launcher, 102: t3_agy, 200: ghostty, 201: term_claude}

        def ancestors(pid):
            out = []
            cur = procs[int(pid)]["ppid"]
            while cur in procs:
                out.append(procs[cur])
                cur = procs[cur]["ppid"]
            return out

        clients = [
            {"address": "0x111", "class": "com.t3tools.T3Code", "pid": 100, "workspace": {"id": 2, "name": "2"}, "title": "T3 Code"},
            {"address": "0x222", "class": "com.mitchellh.ghostty", "pid": 200, "workspace": {"id": 1, "name": "1"}, "title": "Ghostty"},
        ]

        t3_card = {
            "pane_id": "t3:thread-1", "pid": 100, "origin": "t3", "origin_label": "T3 Code",
            "agent": "agy", "agent_display": "Agy", "status": "working", "title": "Fix bug",
            "detail": "Running tests", "cwd": "~/repo/agent-orchestr", "repo": "agent-orchestr",
            "workspace": "Desktop 2", "tab": "main", "pane_label": "", "focused": False,
            "model": "gemini-4-neon", "session_path": "", "has_question": False,
            "can_focus": True, "can_control": False,
        }

        with mock.patch.object(ac.glob, "glob", side_effect=lambda pat: [f"/proc/{p}" for p in procs] if pat == "/proc/[0-9]*" else []), \
             mock.patch.object(ac, "get_process_info", side_effect=lambda pid: procs[int(pid)]), \
             mock.patch.object(ac, "get_process_ancestors", side_effect=ancestors), \
             mock.patch.object(ac, "get_hypr_clients", return_value=clients), \
             mock.patch.object(ac, "read_claude_hook_status", return_value=None), \
             mock.patch.object(ac, "find_session_for_process", return_value=None), \
             mock.patch.object(ac, "read_t3_agents", return_value=(True, [t3_card])):
            rows = ac.scan_standalone_agents([], set(), set())

        self.assertEqual([r["pane_id"] for r in rows], ["terminal:addr:0x222", "t3:thread-1"])
        self.assertEqual(rows[1]["status"], "working")

    def test_focus_and_kill_contract_for_t3_targets(self):
        clients = [
            {"address": "0x555ea1d4bd60", "class": "com.t3tools.T3Code", "title": "T3 Code", "workspace": {"id": 2}},
        ]
        with mock.patch.object(ac, "get_hypr_clients", return_value=clients), \
             mock.patch.object(ac, "focus_hypr_window") as focus_mock:
            res = ac.focus_pane("t3:37ed561f")
        self.assertTrue(res["ok"])
        focus_mock.assert_called_once_with(clients[0])

        with mock.patch.object(ac, "close_hypr_window") as close_mock, \
             mock.patch.object(ac.os, "kill") as kill_mock:
            res = ac.kill_target("t3:37ed561f")
        self.assertFalse(res["ok"])
        self.assertIn("managed inside T3 Code", res["error"])
        close_mock.assert_not_called()
        kill_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
