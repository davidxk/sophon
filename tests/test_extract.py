"""Unit tests for the deterministic extractors. Run: python3 -m unittest discover tests"""
import json, os, sqlite3, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from sophon import index, search


def recs(gen):
    return [(r, t) for r, _, t in gen]


class ClaudeTest(unittest.TestCase):
    def test_messages(self):
        self.assertEqual(recs(index.extract_claude(
            {"type": "user", "message": {"content": "找一下 ledger csv"}})), [("user", "找一下 ledger csv")])
        got = recs(index.extract_claude({"type": "assistant", "message": {"content": [
            {"type": "thinking", "thinking": "secret"},
            {"type": "text", "text": "好的"},
            {"type": "tool_use", "name": "Bash", "input": {"command": "rg ledger"}}]}}))
        self.assertEqual(got[0], ("assistant", "好的"))
        self.assertEqual(got[1][0], "tool")
        self.assertIn("rg ledger", got[1][1])
        self.assertEqual(len(got), 2)  # thinking dropped

    def test_injected_and_meta(self):
        self.assertEqual(recs(index.extract_claude(
            {"type": "user", "message": {"content": "<task-notification> done"}}))[0][0], "tool_out")
        self.assertEqual(recs(index.extract_claude(
            {"type": "user", "isMeta": True, "message": {"content": "x"}})), [])


class CodexTest(unittest.TestCase):
    def test_user_sources(self):
        ic = {"type": "event_msg", "payload": {"type": "item_completed", "item": {
            "type": "UserMessage", "content": [{"type": "text", "text": "翻译一下"}]}}}
        self.assertEqual(recs(index.extract_codex(ic)), [("user", "翻译一下")])
        env = {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [
            {"type": "input_text", "text": "<environment_context>\n<cwd>/x</cwd>"}]}}
        self.assertEqual(recs(index.extract_codex(env)), [])

    def test_jsonl_partial_and_big_lines(self):
        with tempfile.NamedTemporaryFile("wb", suffix=".jsonl", delete=False) as f:
            big = json.dumps({"type": "response_item", "payload": {
                "type": "function_call_output", "output": "x" * (index.BIG_LINE + 10)}})
            f.write((json.dumps({"type": "event_msg", "payload": {"type": "user_message", "message": "hi"}})
                     + "\n" + big + "\n").encode())
            f.write(b'{"type":"event_msg","payload":{"type":"user_mes')  # partial line
            path = f.name
        out = list(index.iter_jsonl(path, 0, "codex"))
        self.assertEqual([r for r, _ in out if r], [("user", "", "hi")])
        end = out[-1][1]
        self.assertLess(end, os.path.getsize(path))  # partial line not consumed
        os.unlink(path)


class CursorTest(unittest.TestCase):
    def test_store_db(self):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "store.db")
        db = sqlite3.connect(p)
        db.execute("CREATE TABLE blobs(id TEXT PRIMARY KEY, data BLOB)")
        db.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT)")
        rows = [
            {"role": "system", "content": "You are..."},
            {"role": "user", "content": "<user_info>os</user_info>"},
            {"role": "user", "content": [{"type": "text", "text": "<user_query>\n修一下登录 bug\n</user_query>"}]},
            {"role": "assistant", "content": [{"type": "text", "text": "看了 auth.ts"}]},
        ]
        for i, r in enumerate(rows):
            db.execute("INSERT INTO blobs VALUES(?,?)", (str(i), json.dumps(r).encode()))
        db.execute("INSERT INTO blobs VALUES('bin', ?)", (b"\x0a\x03abc",))
        db.commit(); db.close()
        got = recs(index.extract_cursor_db(p))
        self.assertEqual(got, [("user", "\n修一下登录 bug\n"), ("assistant", "看了 auth.ts")])

    def test_store_db_tools_and_injected(self):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "store.db")
        db = sqlite3.connect(p)
        db.execute("CREATE TABLE blobs(id TEXT PRIMARY KEY, data BLOB)")
        rows = [
            {"role": "user", "content": "<system_reminder>mode switched</system_reminder>"},
            {"role": "assistant", "content": [
                {"type": "text", "text": "先看看"},
                {"type": "tool-call", "toolName": "Shell", "args": {"command": "rg login"}}]},
            {"role": "tool", "content": [{"type": "tool-result", "result": {"out": "auth.ts:3"}}]},
        ]
        for i, r in enumerate(rows):
            db.execute("INSERT INTO blobs VALUES(?,?)", (str(i), json.dumps(r).encode()))
        db.commit(); db.close()
        got = recs(index.extract_cursor_db(p))
        self.assertEqual([r for r, _ in got], ["tool_out", "assistant", "tool", "tool_out"])
        self.assertIn("rg login", got[2][1])
        self.assertIn("auth.ts:3", got[3][1])

    def test_cursor_workspace(self):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "store.db")
        db = sqlite3.connect(p)
        db.execute("CREATE TABLE blobs(id TEXT PRIMARY KEY, data BLOB)")
        db.execute("INSERT INTO blobs VALUES(?,?)", ("0", json.dumps(
            {"role": "user", "content": "<user_info>Workspace Path: /w/app\n</user_info>"}).encode()))
        db.commit(); db.close()
        from sophon import discover
        self.assertEqual(discover.cursor_workspace(p), "/w/app")
        self.assertEqual(discover.cursor_workspace(os.path.join(d, "missing.db")), "")

    def test_cursor_store_path(self):
        self.assertEqual(index.cursor_store("/c/chats/h/id/meta.json"), "/c/chats/h/id/store.db")
        self.assertEqual(index.cursor_store("/c/chats/h/id/store.db"), "/c/chats/h/id/store.db")


class SearchTest(unittest.TestCase):
    def test_scoring_prefers_user_hits_and_coverage(self):
        os.environ["SOPHON_HOME"] = tempfile.mkdtemp()
        db = sqlite3.connect(":memory:")
        db.executescript("""
          CREATE TABLE sessions(id,agent,dir,title,first_prompt,project,branch,tags,created,last_active,path,status);
          CREATE TABLE files(session_id,path,size,mtime,offset,hidden);
          CREATE TABLE msgs(session_id,seq,role,ts,text);""")
        for sid in "abc":
            db.execute("INSERT INTO sessions VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                       (sid, "claude-code", "/r/" + sid, "", "", "", "", "", 0, 0, "", "active"))
        db.executemany("INSERT INTO msgs VALUES(?,?,?,?,?)", [
            ("a", 1, "user", "", "Ledger CSV 解析报错"),
            ("b", 1, "tool_out", "", "ledger"),
            ("c", 1, "user", "", "csv only")])
        db.execute("INSERT INTO files VALUES('c','',0,0,0,1)")  # hidden
        res = search.score(db, {"concepts": [{"terms": ["ledger"], "weight": 3},
                                             {"terms": ["csv"], "weight": 1}]})
        self.assertEqual([r["id"] for r in res], ["a", "b"])


if __name__ == "__main__":
    unittest.main()
