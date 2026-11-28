# sophon

**Find a past coding-agent chat by describing it, then jump straight back in.**

`sophon` searches the full text of your local **Claude Code**, **Codex CLI**, and **Cursor CLI** sessions. You describe the chat in your own words, in any language, pick a match from the list, and it runs `cd <that dir> && claude --resume <id>` (or the Codex / Cursor equivalent).

```
$ sophon
要找哪个会话？ the one where we fixed the CSV importer choking on BOM headers
· 索引 142 个会话（来源 native，更新 3，0.1s）
· 理解描述…
· 搜索词: BOM/utf-8-sig/﻿ · CSV/importer/csv.DictReader · header/表头  [目录≈ledger]
· 让 Claude 从 15 个候选里挑…
 1. claude 3天前      ~/code/ledger  94%
    Fix CSV import header parsing
    → 用户报 BOM 导致首列名不匹配，改用 utf-8-sig
    [user] the importer drops the first column on files exported from the bank…
 2. codex  2周前      ~/code/ledger  31%
    Add Fidelity CSV support
    → 同一导入器，但主题是新增券商格式
编号=进入 · v编号=详情 · a=显示全部 · 直接输入=换个描述重新搜 · q=退出
> 1
→ cd /Users/you/code/ledger && claude --resume 4f0c2a1e-…
```

## Why

Agent chats pile up across projects and tools. You usually remember *what* the chat was about ("the 2:3 crop where the person got smaller"), not its title, date, or directory. Asking an agent to dig through `~/.claude` or `~/.codex` works, but it's slow and it improvises each time.

sophon turns that search into a fixed pipeline. Scripts do every deterministic step. Claude is called only twice: to turn your description into search terms, and to judge the evidence.

## How it works

| # | step | done by |
|---|---|---|
| 1 | **Sync**: list sessions and incrementally index their full text into SQLite. Each JSONL file is parsed from the last byte offset seen, so re-runs take ~0.1 s. | script |
| 2 | **Plan**: turn the description into groups of synonyms (mixed CJK/English), identifiers, file names, regexes, a time range, and directory/tool hints. | `claude -p` (haiku), JSON schema |
| 3 | **Search**: substring and regex match over user prompts, assistant replies, tool calls (commands, paths) and the head of tool output. Scoring weighs term rarity, where the hit is (your own words > replies > tool calls > tool output), how many concepts match, and the hints. | script |
| 4 | **Rerank**: show the top 15 candidates with evidence snippets; get back ordered picks, a confidence and a one-line reason. | `claude -p` (sonnet), JSON schema |
| 5 | **Choose**: pick a number, `v N` for details, or type a new description to search again. | script |
| 6 | **Resume**: `claude --resume`, `codex resume`, or `cursor-agent --resume`, in the session's original directory. | script |

Notes on the details:

- Both LLM calls run with `--no-session-persistence --tools "" --strict-mcp-config --setting-sources ""`. They have no tools and leave no new sessions in the history you're searching.
- Identifiers and quoted strings you type (`main.py`, `"2:3"`, `wallfacer`) are always searched, even if the model leaves them out of its plan.
- Some sessions are hidden by default: Codex guardian/reviewer sub-threads, and Claude Code runs started by `claude -p` / the SDK (usually scripts). Use `--all` to include them.
- Huge transcripts are fine. Lines with big tool output or embedded images are skipped by checking their first bytes, before any JSON parsing. A 2.6 GB history indexes in about 8 s the first time.

## Session discovery: wallfacer or native

If [**wallfacer**](https://github.com/pradipta/wallfacer) is installed, sophon gets the session list from it (`wallfacer sync`, then `wallfacer list --json`). You get everything wallfacer knows: Claude Code, Codex, Cursor CLI, Kiro CLI, plus the titles, tags and projects you set there.

Without wallfacer, sophon reads each tool's default storage location directly:

| agent | location (override) |
|---|---|
| Claude Code | `~/.claude/projects/*/*.jsonl` (`CLAUDE_CONFIG_DIR`) |
| Codex CLI | `~/.codex/sessions/**/*.jsonl` + `session_index.jsonl` (`CODEX_HOME`) |
| Cursor CLI | `~/.cursor/chats/*/*/store.db` (`CURSOR_HOME`), best effort |

Force one source with `SOPHON_BACKEND=wallfacer|native`. The default is `auto`.

## Install

Requirements: Python ≥ 3.9 (standard library only) and the [`claude`](https://docs.claude.com/en/docs/claude-code) CLI, logged in. Optionally `codex`, `cursor-agent` and `wallfacer`.

```bash
git clone https://github.com/davidxk/sophon.git
cd sophon && ./install.sh          # bin/sophon -> ~/.local/bin, skill -> ~/.claude/skills & ~/.codex/skills
```

or

```bash
pipx install git+https://github.com/davidxk/sophon.git
```

**Recommended: shell integration.** Without it, sophon `exec`s the agent in the session's directory, and when the agent exits you're back where you started. With it, the jump runs in your own shell, literally `cd <dir> && claude --resume <id>`. You stay in that directory afterwards, and the command lands in your history.

```bash
# bash: ~/.bashrc or ~/.bash_profile   ·   zsh: ~/.zshrc
source /path/to/sophon/shell/sophon.bash
```

### Where you end up afterwards

With shell integration you choose what happens when the agent exits:

| `SOPHON_AFTER` | runs | after exit |
|---|---|---|
| `stay` (default) | `cd <dir> && claude --resume <id>` | you're in the session's directory |
| `back` | `(cd <dir> && claude --resume <id>)` | you're back where you ran sophon |

Set it once in `~/.bash_profile` / `~/.zshrc` (`export SOPHON_AFTER=back`), or for a single run with `--after back`. Without shell integration it is always `back`.

## Use it from your agent

`install.sh` also links a [skill](skills/sophon/SKILL.md) into `~/.claude/skills/` and `~/.codex/skills/`. When you mention an earlier chat, for example "上次我们讨论的那个方案是什么", the agent uses the skill to run sophon non-interactively. It finds the session, reads it, and answers, or it hands you the resume command:

```bash
sophon --json "description"      # candidates as JSON: reason, confidence, evidence, resume command
sophon --dump <id-prefix>        # the session's user/assistant messages, numbered (--tools adds tool calls)
```

The calling session is excluded from results automatically (`CLAUDE_CODE_SESSION_ID`), so it doesn't find itself.

## Usage

```
sophon [description]     ask interactively if omitted
  --fast                 skip the rerank call (one haiku call, ~3-4 s total)
  --no-llm               plain keyword search, split on whitespace
  --agent codex          only one tool (claude-code / codex / cursor-agent)
  --all                  include claude -p / SDK runs and Codex sub-threads
  -n 20                  number of candidates (default 15)
  --reindex              rebuild the index from scratch
  --print                print the cd && resume command instead of running it
  --after stay|back      after the agent exits: stay in its dir / return here (default: $SOPHON_AFTER or stay)
  --json                 non-interactive: print candidates as JSON
  --dump ID              print a session's indexed text (--tools to include tool calls)
  --exclude ID           drop a session from results (repeatable)
```

| env | default |
|---|---|
| `SOPHON_PLAN_MODEL` | `haiku` |
| `SOPHON_RERANK_MODEL` | `sonnet` |
| `SOPHON_HOME` (index location) | `~/.cache/sophon` |
| `SOPHON_BACKEND` | `auto` |
| `SOPHON_AFTER` | `stay` (or `back`) |

A full search takes about 8–12 s, almost all of it the two model calls. Each search costs a fraction of a cent on haiku; the sonnet rerank adds a little more.

## Privacy

Everything is indexed locally in `~/.cache/sophon/index.db`. The only data that leaves your machine goes to Claude through your own `claude` CLI: your description, a list of your working-directory paths (for the plan step), and for the top candidates their titles, a few prompts and short snippets around the hits (for the rerank step). `--no-llm` sends nothing.

## Limitations

- Cursor **CLI** (`cursor-agent`) only. Cursor IDE chats aren't supported, because the editor has no command to open a specific chat. The `store.db` parser was written from the documented format and tested against synthetic data, not a real install yet. Issues welcome.
- The interface text is in Chinese. The search itself works in any language.

## Development

```bash
python3 -m unittest discover tests
```

## Credits

The name and the idea owe a lot to [**wallfacer**](https://github.com/pradipta/wallfacer), a terminal session manager that indexes coding-agent sessions and lets you name, tag, search and resume them. wallfacer answers "show me my sessions". sophon adds "find the one I'm describing": it searches full text and lets an LLM do the matching. When wallfacer is installed, sophon uses it as its session source.

In *The Three-Body Problem*, the Wallfacers hide their plans inside their own heads, and the **sophons** are the all-seeing particles that watch everything. This sophon only watches your agent transcripts, and it's on your side.

## License

MIT
