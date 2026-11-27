"""Native discovery against synthetic agent stores. Run: python3 -m unittest discover tests"""
import json, os, sqlite3, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sophon import discover


def jsonl(path, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")


class NativeDiscoveryTest(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        for k, v in {"CLAUDE_CONFIG_DIR": "claude", "CODEX_HOME": "codex", "CURSOR_HOME": "cursor"}.items():
            os.environ[k] = os.path.join(self.root, v)

    def test_claude(self):
        p = os.path.join(self.root, "claude/projects/-w-proj/aaaa-1111.jsonl")
        jsonl(p, [
            {"type": "permission-mode", "permissionMode": "auto"},
            {"type": "user", "isMeta": True, "cwd": "/w/proj", "message": {"content": "<local-command-caveat>"}},
            {"type": "user", "cwd": "/w/proj", "gitBranch": "main", "timestamp": "2026-01-02T03:04:05Z",
             "message": {"content": "parse the ledger csv"}},
            {"type": "ai-title", "aiTitle": "Ledger CSV parsing"},
        ])
        jsonl(os.path.join(self.root, "claude/projects/-w-proj/aaaa-1111/subagents/agent-x.jsonl"),
              [{"type": "user", "message": {"content": "sub"}}])
        (s,) = discover.claude_sessions()
        self.assertEqual((s["id"], s["dir"], s["branch"], s["title"], s["first_prompt"]),
                         ("aaaa-1111", "/w/proj", "main", "Ledger CSV parsing", "parse the ledger csv"))

    def test_codex(self):
        sid = "0190aaaa-bbbb-7ccc-8ddd-eeeeffff0000"
        jsonl(os.path.join(self.root, f"codex/sessions/2026/10/30/rollout-2026-01-01T00-00-00-{sid}.jsonl"), [
            {"type": "session_meta", "payload": {"id": sid, "cwd": "/w/img", "timestamp": "2026-10-30T23:33:54Z"}},
            {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [
                {"type": "input_text", "text": "<environment_context>…"}]}},
            {"type": "event_msg", "payload": {"type": "item_completed", "item": {
                "type": "UserMessage", "content": [{"type": "text", "text": "crop images to 2:3"}]}}},
        ])
        jsonl(os.path.join(self.root, "codex/session_index.jsonl"), [{"id": sid, "thread_name": "2:3 crop"}])
        (s,) = discover.codex_sessions()
        self.assertEqual((s["id"], s["dir"], s["title"], s["first_prompt"]),
                         (sid, "/w/img", "2:3 crop", "crop images to 2:3"))

    def test_cursor(self):
        d = os.path.join(self.root, "cursor/chats/abcdef/chat-42")
        os.makedirs(d)
        db = sqlite3.connect(os.path.join(d, "store.db"))
        db.execute("CREATE TABLE blobs(id TEXT, data BLOB)")
        db.execute("CREATE TABLE meta(key TEXT, value TEXT)")
        db.execute("INSERT INTO meta VALUES('0', ?)", (json.dumps({"agentId": "chat-42", "name": "Login bug"}).encode().hex(),))
        db.execute("INSERT INTO blobs VALUES('1', ?)", (json.dumps({"role": "user", "content": [{"type": "text",
                   "text": "<user_info>Workspace Path: /w/web</user_info><user_query>fix login</user_query>"}]}).encode(),))
        db.commit(); db.close()
        (s,) = discover.cursor_sessions()
        self.assertEqual((s["id"], s["dir"], s["title"], s["first_prompt"]),
                         ("chat-42", "/w/web", "Login bug", "fix login"))

    def test_missing_stores_are_fine(self):
        self.assertEqual(discover.discover(), [])


if __name__ == "__main__":
    unittest.main()
