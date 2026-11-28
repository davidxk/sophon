"""Deterministic retrieval: score sessions against a search plan.

A plan (from the LLM, or built from raw keywords with --no-llm) looks like:
  {"concepts": [{"terms": ["ledger", "账本"], "weight": 3}, ...],
   "regex": ["2\\s*[:：]\\s*3"],
   "dir_hints": ["ledger"], "agents": ["codex"],
   "after": "2026-11-01", "before": null}

Every term is a case-insensitive substring match over the full-text index
(user / assistant / tool-call text) plus session metadata. Concepts are
OR-groups of synonyms; a session's score rewards hitting many distinct
concepts, rare concepts, and hits in the user's own messages.
"""
from __future__ import annotations

import math
import re
import sqlite3
from datetime import datetime

ROLE_W = {"meta": 4.0, "user": 3.0, "assistant": 1.0, "tool": 0.6, "tool_out": 0.3}


def _like(term: str) -> str:
    return "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _date(s) -> int | None:
    if not s:
        return None
    try:
        return int(datetime.fromisoformat(str(s)[:10]).timestamp())
    except ValueError:
        return None


def _term_hits(db: sqlite3.Connection, term: str) -> dict[str, dict[str, int]]:
    """session_id -> {role: hit_count} for one substring term."""
    hits: dict[str, dict[str, int]] = {}
    pat = _like(term)
    for sid, role, n in db.execute(
            "SELECT session_id, role, COUNT(*) FROM msgs WHERE text LIKE ? ESCAPE '\\' "
            "GROUP BY session_id, role", (pat,)):
        hits.setdefault(sid, {})[role] = n
    for (sid,) in db.execute(
            "SELECT id FROM sessions WHERE title LIKE ?1 ESCAPE '\\' OR first_prompt LIKE ?1 ESCAPE '\\' "
            "OR dir LIKE ?1 ESCAPE '\\' OR project LIKE ?1 ESCAPE '\\' OR tags LIKE ?1 ESCAPE '\\'", (pat,)):
        hits.setdefault(sid, {})["meta"] = 1
    return hits


def _regex_hits(db: sqlite3.Connection, rx: re.Pattern) -> dict[str, dict[str, int]]:
    hits: dict[str, dict[str, int]] = {}
    for sid, role, text in db.execute("SELECT session_id, role, text FROM msgs"):
        if rx.search(text):
            d = hits.setdefault(sid, {})
            d[role] = d.get(role, 0) + 1
    for sid, title, fp in db.execute("SELECT id, title, first_prompt FROM sessions"):
        if rx.search(title or "") or rx.search(fp or ""):
            hits.setdefault(sid, {})["meta"] = 1
    return hits


def _compile(patterns) -> list[re.Pattern]:
    out = []
    for p in patterns or []:
        try:
            out.append(re.compile(p, re.I))
        except re.error:
            pass
    return out


def score(db: sqlite3.Connection, plan: dict, limit: int = 15, include_hidden: bool = False,
          exclude: tuple = ()) -> list[dict]:
    where = "" if include_hidden else " WHERE id NOT IN (SELECT session_id FROM files WHERE hidden=1)"
    sessions = {r[0]: dict(zip(
        ("id", "agent", "dir", "title", "first_prompt", "project", "branch", "tags",
         "created", "last_active", "path", "status"), r))
        for r in db.execute("SELECT * FROM sessions" + where)}
    for x in exclude:
        sessions.pop(x, None)
    n = max(len(sessions), 1)

    concepts = []  # list of (label, weight, {sid: {role: n}})
    for c in plan.get("concepts") or []:
        terms = [t.strip() for t in c.get("terms") or [] if t and t.strip()]
        if not terms:
            continue
        merged: dict[str, dict[str, int]] = {}
        for t in terms:
            for sid, roles in _term_hits(db, t).items():
                m = merged.setdefault(sid, {})
                for role, k in roles.items():
                    m[role] = max(m.get(role, 0), k)
        concepts.append(("/".join(terms[:3]), float(c.get("weight") or 1), merged))
    for rx in _compile(plan.get("regex")):
        concepts.append((f"/{rx.pattern}/", 2.0, _regex_hits(db, rx)))

    dir_hints = [d.lower() for d in plan.get("dir_hints") or [] if d]
    agents = [a.lower() for a in plan.get("agents") or [] if a]
    after, before = _date(plan.get("after")), _date(plan.get("before"))
    if before:
        before += 86400

    results = []
    for sid, s in sessions.items():
        total, matched = 0.0, []
        for label, w, hits in concepts:
            roles = hits.get(sid)
            if not roles:
                continue
            df = len(hits)
            idf = math.log(1 + n / df)
            strength = sum(ROLE_W.get(r, 0.5) * math.log1p(k) for r, k in roles.items())
            total += w * idf * (1 + math.log1p(strength))
            matched.append(label)
        if concepts and not matched:
            continue
        coverage = len(matched) / len(concepts) if concepts else 1.0
        total *= 0.4 + 0.6 * coverage ** 2
        if not concepts:
            total = 1.0
        if dir_hints and any(h in (s["dir"] or "").lower() or h in (s["project"] or "").lower()
                             for h in dir_hints):
            total *= 1.6
        if agents:
            total *= 1.8 if any(a in s["agent"].lower() for a in agents) else 0.5
        if after or before:
            lo, hi = s["created"] or s["last_active"], s["last_active"] or s["created"]
            inside = (not after or hi >= after) and (not before or lo <= before)
            total *= 1.0 if inside else 0.35
        results.append({**s, "score": round(total, 3), "matched": matched})

    results.sort(key=lambda r: (r["score"], r["last_active"]), reverse=True)
    if not concepts:  # no terms at all: newest first
        results.sort(key=lambda r: r["last_active"], reverse=True)
    return results[:limit]


def snippets(db: sqlite3.Connection, sid: str, plan: dict, k: int = 4, width: int = 90) -> list[str]:
    """Short context windows around hits, user messages first."""
    terms = [t for c in plan.get("concepts") or [] for t in c.get("terms") or [] if t]
    pats = [re.compile(re.escape(t), re.I) for t in sorted(set(terms), key=len, reverse=True)]
    pats += _compile(plan.get("regex"))
    if not pats:
        return []
    out, seen_terms = [], set()
    rows = db.execute(
        "SELECT role, text FROM msgs WHERE session_id=? ORDER BY "
        "CASE role WHEN 'user' THEN 0 WHEN 'assistant' THEN 1 WHEN 'tool' THEN 2 ELSE 3 END, seq",
        (sid,))
    for role, text in rows:
        for p in pats:
            m = p.search(text)
            if not m or p.pattern in seen_terms:
                continue
            seen_terms.add(p.pattern)
            a, b = max(0, m.start() - width), min(len(text), m.end() + width)
            frag = re.sub(r"\s+", " ", text[a:b]).strip()
            out.append(f"[{role}] {'…' if a else ''}{frag}{'…' if b < len(text) else ''}")
            break
        if len(out) >= k:
            break
    return out


def user_prompts(db: sqlite3.Connection, sid: str, k: int = 4, width: int = 160) -> list[str]:
    """First few + last user prompts, for the reranker and detail view."""
    rows = [r[0] for r in db.execute(
        "SELECT text FROM msgs WHERE session_id=? AND role='user' ORDER BY seq", (sid,))]
    pick = rows[:k] + (rows[-1:] if len(rows) > k else [])
    return [re.sub(r"\s+", " ", t)[:width] for t in pick]


def keyword_plan(query: str) -> dict:
    """Fallback plan without LLM: each whitespace token is its own concept."""
    toks = [t for t in re.split(r"[\s,，。、;；]+", query) if t]
    return {"concepts": [{"terms": [t], "weight": 1} for t in toks]}
