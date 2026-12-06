#!/usr/bin/env python3
"""Round-two Stop regression: blast radius and honest reporting (1.1.12).

Verifier HANCORE-linux on #17181: the per-agent Stop signalled correctly but
still closed the whole terminal window, including when signalling had been
skipped. A shared terminal (two agents in tabs/splits of one window) lost
unrelated work; a pidfd/send refusal was turned into a window kill.

These tests are hermetic: /proc is a fake table, Hyprland is a fake client
list, pidfds are fake and os.kill records instead of delivering.

Run:  python3 tests/test_stop_blast_radius.py
"""

import os
import signal
import sys
import types
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_agent_ctl():
    path = os.path.join(REPO_ROOT, "agent_ctl.py")
    module = types.ModuleType("agent_ctl_stop_blast_radius_under_test")
    module.__file__ = path
    with open(path, encoding="utf-8") as f:
        code = compile(f.read(), path, "exec")
    exec(code, module.__dict__)
    return module


ac = _load_agent_ctl()

TERM_PID = 500
WINDOW = "0xaaa"
OTHER_WINDOW = "0xbbb"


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
        return {"pid": int(pid), "ppid": ppid, "state": state,
                "cmd": cmd, "argv": cmd.split(" "),
                "cwd": self.cwds.get(int(pid), "/tmp/repo")}

    def glob(self, pattern):
        if pattern != "/proc/[0-9]*":
            return []
        return [f"/proc/{pid}" for pid in sorted(self.entries)]


class StopCase(unittest.TestCase):
    def setUp(self):
        # Two agent sessions in ONE terminal window (same GUI pid, same
        # address): 201 and 202 are separate tabs/splits. 201 has a child.
        self.procs = FakeProcTable({
            TERM_PID: ("S", 1, 10, "ghostty"),
            201: ("S", TERM_PID, 111, "claude"),
            301: ("S", 201, 112, "bash helper"),
            202: ("S", TERM_PID, 222, "claude"),
            900: ("S", 1, 333, "claude"),
        })
        self.clients = [
            {"address": WINDOW, "pid": TERM_PID, "class": "com.mitchellh.ghostty",
             "title": "repo"},
        ]
        self.signalled = []
        self.closed = []
        self._next_fd = 7000
        self._fd_pid = {}
        self.send_hook = None

        def fake_pidfd_open(pid):
            fields = self.procs.stat_fields(pid)
            if fields is None:
                raise ProcessLookupError(pid)
            fd = self._next_fd
            self._next_fd += 1
            self._fd_pid[fd] = int(pid)
            return fd

        def fake_pidfd_send(fd, sig, info, flags):
            self.assertEqual(sig, signal.SIGTERM)
            pid = self._fd_pid[fd]
            if self.send_hook:
                self.send_hook(pid)
            self.signalled.append(pid)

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
            mock.patch.object(ac.os, "kill",
                              lambda pid, sig: self.signalled.append(pid)),
            mock.patch.object(ac, "_PIDFD_OPEN", fake_pidfd_open),
            mock.patch.object(ac, "_PIDFD_SEND", fake_pidfd_send),
            mock.patch.object(ac.os, "close", lambda fd: self._fd_pid.pop(fd, None)),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def target(self, pid=201, starttime=111, addr=WINDOW, terminal_pid=TERM_PID,
               terminal_starttime=10):
        return ac.encode_terminal_session_id(pid, starttime, addr,
                                             terminal_pid, terminal_starttime)


class SharedWindow(StopCase):
    def test_two_agents_in_one_window_signal_one_and_leave_the_window_open(self):
        res = ac.kill_target(self.target())
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["signalled"])
        self.assertEqual(res["status"], "signalled")
        self.assertIn(201, self.signalled)
        self.assertIn(301, self.signalled)
        self.assertNotIn(202, self.signalled)
        self.assertNotIn(900, self.signalled)
        self.assertFalse(res["window_closed"])
        self.assertEqual(self.closed, [])
        self.assertIn("2 agent sessions", res["window_close_skipped"])

    def test_unprovable_proc_scan_does_not_fall_through_to_close(self):
        # 202 is a real sibling. If the /proc scan needed to prove the window
        # fails, that is "unknown", not "no siblings": closing here would kill
        # 202's work just as surely as reading the empty list as safe.
        with mock.patch.object(ac, "get_process_ancestors",
                               side_effect=OSError("proc scan failed")):
            res = ac.kill_target(self.target())
        # The window assertions come first so this also fails on the old code
        # for the blast radius itself (it closed the window) rather than only
        # for a missing result field.
        self.assertFalse(res["window_closed"], res)
        self.assertEqual(self.closed, [])
        self.assertEqual(res.get("window_close_skipped"),
                         "could not prove how many agent sessions the window holds")
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["signalled"])
        self.assertNotIn(202, self.signalled)

    def test_helper_never_uses_an_empty_list_for_unknown(self):
        self.procs.entries.pop(202)
        self.assertEqual(ac.agent_sessions_in_window(WINDOW, TERM_PID, 10),
                         ([201], True))
        with mock.patch.object(ac.glob, "glob", return_value=[]):
            self.assertIsNone(ac.agent_sessions_in_window(WINDOW, TERM_PID, 10))

    def test_separate_windows_of_one_gui_can_still_close_the_selected_one(self):
        self.procs.cwds[202] = "/tmp/repo-b"
        self.clients = [
            {"address": WINDOW, "pid": TERM_PID, "class": "com.mitchellh.ghostty",
             "title": "repo-a"},
            {"address": OTHER_WINDOW, "pid": TERM_PID, "class": "com.mitchellh.ghostty",
             "title": "repo-b"},
        ]
        self.procs.cwds[201] = "/tmp/repo-a"
        res = ac.kill_target(self.target())
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["signalled"])
        self.assertTrue(res["window_closed"])
        self.assertEqual(self.closed, [WINDOW])
        self.assertNotIn(202, self.signalled)


class SignallingSkipped(StopCase):
    def test_missing_pidfd_reports_skipped_and_never_closes(self):
        with mock.patch.object(ac, "_PIDFD_OPEN", None):
            res = ac.kill_target(self.target())
        self.assertFalse(res["ok"])
        self.assertFalse(res["signalled"])
        self.assertEqual(res["status"], "skipped")
        self.assertIn("pidfd", res["signal_skipped"])
        self.assertFalse(res["window_closed"])
        self.assertEqual(self.closed, [])
        self.assertEqual(self.signalled, [])

    def test_identity_refusal_reports_skipped_and_never_closes(self):
        self.procs.entries[201] = ("S", TERM_PID, 999, "claude")
        res = ac.kill_target(self.target())
        self.assertFalse(res["ok"])
        self.assertFalse(res["signalled"])
        self.assertEqual(res["status"], "skipped")
        self.assertFalse(res["window_closed"])
        self.assertEqual(self.closed, [])
        self.assertEqual(self.signalled, [])

    def test_gone_target_reports_gone_and_never_closes(self):
        del self.procs.entries[201]
        res = ac.kill_target(self.target())
        self.assertFalse(res["ok"])
        self.assertFalse(res["signalled"])
        self.assertEqual(res["status"], "gone")
        self.assertFalse(res["window_closed"])
        self.assertEqual(self.closed, [])
        self.assertEqual(self.signalled, [])

    def test_root_send_failure_is_not_a_window_kill(self):
        # The root is verified, so the old code took refusal=None and closed
        # the window even though nothing was signalled.
        def fail_root(pid):
            if pid == 201:
                raise ProcessLookupError(pid)

        self.send_hook = fail_root
        res = ac.kill_target(self.target())
        self.assertFalse(res["ok"])
        self.assertFalse(res["signalled"])
        self.assertEqual(res["status"], "skipped")
        self.assertIn("did not reach", res["signal_skipped"])
        self.assertFalse(res["window_closed"])
        self.assertEqual(self.closed, [])
        self.assertNotIn(201, self.signalled)


class SingleSession(StopCase):
    def test_single_agent_terminal_is_signalled_and_closed(self):
        del self.procs.entries[202]
        res = ac.kill_target(self.target())
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["signalled"])
        self.assertEqual(res["status"], "signalled")
        self.assertTrue(res["window_closed"])
        self.assertNotIn("window_close_skipped", res)
        self.assertEqual(self.closed, [WINDOW])
        self.assertIn(201, self.signalled)
        self.assertIn(301, self.signalled)


if __name__ == "__main__":
    unittest.main(verbosity=2 if "-v" in sys.argv else 1)
