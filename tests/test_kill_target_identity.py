#!/usr/bin/env python3
"""Stop must target the agent's own process identity, not its terminal GUI.

Regression for the marketplace verifier block on [Verify] #16523
(HANCORE-linux, Medium) at 1.1.10: standalone terminal cards were keyed by a
Hyprland window address and Stop walked every descendant of that window's
process. Terminals can share one GUI process across separate windows, so one
card's Stop could SIGTERM unrelated agent sessions.

Every test is hermetic: /proc is a fake table, Hyprland is a fake client list,
and os.kill is recorded instead of delivered.

Run:  python3 tests/test_kill_target_identity.py
"""

import importlib.util
import os
import signal
import sys
import types
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_agent_ctl():
    """Load agent_ctl.py from source (never a stale pyc)."""
    path = os.path.join(REPO_ROOT, "agent_ctl.py")
    module = types.ModuleType("agent_ctl_identity_under_test")
    module.__file__ = path
    with open(path, encoding="utf-8") as f:
        code = compile(f.read(), path, "exec")
    exec(code, module.__dict__)
    return module


ac = _load_agent_ctl()

TERM_PID = 500


class FakeProcTable:
    """Minimal /proc: pid -> (state, ppid, starttime, cmd)."""

    def __init__(self, entries, cwds=None):
        self.entries = dict(entries)
        self.cwds = dict(cwds or {})

    def stat_fields(self, pid):
        entry = self.entries.get(int(pid))
        if entry is None:
            return None
        state, ppid, starttime, _cmd = entry
        fields = [b""] * 20
        fields[0] = state.encode()
        fields[1] = str(ppid).encode()
        fields[19] = str(starttime).encode()
        return fields

    def info(self, pid):
        entry = self.entries.get(int(pid))
        if entry is None:
            return None
        state, ppid, _starttime, cmd = entry
        argv = cmd.split(" ")
        return {"pid": int(pid), "ppid": ppid, "state": state,
                "cmd": cmd, "argv": argv, "cwd": self.cwds.get(int(pid), "/tmp")}

    def glob(self, pattern):
        if pattern != "/proc/[0-9]*":
            return []
        return [f"/proc/{pid}" for pid in sorted(self.entries)]


class IdentityCase(unittest.TestCase):
    def setUp(self):
        # Two agent sessions (201, 202) under ONE terminal GUI process (500),
        # in two different windows. 201 owns a child (301) and grandchild (401).
        # 900 is an unrelated agent outside the tree.
        self.procs = FakeProcTable({
            TERM_PID: ("S", 1, 10, "ghostty"),
            201: ("S", TERM_PID, 111, "claude"),
            301: ("S", 201, 112, "bash helper"),
            401: ("S", 301, 113, "node tool"),
            202: ("S", TERM_PID, 222, "claude"),
            900: ("S", 1, 333, "claude"),
        }, cwds={201: "/tmp/repo-a", 202: "/tmp/repo-b"})
        self.clients = [
            {"address": "0xaaa", "pid": TERM_PID, "class": "com.mitchellh.ghostty",
             "title": "repo-a"},
            {"address": "0xbbb", "pid": TERM_PID, "class": "com.mitchellh.ghostty",
             "title": "repo-b"},
        ]
        self.signalled = []
        self.signalled_identities = []
        self.closed = []
        self._next_fd = 5000
        self._fd_pid = {}
        self._fd_start = {}
        self.pidfd_open_hook = None

        def fake_kill(pid, sig):
            self.assertEqual(sig, signal.SIGTERM)
            self.signalled.append(pid)

        def fake_pidfd_open(pid):
            if self.pidfd_open_hook:
                self.pidfd_open_hook(pid)
            fields = self.procs.stat_fields(pid)
            if fields is None:
                raise ProcessLookupError(pid)
            fd = self._next_fd
            self._next_fd += 1
            self._fd_pid[fd] = pid
            self._fd_start[fd] = int(fields[19])
            return fd

        def fake_pidfd_send(fd, sig, info, flags):
            self.assertEqual(sig, signal.SIGTERM)
            pid = self._fd_pid[fd]
            self.signalled.append(pid)
            self.signalled_identities.append((pid, self._fd_start[fd]))

        def fake_close(fd):
            self._fd_pid.pop(fd, None)
            self._fd_start.pop(fd, None)

        def fake_close_window(addr, env=None):
            self.closed.append(addr)
            return True

        patches = [
            mock.patch.object(ac, "_proc_stat_fields", self.procs.stat_fields),
            mock.patch.object(ac, "get_process_info", self.procs.info),
            mock.patch.object(ac.glob, "glob", self.procs.glob),
            mock.patch.object(ac, "get_hypr_env", lambda: {}),
            mock.patch.object(ac, "get_hypr_clients", lambda: self.clients),
            mock.patch.object(ac, "close_hypr_window", fake_close_window),
            mock.patch.object(ac.os, "kill", fake_kill),
            mock.patch.object(ac, "_PIDFD_OPEN", fake_pidfd_open),
            mock.patch.object(ac, "_PIDFD_SEND", fake_pidfd_send),
            mock.patch.object(ac.os, "close", fake_close),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def target(self, pid, starttime, addr="", terminal_pid=TERM_PID, terminal_starttime=10):
        return ac.encode_terminal_session_id(pid, starttime, addr,
                                             terminal_pid, terminal_starttime)


class TwoSessionsShareOneGui(IdentityCase):
    def test_stop_one_leaves_the_other_sessions_processes_alive(self):
        res = ac.kill_target(self.target(201, 111, "0xaaa"))
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["root_pid"], 201)
        self.assertEqual(set(self.signalled), {201, 301, 401})
        self.assertNotIn(202, self.signalled)
        self.assertNotIn(900, self.signalled)
        # The window still holds 202's live processes, so it is not exclusive
        # and must stay open; only the selected session is signalled.
        self.assertFalse(res["window_closed"])
        self.assertEqual(self.closed, [])
        self.assertIn("window is not exclusive", res["window_close_skipped"])

    def test_stop_never_walks_the_shared_gui_process(self):
        # If the identity path ever falls back to the terminal GUI, this fails.
        with mock.patch.object(ac, "agent_pids_in_window",
                               side_effect=AssertionError("GUI walk used for Stop")):
            res = ac.kill_target(self.target(201, 111, "0xaaa"))
        self.assertTrue(res["ok"], res)
        self.assertNotIn(202, self.signalled)


class StaleIdentityRefusals(IdentityCase):
    def test_reused_pid_with_a_different_start_time_is_refused(self):
        self.procs.entries[201] = ("S", TERM_PID, 999, "claude")
        res = ac.kill_target(self.target(201, 111, "0xaaa"))
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "identity-mismatch")
        self.assertIn("start time", res["error"])
        self.assertEqual(self.signalled, [])
        self.assertEqual(self.closed, [])

    def test_gone_process_is_refused_not_wildcard_killed(self):
        del self.procs.entries[201]
        res = ac.kill_target(self.target(201, 111, "0xaaa"))
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "session-gone")
        self.assertEqual(self.signalled, [])
        # The sibling under the same GUI must never be the fallback.
        self.assertNotIn(202, self.signalled)

    def test_missing_start_time_is_refused(self):
        res = ac.kill_target(ac.encode_terminal_session_id(201, None, "0xaaa"))
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "invalid-identity")
        self.assertEqual(self.signalled, [])

    def test_malformed_identity_is_refused(self):
        res = ac.kill_target("terminal:session:not-a-pid:111:0xaaa")
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "invalid-identity")
        self.assertEqual(self.signalled, [])


class IdentityMatch(IdentityCase):
    def test_a_different_pid_with_the_same_start_time_is_not_this_identity(self):
        # Start times are ticks since boot and are not unique across processes.
        # Only the recorded pid may be the target.
        self.procs.entries[202] = ("S", TERM_PID, 111, "claude")
        res = ac.kill_target(self.target(201, 111, "0xaaa"))
        self.assertTrue(res["ok"], res)
        self.assertNotIn(202, self.signalled)


class StaleWindowAddress(IdentityCase):
    def test_address_reused_by_a_different_window_is_not_closed(self):
        # 0xaaa now belongs to another terminal (pid 600), not the recorded
        # terminal pid 500. Stop may kill the session but must not close it.
        del self.procs.entries[202]
        self.procs.entries[600] = ("S", 1, 10, "other-term")
        self.clients = [self.clients[0]]
        self.clients[0]["pid"] = 600
        res = ac.kill_target(self.target(201, 111, "0xaaa"))
        self.assertTrue(res["ok"], res)
        self.assertEqual(self.closed, [])
        self.assertFalse(res["window_closed"])
        self.assertIn("terminal identity", res["window_close_skipped"])
        self.assertEqual(set(self.signalled), {201, 301, 401})

    def test_reused_terminal_pid_start_time_is_not_closed(self):
        # Same pid, different process: the recorded terminal was recycled.
        self.procs.entries[TERM_PID] = ("S", 1, 999, "ghostty")
        res = ac.kill_target(self.target(201, 111, "0xaaa"))
        self.assertTrue(res["ok"], res)
        self.assertEqual(self.closed, [])
        self.assertFalse(res["window_closed"])

    def test_focus_does_not_use_a_reused_address(self):
        self.procs.entries[600] = ("S", 1, 10, "other-term")
        self.clients[0]["pid"] = 600
        focused = []
        with mock.patch.object(ac, "focus_hypr_window",
                               lambda win: focused.append(win.get("address"))), \
             mock.patch.object(ac, "get_process_ancestors",
                               return_value=[self.procs.info(TERM_PID)]), \
             mock.patch.object(ac, "match_hypr_client_for_terminal", return_value=None):
            res = ac.focus_pane(self.target(201, 111, "0xaaa"))
        self.assertFalse(res["ok"])
        self.assertEqual(focused, [])

    def test_legacy_identity_without_terminal_data_does_not_close_by_address(self):
        # An old 3-field id has no terminal identity, so the address alone is
        # never enough to close (or focus) a window.
        legacy = ac.encode_terminal_session_id(201, 111, "0xaaa")
        res = ac.kill_target(legacy)
        self.assertTrue(res["ok"], res)
        self.assertEqual(self.closed, [])
        self.assertFalse(res["window_closed"])


class RootIdentity(IdentityCase):
    def test_non_agent_root_is_refused_without_signalling(self):
        # A same-uid non-agent (and any wrapper not matching the plugin's agent
        # shape) must not hand its whole subtree to the signal.
        self.procs.entries[700] = ("S", 1, 10, "sleep 60")
        res = ac.kill_target(self.target(700, 10, "0xccc"))
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "ambiguous-identity")
        self.assertIn("not a recognized agent", res["error"])
        self.assertEqual(self.signalled, [])
        self.assertEqual(self.closed, [])

    def test_root_recycled_between_resolution_and_signal_is_not_signalled(self):
        # The verified root exits and its pid is reused before the pidfd is
        # opened. The start-time re-read under the fd must refuse, not signal.
        def recycle(pid):
            if pid == 201:
                self.procs.entries[201] = ("S", TERM_PID, 999, "claude")
                self.pidfd_open_hook = None

        self.pidfd_open_hook = recycle
        res = ac.kill_target(self.target(201, 111, "0xaaa"))
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "identity-mismatch")
        self.assertEqual(self.signalled, [])
        self.assertEqual(self.closed, [])

    def test_missing_pidfd_fails_closed(self):
        with mock.patch.object(ac, "_PIDFD_OPEN", None):
            res = ac.kill_target(self.target(201, 111, "0xaaa"))
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "pidfd-unavailable")
        self.assertEqual(self.signalled, [])
        self.assertEqual(self.closed, [])

    def test_window_lookup_cannot_redirect_an_already_pinned_signal(self):
        # The old order spent a Hyprland round-trip before os.kill; recycling
        # the pid during that lookup then sent the signal to the wrong
        # process. The pid is pinned and signalled first now.
        def recycle_on_window_lookup():
            self.procs.entries[201] = ("S", TERM_PID, 999, "claude")
            return self.clients

        with mock.patch.object(ac, "get_hypr_clients", side_effect=recycle_on_window_lookup):
            res = ac.kill_target(self.target(201, 111, "0xaaa"))
        self.assertTrue(res["ok"], res)
        self.assertIn((201, 111), self.signalled_identities)
        self.assertNotIn((201, 999), self.signalled_identities)

    def test_window_close_happens_after_the_signals(self):
        events = []
        # Make the terminal own exactly this one window and make the window
        # exclusively 201's, so the positive gate can close it.
        del self.procs.entries[202]
        self.clients = [self.clients[0]]

        def send(fd, sig, info, flags):
            self.assertEqual(sig, signal.SIGTERM)
            events.append(("signal", self._fd_pid[fd]))

        def close(addr, env=None):
            events.append(("close", addr))
            return True

        with mock.patch.object(ac, "_PIDFD_SEND", side_effect=send), \
             mock.patch.object(ac, "close_hypr_window", side_effect=close):
            res = ac.kill_target(self.target(201, 111, "0xaaa"))
        self.assertTrue(res["ok"], res)
        self.assertEqual(events[-1], ("close", "0xaaa"))
        self.assertTrue(all(kind == "signal" for kind, _v in events[:-1]))


class ChildrenOfVerifiedPid(IdentityCase):
    def test_children_are_stopped_and_nothing_outside_the_tree(self):
        res = ac.kill_target(self.target(201, 111, "0xaaa"))
        self.assertTrue(res["ok"], res)
        self.assertEqual(set(res["killed_pids"]), {201, 301, 401})
        self.assertNotIn(900, self.signalled)
        self.assertNotIn(TERM_PID, self.signalled)
        self.assertNotIn(202, self.signalled)

    def test_reused_child_pid_is_not_signalled(self):
        # 301 exits after the tree walk; its pid is reused by a new process.
        # The per-child start-time re-check must turn that signal into a no-op.
        def table_start(pid):
            fields = self.procs.stat_fields(pid)
            return int(fields[19]) if fields else None

        calls = {}

        def flaky_start(pid):
            calls[pid] = calls.get(pid, 0) + 1
            if int(pid) == 301 and calls[pid] >= 2:
                return 999
            return table_start(pid)

        with mock.patch.object(ac, "_proc_starttime", side_effect=flaky_start):
            res = ac.kill_target(self.target(201, 111, "0xaaa"))
        self.assertTrue(res["ok"], res)
        self.assertNotIn(301, self.signalled)
        self.assertNotIn(999, self.signalled)
        self.assertEqual(res["skipped_pids"], [301])
        self.assertEqual(set(res["killed_pids"]), {201, 401})


class AmbiguousResolution(IdentityCase):
    def test_defensive_duplicate_candidate_branch_refuses(self):
        # A pid + start time names exactly one process, so this branch cannot
        # fire on a healthy /proc. It is a defence against a corrupted or
        # inconsistent read (and is exercised here through the resolver seam).
        with mock.patch.object(ac, "_identity_candidates", lambda pid, start: [pid, 202]):
            res = ac.kill_target(self.target(201, 111, "0xaaa"))
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "ambiguous-identity")
        self.assertIn("ambiguous", res["error"].lower())
        self.assertEqual(self.signalled, [])

    def test_legacy_window_with_two_agents_refuses(self):
        # The ambiguity that occurs in production: two agent sessions share
        # one terminal window, so no process identity exists to choose one.
        def fake_window_agents(win_pid):
            return [201, 202] if win_pid == TERM_PID else []

        with mock.patch.object(ac, "agent_pids_in_window", fake_window_agents):
            res = ac.kill_target("terminal:addr:0xaaa")
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "ambiguous-target")
        self.assertIn("share", res["error"])
        self.assertEqual(self.signalled, [])

    def test_identity_pointing_at_the_terminal_gui_is_refused(self):
        # A crafted/stale record must not turn the shared GUI into the target.
        res = ac.kill_target(self.target(TERM_PID, 10, "0xaaa"))
        self.assertFalse(res["ok"])
        self.assertEqual(res["code"], "ambiguous-identity")
        self.assertEqual(self.signalled, [])


class DiscoveredRecordCarriesIdentity(IdentityCase):
    def test_scan_records_pid_start_time_and_window(self):
        claude = {
            "pid": 201, "ppid": TERM_PID, "cmd": "/usr/bin/claude",
            "argv": ["/usr/bin/claude"], "cwd": "/tmp/repo", "state": "S",
        }
        procs = {201: claude}
        clients = [{"address": "0xaaa", "pid": TERM_PID, "class": "com.mitchellh.ghostty",
                    "workspace": {"id": 1, "name": "1"}, "title": "Ghostty"}]

        def ancestors(pid):
            return [self.procs.info(TERM_PID)] if int(pid) == 201 else []

        with mock.patch.object(ac.glob, "glob",
                               side_effect=lambda pat: [f"/proc/{p}" for p in procs]
                               if pat == "/proc/[0-9]*" else []), \
             mock.patch.object(ac, "get_process_info", lambda pid: procs.get(int(pid))), \
             mock.patch.object(ac, "get_process_ancestors", side_effect=ancestors), \
             mock.patch.object(ac, "get_hypr_clients", return_value=clients), \
             mock.patch.object(ac, "read_claude_hook_status", return_value=None), \
             mock.patch.object(ac, "find_session_for_process", return_value=None), \
             mock.patch.object(ac, "match_hypr_client_for_terminal", return_value=clients[0]):
            rows = ac.scan_standalone_agents([], set(), set())

        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["pid"], 201)
        self.assertEqual(row["process_starttime"], 111)
        self.assertEqual(row["window_address"], "0xaaa")
        self.assertEqual(row["terminal_pid"], TERM_PID)
        self.assertEqual(row["kill_id"], row["pane_id"])
        self.assertEqual(row["pane_id"], "terminal:session:201:111:500:10:0xaaa")


if __name__ == "__main__":
    unittest.main(verbosity=2 if "-v" in sys.argv else 1)
