"""Only fake the executor. All handoffs use real files in a temporary git repo."""
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import cycle
import relay


class Flow(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.a = root / ".agents"
        self.a.mkdir()
        (root / ".gitignore").write_text(".agents/\n")
        for args in (["init", "-q"], ["add", ".gitignore"],
                     ["-c", "user.name=local", "-c", "user.email=test@example.invalid",
                      "commit", "-qm", "seed"]):
            subprocess.run(["git", *args], cwd=root, check=True)
        for p in (patch.object(cycle, "HERE", self.a), patch.object(relay, "ROOT", root),
                  patch.object(relay, "BOX", self.a / "handoffs"),
                  patch.object(relay, "idle", return_value=True),
                  patch.object(relay, "invoke", return_value="模拟回执")):
            p.start()
            self.addCleanup(p.stop)
        self.goal = self.a / "next.md"
        self.goal.write_text("验收单个模块", encoding="utf8")

    def test_return_and_accept(self):
        self.assertEqual(cycle.poll(), "START")
        cycle.main(["start"])
        i = cycle.latest()["id"]
        self.assertEqual(cycle.poll(), "REVIEW " + i)
        with self.assertRaises(ValueError):
            cycle.main(["start"])
        (self.a / "verdict.md").write_text("失败", encoding="utf8")
        cycle.main(["decide", i, "REJECTED"])
        self.goal.write_text("修正", encoding="utf8")
        self.assertEqual(cycle.poll(), "SEND " + i)
        cycle.main(["send", i])
        j = cycle.latest()["id"]
        self.assertNotEqual(i, j)
        (self.a / "verdict.md").write_text("复验通过", encoding="utf8")
        cycle.main(["decide", j, "ACCEPTED"])
        self.assertEqual(cycle.poll(), "ACCEPTED " + j)
        self.assertEqual(relay.invoke.call_count, 2)

    def test_idle_stop_and_lock(self):
        relay.idle.return_value = False
        cycle.main(["start"])
        self.assertTrue(self.goal.exists())
        (self.a / "cycle.lock").touch()
        self.assertEqual(cycle.poll(), "WAIT")
        with self.assertRaises(FileExistsError):
            cycle.main(["start"])
        (self.a / "STOP").touch()
        self.assertEqual(cycle.poll(), "STOP")
        with self.assertRaises(RuntimeError):
            cycle.main(["start"])
        relay.invoke.assert_not_called()

    def test_modified_report(self):
        cycle.main(["start"])
        i = cycle.latest()["id"]
        (relay.BOX / i / "REPORT.md").write_text("changed")
        with self.assertRaises(ValueError):
            relay.read(i, quiet=True)

    def test_blocked(self):
        relay.invoke.return_value = "BLOCKED missing dependency"
        cycle.main(["start"])
        i = cycle.latest()["id"]
        self.assertEqual(cycle.poll(), "BLOCKED " + i)
        with self.assertRaises(ValueError):
            cycle.main(["decide", i, "ACCEPTED"])


if __name__ == "__main__":
    unittest.main()
