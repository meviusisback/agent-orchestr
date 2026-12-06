#!/usr/bin/env python3
"""Hermetic tests for Orca session discovery from agent-session-domain.db.

Every fixture is a local temporary SQLite database; no orca binary, runtime
socket, network or real ~/.config/orca is touched. Safe to run on a live
desktop with real Orca sessions.

Run:  python3 tests/test_orca_sessions.py
"""

import contextlib
import io
import json
import os
import shutil
import sqlite3
import tempfile
import time
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_agent_ctl():
    """Load agent_ctl.py from SOURCE, never from a bytecode cache.

    The mutation sweep rewrites this file between runs; a pyc whose mtime
    (whole seconds) and size both match would hide the edit and report a guard
    as SURVIVED when it was actually removed. Compiling the text we just read
    cannot go stale.
    """
    path = os.path.join(ROOT, "agent_ctl.py")
    module = types.ModuleType("agent_ctl_orca_test")
    module.__file__ = path
    with open(path, encoding="utf-8") as f:
        code = compile(f.read(), path, "exec")
    exec(code, module.__dict__)
    return module


ac = _load_agent_ctl()

# The production reader anchors at `trust_root` for files BELOW the root, but
# its root fd is checked with `_chain_trusted(root, ..., root)`, which starts at
# the root's PARENT and walks to `/`. A tmp fixture's `/tmp` ancestor is
# world-writable and correctly fails that walk. Anchor the test module's chain
# at the fixture root itself (the same pattern the credential-confinement suite
# uses): the root's own owner/mode are still checked, and every level below it
# goes through the real chain walk. Production is untouched.
_real_chain_trusted = ac._chain_trusted


def _fixture_chain_trusted(path, ancestor_uids, trust_root):
    if path == trust_root:
        return ac._trusted_dir(path, ancestor_uids)
    return _real_chain_trusted(path, ancestor_uids, trust_root)


ac._chain_trusted = _fixture_chain_trusted


def _fixture_home() -> str:
    """A writable 0700 fixture home under the system temp area.

    The reader anchors its trust walk at the caller-supplied ``trust_root``, so
    a temp fixture under a world-writable ``/tmp`` is legitimate: the 0700
    fixture is the anchor and nothing above it is trusted. That is what lets
    this suite actually run in a sandbox with a read-only or foreign-owned real
    ``$HOME`` instead of skipping its trust tests there. The real profile is
    never read or written.
    """
    try:
        home = tempfile.mkdtemp(prefix="orca-agent-home-")
    except OSError:
        # A sandbox can make /tmp unwritable; the checkout itself is writable.
        home = tempfile.mkdtemp(prefix=".orca-agent-home-", dir=ROOT)
    os.chmod(home, 0o700)
    return home


def _create_orca_db(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE agent_session_records (
            session_id TEXT PRIMARY KEY,
            record_json TEXT NOT NULL
        );
        CREATE TABLE journal_chat_state (
            session_id TEXT PRIMARY KEY,
            workspace_id TEXT NOT NULL,
            last_sequence INTEGER NOT NULL DEFAULT 0,
            last_activity_at INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE journal_items (
            session_id TEXT NOT NULL,
            epoch TEXT NOT NULL,
            item_id TEXT NOT NULL,
            ordinal INTEGER NOT NULL DEFAULT 0,
            sequence INTEGER NOT NULL DEFAULT 0,
            hidden INTEGER NOT NULL DEFAULT 0,
            kind TEXT,
            lifecycle_state TEXT,
            live_work INTEGER NOT NULL DEFAULT 0,
            prompt INTEGER NOT NULL DEFAULT 0,
            payload_json TEXT NOT NULL,
            PRIMARY KEY(session_id, epoch, item_id)
        );
        """
    )
    os.chmod(path, 0o600)
    return conn


def _record(
    session_id: str,
    *,
    provider: str = "opencode2",
    workspace: str = "repo-id::/home/alberto/repo/project",
    workspace_kind: str = "git-worktree",
    updated_ms: int = 1796133590000,
    last_state: str = "open",
    outcome=None,
    prompt=None,
    model=None,
    claim: str = "live",
    owner_pid=4242,
    placement_pid=None,
):
    record = {
        "schemaVersion": 2,
        "sessionId": session_id,
        "location": {
            "executionHostId": "local",
            "workspaceId": workspace,
            "workspaceKind": workspace_kind,
        },
        "provider": provider,
        "createdAt": updated_ms - 60000,
        "updatedAt": updated_ms,
        "lease": {
            "sessionId": session_id,
            "claimStatus": claim,
            "ownerProcess": ({"hostId": "local", "pid": owner_pid}
                             if isinstance(owner_pid, int) and owner_pid > 0 else None),
        },
        "lastTurn": {
            "state": last_state,
            "at": updated_ms,
            "outcome": outcome,
        },
    }
    if prompt is not None:
        record["lastTurn"]["prompt"] = prompt
    if model is not None:
        record["options"] = {"model": model}
    if isinstance(placement_pid, int) and placement_pid > 0:
        record["lastRunPlacement"] = {"kind": "direct", "agent": {"pid": placement_pid}}
    return json.dumps(record, ensure_ascii=False)


def _item(conn, session_id, item_id, *, kind="message", lifecycle=None, live_work=0,
          prompt=0, hidden=0, sequence=1, ordinal=1, text=""):
    payload = json.dumps({"body": {"kind": kind, "blocks": [{"type": "text", "text": text}]}})
    conn.execute(
        "INSERT INTO journal_items(session_id, epoch, item_id, ordinal, sequence, hidden, "
        "kind, lifecycle_state, live_work, prompt, payload_json) "
        "VALUES (?, 'e1', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (session_id, item_id, ordinal, sequence, hidden, kind, lifecycle, live_work, prompt, payload),
    )


def _chat_state(conn, session_id, workspace_id="ws", activity=1796133590000):
    conn.execute(
        "INSERT OR REPLACE INTO journal_chat_state(session_id, workspace_id, last_sequence, last_activity_at) "
        "VALUES (?, ?, 1, ?)",
        (session_id, workspace_id, activity),
    )


class _DeadlineCursor:
    """Cursor proxy that can advance a fake clock after the candidate query."""

    def __init__(self, real, clock):
        object.__setattr__(self, "_real", real)
        object.__setattr__(self, "_clock", clock)
        object.__setattr__(self, "_last_sql", "")

    def execute(self, sql, params=()):
        object.__setattr__(self, "_last_sql", sql)
        self._real.execute(sql, params)
        return self

    def fetchall(self):
        rows = self._real.fetchall()
        if "AS record_session_id" in self._last_sql:
            # The candidate query is done; the next diagnostic COUNT must see a
            # clock past the deadline so its progress handler aborts.
            self._clock["now"] = 10 ** 9
        return rows

    def fetchone(self):
        return self._real.fetchone()

    def __iter__(self):
        return iter(self._real)


class _DeadlineConn:
    """Connection proxy forwarding everything except cursor() to the real DB."""

    def __init__(self, real, clock):
        object.__setattr__(self, "_real", real)
        object.__setattr__(self, "_clock", clock)

    def __setattr__(self, name, value):
        if name in ("_real", "_clock"):
            object.__setattr__(self, name, value)
        else:
            setattr(self._real, name, value)

    def cursor(self):
        return _DeadlineCursor(self._real.cursor(), self._clock)

    def set_progress_handler(self, *args, **kwargs):
        return self._real.set_progress_handler(*args, **kwargs)

    def close(self):
        return self._real.close()


class OrcaReaderCase(unittest.TestCase):
    def setUp(self):
        self.home = _fixture_home()
        self.base = os.path.join(self.home, "home")
        os.makedirs(self.base, mode=0o700)
        os.chmod(self.base, 0o700)
        self.addCleanup(shutil.rmtree, self.home, True)
        self.db_path = os.path.join(self.base, "agent-session-domain.db")
        self.now = 1796133600.0

    def read(self):
        return ac.read_orca_sessions(db_path=self.db_path, now=self.now, trust_root=self.base)


class TestOrcaStateMapping(OrcaReaderCase):
    def test_running_approval_question_error_completed_and_open_is_not_waiting(self):
        conn = _create_orca_db(self.db_path)
        now_ms = int(self.now * 1000) - 5000

        conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                     ("s-running", _record("s-running", updated_ms=now_ms)))
        _item(conn, "s-running", "i1", kind="turn", lifecycle="running", sequence=10)
        _item(conn, "s-running", "i2", kind="message", sequence=11)

        conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                     ("s-approval", _record("s-approval", updated_ms=now_ms)))
        _item(conn, "s-approval", "i3", kind="approval", lifecycle="pending", sequence=20)

        conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                     ("s-question", _record("s-question", updated_ms=now_ms)))
        _item(conn, "s-question", "i4", kind="question", lifecycle="pending", sequence=30)

        conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                     ("s-failure", _record("s-failure", updated_ms=now_ms,
                                           last_state="settled", outcome="failure")))
        conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                     ("s-cancel", _record("s-cancel", updated_ms=now_ms,
                                          last_state="settled", outcome="cancellation")))
        conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                     ("s-done", _record("s-done", updated_ms=now_ms,
                                        last_state="settled", outcome="success")))
        # lastTurn.state='open' alone must never mean waiting.
        conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                     ("s-open", _record("s-open", updated_ms=now_ms, last_state="open")))
        for sid in ("s-running", "s-approval", "s-question", "s-failure",
                    "s-cancel", "s-done", "s-open"):
            _chat_state(conn, sid)
        conn.commit()
        conn.close()

        ok, cards = self.read()
        self.assertTrue(ok)
        by_id = {c["pane_id"]: c for c in cards}
        self.assertEqual(set(by_id), {f"orca:session:{s}" for s in (
            "s-running", "s-approval", "s-question", "s-failure",
            "s-cancel", "s-done", "s-open")})

        self.assertEqual(by_id["orca:session:s-running"]["status"], "working")
        self.assertEqual(by_id["orca:session:s-approval"]["status"], "waiting")
        self.assertFalse(by_id["orca:session:s-approval"]["has_question"])
        self.assertEqual(by_id["orca:session:s-approval"]["waiting_kind"], "approval")
        self.assertEqual(by_id["orca:session:s-approval"]["detail"], "Waiting for approval")
        self.assertEqual(by_id["orca:session:s-question"]["status"], "waiting")
        self.assertTrue(by_id["orca:session:s-question"]["has_question"])
        self.assertEqual(by_id["orca:session:s-question"]["waiting_kind"], "question")
        self.assertEqual(by_id["orca:session:s-question"]["detail"], "Waiting for input")
        self.assertEqual(by_id["orca:session:s-failure"]["status"], "error")
        self.assertEqual(by_id["orca:session:s-cancel"]["status"], "error")
        self.assertEqual(by_id["orca:session:s-done"]["status"], "completed")
        self.assertEqual(by_id["orca:session:s-open"]["status"], "idle")
        self.assertFalse(by_id["orca:session:s-open"]["has_question"])
        self.assertIsNone(by_id["orca:session:s-open"]["waiting_kind"])

        for card in cards:
            self.assertFalse(card["can_focus"])
            self.assertFalse(card["can_control"])
            self.assertEqual(card["origin"], "orca")

    def test_live_work_maps_to_working(self):
        conn = _create_orca_db(self.db_path)
        conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                     ("s-live", _record("s-live", updated_ms=int(self.now * 1000) - 5000)))
        _item(conn, "s-live", "i1", kind="status", live_work=1, sequence=1)
        _chat_state(conn, "s-live")
        conn.commit()
        conn.close()
        ok, cards = self.read()
        self.assertTrue(ok)
        self.assertEqual(cards[0]["status"], "working")

    def test_one_card_per_session_with_many_journal_items(self):
        conn = _create_orca_db(self.db_path)
        conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                     ("s-many", _record("s-many", updated_ms=int(self.now * 1000) - 5000)))
        for i in range(1, 12):
            _item(conn, "s-many", f"i{i}", kind="message", sequence=i, text=f"line {i}")
        _item(conn, "s-many", "turn", kind="turn", lifecycle="running", sequence=20)
        _item(conn, "s-many", "prompt", kind="message", prompt=1, sequence=21, text="latest")
        _chat_state(conn, "s-many")
        conn.commit()
        conn.close()
        ok, cards = self.read()
        self.assertTrue(ok)
        self.assertEqual([c["pane_id"] for c in cards], ["orca:session:s-many"])

    def test_card_identity_is_the_record_session_id_not_the_row_key(self):
        conn = _create_orca_db(self.db_path)
        now_ms = int(self.now * 1000) - 5000
        # The row key is deliberately different: the card identity must come
        # from the record's sessionId, not from the table key.
        conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                     ("row-key-is-not-identity", _record("canonical-id", updated_ms=now_ms)))
        _chat_state(conn, "canonical-id")
        conn.commit()
        conn.close()
        ok, cards = self.read()
        self.assertTrue(ok)
        self.assertEqual([c["pane_id"] for c in cards], ["orca:session:canonical-id"])

    def test_provider_mapping_and_model_only_when_present(self):
        conn = _create_orca_db(self.db_path)
        now_ms = int(self.now * 1000) - 5000
        conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                     ("s-oc2", _record("s-oc2", provider="opencode2", updated_ms=now_ms,
                                       model="opencode-go/deepseek-v4.1-flash")))
        conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                     ("s-pi", _record("s-pi", provider="pi", updated_ms=now_ms)))
        conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                     ("s-omp", _record("s-omp", provider="omp", updated_ms=now_ms)))
        conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                     ("s-agy", _record("s-agy", provider="antigravity", updated_ms=now_ms)))
        for sid in ("s-oc2", "s-pi", "s-omp", "s-agy"):
            _chat_state(conn, sid)
        conn.commit()
        conn.close()
        ok, cards = self.read()
        self.assertTrue(ok)
        by_agent = {c["agent"]: c for c in cards}
        self.assertEqual(set(by_agent), {"opencode", "pi", "omp", "agy"})
        self.assertEqual(by_agent["opencode"]["agent_display"], "OpenCode")
        self.assertEqual(by_agent["pi"]["agent_display"], "Pi")
        self.assertNotEqual(by_agent["pi"]["agent_display"], "OMP")
        self.assertEqual(by_agent["omp"]["agent_display"], "OMP")
        self.assertEqual(by_agent["agy"]["agent_display"], "Agy")
        self.assertTrue(by_agent["opencode"]["model"].endswith("deepseek-v4.1-flash"))
        self.assertEqual(by_agent["pi"]["model"], "")
        self.assertEqual(by_agent["omp"]["model"], "")
        self.assertEqual(by_agent["agy"]["model"], "")

    def test_prompt_choice_settled_vs_live_redaction_and_cap(self):
        conn = _create_orca_db(self.db_path)
        now_ms = int(self.now * 1000) - 5000
        secret = "sk-ant-api03-secretvalue1234567890abcdef"
        conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                     ("s-done", _record("s-done", updated_ms=now_ms, last_state="settled",
                                        outcome="success", prompt="settled " + secret)))
        conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                     ("s-live", _record("s-live", updated_ms=now_ms, last_state="open",
                                        prompt="stale settled prompt")))
        _item(conn, "s-live", "turn", kind="turn", lifecycle="running", sequence=1)
        _item(conn, "s-live", "p10", kind="message", prompt=1, sequence=10,
              text="older prompt")
        _item(conn, "s-live", "p20", kind="message", prompt=1, sequence=20,
              text="newest live prompt " + "x" * 800)
        _item(conn, "s-live", "hidden", kind="message", prompt=1, hidden=1, sequence=999,
              text="hidden prompt must not win")
        for sid in ("s-done", "s-live"):
            _chat_state(conn, sid)
        conn.commit()
        conn.close()
        ok, cards = self.read()
        self.assertTrue(ok)
        by_id = {c["pane_id"]: c for c in cards}
        done = by_id["orca:session:s-done"]
        self.assertTrue(done["title"].startswith("settled"), done["title"])
        self.assertNotIn("secretvalue1234567890", done["title"])
        live = by_id["orca:session:s-live"]
        self.assertTrue(live["title"].startswith("newest live prompt"))
        self.assertNotIn("stale settled", live["title"])
        self.assertNotIn("hidden prompt", live["title"])
        self.assertLessEqual(len(live["title"]), ac.MAX_PROMPT_CHARS)

    def test_large_last_prompt_does_not_drop_the_session(self):
        """A large-but-bounded prompt still produces a card and is capped."""
        conn = _create_orca_db(self.db_path)
        now_ms = int(self.now * 1000) - 5000
        big_prompt = "pasted " + ("x" * (1024 * 1024))
        conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                     ("s-big", _record("s-big", updated_ms=now_ms, last_state="settled",
                                       outcome="success", prompt=big_prompt)))
        _chat_state(conn, "s-big")
        conn.commit()
        conn.close()
        ok, cards = self.read()
        self.assertTrue(ok)
        self.assertEqual([c["pane_id"] for c in cards], ["orca:session:s-big"])
        self.assertTrue(cards[0]["title"].startswith("pasted"), cards[0]["title"])
        self.assertLessEqual(len(cards[0]["title"]), ac.MAX_PROMPT_CHARS)

    def test_malformed_record_is_counted_as_degraded_not_silently_dropped(self):
        conn = _create_orca_db(self.db_path)
        now_ms = int(self.now * 1000) - 5000
        conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                     ("s-valid", _record("s-valid", updated_ms=now_ms)))
        _chat_state(conn, "s-valid")
        conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                     ("s-bad", "{not valid json"))
        conn.commit()
        conn.close()
        old = ac._ORCA_DB_SKIPPED
        self.addCleanup(setattr, ac, "_ORCA_DB_SKIPPED", old)
        ok, cards = self.read()
        self.assertTrue(ok)
        self.assertEqual([c["pane_id"] for c in cards], ["orca:session:s-valid"])
        self.assertEqual(ac._ORCA_DB_SKIPPED, 1)
        # A clean read clears the degraded count rather than carrying it over.
        conn = _create_orca_db(os.path.join(self.base, "clean.db"))
        conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                     ("s-clean", _record("s-clean", updated_ms=now_ms)))
        _chat_state(conn, "s-clean")
        conn.commit()
        conn.close()
        ok, _cards = ac.read_orca_sessions(
            db_path=os.path.join(self.base, "clean.db"), now=self.now, trust_root=self.base)
        self.assertTrue(ok)
        self.assertEqual(ac._ORCA_DB_SKIPPED, 0)

    def test_oversized_record_is_skipped_before_extraction(self):
        """The whole-record bound is BYTES and applies BEFORE json_extract.

        The prompt is multi-byte: its character count is under the 4 MiB
        constant but its UTF-8 byte count is over it. A character `length()`
        would admit it; `length(CAST(... AS BLOB))` excludes it before
        `json_valid` parses it. With a reduced budget the read still completes.
        """
        conn = _create_orca_db(self.db_path)
        now_ms = int(self.now * 1000) - 5000
        conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                     ("s-normal", _record("s-normal", updated_ms=now_ms)))
        _chat_state(conn, "s-normal")
        huge = "\u00e9" * ((ac.ORCA_MAX_RECORD_BYTES // 2) + 1024)
        conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                     ("s-oversized", _record("s-oversized", updated_ms=now_ms,
                                             last_state="settled", outcome="success",
                                             prompt=huge)))
        conn.commit()
        conn.close()
        old_skipped = ac._ORCA_DB_SKIPPED
        old_seconds = ac.ORCA_QUERY_SECONDS
        ac.ORCA_QUERY_SECONDS = 1.0
        self.addCleanup(setattr, ac, "_ORCA_DB_SKIPPED", old_skipped)
        self.addCleanup(setattr, ac, "ORCA_QUERY_SECONDS", old_seconds)
        start = time.monotonic()
        ok, cards = self.read()
        elapsed = time.monotonic() - start
        self.assertTrue(ok)
        self.assertEqual([c["pane_id"] for c in cards], ["orca:session:s-normal"])
        self.assertGreaterEqual(ac._ORCA_DB_SKIPPED, 1)
        self.assertLess(elapsed, 2.0, "oversized record was not excluded before extraction")

    def test_non_text_prompt_is_never_serialised(self):
        conn = _create_orca_db(self.db_path)
        now_ms = int(self.now * 1000) - 5000
        record = json.loads(_record("s-array", updated_ms=now_ms,
                                    last_state="settled", outcome="success"))
        record["lastTurn"]["prompt"] = ["x" * 4000, {"nested": "y" * 4000}]
        conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                     ("s-array", json.dumps(record)))
        _chat_state(conn, "s-array")
        conn.commit()
        conn.close()
        old_skipped = ac._ORCA_DB_SKIPPED
        self.addCleanup(setattr, ac, "_ORCA_DB_SKIPPED", old_skipped)
        ok, cards = self.read()
        self.assertTrue(ok)
        self.assertEqual([c["pane_id"] for c in cards], ["orca:session:s-array"])
        self.assertNotIn("xxxx", cards[0]["title"])
        self.assertEqual(ac._ORCA_DB_SKIPPED, 0)

    def test_card_cap_overflow_is_counted(self):
        conn = _create_orca_db(self.db_path)
        now_ms = int(self.now * 1000) - 5000
        total = ac.ORCA_MAX_CARDS + 3
        for i in range(total):
            sid = f"s-cap-{i:02d}"
            conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                         (sid, _record(sid, updated_ms=now_ms)))
        conn.commit()
        conn.close()
        old_skipped = ac._ORCA_DB_SKIPPED
        self.addCleanup(setattr, ac, "_ORCA_DB_SKIPPED", old_skipped)
        ok, cards = self.read()
        self.assertTrue(ok)
        self.assertEqual(len(cards), ac.ORCA_MAX_CARDS)
        self.assertGreaterEqual(ac._ORCA_DB_SKIPPED, total - ac.ORCA_MAX_CARDS)

    def test_candidate_cap_overflow_is_counted_by_the_live_total(self):
        """More than ORCA_MAX_CANDIDATES live rows: the live_total count is the
        third LIMIT-protected count, and its overflow must reach skipped_records."""
        conn = _create_orca_db(self.db_path)
        now_ms = int(self.now * 1000) - 5000
        total = ac.ORCA_MAX_CANDIDATES + 6
        for i in range(total):
            sid = f"s-many-{i:03d}"
            conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                         (sid, _record(sid, updated_ms=now_ms)))
        conn.commit()
        conn.close()
        old_skipped = ac._ORCA_DB_SKIPPED
        old_capped = ac._ORCA_RECORD_COUNT_CAPPED
        self.addCleanup(setattr, ac, "_ORCA_DB_SKIPPED", old_skipped)
        self.addCleanup(setattr, ac, "_ORCA_RECORD_COUNT_CAPPED", old_capped)
        ok, cards = self.read()
        self.assertTrue(ok)
        self.assertEqual(len(cards), ac.ORCA_MAX_CARDS)
        # 32 card-cap skips alone would be exactly max_candidates - max_cards;
        # the extra 6 proves the live_total count contributed.
        self.assertGreater(ac._ORCA_DB_SKIPPED,
                           ac.ORCA_MAX_CANDIDATES - ac.ORCA_MAX_CARDS)

    def test_dump_status_json_fallback_keeps_the_capped_flag(self):
        huge = "x" * (ac.STATUS_MAX_BYTES + 100)
        text = ac.dump_status_json({
            "ok": True,
            "junk": huge,
            "orca_skipped_records": 513,
            "orca_skipped_capped": True,
            "orca_cli_refusal": "no trusted orca executable on PATH",
            "summary": {"total": 1},
        })
        parsed = json.loads(text)
        self.assertTrue(parsed.get("truncated"), parsed)
        self.assertEqual(parsed.get("orca_skipped_records"), 513)
        self.assertTrue(parsed.get("orca_skipped_capped"))
        self.assertEqual(parsed.get("orca_cli_refusal"),
                         "no trusted orca executable on PATH")

    def test_record_count_cap_is_reported_as_a_lower_bound(self):
        conn = _create_orca_db(self.db_path)
        for i in range(ac.ORCA_MAX_COUNT_ROWS + 100):
            conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                         (f"bad-{i}", "{not valid json"))
        conn.commit()
        conn.close()
        old_skipped = ac._ORCA_DB_SKIPPED
        old_capped = ac._ORCA_RECORD_COUNT_CAPPED
        self.addCleanup(setattr, ac, "_ORCA_DB_SKIPPED", old_skipped)
        self.addCleanup(setattr, ac, "_ORCA_RECORD_COUNT_CAPPED", old_capped)
        ok, cards = self.read()
        self.assertTrue(ok)
        self.assertEqual(cards, [])
        self.assertEqual(ac._ORCA_DB_SKIPPED, ac.ORCA_MAX_COUNT_ROWS + 1)
        self.assertTrue(ac._ORCA_RECORD_COUNT_CAPPED)

    def _oversized_record(self, session_id, *, updated_ms, claim="live"):
        huge = "x" * (ac.ORCA_MAX_RECORD_BYTES + 1024)
        return _record(session_id, updated_ms=updated_ms, last_state="settled",
                       outcome="success", prompt=huge, claim=claim)

    def test_stale_oversized_record_is_counted_by_the_length_only_query(self):
        """Stale oversized rows are counted again, deliberately.

        The oversized count is length-only (no json_valid, no live predicate),
        so it counts a record the reader cannot parse whatever its timestamp.
        A "check the state DB" nag is the safer direction.
        """
        conn = _create_orca_db(self.db_path)
        now_ms = int(self.now * 1000) - 5000
        stale_ms = int(self.now * 1000) - (ac.ORCA_RECENT_ACTIVE_SEC + 3600) * 1000
        conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                     ("s-normal", _record("s-normal", updated_ms=now_ms)))
        _chat_state(conn, "s-normal")
        conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                     ("s-stale", self._oversized_record(
                         "s-stale", updated_ms=stale_ms, claim="released")))
        conn.commit()
        conn.close()
        old_skipped = ac._ORCA_DB_SKIPPED
        old_capped = ac._ORCA_RECORD_COUNT_CAPPED
        self.addCleanup(setattr, ac, "_ORCA_DB_SKIPPED", old_skipped)
        self.addCleanup(setattr, ac, "_ORCA_RECORD_COUNT_CAPPED", old_capped)
        ok, cards = self.read()
        self.assertTrue(ok)
        self.assertEqual([c["pane_id"] for c in cards], ["orca:session:s-normal"])
        self.assertGreaterEqual(ac._ORCA_DB_SKIPPED, 1)
        self.assertFalse(ac._ORCA_RECORD_COUNT_CAPPED)

    def test_oversized_but_malformed_record_is_counted(self):
        """A row that is both oversized AND invalid must not fall between counts.

        The malformed count is size-bounded; the oversized count is length-only,
        so it sees this row even though json_valid would reject it. This is the
        reproduced regression: skipped=1 before, skipped=0 at 9b5ba7d.
        """
        conn = _create_orca_db(self.db_path)
        now_ms = int(self.now * 1000) - 5000
        conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                     ("s-normal", _record("s-normal", updated_ms=now_ms)))
        _chat_state(conn, "s-normal")
        invalid_oversized = "{not valid json " + ("x" * (ac.ORCA_MAX_RECORD_BYTES + 1024))
        conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                     ("s-both", invalid_oversized))
        conn.commit()
        conn.close()
        old_skipped = ac._ORCA_DB_SKIPPED
        old_capped = ac._ORCA_RECORD_COUNT_CAPPED
        self.addCleanup(setattr, ac, "_ORCA_DB_SKIPPED", old_skipped)
        self.addCleanup(setattr, ac, "_ORCA_RECORD_COUNT_CAPPED", old_capped)
        ok, cards = self.read()
        self.assertTrue(ok)
        self.assertEqual([c["pane_id"] for c in cards], ["orca:session:s-normal"])
        self.assertGreaterEqual(ac._ORCA_DB_SKIPPED, 1)
        self.assertFalse(ac._ORCA_RECORD_COUNT_CAPPED)

    def test_live_oversized_record_is_counted(self):
        conn = _create_orca_db(self.db_path)
        now_ms = int(self.now * 1000) - 5000
        conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                     ("s-normal", _record("s-normal", updated_ms=now_ms)))
        _chat_state(conn, "s-normal")
        conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                     ("s-live-big", self._oversized_record(
                         "s-live-big", updated_ms=now_ms)))
        conn.commit()
        conn.close()
        old_skipped = ac._ORCA_DB_SKIPPED
        old_capped = ac._ORCA_RECORD_COUNT_CAPPED
        self.addCleanup(setattr, ac, "_ORCA_DB_SKIPPED", old_skipped)
        self.addCleanup(setattr, ac, "_ORCA_RECORD_COUNT_CAPPED", old_capped)
        ok, cards = self.read()
        self.assertTrue(ok)
        self.assertEqual([c["pane_id"] for c in cards], ["orca:session:s-normal"])
        self.assertGreaterEqual(ac._ORCA_DB_SKIPPED, 1)
        self.assertFalse(ac._ORCA_RECORD_COUNT_CAPPED)

    def test_snapshot_carries_the_orca_skipped_count_and_read_reason(self):
        old_skipped = ac._ORCA_DB_SKIPPED
        old_reason = ac._ORCA_READ_DEGRADED
        old_capped = ac._ORCA_RECORD_COUNT_CAPPED
        old_cli_reason = ac._ORCA_CLI_REFUSAL
        ac._ORCA_DB_SKIPPED = 513
        ac._ORCA_READ_DEGRADED = "state DB schema missing"
        ac._ORCA_RECORD_COUNT_CAPPED = True
        ac._ORCA_CLI_REFUSAL = "'orca' is not a trusted executable"
        self.addCleanup(setattr, ac, "_ORCA_DB_SKIPPED", old_skipped)
        self.addCleanup(setattr, ac, "_ORCA_READ_DEGRADED", old_reason)
        self.addCleanup(setattr, ac, "_ORCA_RECORD_COUNT_CAPPED", old_capped)
        self.addCleanup(setattr, ac, "_ORCA_CLI_REFUSAL", old_cli_reason)
        with mock.patch.object(ac, "get_herdr_server_pids", return_value=[]), \
             mock.patch.object(ac, "herdr_session_sockets", return_value=[]), \
             mock.patch.object(ac, "herdr_core_sockets", return_value=[]), \
             mock.patch.object(ac, "herdr_machine_list", return_value=[]), \
             mock.patch.object(ac, "scan_orca_agents", return_value=[]), \
             mock.patch.object(ac, "scan_standalone_agents", return_value=[]), \
             mock.patch.object(ac, "_collect_peer_cards", return_value=([], [])), \
             mock.patch.object(ac, "read_hermes_registry", return_value=[]), \
             mock.patch.object(ac, "query_orca_terminals", return_value=[]):
            data = ac.fetch_all_agents()
        self.assertEqual(data["orca_skipped_records"], 513)
        self.assertTrue(data["orca_skipped_capped"])
        self.assertEqual(data["orca_read_degraded"], "state DB schema missing")
        self.assertEqual(data["orca_cli_refusal"],
                         "'orca' is not a trusted executable")


class TestOrcaReaderConfinement(OrcaReaderCase):
    def test_missing_db_is_silent_and_yields_no_cards(self):
        missing = os.path.join(self.base, "does-not-exist.db")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            ok, cards = ac.read_orca_sessions(db_path=missing, now=self.now, trust_root=self.base)
        self.assertFalse(ok)
        self.assertEqual(cards, [])
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(ac._ORCA_READ_DEGRADED, "")

    def test_missing_schema_reports_a_read_reason(self):
        conn = _create_orca_db(self.db_path)
        conn.execute("DROP TABLE journal_chat_state")
        conn.commit()
        conn.close()
        old = ac._ORCA_READ_DEGRADED
        self.addCleanup(setattr, ac, "_ORCA_READ_DEGRADED", old)
        ok, cards = self.read()
        self.assertFalse(ok)
        self.assertEqual(cards, [])
        self.assertEqual(ac._ORCA_READ_DEGRADED, "state DB schema missing")

    def test_budget_exhausted_during_counting_is_degraded_not_clean(self):
        """An aborted COUNT must not become 'clean read, 0 skipped'.

        The live slice is empty (every record is invalid), so the early return
        is reached only after the count block. The fake clock moves past the
        deadline once the candidate query finishes; the first COUNT aborts via
        the progress handler and must surface as a read reason.
        """
        conn = _create_orca_db(self.db_path)
        for i in range(1000):
            conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                         (f"bad-{i}", "{not valid json"))
        conn.commit()
        conn.close()
        clock = {"now": 1000.0}
        real_connect = ac.sqlite3.connect
        old_reason = ac._ORCA_READ_DEGRADED
        old_seconds = ac.ORCA_QUERY_SECONDS
        old_step = ac.ORCA_QUERY_STEP_BUDGET
        ac.ORCA_QUERY_SECONDS = 5.0
        ac.ORCA_QUERY_STEP_BUDGET = 1
        self.addCleanup(setattr, ac, "_ORCA_READ_DEGRADED", old_reason)
        self.addCleanup(setattr, ac, "ORCA_QUERY_SECONDS", old_seconds)
        self.addCleanup(setattr, ac, "ORCA_QUERY_STEP_BUDGET", old_step)

        def connect_proxy(*args, **kwargs):
            return _DeadlineConn(real_connect(*args, **kwargs), clock)

        with mock.patch.object(ac.time, "monotonic", side_effect=lambda: clock["now"]), \
             mock.patch.object(ac.sqlite3, "connect", side_effect=connect_proxy):
            ok, cards = self.read()
        self.assertFalse(ok, "an aborted COUNT was reported as a clean read")
        self.assertEqual(cards, [])
        self.assertEqual(ac._ORCA_READ_DEGRADED, "query deadline")

    def test_corrupt_db_is_silent_and_never_echoes_content(self):
        secret = "sk-ant-api03-secretvalue1234567890abcdef"
        with open(self.db_path, "wb") as f:
            f.write(f"not a sqlite database {secret}".encode())
        os.chmod(self.db_path, 0o600)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            ok, cards = ac.read_orca_sessions(db_path=self.db_path, now=self.now, trust_root=self.base)
        self.assertFalse(ok)
        self.assertEqual(cards, [])
        self.assertEqual(err.getvalue(), "")
        self.assertNotIn(secret, err.getvalue())
        self.assertIn(ac._ORCA_READ_DEGRADED,
                      ("schema query failed", "state DB read failed"))
        self.assertNotIn(secret, ac._ORCA_READ_DEGRADED)

    def test_unexpected_read_error_sets_a_content_free_reason(self):
        conn = _create_orca_db(self.db_path)
        conn.close()
        old = ac._ORCA_READ_DEGRADED
        self.addCleanup(setattr, ac, "_ORCA_READ_DEGRADED", old)
        with mock.patch.object(ac, "_orca_sidecars_trusted",
                               side_effect=RuntimeError("secret prompt text")):
            ok, cards = self.read()
        self.assertFalse(ok)
        self.assertEqual(cards, [])
        self.assertEqual(ac._ORCA_READ_DEGRADED, "state DB read failed")
        self.assertNotIn("secret", ac._ORCA_READ_DEGRADED)

    def test_symlinked_db_is_refused(self):
        real = os.path.join(self.base, "real.db")
        conn = _create_orca_db(real)
        conn.close()
        link = os.path.join(self.base, "link.db")
        os.symlink(real, link)
        ok, cards = ac.read_orca_sessions(db_path=link, now=self.now, trust_root=self.base)
        self.assertFalse(ok)
        self.assertEqual(cards, [])
        self.assertEqual(ac._ORCA_READ_DEGRADED, "state DB refused")

    def test_fifo_db_is_refused_without_wedging(self):
        fifo = os.path.join(self.base, "fifo.db")
        os.mkfifo(fifo)
        ok, cards = ac.read_orca_sessions(db_path=fifo, now=self.now, trust_root=self.base)
        self.assertFalse(ok)
        self.assertEqual(cards, [])

    def test_group_writable_db_is_refused(self):
        conn = _create_orca_db(self.db_path)
        conn.close()
        os.chmod(self.db_path, 0o666)
        ok, cards = self.read()
        self.assertFalse(ok)
        self.assertEqual(cards, [])

    def test_db_owned_by_another_uid_is_refused(self):
        conn = _create_orca_db(self.db_path)
        conn.close()
        ok, cards = ac.read_orca_sessions(
            db_path=self.db_path, now=self.now, trust_root=self.base,
            uid=os.getuid() + 1,
        )
        self.assertFalse(ok)
        self.assertEqual(cards, [])

    def test_leaf_owner_check_uses_the_injected_uid_only(self):
        """Isolate the leaf guard: ancestors are trusted as the real uid.

        The reader-wide check above can be satisfied by the ancestor walk too;
        this pins the owner test on the opened DB descriptor itself, which is
        the only check a same-uid-swapped leaf has to pass.
        """
        conn = _create_orca_db(self.db_path)
        conn.close()
        fd = os.open(self.db_path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
        try:
            with self.assertRaises(ac._OrcaRefused):
                ac._orca_validate_fd(
                    fd, os.path.realpath(self.base),
                    os.getuid() + 1, (os.getuid(), 0),
                )
        finally:
            os.close(fd)

    def test_writable_ancestor_is_refused(self):
        nested = os.path.join(self.base, "nested")
        os.makedirs(nested, mode=0o777)
        os.chmod(nested, 0o777)
        target = os.path.join(nested, "agent-session-domain.db")
        conn = _create_orca_db(target)
        conn.close()
        os.chmod(target, 0o600)
        ok, cards = ac.read_orca_sessions(db_path=target, now=self.now, trust_root=self.base)
        self.assertFalse(ok)
        self.assertEqual(cards, [])

    def test_path_outside_trust_root_is_refused(self):
        outside = tempfile.mkdtemp(prefix="orca-outside-", dir=self.home)
        self.addCleanup(shutil.rmtree, outside, True)
        target = os.path.join(outside, "agent-session-domain.db")
        conn = _create_orca_db(target)
        conn.close()
        ok, cards = ac.read_orca_sessions(db_path=target, now=self.now, trust_root=self.base)
        self.assertFalse(ok)
        self.assertEqual(cards, [])

    def test_symlinked_orca_config_directory_is_refused(self):
        """Every level is opened through its parent with O_NOFOLLOW.

        The symlink target is INSIDE the trust root on purpose: containment
        alone would accept it, so only O_NOFOLLOW at the directory open stops
        the path from being redirected.
        """
        config = os.path.join(self.base, ".config")
        os.makedirs(config, mode=0o700)
        real_orca = os.path.join(self.base, "real-orca")
        os.makedirs(real_orca, mode=0o700)
        conn = _create_orca_db(os.path.join(real_orca, "agent-session-domain.db"))
        conn.close()
        os.symlink("../real-orca", os.path.join(config, "orca"))
        ok, cards = ac.read_orca_sessions(now=self.now, trust_root=self.base)
        self.assertFalse(ok)
        self.assertEqual(cards, [])

    def test_symlinked_sidecar_outside_the_root_is_refused(self):
        conn = _create_orca_db(self.db_path)
        conn.close()
        outside = os.path.join(self.base, "outside-wal")
        with open(outside, "w") as f:
            f.write("not a wal")
        os.symlink(outside, self.db_path + "-wal")
        ok, cards = self.read()
        self.assertFalse(ok)
        self.assertEqual(cards, [])

    def test_group_writable_sidecar_with_live_rows_is_refused(self):
        """A valid but tamperable WAL must refuse the read, not be consulted.

        The writer keeps an uncheckpointed row in the WAL; if the sidecar guard
        is removed, SQLite happily reads that WAL and returns the row. The guard
        is what turns a group-writable sidecar into a refusal.
        """
        writer = _create_orca_db(self.db_path)
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                       ("s-wal", _record("s-wal", updated_ms=int(self.now * 1000) - 5000)))
        _chat_state(writer, "s-wal")
        writer.commit()
        wal = self.db_path + "-wal"
        try:
            self.assertTrue(os.path.exists(wal), "fixture did not create a WAL")
            os.chmod(wal, 0o666)
            ok, cards = self.read()
        finally:
            writer.close()
        self.assertFalse(ok)
        self.assertEqual(cards, [])

    def test_uncheckpointed_wal_rows_are_visible(self):
        """The reader must see the live WAL, so immutable=1 is forbidden."""
        conn = _create_orca_db(self.db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                     ("s-wal", _record("s-wal", updated_ms=int(self.now * 1000) - 5000)))
        _chat_state(conn, "s-wal")
        conn.commit()
        try:
            ok, cards = self.read()
        finally:
            conn.close()
        self.assertTrue(ok)
        self.assertEqual([c["pane_id"] for c in cards], ["orca:session:s-wal"])

    def test_connection_uri_is_the_validated_descriptor_read_only(self):
        conn = _create_orca_db(self.db_path)
        conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                     ("s-fd", _record("s-fd", updated_ms=int(self.now * 1000) - 5000)))
        _chat_state(conn, "s-fd")
        conn.commit()
        conn.close()
        seen = []
        real_connect = ac.sqlite3.connect

        def capture(*args, **kwargs):
            seen.append(args[0] if args else kwargs.get("database"))
            return real_connect(*args, **kwargs)

        with mock.patch.object(ac.sqlite3, "connect", side_effect=capture):
            ok, _cards = self.read()
        self.assertTrue(ok)
        self.assertEqual(len(seen), 1)
        self.assertIn("/proc/self/fd/", seen[0])
        self.assertIn("mode=ro", seen[0])
        self.assertNotIn("immutable=1", seen[0])


class TestOrcaMergeAndAncestorGuard(OrcaReaderCase):
    def test_db_card_wins_when_cli_describes_the_same_worktree(self):
        db_card = {
            "pane_id": "orca:session:abc", "pid": 4242, "origin": "orca",
            "origin_label": "Orca Session", "agent": "opencode", "agent_display": "OpenCode",
            "status": "working", "title": "DB prompt", "detail": "Turn running",
            "cwd": "~/repo/project", "repo": "project", "workspace": "Orca · project",
            "tab": "Orca session", "pane_label": "git worktree", "focused": False,
            "model": "", "session_path": "", "has_question": False,
            "can_focus": False, "can_control": False,
            "_workspace_path": "/home/alberto/repo/project",
        }
        term = {
            "handle": "h1", "connected": True, "title": "OMP",
            "worktreePath": "/home/alberto/repo/project", "branch": "main",
            "lastOutputAt": 1,
        }
        with mock.patch.object(ac, "read_orca_sessions", return_value=(True, [dict(db_card)])), \
             mock.patch.object(ac, "query_orca_terminals", return_value=[term]), \
             mock.patch.object(ac, "find_latest_session_for_cwd", return_value=None), \
             mock.patch.object(ac, "get_omp_default_model", return_value=""):
            rows = ac.scan_orca_agents(set())
        self.assertEqual([r["pane_id"] for r in rows], ["orca:session:abc"])
        self.assertNotIn("_workspace_path", rows[0])

    def test_terminal_only_session_is_kept_alongside_db_cards(self):
        db_card = {
            "pane_id": "orca:session:abc", "pid": 4242, "origin": "orca",
            "origin_label": "Orca Session", "agent": "opencode", "agent_display": "OpenCode",
            "status": "idle", "title": "DB prompt", "detail": "Ready for prompt",
            "cwd": "", "repo": "", "workspace": "Orca · folder", "tab": "Orca session",
            "pane_label": "folder", "focused": False, "model": "", "session_path": "",
            "has_question": False, "can_focus": False, "can_control": False,
            "_workspace_path": "",
        }
        term = {
            "handle": "h2", "connected": True, "title": "OMP",
            "worktreePath": "/home/alberto/repo/terminal-only", "branch": "main",
            "lastOutputAt": 1,
        }
        with mock.patch.object(ac, "read_orca_sessions", return_value=(True, [dict(db_card)])), \
             mock.patch.object(ac, "query_orca_terminals", return_value=[term]), \
             mock.patch.object(ac, "find_latest_session_for_cwd", return_value=None), \
             mock.patch.object(ac, "get_omp_default_model", return_value=""):
            rows = ac.scan_orca_agents(set())
        self.assertEqual([r["pane_id"] for r in rows],
                         ["orca:session:abc", "orca:term:h2"])
        self.assertFalse(rows[1]["can_focus"])
        self.assertFalse(rows[1]["can_control"])

    def test_pi_terminal_card_is_pi_not_omp(self):
        term = {
            "handle": "h-pi", "connected": True, "title": "Pi",
            "worktreePath": "/home/alberto/repo/pi-project", "branch": "main",
            "lastOutputAt": 1,
        }
        with mock.patch.object(ac, "read_orca_sessions", return_value=(False, [])), \
             mock.patch.object(ac, "query_orca_terminals", return_value=[term]), \
             mock.patch.object(ac, "find_latest_session_for_cwd", return_value=None):
            rows = ac.scan_orca_agents(set())
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["agent"], "pi")
        self.assertEqual(rows[0]["agent_display"], "Pi")
        self.assertNotEqual(rows[0]["agent_display"], "OMP")

    def test_folder_workspace_prefix_dedupes_when_neither_side_has_a_pid(self):
        """A `folder:<uuid>` record has no path half; the id PREFIX must join.

        This is the exact live shape that used to double: 10 of 58 records are
        folder workspaces, so path-only dedupe matched none of them and the
        roster emitted a second card for the same session. With no pid on
        either side, the prefix is the only available signal.
        """
        folder_id = "folder:1743ecbf-48b5-47a6-aee8-e875238d95d0"
        conn = _create_orca_db(self.db_path)
        conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                     ("s-folder", _record(
                         "s-folder", workspace=folder_id, workspace_kind="folder",
                         owner_pid=None,
                         updated_ms=int(self.now * 1000) - 5000)))
        _chat_state(conn, "s-folder", workspace_id=folder_id)
        conn.commit()
        conn.close()

        term = self._folder_term("h3", folder_id)
        rows = self._scan_folder([term])
        self.assertEqual([r["pane_id"] for r in rows], ["orca:session:s-folder"])
        self.assertFalse(any(r["pane_id"].startswith("orca:term:") for r in rows), rows)

    def test_folder_same_session_with_matching_pid_is_one_card(self):
        folder_id = "folder:1743ecbf-48b5-47a6-aee8-e875238d95d0"
        conn = _create_orca_db(self.db_path)
        conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                     ("s-folder", _record(
                         "s-folder", workspace=folder_id, workspace_kind="folder",
                         owner_pid=4242,
                         updated_ms=int(self.now * 1000) - 5000)))
        _chat_state(conn, "s-folder", workspace_id=folder_id)
        conn.commit()
        conn.close()

        term = self._folder_term("h3", folder_id, pid=4242)
        rows = self._scan_folder([term])
        self.assertEqual([r["pane_id"] for r in rows], ["orca:session:s-folder"])

    def test_two_agents_in_the_same_folder_keep_their_own_cards(self):
        """Prefix alone is too coarse: a second folder agent must not vanish.

        DB has one session (pid 100); the roster has that session's terminal
        (pid 100) and a genuinely different agent's terminal (pid 200) in the
        same folder. Prefix-only dedupe suppressed BOTH terminals; the pid
        match suppresses only the first, so the second keeps its card.
        """
        folder_id = "folder:1743ecbf-48b5-47a6-aee8-e875238d95d0"
        conn = _create_orca_db(self.db_path)
        conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                     ("s-folder-a", _record(
                         "s-folder-a", workspace=folder_id, workspace_kind="folder",
                         owner_pid=100,
                         updated_ms=int(self.now * 1000) - 5000)))
        _chat_state(conn, "s-folder-a", workspace_id=folder_id)
        conn.commit()
        conn.close()

        term_a = self._folder_term("h-a", folder_id, pid=100, cwd="/repo/folder-a")
        term_b = self._folder_term("h-b", folder_id, pid=200, cwd="/repo/folder-b")
        rows = self._scan_folder([term_a, term_b])
        self.assertEqual([r["pane_id"] for r in rows],
                         ["orca:session:s-folder-a", "orca:term:h-b"])
        self.assertFalse(any(r["pane_id"] == "orca:term:h-a" for r in rows), rows)

    def test_known_terminal_pid_with_unknown_db_pid_is_not_suppressed(self):
        """A pid known on ONE side cannot prove same session.

        Suppressing here would let a real agent disappear behind a pid-less DB
        card. Keep both: a visible duplicate is safer than a missing agent.
        """
        folder_id = "folder:1743ecbf-48b5-47a6-aee8-e875238d95d0"
        conn = _create_orca_db(self.db_path)
        conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                     ("s-unknown", _record(
                         "s-unknown", workspace=folder_id, workspace_kind="folder",
                         owner_pid=None,
                         updated_ms=int(self.now * 1000) - 5000)))
        _chat_state(conn, "s-unknown", workspace_id=folder_id)
        conn.commit()
        conn.close()

        term = self._folder_term("h-known", folder_id, pid=4242)
        rows = self._scan_folder([term])
        self.assertEqual([r["pane_id"] for r in rows],
                         ["orca:session:s-unknown", "orca:term:h-known"])

    def test_folder_uses_last_run_placement_pid_when_owner_is_absent(self):
        """`lastRunPlacement.agent.pid` is the fallback 1:1 key for a released lease."""
        folder_id = "folder:1743ecbf-48b5-47a6-aee8-e875238d95d0"
        conn = _create_orca_db(self.db_path)
        conn.execute("INSERT INTO agent_session_records VALUES (?, ?)",
                     ("s-placement", _record(
                         "s-placement", workspace=folder_id, workspace_kind="folder",
                         owner_pid=None, placement_pid=555,
                         updated_ms=int(self.now * 1000) - 5000)))
        _chat_state(conn, "s-placement", workspace_id=folder_id)
        conn.commit()
        conn.close()

        term_a = self._folder_term("h-pa", folder_id, pid=555, cwd="/repo/pa")
        term_b = self._folder_term("h-pb", folder_id, pid=666, cwd="/repo/pb")
        rows = self._scan_folder([term_a, term_b])
        self.assertEqual([r["pane_id"] for r in rows],
                         ["orca:session:s-placement", "orca:term:h-pb"])
        self.assertFalse(any(r["pane_id"] == "orca:term:h-pa" for r in rows), rows)

    @staticmethod
    def _folder_term(handle, folder_id, pid=None, cwd="/home/alberto/repo/folder"):
        term = {
            "handle": handle, "connected": True, "title": "OMP",
            # The CLI emits the same workspace id with a path half.
            "worktreeId": folder_id + "::" + cwd,
            "worktreePath": cwd, "branch": "main", "lastOutputAt": 1,
        }
        if pid is not None:
            term["pid"] = pid
        return term

    def _scan_folder(self, terms):
        real_reader = ac.read_orca_sessions

        def read_fixture():
            return real_reader(db_path=self.db_path, now=self.now, trust_root=self.base)

        with mock.patch.object(ac, "read_orca_sessions", side_effect=read_fixture), \
             mock.patch.object(ac, "query_orca_terminals", return_value=terms), \
             mock.patch.object(ac, "find_latest_session_for_cwd", return_value=None), \
             mock.patch.object(ac, "get_omp_default_model", return_value=""):
            return ac.scan_orca_agents(set())

    def _orca_process_fixture(self):
        orca_main = {"pid": 100, "ppid": 1, "cmd": "/opt/stably-orca/orca-ide",
                     "argv": ["/opt/stably-orca/orca-ide"], "cwd": "/home/alberto", "state": "S"}
        orca_host = {"pid": 101, "ppid": 100, "cmd": "/opt/stably-orca/resources/bin/orca-provider-exec",
                     "argv": ["/opt/stably-orca/resources/bin/orca-provider-exec"], "cwd": "/home/alberto", "state": "S"}
        pi = {"pid": 102, "ppid": 101, "cmd": "/home/alberto/.local/bin/pi --mode rpc",
              "argv": ["/home/alberto/.local/bin/pi", "--mode", "rpc"],
              "cwd": "/home/alberto/repo/orca-native", "state": "S"}
        ghostty = {"pid": 200, "ppid": 1, "cmd": "/usr/bin/ghostty",
                   "argv": ["/usr/bin/ghostty"], "cwd": "/home/alberto", "state": "S"}
        claude = {"pid": 201, "ppid": 200, "cmd": "/usr/bin/claude",
                  "argv": ["/usr/bin/claude"], "cwd": "/home/alberto/repo/other", "state": "S"}
        procs = {100: orca_main, 101: orca_host, 102: pi, 200: ghostty, 201: claude}

        def ancestors(pid):
            out, cur = [], procs[int(pid)]["ppid"]
            while cur in procs:
                out.append(procs[cur])
                cur = procs[cur]["ppid"]
            return out

        clients = [
            {"address": "0x111", "class": "orca", "pid": 100,
             "workspace": {"id": 1, "name": "1"}, "title": "Orca"},
            {"address": "0x222", "class": "com.mitchellh.ghostty", "pid": 200,
             "workspace": {"id": 2, "name": "2"}, "title": "Ghostty"},
        ]
        return procs, ancestors, clients

    def test_acp_process_under_orca_never_becomes_a_generic_terminal_card(self):
        procs, ancestors, clients = self._orca_process_fixture()
        old = ac._ORCA_DB_READABLE
        ac._ORCA_DB_READABLE = False
        self.addCleanup(setattr, ac, "_ORCA_DB_READABLE", old)
        with mock.patch.object(ac.glob, "glob",
                               side_effect=lambda pat: [f"/proc/{p}" for p in procs]
                               if pat == "/proc/[0-9]*" else []), \
             mock.patch.object(ac, "get_process_info", side_effect=lambda pid: procs[int(pid)]), \
             mock.patch.object(ac, "get_process_ancestors", side_effect=ancestors), \
             mock.patch.object(ac, "get_hypr_clients", return_value=clients), \
             mock.patch.object(ac, "read_claude_hook_status", return_value=None), \
             mock.patch.object(ac, "find_session_for_process", return_value=None):
            rows = ac.scan_standalone_agents([], set(), set())
        orca_rows = [r for r in rows if r["pid"] == 102]
        self.assertEqual(len(orca_rows), 1, rows)
        self.assertEqual(orca_rows[0]["pane_id"], "orca:proc:102")
        self.assertEqual(orca_rows[0]["origin"], "orca")
        self.assertFalse(orca_rows[0]["can_focus"])
        self.assertFalse(orca_rows[0]["can_control"])
        # The unrelated terminal agent is untouched.
        self.assertTrue(any(r["pid"] == 201 and r["origin"] == "terminal" for r in rows), rows)

    def test_orca_process_is_dropped_when_the_db_card_set_is_authoritative(self):
        procs, ancestors, clients = self._orca_process_fixture()
        old = ac._ORCA_DB_READABLE
        ac._ORCA_DB_READABLE = True
        self.addCleanup(setattr, ac, "_ORCA_DB_READABLE", old)
        with mock.patch.object(ac.glob, "glob",
                               side_effect=lambda pat: [f"/proc/{p}" for p in procs]
                               if pat == "/proc/[0-9]*" else []), \
             mock.patch.object(ac, "get_process_info", side_effect=lambda pid: procs[int(pid)]), \
             mock.patch.object(ac, "get_process_ancestors", side_effect=ancestors), \
             mock.patch.object(ac, "get_hypr_clients", return_value=clients), \
             mock.patch.object(ac, "read_claude_hook_status", return_value=None), \
             mock.patch.object(ac, "find_session_for_process", return_value=None):
            rows = ac.scan_standalone_agents([], set(), set())
        self.assertFalse(any(r["pid"] == 102 for r in rows), rows)


class TestOrcaControlRefusals(unittest.TestCase):
    def test_orca_focus_and_kill_refuse_without_touching_a_socket(self):
        calls = []

        def fake_socket(*args, **kwargs):
            calls.append((args, kwargs))
            return {"result": {}}

        with mock.patch.object(ac, "query_herdr_socket", side_effect=fake_socket), \
             mock.patch.object(ac, "get_hypr_clients", return_value=[]), \
             mock.patch.object(ac, "get_hypr_env", return_value={}), \
             mock.patch.object(ac.socket, "socket", side_effect=AssertionError("socket used")):
            for target in ("orca:session:abc", "orca:term:1", "orca:proc:42"):
                focus = ac.focus_pane(target)
                kill = ac.kill_target(target)
                self.assertFalse(focus["ok"], focus)
                self.assertFalse(kill["ok"], kill)
                self.assertFalse(kill.get("signalled"), kill)
        self.assertEqual(calls, [])

    def test_herdr_pane_kill_is_unaffected(self):
        calls = []

        def fake_socket(method, params=None, **kwargs):
            calls.append((method, params))
            return {"result": {"closed": True}}

        with mock.patch.object(ac, "query_herdr_socket", side_effect=fake_socket), \
             mock.patch.object(ac, "get_hypr_env", return_value={}):
            res = ac.kill_target("herdr:default|w1:p5")
        self.assertTrue(res["ok"], res)
        self.assertEqual(calls, [("pane.close", {"pane_id": "w1:p5"})])

    def test_herdr_focus_is_unaffected(self):
        win = {"address": "0xabc", "class": "foot", "title": "herdr", "workspace": {"id": 1}}
        with mock.patch.object(ac, "get_hypr_clients", return_value=[win]), \
             mock.patch.object(ac, "herdr_socket_for_session", return_value="/nonexistent"), \
             mock.patch.object(ac, "focus_hypr_window") as focus_mock:
            res = ac.focus_pane("herdr:default|w1:p5")
        self.assertTrue(res["ok"], res)
        focus_mock.assert_called_once_with(win)


class TestOrcaProcessClassification(unittest.TestCase):
    def test_orca_process_detection(self):
        self.assertTrue(ac.is_orca_process("/opt/stably-orca/orca-ide --disable-features=Vulkan"))
        self.assertTrue(ac.is_orca_process(
            "/opt/stably-orca/resources/bin/orca-provider-exec --cli-input-fd7 1000 3000"))
        self.assertTrue(ac.is_orca_process(
            "/opt/stably-orca/orca-ide /opt/stably-orca/resources/app.asar.unpacked/out/main/daemon-entry.js"))
        self.assertFalse(ac.is_orca_process("/usr/bin/ghostty -e orca"))
        self.assertFalse(ac.is_orca_process("/usr/bin/git log --grep orca"))
        self.assertFalse(ac.is_orca_process("/home/alberto/.local/bin/pi --mode rpc"))

    def test_terminal_pid_shapes(self):
        self.assertEqual(ac._orca_terminal_pid({"pid": 5}), 5)
        self.assertEqual(ac._orca_terminal_pid({"foreground": {"pid": 6}}), 6)
        self.assertEqual(ac._orca_terminal_pid({"process": {"pid": 7}}), 7)
        self.assertIsNone(ac._orca_terminal_pid({}))
        self.assertIsNone(ac._orca_terminal_pid({"pid": "5"}))

    def test_pi_terminal_title_classifies_as_pi(self):
        self.assertEqual(ac.classify_orca_terminal({"title": "Pi"}), "pi")
        self.assertNotEqual(ac.classify_orca_terminal({"title": "Pi"}), "omp")


class TestOrcaReaderSqlGuards(unittest.TestCase):
    def test_byte_bound_precedes_json_valid_in_the_candidate_query(self):
        with open(os.path.join(ROOT, "agent_ctl.py"), encoding="utf-8") as f:
            src = f.read()
        start = src.index("AS record_session_id")
        end = src.index("LIMIT ?;", start)
        block = src[start:end]
        self.assertIn('"WHERE length(CAST(record_json AS BLOB)) <= ? "', block)
        self.assertLess(
            block.index('"WHERE length(CAST(record_json AS BLOB)) <= ? "'),
            block.index('"  AND json_valid(record_json) "'),
        )
        self.assertNotIn('"  AND length(record_json) <= ? "', src)


class TestOrcaPanelWiring(unittest.TestCase):
    def test_panel_footer_reads_orca_skipped_records_and_reason(self):
        with open(os.path.join(ROOT, "Panel.qml"), encoding="utf-8") as f:
            qml = f.read()
        self.assertIn("orca_skipped_records", qml)
        self.assertIn("orca_skipped_capped", qml)
        self.assertIn("orca_read_degraded", qml)
        self.assertIn("orca_cli_refusal", qml)
        self.assertIn("orcaSkipped > 0", qml)
        self.assertIn("orcaCapped", qml)
        self.assertIn("Boolean(root.rawData && root.rawData.orca_skipped_capped)", qml)
        self.assertIn("if (orcaCapped) {", qml)
        self.assertIn("at least ", qml)
        self.assertIn("record count capped", qml)
        self.assertIn("Orca record skipped", qml)
        self.assertIn("Orca records skipped", qml)
        self.assertIn('if (orcaReason) return "Orca read degraded: "', qml)
        self.assertIn('if (orcaCliReason) return "Orca CLI refused: "', qml)

    @staticmethod
    def _badge(status, waiting_kind=None):
        """Mirror of Model.js statusBadgeText()."""
        s = str(status or "").lower()
        if s in ("completed", "done"):
            return "DONE ✓"
        if s == "working":
            return "ACTIVE"
        if s == "waiting":
            return "APPROVAL" if str(waiting_kind or "").lower() == "approval" else "PROMPT"
        if s == "error":
            return "ERROR"
        if s == "unknown":
            return "UNKNOWN"
        return "IDLE"

    def test_approval_badge_is_not_the_question_affordance(self):
        self.assertEqual(self._badge("waiting", "approval"), "APPROVAL")
        self.assertEqual(self._badge("waiting", "question"), "PROMPT")
        self.assertEqual(self._badge("waiting", None), "PROMPT")

    def test_panel_passes_waiting_kind_to_the_badge(self):
        with open(os.path.join(ROOT, "Panel.qml"), encoding="utf-8") as f:
            qml = f.read()
        with open(os.path.join(ROOT, "Model.js"), encoding="utf-8") as f:
            model = f.read()
        self.assertIn("Model.statusBadgeText(modelData.status, modelData.waiting_kind)", qml)
        self.assertIn("function statusBadgeText(status, waitingKind)", model)
        self.assertIn('=== "approval" ? "APPROVAL" : "PROMPT"', model)


if __name__ == "__main__":
    unittest.main()
