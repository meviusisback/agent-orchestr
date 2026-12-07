#!/usr/bin/env python3
"""Pi is its own tool: every label path must agree, and its transcript is its own.

Class 1 property: the tool that owns a card survives every path that labels it.
These tests pin the four label sources (DB provider, Orca terminal title,
standalone argv0, Orca preview heuristic) to a single table, plus the Pi
session root and the OMP-default isolation that made a standalone Pi card
render as OMP.
"""

import glob as glob_module
import importlib.util
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("agent_ctl_under_test", os.path.join(ROOT, "agent_ctl.py"))
assert spec and spec.loader
ac = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ac)

# Patching ac.glob.glob mutates the shared glob module, so keep the real
# function before any patch and delegate non-/proc patterns to it.
_REAL_GLOB = glob_module.glob

# The Pi reader anchors its trust walk at the validated home. A temp fixture
# under TMPDIR has a world-writable /tmp ancestor, so anchor the walk at the
# fixture root itself: its own owner/mode are still checked, and every level
# below it goes through the real chain walk. Production is untouched.
_REAL_CHAIN_TRUSTED = ac._chain_trusted


def _fixture_chain_trusted(path, ancestor_uids, trust_root):
    if path == trust_root:
        return ac._trusted_dir(path, ancestor_uids)
    return _REAL_CHAIN_TRUSTED(path, ancestor_uids, trust_root)


ac._chain_trusted = _fixture_chain_trusted

MISE_PI = "/home/alberto/.local/share/mise/installs/pi/latest/pi/pi"
MISE_OMP = "/home/alberto/.local/share/mise/installs/omp/latest/omp/omp"
OMP_DEFAULT = "muse-spark-1.3-contributor"


def _write_session(path: str, cwd: str, model_key: str = None, model: str = "") -> None:
    """Write one OMP-shaped JSONL session; Pi uses `modelId`, OMP uses `model`."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    lines = [
        {"type": "session", "version": 3, "id": "s-1", "timestamp": "2026-09-03T08:17:13.103Z", "cwd": cwd},
    ]
    if model_key:
        change = {"type": "model_change", "id": "m-1", "parentId": None,
                  "timestamp": "2026-09-03T08:17:14.103Z"}
        change[model_key] = model
        lines.append(change)
    lines.extend([
        {"type": "message", "id": "u-1", "parentId": "m-1",
         "timestamp": "2026-09-03T08:17:20.103Z",
         "message": {"role": "user", "content": [{"type": "text", "text": "fix the pi label"}]}},
        {"type": "message", "id": "a-1", "parentId": "u-1",
         "timestamp": "2026-09-03T08:17:30.103Z",
         "message": {"role": "assistant", "content": [{"type": "text", "text": "Done."}]}},
    ])
    with open(path, "w", encoding="utf-8") as f:
        for line in lines:
            f.write(json.dumps(line) + "\n")


def _encoded_dir(root: str, folder: str) -> str:
    return os.path.join(root, f"--home-alberto-{folder}--")


def _pi_dir_for(root: str, cwd: str) -> str:
    """Pi's exact encoded directory for a cwd."""
    return os.path.join(root, "--" + cwd.strip("/").replace("/", "-") + "--")


def _temp_home(case) -> str:
    """A 0700 fixture home under TMPDIR; never inside the real $HOME."""
    home = tempfile.mkdtemp(prefix="pi-standalone-home-")
    case.addCleanup(shutil.rmtree, home, True)
    return home


def _model_js_call(function: str, agent: str) -> str:
    """Run one Model.js client function, not a Python re-implementation."""
    node = shutil.which("node")
    if not node:
        raise unittest.SkipTest("node is required to evaluate Model.js")
    model = os.path.join(ROOT, "Model.js")
    script = (
        "const fs=require('fs');"
        "const src=fs.readFileSync(process.argv[1],'utf8');"
        "const fn=new Function(src+'; return '+process.argv[2]+';')();"
        "process.stdout.write(fn(process.argv[3]));"
    )
    proc = subprocess.run([node, "-e", script, model, function, agent],
                          capture_output=True, text=True, check=True)
    return proc.stdout


def _model_js_display(agent: str) -> str:
    return _model_js_call("agentDisplayName", agent)


def _model_js_icon(agent: str) -> str:
    return _model_js_call("agentIconPath", agent)


class TestLabelAgreement(unittest.TestCase):
    """source x tool -> expected agent_type; a diverging path fails here."""

    def test_every_label_source_keeps_pi_and_omp_distinct(self):
        preview_title = "fix login · deepseek-v4.1-flash"
        rows = [
            # DB provider (normalize_orca_provider), key and display
            ("db_provider", "pi", ac.normalize_orca_provider("pi")[0], "pi"),
            ("db_provider", "omp", ac.normalize_orca_provider("omp")[0], "omp"),
            ("db_provider_display", "pi", ac.normalize_orca_provider("pi")[1], "Pi"),
            ("db_provider_display", "omp", ac.normalize_orca_provider("omp")[1], "OMP"),
            # Orca terminal title (_ORCA_AGENT_ALIASES / classify_orca_terminal)
            ("orca_title", "pi", ac.classify_orca_terminal({"title": "Pi"}), "pi"),
            ("orca_title", "omp", ac.classify_orca_terminal({"title": "OMP"}), "omp"),
            # Standalone argv0, including the live mise install and a decoy
            # parent directory that spells the other tool.
            ("standalone_argv0", "pi", ac.classify_standalone_agent(MISE_PI), "pi"),
            ("standalone_argv0", "pi", ac.classify_standalone_agent("pi --mode rpc"), "pi"),
            ("standalone_argv0", "pi",
             ac.classify_standalone_agent("/opt/omp/tools/pi/pi"), "pi"),
            ("standalone_argv0", "omp", ac.classify_standalone_agent(MISE_OMP), "omp"),
            ("standalone_argv0", "omp", ac.classify_standalone_agent("omp"), "omp"),
            # Preview/detail heuristic (dynamic title + visible TUI evidence)
            ("preview_heuristic", "pi",
             ac.classify_orca_terminal({"title": preview_title, "preview": "pi > fix login"}), "pi"),
            ("preview_heuristic", "omp",
             ac.classify_orca_terminal({"title": preview_title, "preview": "omp > fix login"}), "omp"),
            # A preview naming both tools is evidence for neither; the old
            # ordered scan always returned omp for this.
            ("preview_ambiguous", "pi+omp",
             ac.classify_orca_terminal({"title": preview_title,
                                        "preview": "pi > fix login\nomp > old command"}), None),
            ("preview_ambiguous", "omp+pi",
             ac.classify_orca_terminal({"title": preview_title,
                                        "preview": "omp > old command\npi > fix login"}), None),
            # Card headline, which the panel prints instead of the chip.
            ("card_title", "pi", ac.agent_title("pi", "repo"), "Pi session in repo"),
            ("card_title", "omp", ac.agent_title("omp", "repo"), "OMP session in repo"),
            # Client-side fallback (Model.js agentDisplayName) used when a card
            # has no agent_display; it used to collapse pi into OMP too.
            ("client_fallback", "pi", _model_js_display("pi"), "Pi"),
            ("client_fallback", "omp", _model_js_display("omp"), "OMP"),
            # No Pi card may render with the OMP mark.
            ("client_icon", "pi", _model_js_icon("pi"), "assets/icons/pi.svg"),
            ("client_icon", "omp", _model_js_icon("omp"), "assets/icons/omp.svg"),
        ]
        for source, tool, actual, expected in rows:
            with self.subTest(source=source, tool=tool, actual=actual):
                self.assertEqual(actual, expected)

    def test_model_js_client_assertions(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is required to run the Model.js assertions")
        proc = subprocess.run(
            [node, os.path.join(ROOT, "tests", "model_client_test.js")],
            capture_output=True, text=True, check=True)
        self.assertIn("labels and icons agree", proc.stdout)

    def test_herdr_core_roster_keeps_pi_and_omp_distinct(self):
        # herdr-core names the foreground program; collapsing pi into omp here
        # would reintroduce the same mislabel from a third roster.
        self.assertEqual(ac.herdr_core_agent_type({"foreground": {"name": "pi"}}), "pi")
        self.assertEqual(ac.herdr_core_agent_type({"foreground": {"name": "omp"}}), "omp")

    def test_display_rule_only_uppercases_omp(self):
        self.assertEqual(ac.agent_display_name("pi"), "Pi")
        self.assertEqual(ac.agent_display_name("omp"), "OMP")
        self.assertEqual(ac.agent_display_name("claude"), "Claude")
        self.assertEqual(ac.agent_display_name("opencode"), "OpenCode")

    def test_no_title_site_bypasses_the_display_helper(self):
        with open(os.path.join(ROOT, "agent_ctl.py"), encoding="utf-8") as handle:
            source = handle.read()
        self.assertNotIn("agent_type.upper()", source)
        self.assertNotIn("agent_type.capitalize()", source)
        with open(os.path.join(ROOT, "Model.js"), encoding="utf-8") as handle:
            model = handle.read()
        self.assertNotIn('a === "omp" || a === "pi"', model)


class TestPiSessionSource(unittest.TestCase):
    def setUp(self):
        self.home = _temp_home(self)
        self.anchor = (os.geteuid(), os.stat("/").st_uid)
        home_patch = mock.patch.object(ac, "validated_home", return_value=self.home)
        home_patch.start()
        self.addCleanup(home_patch.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.pi_dir = os.path.join(self.home, ".pi", "agent", "sessions")
        self.omp_dir = os.path.join(self.tmp.name, "omp")
        os.makedirs(self.pi_dir)
        os.makedirs(self.omp_dir)
        self.cwd = "/home/alberto/Work"
        self.pi_session = os.path.join(_pi_dir_for(self.pi_dir, self.cwd),
                                       "2026-09-03T08-17-13-103Z_01a06657.jsonl")
        self.omp_session = os.path.join(_encoded_dir(self.omp_dir, "Work"),
                                        "2026-09-16T12-06-37-870Z_01a0aa1c.jsonl")
        _write_session(self.pi_session, self.cwd, "modelId", "deepseek-v4.1-flash")
        _write_session(self.omp_session, self.cwd, "model", "opendesign/omp-model")
        dirs = mock.patch.multiple(
            ac, PI_SESSIONS_DIR=self.pi_dir, OMP_SESSIONS_DIR=self.omp_dir)
        dirs.start()
        self.addCleanup(dirs.stop)

    def _patched_dirs(self):
        return mock.patch.multiple(ac, PI_SESSIONS_DIR=self.pi_dir, OMP_SESSIONS_DIR=self.omp_dir)

    def test_mapped_root_uid_anchor_threads_through_the_pi_reader(self):
        # A bwrap user namespace makes `/` a uid other than 0. On this host
        # use a sentinel so the test proves the anchor is threaded, not that 0
        # happens to be in both the default and the injected tuple.
        mapped = self.anchor if self.anchor[1] != 0 else (self.anchor[0], 424242)
        with mock.patch.object(ac, "validated_home", return_value=None) as validated:
            self.assertIsNone(ac._pi_sessions_root_fd(ancestor_uids=mapped))
            validated.assert_called_once_with(os.getuid(), mapped)
        with self._patched_dirs():
            self.assertEqual(
                ac.find_latest_session_for_cwd("pi", self.cwd, ancestor_uids=mapped),
                self.pi_session)
            self.assertEqual(
                ac.extract_pi_task_from_session(
                    self.pi_session, ancestor_uids=mapped)[2],
                "deepseek-v4.1-flash")
            with mock.patch.object(ac, "get_process_open_session", return_value=None), \
                 mock.patch.object(ac, "get_process_start_time", return_value=time.time() - 1):
                self.assertEqual(
                    ac.find_session_for_process(
                        "pi", 500, self.cwd, set(), ancestor_uids=mapped),
                    self.pi_session)

    def test_sticky_tmp_parent_is_trusted_but_plain_writable_is_not(self):
        # A TMPDIR-backed home needs /tmp to be a safe parent; the sticky bit
        # is what makes that safe. A plain 0777 directory stays refused.
        sticky = os.path.join(self.home, "sticky")
        plain = os.path.join(self.home, "plain")
        os.mkdir(sticky, 0o1777)
        os.chmod(sticky, 0o1777)
        os.mkdir(plain, 0o777)
        os.chmod(plain, 0o777)
        self.assertTrue(ac._trusted_dir(sticky, (os.getuid(),)))
        self.assertFalse(ac._trusted_dir(plain, (os.getuid(),)))

    def test_latest_session_is_read_from_the_tool_own_root(self):
        with self._patched_dirs():
            self.assertEqual(ac.find_latest_session_for_cwd("pi", self.cwd), self.pi_session)
            self.assertEqual(ac.find_latest_session_for_cwd("omp", self.cwd), self.omp_session)

    def test_process_session_never_crosses_roots(self):
        with self._patched_dirs(), \
             mock.patch.object(ac, "get_process_open_session", return_value=None), \
             mock.patch.object(ac, "get_process_start_time", return_value=time.time() - 1):
            self.assertEqual(ac.find_session_for_process("pi", 500, self.cwd, set()), self.pi_session)
            self.assertEqual(ac.find_session_for_process("omp", 501, self.cwd, set()), self.omp_session)

    def test_cwd_matches_the_full_encoded_component_not_the_basename(self):
        cwd_a = "/home/alberto/a/work"
        cwd_b = "/home/alberto/b/work"
        path_a = os.path.join(_pi_dir_for(self.pi_dir, cwd_a), "a.jsonl")
        path_b = os.path.join(_pi_dir_for(self.pi_dir, cwd_b), "b.jsonl")
        _write_session(path_a, cwd_a, "modelId", "model-a")
        _write_session(path_b, cwd_b, "modelId", "model-b")
        with self._patched_dirs():
            self.assertEqual(ac.find_latest_session_for_cwd("pi", cwd_b), path_b)
            self.assertEqual(ac.extract_pi_task_from_session(path_b)[2], "model-b")

    def test_symlinked_session_root_is_refused(self):
        real = os.path.join(self.home, "real-sessions")
        shutil.rmtree(self.pi_dir)
        os.makedirs(_pi_dir_for(real, self.cwd))
        _write_session(os.path.join(_pi_dir_for(real, self.cwd), "s.jsonl"),
                       self.cwd, "modelId", "shadow-model")
        os.symlink(real, self.pi_dir)
        session_path = os.path.join(
            self.pi_dir, os.path.basename(_pi_dir_for(real, self.cwd)), "s.jsonl")
        with self._patched_dirs():
            self.assertIsNone(ac.find_latest_session_for_cwd("pi", self.cwd))
            self.assertEqual(ac.extract_pi_task_from_session(session_path)[2], None)

    def test_symlinked_or_writable_session_file_is_refused(self):
        session_dir = _pi_dir_for(self.pi_dir, self.cwd)
        os.makedirs(session_dir, exist_ok=True)
        os.unlink(self.pi_session)
        outside = os.path.join(self.home, "outside.jsonl")
        _write_session(outside, self.cwd, "modelId", "outside-model")
        link = os.path.join(session_dir, "link.jsonl")
        os.symlink(outside, link)
        writable = os.path.join(session_dir, "writable.jsonl")
        _write_session(writable, self.cwd, "modelId", "writable-model")
        os.chmod(writable, 0o666)
        with self._patched_dirs():
            self.assertIsNone(ac.find_latest_session_for_cwd("pi", self.cwd))
            self.assertEqual(ac.extract_pi_task_from_session(link)[2], None)
            self.assertEqual(ac.extract_pi_task_from_session(writable)[2], None)

    def test_a_pi_process_holding_an_omp_fd_does_not_borrow_it(self):
        def cross_tool_fd(pid):
            return self.omp_session if int(pid) == 500 else self.pi_session

        with self._patched_dirs(), \
             mock.patch.object(ac, "get_process_open_session", side_effect=cross_tool_fd), \
             mock.patch.object(ac, "get_process_start_time", return_value=time.time() - 1):
            # The OMP fd is outside the Pi root, so it is refused and the Pi
            # session for this cwd wins instead of the OMP transcript.
            self.assertEqual(ac.find_session_for_process("pi", 500, self.cwd, set()),
                             self.pi_session)
            # Symmetric direction: an OMP process holding a Pi fd must not take it.
            self.assertEqual(ac.find_session_for_process("omp", 501, self.cwd, set()),
                             self.omp_session)
        with self._patched_dirs(), \
             mock.patch.object(ac, "get_process_open_session", return_value=self.omp_session), \
             mock.patch.object(ac, "get_process_start_time", return_value=0):
            # No Pi session to fall back to: refuse rather than take the OMP fd.
            self.assertIsNone(ac.find_session_for_process("pi", 500, self.cwd, set()))

    def test_secret_shaped_model_ids_are_redacted(self):
        secret_session = os.path.join(_pi_dir_for(self.pi_dir, self.cwd), "secret.jsonl")
        _write_session(secret_session, self.cwd, "modelId", "sk-live-abcdefghijklmnop")
        model = ac.extract_pi_task_from_session(secret_session)[2]
        self.assertIsInstance(model, str)
        self.assertIn("REDACTED", model)
        self.assertNotIn("abcdefghijklmnop", model)

    def test_omp_default_is_only_read_when_its_session_has_no_model(self):
        with mock.patch.object(ac, "get_omp_default_model",
                               side_effect=AssertionError("eager default read")):
            self.assertEqual(ac.extract_omp_task_from_session(self.pi_session)[2],
                             "deepseek-v4.1-flash")
            no_model = os.path.join(_pi_dir_for(self.pi_dir, self.cwd), "no-model.jsonl")
            _write_session(no_model, self.cwd)
            with mock.patch.object(ac, "get_omp_default_model", return_value=OMP_DEFAULT):
                self.assertEqual(ac.extract_omp_task_from_session(no_model)[2], OMP_DEFAULT)

    def test_fifo_session_leaf_does_not_block_or_classify(self):
        session_dir = _pi_dir_for(self.pi_dir, self.cwd)
        os.makedirs(session_dir, exist_ok=True)
        os.unlink(self.pi_session)
        fifo = os.path.join(session_dir, "fifo.jsonl")
        os.mkfifo(fifo)
        started = time.monotonic()
        with self._patched_dirs():
            self.assertIsNone(ac.find_latest_session_for_cwd("pi", self.cwd))
            self.assertEqual(ac.extract_pi_task_from_session(fifo)[2], None)
        self.assertLess(time.monotonic() - started, 1.0)

    def test_symlinked_pi_session_is_not_stat_ed_or_listed(self):
        session_dir = _pi_dir_for(self.pi_dir, self.cwd)
        os.makedirs(session_dir, exist_ok=True)
        os.unlink(self.pi_session)
        outside = os.path.join(self.home, "outside.jsonl")
        _write_session(outside, self.cwd, "modelId", "outside-model")
        link = os.path.join(session_dir, "link.jsonl")
        os.symlink(outside, link)
        seen = []
        real_stat = os.stat

        def recorded_stat(path, *args, **kwargs):
            seen.append(os.fspath(path))
            return real_stat(path, *args, **kwargs)

        with self._patched_dirs(), \
             mock.patch.object(ac.os, "stat", side_effect=recorded_stat):
            self.assertEqual(ac._pi_session_candidates(self.cwd), [])
            self.assertIsNone(ac.find_latest_session_for_cwd("pi", self.cwd))
        self.assertNotIn(link, seen)
        self.assertNotIn(outside, seen)

    def test_omp_candidate_glob_does_not_stat_symlink_targets(self):
        os.unlink(self.omp_session)
        session_dir = _encoded_dir(self.omp_dir, "Work")
        outside = os.path.join(self.home, "outside-omp.jsonl")
        _write_session(outside, self.cwd, "model", "outside-model")
        link = os.path.join(session_dir, "link.jsonl")
        os.symlink(outside, link)
        real_getmtime = os.path.getmtime
        stat_calls = []

        def recording_getmtime(path):
            stat_calls.append(os.fspath(path))
            return real_getmtime(path)

        with self._patched_dirs(), \
             mock.patch.object(ac.os.path, "getmtime", side_effect=recording_getmtime):
            self.assertEqual(ac._session_candidates_for_cwd(self.omp_dir, self.cwd), [])
        self.assertNotIn(link, stat_calls)
        self.assertNotIn(outside, stat_calls)

    def test_orca_pi_terminal_reads_the_pi_session_model(self):
        term = {"handle": "h-pi", "connected": True, "title": "Pi",
                "worktreePath": self.cwd, "branch": "main", "lastOutputAt": 1}
        with self._patched_dirs(), \
             mock.patch.object(ac, "read_orca_sessions", return_value=(False, [])), \
             mock.patch.object(ac, "query_orca_terminals", return_value=[term]), \
             mock.patch.object(ac, "find_latest_session_for_cwd", return_value=self.pi_session), \
             mock.patch.object(ac, "get_omp_default_model", return_value=OMP_DEFAULT):
            rows = ac.scan_orca_agents(set())
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(rows[0]["agent"], "pi")
        self.assertEqual(rows[0]["agent_display"], "Pi")
        self.assertEqual(rows[0]["model"], "deepseek-v4.1-flash")
        self.assertNotEqual(rows[0]["model"], OMP_DEFAULT)

    def test_pi_reads_modelId_and_has_no_default_model(self):
        no_model = os.path.join(_pi_dir_for(self.pi_dir, self.cwd), "no-model.jsonl")
        _write_session(no_model, self.cwd)
        with mock.patch.object(ac, "get_omp_default_model", return_value=OMP_DEFAULT):
            self.assertEqual(ac.extract_pi_task_from_session(self.pi_session)[2], "deepseek-v4.1-flash")
            self.assertEqual(ac.extract_pi_task_from_session(no_model)[2], "")
            # OMP keeps its configured default when its own session has none.
            self.assertEqual(ac.extract_omp_task_from_session(no_model)[2], OMP_DEFAULT)


class TestStandalonePiCard(unittest.TestCase):
    """The reported bug: a Foot tab running the mise `pi` binary showed as OMP."""

    CWD = "/home/alberto/Work"

    def setUp(self):
        self.home = _temp_home(self)
        self.anchor = (os.geteuid(), os.stat("/").st_uid)
        home_patch = mock.patch.object(ac, "validated_home", return_value=self.home)
        home_patch.start()
        self.addCleanup(home_patch.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.pi_dir = os.path.join(self.home, ".pi", "agent", "sessions")
        self.omp_dir = os.path.join(self.tmp.name, "omp")
        os.makedirs(self.pi_dir)
        os.makedirs(self.omp_dir)

    def _rows(self, cmd, argv, model_key=None, model="", pi_session=True, omp_session=False):
        cwd = self.CWD
        pi_path = os.path.join(_pi_dir_for(self.pi_dir, cwd), "pi.jsonl")
        omp_path = os.path.join(_encoded_dir(self.omp_dir, "Work"), "omp.jsonl")
        if pi_session:
            _write_session(pi_path, cwd, model_key, model)
        if omp_session:
            # No model: exercises the OMP configured-default path.
            _write_session(omp_path, cwd)
        procs = {
            400: {"pid": 400, "ppid": 1, "cmd": "/usr/bin/foot", "argv": ["/usr/bin/foot"],
                  "cwd": cwd, "state": "S"},
            500: {"pid": 500, "ppid": 400, "cmd": cmd, "argv": argv, "cwd": cwd, "state": "S"},
        }

        def ancestors(pid):
            return [procs[400]] if int(pid) == 500 else []

        clients = [{"address": "0xabc", "class": "foot", "pid": 400,
                    "workspace": {"id": 1, "name": "1"}, "title": "pi"}]
        with mock.patch.multiple(ac, PI_SESSIONS_DIR=self.pi_dir, OMP_SESSIONS_DIR=self.omp_dir), \
             mock.patch.object(ac.glob, "glob",
                               side_effect=lambda pat: [f"/proc/{p}" for p in procs]
                               if pat == "/proc/[0-9]*" else _REAL_GLOB(pat)), \
             mock.patch.object(ac, "get_process_info", side_effect=lambda pid: procs[int(pid)]), \
             mock.patch.object(ac, "get_process_ancestors", side_effect=ancestors), \
             mock.patch.object(ac, "get_hypr_clients", return_value=clients), \
             mock.patch.object(ac, "get_process_open_session", return_value=None), \
             mock.patch.object(ac, "get_process_start_time", return_value=time.time() - 1), \
             mock.patch.object(ac, "_proc_starttime", return_value=1234), \
             mock.patch.object(ac, "get_omp_default_model", return_value=OMP_DEFAULT):
            return ac.scan_standalone_agents([], set(), set())

    def test_mise_pi_path_is_pi_with_its_own_model(self):
        rows = self._rows(MISE_PI, [MISE_PI, "--mode", "rpc"],
                          model_key="modelId", model="deepseek-v4.1-flash")
        pi_rows = [r for r in rows if r["pid"] == 500]
        self.assertEqual(len(pi_rows), 1, rows)
        card = pi_rows[0]
        self.assertEqual(card["agent"], "pi")
        self.assertEqual(card["agent_display"], "Pi")
        self.assertEqual(card["model"], "deepseek-v4.1-flash")
        self.assertNotEqual(card["model"], OMP_DEFAULT)
        self.assertTrue(card["session_path"].startswith(self.pi_dir), card["session_path"])

    def test_pi_headline_uses_the_pi_label(self):
        rows = self._rows(MISE_PI, [MISE_PI], pi_session=False)
        card = next(r for r in rows if r["pid"] == 500)
        self.assertEqual(card["agent_display"], "Pi")
        self.assertEqual(card["title"], "Pi session in Work")

    def test_pi_without_a_session_model_shows_no_model(self):
        rows = self._rows(MISE_PI, [MISE_PI], pi_session=True)
        pi_rows = [r for r in rows if r["pid"] == 500]
        self.assertEqual(len(pi_rows), 1, rows)
        self.assertEqual(pi_rows[0]["agent"], "pi")
        self.assertEqual(pi_rows[0]["model"], "")
        self.assertNotEqual(pi_rows[0]["model"], OMP_DEFAULT)

    def test_standalone_omp_keeps_the_omp_default(self):
        rows = self._rows("/usr/local/bin/omp", ["/usr/local/bin/omp"], pi_session=False,
                          omp_session=True)
        omp_rows = [r for r in rows if r["pid"] == 500]
        self.assertEqual(len(omp_rows), 1, rows)
        card = omp_rows[0]
        self.assertEqual(card["agent"], "omp")
        self.assertEqual(card["agent_display"], "OMP")
        self.assertEqual(card["model"], OMP_DEFAULT)
        self.assertTrue(card["session_path"].startswith(self.omp_dir), card["session_path"])

    def test_pi_never_borrows_an_omp_session_from_the_same_cwd(self):
        rows = self._rows(MISE_PI, [MISE_PI], pi_session=False, omp_session=True)
        pi_rows = [r for r in rows if r["pid"] == 500]
        self.assertEqual(len(pi_rows), 1, rows)
        card = pi_rows[0]
        self.assertEqual(card["agent"], "pi")
        self.assertEqual(card["session_path"], "")
        self.assertEqual(card["model"], "")
        self.assertNotEqual(card["model"], OMP_DEFAULT)


if __name__ == "__main__":
    unittest.main()
