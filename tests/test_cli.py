"""Resume command construction. Run: python3 -m unittest discover tests"""
import json, os, subprocess, sys, tempfile, unittest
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


class AfterEnvTest(unittest.TestCase):
    def run_sophon(self, *args):
        h = tempfile.mkdtemp()
        env = dict(os.environ, SOPHON_AFTER="bogus", SOPHON_BACKEND="native", SOPHON_HOME=h,
                   CLAUDE_CONFIG_DIR=h, CODEX_HOME=h, CURSOR_HOME=h)
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        return subprocess.run([sys.executable, os.path.join(root, "bin", "sophon"), *args],
                              env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL)

    def test_bad_after_does_not_break_json(self):
        p = self.run_sophon("--no-llm", "--json", "anything")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["candidates"], [])

    def test_bad_after_rejected_interactively(self):
        p = self.run_sophon("--no-llm", "anything")
        self.assertIn("SOPHON_AFTER", p.stderr)


if __name__ == "__main__":
    unittest.main()
