"""Resume command construction. Run: python3 -m unittest discover tests"""
import os, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sophon import cli


class ResumeLineTest(unittest.TestCase):
    def test_stay_and_back(self):
        d = tempfile.mkdtemp(prefix="my dir ")
        cd = {"agent": "claude-code", "id": "abc", "dir": d}
        stay, _, _ = cli.resume_line(cd, back=False)
        back, _, _ = cli.resume_line(cd, back=True)
        self.assertEqual(stay, f"cd '{d}' && claude --resume abc")
        self.assertEqual(back, f"({stay})")  # subshell: caller's cwd untouched

    def test_agents(self):
        self.assertEqual(cli.resume_cmd({"agent": "codex", "id": "x"}), ["codex", "resume", "x"])
        self.assertEqual(cli.resume_cmd({"agent": "kiro-cli", "id": "x"}), ["wallfacer", "resume", "x"])


if __name__ == "__main__":
    unittest.main()
