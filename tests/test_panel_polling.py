"""The panel polls faster when the user is looking and slows down when idle.

Panel.qml has no QML test harness, so these lock the three interval branches
that matter: popup open (2 s), agents active with the popup closed (5 s), and
everything idle with the popup closed (15 s floor, never a bare 3 s when the
default refreshIntervalSec is 3).
"""

import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TestPanelPolling(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(os.path.join(ROOT, "Panel.qml"), encoding="utf-8") as f:
            cls.qml = f.read()

    def _poll_interval_block(self):
        start = self.qml.index("// Periodic status poll")
        end = self.qml.index("onTriggered: root.fetchStatus()", start)
        return self.qml[start:end]

    def test_popup_open_stays_fast(self):
        self.assertIn("if (root.opened) return 2000", self._poll_interval_block())

    def test_active_agents_poll_at_5s(self):
        block = self._poll_interval_block()
        self.assertIn(
            "if (root.summary.working > 0 || root.summary.waiting > 0) return 5000",
            block,
        )

    def test_idle_closed_popup_has_15s_floor(self):
        block = self._poll_interval_block()
        self.assertIn(
            "return Math.max(15000, root.refreshIntervalSec * 1000)", block
        )
        self.assertNotIn("Math.max(3000", block)


if __name__ == "__main__":
    unittest.main()
