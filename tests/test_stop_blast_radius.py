#!/usr/bin/env python3
"""Round-three Stop regression: positive exclusivity before a window close (1.1.13).

Verifier HANCORE-linux on #17193 (class 7): round two proved only that no
*other recognized agent* was in the terminal window, which says nothing about
an unrelated shell, editor or job in another tab or split. The amended gate
requires POSITIVE exclusivity: the plugin may close a window only when it can
show that the window belongs exclusively to the selected session, and must
report why it left the window open otherwise.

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
        # An unreadable /proc is a failed scan, not an empty one.
        if getattr(self, "unreadable", False):
            return []
        return [f"/proc/{pid}" for pid in sorted(self.entries)]


class StopCase(unittest.TestCase):
    def setUp(self):
        # One exclusive-capable window: the terminal directly runs the session
        # (201), which has one verified child (301). The terminal process is
        # the window's pid (500), so the inventory can be attributed.
        self.procs = FakeProcTable({
            TERM_PID: ("S", 1, 10, "ghostty"),
            201: ("S", TERM_PID, 111, "claude"),
            301: ("S", 201, 112, "bash helper"),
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

    def add_process(self, pid, ppid, starttime, cmd):
        self.procs.entries[pid] = ("S", ppid, starttime, cmd)


class ExclusiveOwnership(StopCase):
    def test_plugin_owned_window_holding_only_the_session_is_closed(self):
        # Positive case: the terminal's one window, the session is its direct
        # payload, and its whole inventory is the session's verified tree.
        res = ac.kill_target(self.target())
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["signalled"])
        self.assertEqual(res["status"], "signalled")
        self.assertTrue(res["window_closed"], res)
        self.assertNotIn("window_close_skipped", res)
        self.assertEqual(self.closed, [WINDOW])
        self.assertIn(201, self.signalled)
        self.assertIn(301, self.signalled)


class UnrelatedWorkInTheWindow(StopCase):
    def test_unrelated_shell_in_another_tab_keeps_the_window_open(self):
        # The old gate scanned for *agents* only, so this shell was invisible
        # and the whole window (including it) was closed.
        self.add_process(777, TERM_PID, 444, "bash")
        res = ac.kill_target(self.target())
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["signalled"])
        self.assertFalse(res["window_closed"], res)
        self.assertEqual(self.closed, [])
        self.assertIn("window is not exclusive", res["window_close_skipped"])
        self.assertIn("PID 777", res["window_close_skipped"])
        self.assertIn("bash", res["window_close_skipped"])
        # The unrelated shell was not signalled and is still in the table.
        self.assertNotIn(777, self.signalled)
        self.assertIn(777, self.procs.entries)

    def test_editor_in_another_split_keeps_the_window_open(self):
        self.add_process(778, TERM_PID, 445, "vim notes.txt")
        res = ac.kill_target(self.target())
        self.assertFalse(res["window_closed"], res)
        self.assertEqual(self.closed, [])
        self.assertIn("window is not exclusive", res["window_close_skipped"])
        self.assertIn("PID 778", res["window_close_skipped"])
        self.assertIn("vim", res["window_close_skipped"])
        self.assertNotIn(778, self.signalled)

    def test_a_job_that_appears_after_the_proof_still_blocks_the_close(self):
        # Prove before the signal, re-check before the close: a process that
        # appears in between must not be swept away by the window close.
        def add_editor(pid):
            if pid == 201:
                self.add_process(779, TERM_PID, 446, "nano notes.txt")

        self.send_hook = add_editor
        res = ac.kill_target(self.target())
        self.assertFalse(res["window_closed"], res)
        self.assertEqual(self.closed, [])
        self.assertIn("window is not exclusive", res["window_close_skipped"])
        self.assertIn("PID 779", res["window_close_skipped"])
        self.assertNotIn(779, self.signalled)


class UnknownProvenance(StopCase):
    def test_window_not_owned_by_the_session_is_not_closed(self):
        # 201 is under an unrelated shell inside the terminal, so the plugin
        # cannot show this window was created to run the session.
        self.add_process(800, TERM_PID, 447, "bash")
        self.procs.entries[201] = ("S", 800, 111, "claude")
        res = ac.kill_target(self.target())
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["signalled"])
        self.assertFalse(res["window_closed"], res)
        self.assertEqual(self.closed, [])
        self.assertIn("window provenance is unknown", res["window_close_skipped"])
        self.assertIn("direct payload", res["window_close_skipped"])
        self.assertNotIn(800, self.signalled)
        self.assertIn(800, self.procs.entries)

    def test_terminal_that_owns_several_windows_cannot_prove_ownership(self):
        # Same GUI process serves two windows: /proc cannot attribute the
        # inventory to this address, so the address alone is not enough.
        self.clients = [
            {"address": WINDOW, "pid": TERM_PID, "class": "com.mitchellh.ghostty",
             "title": "repo-a"},
            {"address": OTHER_WINDOW, "pid": TERM_PID, "class": "com.mitchellh.ghostty",
             "title": "repo-b"},
        ]
        res = ac.kill_target(self.target())
        self.assertTrue(res["signalled"])
        self.assertFalse(res["window_closed"], res)
        self.assertEqual(self.closed, [])
        self.assertIn("window provenance is unknown", res["window_close_skipped"])
        self.assertIn("2 windows", res["window_close_skipped"])

    def test_unreadable_inventory_is_unknown_not_empty(self):
        # The identity resolver can still read /proc, but the window inventory
        # cannot: that is "unknown", never "empty".
        with mock.patch.object(ac, "_window_process_inventory", return_value=None):
            res = ac.kill_target(self.target())
        self.assertTrue(res["signalled"])
        self.assertFalse(res["window_closed"], res)
        self.assertEqual(self.closed, [])
        self.assertIn("window provenance is unknown", res["window_close_skipped"])
        self.assertIn("inventory", res["window_close_skipped"])

    def test_inventory_helper_returns_none_for_a_failed_scan(self):
        self.assertEqual([i["pid"] for i in
                          ac._window_process_inventory(TERM_PID, 10)], [201, 301])
        self.procs.unreadable = True
        self.assertIsNone(ac._window_process_inventory(TERM_PID, 10))
        self.assertIsNone(ac._window_process_inventory(TERM_PID, 999))


class AnotherRecognisedAgent(StopCase):
    def test_another_agent_in_the_window_keeps_it_open(self):
        self.add_process(202, TERM_PID, 222, "claude")
        res = ac.kill_target(self.target())
        self.assertTrue(res["signalled"])
        self.assertFalse(res["window_closed"], res)
        self.assertEqual(self.closed, [])
        self.assertIn("window is not exclusive", res["window_close_skipped"])
        self.assertIn("another agent session", res["window_close_skipped"])
        self.assertIn("PID 202", res["window_close_skipped"])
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
        # The root is verified, so a refusal=None would otherwise close the
        # window even though nothing was signalled.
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

    def test_skipped_signal_never_closes_even_with_proven_ownership(self):
        # Exclusivity was provable, but the signal was skipped: the close must
        # not become a kill by other means.
        with mock.patch.object(ac, "_PIDFD_SEND", None):
            res = ac.kill_target(self.target())
        self.assertFalse(res["signalled"])
        self.assertFalse(res["window_closed"])
        self.assertEqual(self.closed, [])


class LegacyAddressPath(StopCase):
    def test_address_only_stop_signals_but_never_closes(self):
        # No recorded terminal/session identity: provenance is unknown, so a
        # live snapshot that happens to look exclusive is not enough. The
        # process is signalled; the window stays open with a reason.
        res = ac.kill_target(f"terminal:addr:{WINDOW}")
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["signalled"])
        self.assertFalse(res["window_closed"], res)
        self.assertEqual(self.closed, [])
        self.assertIn("no recorded terminal identity", res["window_close_skipped"])


if __name__ == "__main__":
    unittest.main(verbosity=2 if "-v" in sys.argv else 1)
