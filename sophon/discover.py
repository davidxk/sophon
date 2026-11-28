"""Native session discovery: used when wallfacer isn't installed (or fails).

Reads each agent's default storage location directly:
  claude-code   ~/.claude/projects/<project>/<session-id>.jsonl
  codex         ~/.codex/sessions/YYYY/MM/DD/rollout-*-<session-id>.jsonl
                (+ ~/.codex/session_index.jsonl for thread names)
  cursor-agent  ~/.cursor/chats/<workspace-hash>/<chat-id>/store.db   (best effort)

Only the head of each file is read for metadata; full text is handled by index.py.
Locations can be overridden with CLAUDE_CONFIG_DIR / CODEX_HOME / CURSOR_HOME.
"""
from __future__ import annotations

import glob
import json
import os
import re
import sqlite3
from datetime import datetime

HEAD_BYTES = 4 << 20   # metadata scan budget per file
HEAD_LINES = 400


def _home(env: str, default: str) -> str:
    return os.path.expanduser(os.environ.get(env) or default)


def _epoch(ts) -> int:
    if not ts:
        return 0
    if isinstance(ts, (int, float)):
        return int(ts / 1000 if ts > 1e12 else ts)
    s = re.sub(r"(\.\d{6})\d+", r"\1", str(ts)).replace("Z", "+00:00")
    try:
        return int(datetime.fromisoformat(s).timestamp())
    except ValueError:
        return 0


def _head(path: str):
    """Yield parsed JSON objects from the first HEAD_LINES / HEAD_BYTES of a JSONL file."""
    read = 0
    with open(path, "rb") as f:
        for i, raw in enumerate(f):
            read += len(raw)
            if i >= HEAD_LINES or read > HEAD_BYTES:
                return
            if len(raw) > 256 * 1024:
                continue
            try:
                obj = json.loads(raw)
            except ValueError:
                continue
            if isinstance(obj, dict):
                yield obj


def _row(**kw) -> dict:
    base = {"id": "", "agent": "", "dir": "", "title": "", "first_prompt": "", "project": "",
            "branch": "", "tags": "", "created": 0, "last_active": 0, "path": "", "status": "active"}
    base.update(kw)
    return base


# ---------------------------------------------------------------- claude

_CLAUDE_SKIP = re.compile(r"\s*(<[a-z-]+>|Caveat: )")


def _claude_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(c.get("text", "") for c in content
                        if isinstance(c, dict) and c.get("type") == "text")
    return ""


def claude_sessions() -> list[dict]:
    root = os.path.join(_home("CLAUDE_CONFIG_DIR", "~/.claude"), "projects")
    out = []
    for path in glob.glob(os.path.join(root, "*", "*.jsonl")):  # top level only: skips subagents/
        sid = os.path.basename(path)[:-6]
        cwd = branch = first = title = ""
        created = 0
        try:
            for o in _head(path):
                cwd = cwd or o.get("cwd") or ""
                branch = branch or o.get("gitBranch") or ""
                created = created or _epoch(o.get("timestamp"))
                if o.get("type") in ("ai-title", "custom-title"):
                    title = o.get("customTitle") or o.get("aiTitle") or title
                elif o.get("type") == "summary" and not title:
                    title = o.get("summary") or ""
                elif o.get("type") == "user" and not first and not o.get("isMeta"):
                    t = _claude_text((o.get("message") or {}).get("content")).strip()
                    if t and not _CLAUDE_SKIP.match(t):
                        first = t
                if cwd and first and title:
                    break
            mtime = int(os.path.getmtime(path))
        except OSError:
            continue
        if not (first or title):
            continue  # empty / snapshot-only file
        out.append(_row(id=sid, agent="claude-code", dir=cwd, branch=branch,
                        title=title or first[:60], first_prompt=first[:500],
                        created=created or mtime, last_active=mtime, path=path))
    return out


# ---------------------------------------------------------------- codex

_CODEX_SKIP = re.compile(r"\s*(<[a-z_]+>|# AGENTS\.md|<INSTRUCTIONS>)")


def codex_sessions() -> list[dict]:
    home = _home("CODEX_HOME", "~/.codex")
    names = {}
    try:
        with open(os.path.join(home, "session_index.jsonl"), encoding="utf-8") as f:
            for line in f:
                try:
                    o = json.loads(line)
                except ValueError:
                    continue
                if o.get("id") and o.get("thread_name"):
                    names[o["id"]] = o["thread_name"]
    except OSError:
        pass
    out = []
    for path in glob.glob(os.path.join(home, "sessions", "**", "*.jsonl"), recursive=True):
        sid = cwd = first = ""
        created = 0
        try:
            for o in _head(path):
                p = o.get("payload") if isinstance(o.get("payload"), dict) else {}
                t, pt = o.get("type"), p.get("type")
                if t == "session_meta":
                    sid = p.get("id") or p.get("session_id") or sid
                    cwd = p.get("cwd") or cwd
                    created = _epoch(p.get("timestamp") or o.get("timestamp"))
                elif not first and t == "event_msg" and pt == "user_message":
                    first = p.get("message") or ""
                elif not first and t == "event_msg" and pt == "item_completed":
                    item = p.get("item") or {}
                    if item.get("type") == "UserMessage":
                        first = " ".join(c.get("text", "") for c in item.get("content") or []
                                         if isinstance(c, dict))
                elif not first and t == "response_item" and pt == "message" and p.get("role") == "user":
                    for c in p.get("content") or []:
                        txt = c.get("text", "") if isinstance(c, dict) else ""
                        if txt and not _CODEX_SKIP.match(txt):
                            first = txt
                            break
                if sid and first:
                    break
            mtime = int(os.path.getmtime(path))
        except OSError:
            continue
        if not sid:
            m = re.search(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$", path)
            sid = m.group(1) if m else ""
        if not sid:
            continue
        first = first.strip()
        out.append(_row(id=sid, agent="codex", dir=cwd, title=names.get(sid) or first[:60],
                        first_prompt=first[:500], created=created or mtime,
                        last_active=mtime, path=path))
    return out


# ---------------------------------------------------------------- cursor-agent

_WS_PATH = re.compile(r"Workspace Path:\s*([^<\"\\\r\n]+)")
_QUERY = re.compile(r"<user_query>(.*?)</user_query>", re.S)


def _cursor_meta(db: sqlite3.Connection) -> dict:
    """meta table holds JSON (sometimes hex-encoded) with name / createdAt."""
    out = {}
    try:
        for _, v in db.execute("SELECT key, value FROM meta"):
            if isinstance(v, bytes):
                v = v.decode("utf-8", "ignore")
            for cand in (v, bytes.fromhex(v).decode("utf-8", "ignore") if re.fullmatch(r"[0-9a-fA-F]+", v or "") else ""):
                try:
                    o = json.loads(cand)
                except (ValueError, TypeError):
                    continue
                if isinstance(o, dict):
                    out.update(o)
    except sqlite3.Error:
        pass
    return out


def _cursor_scan(db: sqlite3.Connection, want_first: bool = True) -> tuple[str, str]:
    """(workspace dir, first user query) from the user turns in a store.db."""
    cwd = first = ""
    for (data,) in db.execute("SELECT data FROM blobs"):
        if isinstance(data, bytes):
            if data[:1] != b"{":
                continue
            data = data.decode("utf-8", "ignore")
        if '"user"' not in data:
            continue
        m = None if cwd else _WS_PATH.search(data)
        if m:
            cwd = m.group(1).strip()
        if want_first and not first:
            m = _QUERY.search(data)
            if m:
                first = m.group(1).strip()
        if cwd and (first or not want_first):
            break
    return cwd, first


def cursor_workspace(path: str) -> str:
    """Workspace dir recorded in a cursor-agent store.db ("" if none)."""
    try:
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            return _cursor_scan(db, want_first=False)[0]
        finally:
            db.close()
    except sqlite3.Error:
        return ""


def cursor_sessions() -> list[dict]:
    root = os.path.join(_home("CURSOR_HOME", "~/.cursor"), "chats")
    out = []
    for path in glob.glob(os.path.join(root, "*", "*", "store.db")):
        sid = os.path.basename(os.path.dirname(path))
        try:
            db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            meta = _cursor_meta(db)
            cwd, first = _cursor_scan(db)
            db.close()
            mtime = int(os.path.getmtime(path))
        except (sqlite3.Error, OSError):
            continue
        out.append(_row(id=meta.get("agentId") or sid, agent="cursor-agent", dir=cwd,
                        title=meta.get("name") or first[:60], first_prompt=first[:500],
                        created=_epoch(meta.get("createdAt")) or mtime, last_active=mtime, path=path))
    return out


def discover() -> list[dict]:
    rows = []
    for fn in (claude_sessions, codex_sessions, cursor_sessions):
        try:
            rows += fn()
        except Exception:  # one broken store shouldn't kill the search
            continue
    return rows
