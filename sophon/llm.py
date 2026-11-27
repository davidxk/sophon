"""The only non-deterministic part: two small `claude -p` calls.

1. plan():   natural-language query -> search plan (synonyms, CN/EN variants,
             paths, regex, time range, dir/agent hints). Runs on haiku.
2. rerank(): top candidates with evidence snippets -> ordered ids + reason.

Both calls run with no tools, no MCP, no settings and no session persistence,
so they don't pollute the history we're searching.
"""
from __future__ import annotations

import json
import os
import subprocess
from datetime import date

PLAN_MODEL = os.environ.get("SOPHON_PLAN_MODEL", "haiku")
RERANK_MODEL = os.environ.get("SOPHON_RERANK_MODEL", "sonnet")

PLAN_SCHEMA = {
    "type": "object",
    "properties": {
        "concepts": {"type": "array", "items": {"type": "object", "properties": {
            "terms": {"type": "array", "items": {"type": "string"}},
            "weight": {"type": "integer", "minimum": 1, "maximum": 3}},
            "required": ["terms", "weight"]}},
        "regex": {"type": "array", "items": {"type": "string"}},
        "dir_hints": {"type": "array", "items": {"type": "string"}},
        "agents": {"type": "array", "items": {"type": "string"}},
        "after": {"type": ["string", "null"]},
        "before": {"type": ["string", "null"]},
    },
    "required": ["concepts"],
}

RERANK_SCHEMA = {
    "type": "object",
    "properties": {"results": {"type": "array", "items": {"type": "object", "properties": {
        "n": {"type": "integer"},
        "confidence": {"type": "integer", "minimum": 0, "maximum": 100},
        "reason": {"type": "string"}},
        "required": ["n", "confidence", "reason"]}}},
    "required": ["results"],
}

PLAN_PROMPT = """You turn a user's fuzzy description of a past coding-agent chat into a search plan.
The search engine does case-insensitive SUBSTRING matching over the chats' full text
(user prompts, assistant replies, tool commands incl. file paths), mixed Chinese/English.

Today is {today}. Agents: claude-code, codex, cursor-agent.
Known working directories (count of sessions):
{dirs}

User's description: {query}

Return:
- concepts: 2-6 distinct ideas from the description. For each, `terms` = synonyms /
  translations / spellings that would literally appear in the chat text (Chinese AND English,
  identifiers, file names, CLI names; 2+ chars; avoid generic words like "问题", "code", "fix").
  weight 3 = distinctive core idea, 1 = weak/generic.
- regex: optional Python regexes for patterns like numbers/ratios ("2\\s*[:：]\\s*3"). Usually empty.
- dir_hints: substrings of directories above that the description points to (only if implied).
- agents: only if the user names a tool ("codex 里", "用 claude 的时候").
- after/before: ISO dates only if the user implies time ("上周", "10月"); otherwise null.
"""

RERANK_PROMPT = """The user is looking for one past coding-agent chat session.
User's description: {query}
Today is {today}.

Candidates (found by keyword search; evidence = text fragments around keyword hits):
{cands}

Pick the candidates that plausibly ARE the session described (not merely related).
Order best first. confidence 0-100. reason: <= 25 Chinese characters on why it matches
(cite concrete evidence). Omit clearly wrong candidates. Return n = candidate number.
"""


class LLMError(RuntimeError):
    pass


def _call(prompt: str, schema: dict, model: str, timeout: int = 90) -> dict:
    cmd = ["claude", "-p", "--model", model, "--no-session-persistence",
           "--output-format", "json", "--tools", "", "--strict-mcp-config",
           "--setting-sources", "", "--json-schema", json.dumps(schema)]
    try:
        p = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=timeout,
                           cwd=os.path.expanduser("~"))
    except FileNotFoundError:
        raise LLMError("找不到 claude 命令")
    except subprocess.TimeoutExpired:
        raise LLMError(f"claude -p 超时（{timeout}s）")
    try:
        out = json.loads(p.stdout)
    except ValueError:
        raise LLMError((p.stderr or p.stdout or "no output").strip()[:300])
    if out.get("is_error"):
        raise LLMError(str(out.get("result"))[:300])
    so = out.get("structured_output")
    if so is None:
        try:
            so = json.loads(out.get("result") or "")
        except ValueError:
            raise LLMError("模型没有返回结构化结果")
    return so


def plan(query: str, dirs: list[tuple[str, int]]) -> dict:
    d = "\n".join(f"  {p} ({n})" for p, n in dirs[:60]) or "  (none)"
    return _call(PLAN_PROMPT.format(today=date.today().isoformat(), dirs=d, query=query),
                 PLAN_SCHEMA, PLAN_MODEL)


def rerank(query: str, cands: list[dict]) -> list[dict]:
    blocks = []
    for i, c in enumerate(cands, 1):
        lines = [f"#{i} agent={c['agent']} dir={c['dir']} created={c['created_s']} "
                 f"last_active={c['last_s']}",
                 f"   title: {c['title'][:120]}"]
        lines += [f"   prompt: {p}" for p in c["prompts"][:4]]
        lines += [f"   evidence: {s}" for s in c["snips"][:4]]
        blocks.append("\n".join(lines))
    res = _call(RERANK_PROMPT.format(query=query, today=date.today().isoformat(),
                                     cands="\n\n".join(blocks)), RERANK_SCHEMA, RERANK_MODEL, 120)
    return [r for r in res.get("results") or [] if 1 <= int(r.get("n", 0)) <= len(cands)]
