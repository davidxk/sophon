"""Deterministic part: session discovery (wallfacer, or native scan) and an incremental
full-text index of every session's messages.

Index lives in ~/.cache/sophon/index.db (override with SOPHON_HOME).
Each session file is tracked by (size, mtime, offset); JSONL files are
append-only, so on change we only parse the new bytes.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from typing import Iterator

HOME = os.environ.get("SOPHON_HOME", os.path.expanduser("~/.cache/sophon"))
DB_PATH = os.path.join(HOME, "index.db")
SCHEMA_VERSION = "6"

# Per-role caps (chars) so huge pastes / tool dumps don't dominate the index.
CAP = {"user": 20000, "assistant": 8000, "tool": 1500, "tool_out": 400}
# Lines bigger than this get a cheap prefix check before json parsing.
BIG_LINE = 256 * 1024


# ---------------------------------------------------------------- database

def connect() -> sqlite3.Connection:
    os.makedirs(HOME, exist_ok=True)
    db = sqlite3.connect(DB_PATH)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
        CREATE TABLE IF NOT EXISTS sessions(
            id TEXT PRIMARY KEY, agent TEXT, dir TEXT, title TEXT,
            first_prompt TEXT, project TEXT, branch TEXT, tags TEXT,
            created INTEGER, last_active INTEGER, path TEXT, status TEXT);
        CREATE TABLE IF NOT EXISTS files(
            session_id TEXT PRIMARY KEY, path TEXT, size INTEGER,
            mtime REAL, offset INTEGER, hidden INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS msgs(
            session_id TEXT, seq INTEGER, role TEXT, ts TEXT, text TEXT);
        CREATE INDEX IF NOT EXISTS msgs_sid ON msgs(session_id, seq);
        """
    )
    row = db.execute("SELECT v FROM meta WHERE k='schema'").fetchone()
    if row is None or row[0] != SCHEMA_VERSION:
        db.executescript("DROP TABLE files; DELETE FROM msgs;")
        db.execute("CREATE TABLE files(session_id TEXT PRIMARY KEY, path TEXT, size INTEGER,"
                   " mtime REAL, offset INTEGER, hidden INTEGER DEFAULT 0)")
        db.execute("INSERT OR REPLACE INTO meta VALUES('schema', ?)", (SCHEMA_VERSION,))
        db.commit()
    return db


# ---------------------------------------------------------------- discovery

def _iso_to_epoch(s: str) -> int:
    if not s:
        return 0
    from datetime import datetime
    s = re.sub(r"(\.\d{6})\d+", r"\1", s)  # Go emits nanoseconds
    try:
        return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return 0


BACKEND = os.environ.get("SOPHON_BACKEND", "auto")  # auto | wallfacer | native
last_backend = ""


def _wallfacer() -> list[dict] | None:
    """Session list from wallfacer (claude/codex/cursor/kiro + your titles/tags).
    Returns None if wallfacer is missing or errors out."""
    import shutil
    if not shutil.which("wallfacer"):
        return None
    try:
        subprocess.run(["wallfacer", "sync"], capture_output=True, timeout=120)
        out = subprocess.run(["wallfacer", "list", "--json"], capture_output=True,
                             text=True, timeout=60, check=True).stdout
        rows = json.loads(out or "[]")
    except (subprocess.SubprocessError, OSError, ValueError):
        return None
    sessions = []
    for r in rows or []:
        sessions.append({
            "id": r.get("ID", ""),
            "agent": r.get("AgentType", ""),
            "dir": r.get("Dir", ""),
            "title": r.get("Title") or r.get("AutoTitle") or "",
            "first_prompt": r.get("FirstPrompt", ""),
            "project": r.get("Project", ""),
            "branch": r.get("GitBranch", ""),
            "tags": ",".join(r.get("Tags") or []),
            "created": _iso_to_epoch(r.get("CreatedAt", "")),
            "last_active": _iso_to_epoch(r.get("LastActiveAt", "")),
            "path": r.get("FilePath", ""),
            "status": r.get("Status", ""),
        })
    return [s for s in sessions if s["id"]]


def discover() -> list[dict]:
    """wallfacer if available (unless SOPHON_BACKEND=native), else scan default locations."""
    global last_backend
    if BACKEND != "native":
        rows = _wallfacer()
        if rows is not None:
            last_backend = "wallfacer"
            return rows
        if BACKEND == "wallfacer":
            sys.exit("sophon: SOPHON_BACKEND=wallfacer 但 wallfacer 不可用")
    from . import discover as native
    last_backend = "native"
    return native.discover()


# ---------------------------------------------------------------- extractors
# Each yields (role, ts, text). role in user/assistant/tool/tool_out.

def _clip(role: str, text: str) -> str:
    text = text.strip()
    cap = CAP[role]
    return text if len(text) <= cap else text[:cap] + " …"


def _tool_result_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(c.get("text", "") for c in content
                         if isinstance(c, dict) and c.get("type") == "text")
    return ""


_CLAUDE_INJECTED = re.compile(
    r"\s*(<task-notification>|<local-command-|<system-reminder>|<bash-stdout>|<bash-stderr>|Caveat: The messages below)")


def extract_claude(obj: dict) -> Iterator[tuple]:
    t = obj.get("type")
    if t not in ("user", "assistant") or obj.get("isMeta"):
        return
    ts = obj.get("timestamp", "")
    content = (obj.get("message") or {}).get("content")
    if isinstance(content, str):
        if t == "user":
            # harness-injected turns (task notifications, local command output) aren't the user typing
            yield ("tool_out" if _CLAUDE_INJECTED.match(content) else "user"), ts, content
        return
    if not isinstance(content, list):
        return
    for c in content:
        if not isinstance(c, dict):
            continue
        ct = c.get("type")
        if ct == "text":
            yield ("user" if t == "user" else "assistant"), ts, c.get("text", "")
        elif ct == "tool_use":
            yield "tool", ts, f"[{c.get('name')}] " + json.dumps(c.get("input"), ensure_ascii=False)
        elif ct == "tool_result":
            yield "tool_out", ts, _tool_result_text(c.get("content"))


_CODEX_INJECTED = re.compile(r"\s*(<[a-z_]+>|# AGENTS\.md|<INSTRUCTIONS>)")


def extract_codex(obj: dict) -> Iterator[tuple]:
    t, p = obj.get("type"), obj.get("payload") or {}
    ts = obj.get("timestamp", "")
    pt = p.get("type") if isinstance(p, dict) else None
    if t == "event_msg" and pt == "user_message":
        yield "user", ts, p.get("message", "")
    elif t == "event_msg" and pt == "item_completed":
        item = p.get("item") or {}
        if item.get("type") == "UserMessage":
            for c in item.get("content") or []:
                if isinstance(c, dict) and c.get("type") in ("text", "Text", "input_text"):
                    yield "user", ts, c.get("text", "")
    elif t == "response_item" and pt == "message" and p.get("role") == "user":
        # older format; skip injected context blocks (<environment_context>, AGENTS.md…)
        for c in p.get("content") or []:
            if isinstance(c, dict) and c.get("type") == "input_text":
                txt = c.get("text", "")
                if not _CODEX_INJECTED.match(txt):
                    yield "user", ts, txt
    elif t == "response_item" and pt == "message" and p.get("role") == "assistant":
        for c in p.get("content") or []:
            if isinstance(c, dict) and c.get("type") in ("output_text", "text"):
                yield "assistant", ts, c.get("text", "")
    elif t == "response_item" and pt in ("function_call", "custom_tool_call", "local_shell_call"):
        arg = p.get("arguments") or p.get("input") or p.get("action") or ""
        if not isinstance(arg, str):
            arg = json.dumps(arg, ensure_ascii=False)
        yield "tool", ts, f"[{p.get('name', pt)}] {arg}"
    elif t == "response_item" and pt in ("function_call_output", "custom_tool_call_output"):
        out = p.get("output")
        if isinstance(out, dict):
            out = out.get("content") or out.get("output") or ""
        yield "tool_out", ts, out if isinstance(out, str) else _tool_result_text(out)


# Prefix markers (first bytes of a line) of record kinds worth parsing even
# when the line is huge. Everything else that's huge is tool output / images.
_BIG_KEEP = {
    "claude-code": (b'"type":"user"', b'"type":"assistant"'),
    "codex": (b'"type":"user_message"', b'"type":"message"', b'"type":"UserMessage"'),
}


def iter_jsonl(path: str, offset: int, agent: str, tick=None):
    """Yield (record, pos); last item is (None, final_offset).
    Only complete lines are consumed. tick(bytes_read) is called every ~8MB."""
    extractor = extract_claude if agent == "claude-code" else extract_codex
    keep = _BIG_KEEP.get(agent, ())
    pos = offset
    next_tick = offset + (8 << 20)
    with open(path, "rb") as f:
        f.seek(offset)
        for raw in f:
            if not raw.endswith(b"\n"):
                break  # partial line being written; pick it up next time
            pos += len(raw)
            if tick and pos >= next_tick:
                tick(pos - offset)
                next_tick = pos + (8 << 20)
            if len(raw) > BIG_LINE:
                head = raw[:600]
                if not any(k in head for k in keep):
                    continue
            try:
                obj = json.loads(raw)
            except ValueError:
                continue
            if isinstance(obj, dict):
                for rec in extractor(obj):
                    yield rec, pos
    yield None, pos


_CURSOR_TAG = re.compile(r"<user_query>(.*?)</user_query>", re.S)
# harness-injected "user" turns (mode switches, task notifications, compaction summaries…)
_CURSOR_INJECTED = re.compile(
    r"\s*(<(system_reminder|timestamp|system_notification|summary|cursor_commands|attached_files|"
    r"manually_attached_skills|transcript_location|image_files)>|Briefly inform the user about the task result)")


def cursor_store(path: str) -> str:
    """wallfacer reports a cursor chat's meta.json; the transcript is store.db next to it."""
    return path if path.endswith(".db") else os.path.join(os.path.dirname(path), "store.db")


def extract_cursor_db(path: str) -> Iterator[tuple]:
    """cursor-agent store.db: content-addressed blobs, some are JSON messages
    {role, content}. Best effort - untested against a real install."""
    try:
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    except sqlite3.Error:
        return
    for tbl in tables:
        try:
            cols = [r[1] for r in db.execute(f"PRAGMA table_info('{tbl}')")]
            col = "data" if "data" in cols else ("value" if "value" in cols else None)
            if not col:
                continue
            rows = db.execute(f"SELECT {col} FROM '{tbl}'")
        except sqlite3.Error:
            continue
        for (data,) in rows:
            if isinstance(data, bytes):
                if not data[:1] in (b"{", b"["):
                    continue
                try:
                    data = data.decode("utf-8")
                except UnicodeDecodeError:
                    continue
            if not isinstance(data, str) or not data.startswith(("{", "[")):
                continue
            try:
                obj = json.loads(data)
            except ValueError:
                continue
            if not isinstance(obj, dict) or obj.get("role") not in ("user", "assistant", "tool"):
                continue
            role = obj["role"]
            content = obj.get("content")
            if isinstance(content, str):
                parts = [(role, content)]
            else:
                parts = []
                for c in content or []:
                    if not isinstance(c, dict):
                        continue
                    ct = c.get("type")
                    if ct == "text":
                        parts.append((role, c.get("text", "")))
                    elif ct == "tool-call":
                        parts.append(("tool", f"[{c.get('toolName')}] "
                                      + json.dumps(c.get("args"), ensure_ascii=False)))
                    elif ct == "tool-result":
                        r = c.get("result")
                        parts.append(("tool", r if isinstance(r, str)
                                      else json.dumps(r, ensure_ascii=False)))
            for prole, text in parts:
                if prole == "tool" and role == "assistant":
                    yield "tool", "", text
                    continue
                if role == "user":
                    q = _CURSOR_TAG.findall(text)
                    if q:
                        text = "\n".join(q)
                    elif text.lstrip().startswith("<user_info>"):
                        continue
                    elif _CURSOR_INJECTED.match(text):
                        yield "tool_out", "", text
                        continue
                yield ("tool_out" if role == "tool" else role), "", text
    db.close()


def is_hidden(path: str, agent: str) -> bool:
    """Non-interactive noise: Codex guardian/reviewer sub-threads (have a parent
    thread) and Claude `claude -p` / SDK runs (entrypoint sdk-*)."""
    try:
        with open(path, "rb") as f:
            if agent == "codex":
                p = (json.loads(f.readline() or b"{}").get("payload") or {})
                return bool(p.get("parent_thread_id")) or isinstance(p.get("source"), dict)
            if agent == "claude-code":
                for _, raw in zip(range(200), f):
                    if b'"entrypoint"' not in raw:
                        continue
                    ep = json.loads(raw).get("entrypoint") or ""
                    return ep.startswith("sdk")
    except (OSError, ValueError):
        pass
    return False


# ---------------------------------------------------------------- update

def refresh(db: sqlite3.Connection, progress=None) -> dict:
    """Sync session list + incrementally index changed files."""
    sessions = discover()
    for s in sessions:  # index & watch the transcript, not wallfacer's meta.json
        if s["agent"] == "cursor-agent" and s["path"]:
            s["path"] = cursor_store(s["path"])
            if not s["dir"]:  # wallfacer sometimes has no dir; resume needs it
                from .discover import cursor_workspace
                s["dir"] = cursor_workspace(s["path"])
    db.execute("DELETE FROM sessions")
    db.executemany(
        "INSERT INTO sessions VALUES(:id,:agent,:dir,:title,:first_prompt,:project,"
        ":branch,:tags,:created,:last_active,:path,:status)", sessions)

    known = {r[0]: r[1:] for r in db.execute("SELECT session_id,path,size,mtime,offset FROM files")}
    todo = []
    for s in sessions:
        path = s["path"]
        try:
            st = os.stat(path)
        except OSError:
            continue
        prev = known.get(s["id"])
        if prev and prev[0] == path and prev[1] == st.st_size and prev[2] == st.st_mtime:
            continue
        todo.append((s, st, prev))

    stats = {"sessions": len(sessions), "updated": 0, "messages": 0}
    total_bytes = sum(st.st_size - (prev[3] if prev and prev[0] == s["path"] and st.st_size >= prev[1]
                                    and s["agent"] != "cursor-agent" else 0)
                      for s, st, prev in todo) or 1
    done_bytes = 0
    t0 = time.time()
    for s, st, prev in todo:
        sid, path, agent = s["id"], s["path"], s["agent"]
        incremental = (prev and prev[0] == path and st.st_size >= prev[1]
                       and agent in ("claude-code", "codex"))
        offset = prev[3] if incremental else 0
        if not incremental:
            db.execute("DELETE FROM msgs WHERE session_id=?", (sid,))
        seq = db.execute("SELECT COALESCE(MAX(seq),0) FROM msgs WHERE session_id=?", (sid,)).fetchone()[0]
        batch = []
        seen_user = {r[0][:2000] for r in db.execute(
            "SELECT text FROM msgs WHERE session_id=? AND role='user'", (sid,))}
        new_offset = offset
        if agent in ("claude-code", "codex"):
            tick = (lambda n: progress(done_bytes + n, total_bytes, t0)) if progress else None
            for rec, pos in iter_jsonl(path, offset, agent, tick):
                new_offset = pos
                if rec is None:
                    break
                role, ts, text = rec
                if role == "user":
                    key = text.strip()[:2000]
                    if key in seen_user:
                        continue
                    seen_user.add(key)
                if text and text.strip():
                    seq += 1
                    batch.append((sid, seq, role, ts, _clip(role, text)))
        elif agent == "cursor-agent":
            for role, ts, text in extract_cursor_db(path):
                if text and text.strip():
                    seq += 1
                    batch.append((sid, seq, role, ts, _clip(role, text)))
            new_offset = st.st_size
        # other agents (kiro-cli…): metadata-only search
        db.executemany("INSERT INTO msgs VALUES(?,?,?,?,?)", batch)
        db.execute("INSERT OR REPLACE INTO files VALUES(?,?,?,?,?,?)",
                   (sid, path, st.st_size, st.st_mtime, new_offset, int(is_hidden(path, agent))))
        db.commit()
        done_bytes += st.st_size - offset
        stats["updated"] += 1
        stats["messages"] += len(batch)
        if progress:
            progress(done_bytes, total_bytes, t0)

    # drop index rows for sessions wallfacer no longer lists (deleted/trashed)
    db.execute("DELETE FROM msgs WHERE session_id NOT IN (SELECT id FROM sessions)")
    db.execute("DELETE FROM files WHERE session_id NOT IN (SELECT id FROM sessions)")
    db.commit()
    return stats
