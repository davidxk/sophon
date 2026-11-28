---
name: sophon
description: Find a past Claude Code / Codex / Cursor CLI conversation on this machine from a fuzzy description, read what was said in it, or give the user the command to resume it. Use when the user refers to an earlier chat or session ("之前那个聊天", "上次我们讨论过的…", "find the session where we…", "what did we decide last time about…", "继续那个会话") or asks you to look up something from their agent history.
---

# sophon: search past agent sessions

`sophon` is a local CLI that indexes the full text of Claude Code, Codex and Cursor CLI sessions. Do not grep `~/.claude` or `~/.codex` by hand; use it.

## 1. Find candidates

Write one description that keeps the user's own distinctive words. Include file names, commands, error text, project or directory names and a rough time if they gave one. Chinese and English both work; mixing them is fine.

```bash
sophon --json "<description>"
```

Never run bare `sophon` (it is interactive). The call takes about 10 s (two small Claude calls). Add `--fast` to skip the rerank step (about 4 s), or `--no-llm` for a plain keyword search with no model calls.

The output is JSON: `{"query", "plan", "candidates": [...]}`. Each candidate has:

- `id`, `agent`, `dir`, `title`, `created`, `last_active`
- `picked`: false means the reranker judged it not to be the described session
- `confidence` (0-100) and `reason`, from the reranker
- `prompts`: the user's first and last prompts
- `evidence`: text around the search hits
- `resume`: a ready-to-run `cd <dir> && <agent> resume <id>` command
- `transcript_file`: the raw transcript on disk

The session you are running in is excluded automatically.

If nothing fits, retry once or twice with different concrete terms, such as an identifier, a path or a likely phrase. Other options: `--agent codex|claude-code|cursor-agent`, `--all` (includes `claude -p` / SDK runs and Codex sub-threads), `-n 25`.

## 2. Read a session

```bash
sophon --dump <id-or-prefix>            # user + assistant messages, numbered
sophon --dump <id-or-prefix> --tools    # also tool calls (truncated)
```

Pipe it through `grep -n`, `sed -n` or `head` instead of reading huge sessions whole. Prefer `--dump` over opening `transcript_file`: transcripts can be gigabytes of tool output and images.

## 3. Report back / resume

- Show the user the best one to three matches: title, tool, directory, last active, and why each matches, citing evidence.
- You cannot switch the user's terminal into another session. If they want to continue one, give them the `resume` command to run, or tell them they can run `sophon` themselves to pick interactively.
- If the user only wanted information from the old chat, answer from `--dump` output and name the session you used.
