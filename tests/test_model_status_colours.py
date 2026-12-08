#!/usr/bin/env python3
"""Status colours: separated states, readable contrast, on every installed theme.

Model.js now solves the completed colour from the theme instead of hard-coding a
grey, and the previous round proved why the assertion has to live in the suite:
`muted` and idle's old `Qt.darker(foreground, 1.8)` resolved two states to
within three hex steps on the active theme, at 3.19:1. The node side asserts a
CIE76 dE floor between completed and idle, a 4.5:1 floor for the completed
colour against the resolved background, and that idle *is* the undimmed
foreground — per theme, never against an assumed background.

The theme list is the machine's own: the shell's Color.qml defaults plus every
`colors.toml` under the installed theme roots. A run that finds no themes fails
rather than passing on nothing.
"""

import os
import shutil
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class ModelStatusColours(unittest.TestCase):
    def test_status_colours_separate_and_readable(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is required to run the Model.js status-colour assertions")
        proc = subprocess.run(
            [node, os.path.join(ROOT, "tests", "model_status_contrast_test.js")],
            capture_output=True, text=True,
        )
        # Loud on failure: the node side prints the per-theme table, then every
        # failing theme with its numbers. Keep that in the assertion message so a
        # red run says which theme and which measurement, not just "exit 1".
        self.assertEqual(
            proc.returncode, 0,
            msg="status colour floors violated\n" + proc.stdout + proc.stderr,
        )
        self.assertIn("status colours separate and readable", proc.stdout)


if __name__ == "__main__":
    unittest.main()
