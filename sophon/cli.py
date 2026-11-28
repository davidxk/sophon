"""sophon - find a past Claude Code / Codex / Cursor chat by description and jump into it.

Pipeline (only step 2 and 4 use an LLM):
  1. sync     wallfacer sync + incremental full-text index        (script)
  2. plan     description -> synonyms / paths / time / dir hints  (claude -p haiku)
  3. search   substring + regex scoring over full text            (script)
  4. rerank   top candidates + evidence -> ordered picks + reason (claude -p sonnet)
  5. choose   numbered list, user picks                           (script)
  6. resume   cd <dir> && <agent resume cmd>                      (script)
"""
from __future__ import annotations

import argparse
import os
import re
import shlex
import shutil
import sys
import time
import unicodedata
from datetime import datetime

from . import __version__, index, llm, search

TTY = sys.stdout.isatty()


def c(code: str, s: str) -> str:
    return f"\033[{code}m{s}\033[0m" if TTY else s


DIM, BOLD, CYAN, GREEN, YELLOW, RED, MAG = "2", "1", "36", "32", "33", "31", "35"
AGENT_COLOR = {"claude-code": "38;5;173", "codex": "38;5;75", "cursor-agent": "38;5;250"}
AGENT_SHORT = {"claude-code": "claude", "codex": "codex", "cursor-agent": "cursor"}


def info(msg: str) -> None:
    sys.stderr.write(c(DIM, msg) + "\n")


# ------------------------------------------------------------------ display utils

def dwidth(s: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in s)


def trunc(s: str, w: int) -> str:
    s = re.sub(r"\s+", " ", (s or "").replace("\ufffd", "")).strip()
    out, n = [], 0
    for ch in s:
        cw = 2 if unicodedata.east_asian_width(ch) in "WF" else 1
        if n + cw > w - 1:
            out.append("…")
            return "".join(out)
        out.append(ch)
        n += cw
    return "".join(out)


def tilde(p: str) -> str:
    h = os.path.expanduser("~")
    return "~" + p[len(h):] if p and p.startswith(h) else (p or "?")


def ago(ts: int) -> str:
    if not ts:
        return "?"
    d = time.time() - ts
    if d < 3600:
        return f"{int(d // 60)}分钟前"
    if d < 86400:
        return f"{int(d // 3600)}小时前"
    if d < 86400 * 30:
        return f"{int(d // 86400)}天前"
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


def fmt_day(ts: int) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else "?"


# ------------------------------------------------------------------ steps

def sync(db, quiet: bool) -> None:
    t0 = time.time()
    shown = [False]

    last = [0.0]

    def progress(done, total, start):
        now = time.time()
        if not sys.stderr.isatty() or now - start < 0.8 or now - last[0] < 0.1:
            return
        last[0] = now
        shown[0] = True
        sys.stderr.write(f"\r{c(DIM, f'  建索引 {done / total * 100:5.1f}%')}")
        sys.stderr.flush()

    st = index.refresh(db, progress)
    if shown[0]:
        sys.stderr.write("\r" + " " * 30 + "\r")
    if not quiet:
        info(f"· 索引 {st['sessions']} 个会话（来源 {index.last_backend}，更新 {st['updated']}，"
             f"{time.time() - t0:.1f}s）")


def known_dirs(db) -> list[tuple[str, int]]:
    return db.execute("SELECT dir, COUNT(*) FROM sessions GROUP BY dir ORDER BY 2 DESC").fetchall()


_LITERAL = re.compile(r"[\"“'‘「`](.+?)[\"”'’」`]|([A-Za-z0-9_./~-]{3,})")


_NOT_LITERAL = {"claude", "codex", "cursor", "cursor-agent", "agent", "chat", "session",
                "the", "and", "with", "那个", "之前"}


def add_literals(plan: dict, query: str) -> dict:
    """Safety net: identifiers / quoted strings the user typed are always searched."""
    have = {t.lower() for cc in plan.get("concepts") or [] for t in cc.get("terms") or []}
    have |= _NOT_LITERAL
    for m in _LITERAL.finditer(query):
        lit = (m.group(1) or m.group(2)).strip()
        if lit and lit.lower() not in have and not lit.isdigit():
            plan.setdefault("concepts", []).append({"terms": [lit], "weight": 2})
            have.add(lit.lower())
    return plan


def describe_plan(plan: dict) -> str:
    parts = ["/".join(cc["terms"][:4]) for cc in plan.get("concepts") or []]
    parts += [f"/{r}/" for r in plan.get("regex") or []]
    extra = []
    if plan.get("dir_hints"):
        extra.append("目录≈" + ",".join(plan["dir_hints"]))
    if plan.get("agents"):
        extra.append("工具=" + ",".join(plan["agents"]))
    if plan.get("after") or plan.get("before"):
        extra.append(f"时间 {plan.get('after') or '…'} ~ {plan.get('before') or '…'}")
    return " · ".join(parts) + (("  [" + "; ".join(extra) + "]") if extra else "")


def excluded(args) -> tuple:
    """Don't return the session we're being called from (it contains the query itself)."""
    ids = list(args.exclude or [])
    for env in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID"):
        if os.environ.get(env):
            ids.append(os.environ[env])
    return tuple(ids)


def find(db, query: str, args) -> tuple[list[dict], dict]:
    plan = None
    if not args.no_llm:
        info("· 理解描述…")
        try:
            plan = llm.plan(query, known_dirs(db))
        except llm.LLMError as e:
            info(f"  ! LLM 生成搜索词失败，改用关键词：{e}")
    if plan is None:
        plan = search.keyword_plan(query)
    plan["concepts"] = [cc for cc in plan.get("concepts") or []
                        if {t.lower() for t in cc.get("terms") or []} - _NOT_LITERAL]
    plan = add_literals(plan, query)
    if args.agent:
        plan["agents"] = [args.agent]
    info("· 搜索词: " + describe_plan(plan))

    cands = search.score(db, plan, limit=args.n, include_hidden=args.all, exclude=excluded(args))
    for cd in cands:
        cd["snips"] = search.snippets(db, cd["id"], plan)
        cd["prompts"] = search.user_prompts(db, cd["id"])
        cd["created_s"], cd["last_s"] = fmt_day(cd["created"]), fmt_day(cd["last_active"])
        cd["reason"], cd["conf"] = "", None
    if not cands or args.fast or args.no_llm:
        return cands, plan

    info(f"· 让 Claude 从 {len(cands)} 个候选里挑…")
    try:
        picks = llm.rerank(query, cands)
    except llm.LLMError as e:
        info(f"  ! 重排失败，按关键词得分排序：{e}")
        return cands, plan
    chosen, seen = [], set()
    for p in picks:
        cd = cands[p["n"] - 1]
        if cd["id"] in seen:
            continue
        seen.add(cd["id"])
        cd["reason"], cd["conf"] = p.get("reason", ""), p.get("confidence")
        chosen.append(cd)
    rest = [cd for cd in cands if cd["id"] not in seen]
    for cd in rest:
        cd["rest"] = True
    return chosen + rest, plan


def render(cands: list[dict], show_all: bool) -> list[dict]:
    cols = shutil.get_terminal_size((100, 20)).columns
    shown = [cd for cd in cands if show_all or not cd.get("rest")]
    if not shown:  # LLM rejected everything: still show keyword hits
        shown = cands
        print(c(YELLOW, "  Claude 认为没有明确匹配；以下是关键词命中："))
    for i, cd in enumerate(shown, 1):
        ag = "{:<6}".format(AGENT_SHORT.get(cd["agent"], cd["agent"]))
        when = ago(cd["last_active"])
        when += " " * max(0, 10 - dwidth(when))
        head = " ".join([c(BOLD, "{:>2}.".format(i)), c(AGENT_COLOR.get(cd["agent"], "0"), ag),
                         c(DIM, when), c(CYAN, tilde(cd["dir"]))])
        if cd.get("conf") is not None:
            head += c(DIM, f"  {cd['conf']}%")
        print(head)
        print("    " + c(BOLD, trunc(cd["title"] or cd["first_prompt"] or "(无标题)", cols - 6)))
        if cd.get("reason"):
            print("    " + c(GREEN, "→ " + trunc(cd["reason"], cols - 8)))
        for s in cd["snips"][:2 if cd.get("reason") else 1]:
            print("    " + c(DIM, trunc(s, cols - 6)))
    hidden = len(cands) - len(shown)
    if hidden > 0:
        print(c(DIM, f"  （另有 {hidden} 个关键词命中被 Claude 排除，输入 a 显示）"))
    return shown


def detail(db, cd: dict) -> None:
    print(c(BOLD, f"\n{cd['title'] or '(无标题)'}"))
    print(f"  工具   {cd['agent']}    id {cd['id']}")
    print(f"  目录   {cd['dir']}" + (f"   分支 {cd['branch']}" if cd.get("branch") else ""))
    print(f"  时间   {cd['created_s']} → {cd['last_s']}")
    print(f"  文件   {cd['path']}")
    if cd.get("matched"):
        print(f"  命中   {' · '.join(cd['matched'])}  (score {cd['score']})")
    print(c(BOLD, "  用户消息:"))
    rows = [r[0] for r in db.execute(
        "SELECT text FROM msgs WHERE session_id=? AND role='user' ORDER BY seq", (cd["id"],))]
    for t in rows[:12]:
        print("   - " + trunc(t, 150))
    if len(rows) > 12:
        print(c(DIM, f"   … 共 {len(rows)} 条"))
    if cd["snips"]:
        print(c(BOLD, "  命中片段:"))
        for s in cd["snips"]:
            print("   " + c(DIM, trunc(s, 200)))
    print()


# ------------------------------------------------------------------ resume

def resume_cmd(cd: dict) -> list[str]:
    a, sid = cd["agent"], cd["id"]
    if a == "claude-code":
        return ["claude", "--resume", sid]
    if a == "codex":
        return ["codex", "resume", sid]
    if a == "cursor-agent":
        exe = "cursor-agent" if shutil.which("cursor-agent") or not shutil.which("agent") else "agent"
        return [exe, "--resume", sid]
    return ["wallfacer", "resume", sid]  # kiro-cli etc. (only discovered via wallfacer)


def resume_line(cd: dict, back: bool) -> tuple[str, str, list[str]]:
    """Shell line for the jump. back=True runs it in a subshell so the caller's
    cwd is untouched when the agent exits; otherwise the cd sticks."""
    argv = resume_cmd(cd)
    d = cd["dir"]
    if not d or not os.path.isdir(d):
        print(c(RED, f"目录不存在：{d or '(未知)'}，将在当前目录启动"))
        d = os.getcwd()
    line = f"cd {shlex.quote(d)} && {' '.join(shlex.quote(x) for x in argv)}"
    return (f"({line})" if back else line), d, argv


def launch(cd: dict, back: bool) -> None:
    line, d, argv = resume_line(cd, back)
    cmd_file = os.environ.get("SOPHON_CMD_FILE")
    note = "退出后回到当前目录" if back or not cmd_file else "退出后留在工作目录"
    print(c(MAG, "→ " + line) + c(DIM, f"   （{note}）"))
    if cmd_file:  # shell wrapper evals it in the user's own shell
        with open(cmd_file, "w") as f:
            f.write(line + "\n")
        sys.exit(0)
    if not back:
        info("  提示：要退出后留在工作目录，需要 shell 集成（source shell/sophon.bash）")
    if not shutil.which(argv[0]):
        sys.exit(f"sophon: 找不到命令 {argv[0]}")
    os.chdir(d)
    os.execvp(argv[0], argv)


# ------------------------------------------------------------------ agent mode

def as_json(cands: list[dict]) -> list[dict]:
    out = []
    for cd in cands:
        argv = resume_cmd(cd)
        out.append({
            "id": cd["id"], "agent": cd["agent"], "dir": cd["dir"], "title": (cd["title"] or "").replace("\ufffd", ""),
            "created": cd["created_s"], "last_active": cd["last_s"],
            "picked": not cd.get("rest"), "confidence": cd.get("conf"), "reason": cd.get("reason") or "",
            "matched": cd.get("matched", []), "score": cd.get("score"),
            "prompts": cd["prompts"], "evidence": cd["snips"],
            "resume": f"cd {shlex.quote(cd['dir'] or '.')} && {' '.join(shlex.quote(x) for x in argv)}",
            "transcript_file": cd["path"],
        })
    return out


def resolve(db, ref: str):
    rows = db.execute("SELECT id, agent, dir, title, created, last_active, path FROM sessions "
                      "WHERE id LIKE ? ORDER BY last_active DESC", (ref + "%",)).fetchall()
    if len(rows) != 1:
        sys.exit(f"sophon: '{ref}' 匹配到 {len(rows)} 个会话" + ("，请给更长的 id 前缀" if rows else ""))
    return rows[0]


def dump(db, ref: str, tools: bool) -> None:
    """Print a session's indexed text (user + assistant, optionally tool calls), seq-numbered."""
    sid, agent, d, title, created, last, path = resolve(db, ref)
    print(f"# {title or '(无标题)'}\nid: {sid}\nagent: {agent}\ndir: {d}\n"
          f"time: {fmt_day(created)} -> {fmt_day(last)}\nfile: {path}\n")
    roles = ("user", "assistant", "tool") if tools else ("user", "assistant")
    q = "SELECT seq, role, text FROM msgs WHERE session_id=? AND role IN (%s) ORDER BY seq" % \
        ",".join("?" * len(roles))
    for seq, role, text in db.execute(q, (sid, *roles)):
        if role == "tool":
            text = re.sub(r"\s+", " ", text)[:300]
        print(f"--- [{seq}] {role}\n{text}\n")


# ------------------------------------------------------------------ main loop

HELP = "编号=进入 · v编号=详情 · a=显示全部 · 直接输入=换个描述重新搜 · q=退出"


def ask(prompt: str) -> str:
    try:
        return input(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        print()
        sys.exit(130)


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(prog="sophon", description="用自然语言找到并切换到过去的 Claude/Codex/Cursor 会话")
    ap.add_argument("query", nargs="*", help="会话描述（不填则交互输入）")
    ap.add_argument("-V", "--version", action="version", version=f"sophon {__version__}")
    ap.add_argument("--no-llm", action="store_true", help="不调用 Claude，按空格分词做关键词搜索")
    ap.add_argument("--fast", action="store_true", help="跳过 Claude 重排（只用一次 haiku）")
    ap.add_argument("--agent", help="只看某个工具：claude-code / codex / cursor-agent")
    ap.add_argument("--all", action="store_true", help="包括 claude -p 脚本会话和 Codex 审核子会话")
    ap.add_argument("-n", type=int, default=15, help="候选数（默认 15）")
    ap.add_argument("--reindex", action="store_true", help="清空并重建全文索引")
    ap.add_argument("--print", dest="print_only", action="store_true", help="只打印命令，不启动")
    ap.add_argument("--after", choices=("stay", "back"),
                    help="agent 退出后：stay=留在会话目录（需 shell 集成）/ back=回到当前目录。"
                         "默认取环境变量 SOPHON_AFTER，未设置则为 stay")
    ap.add_argument("--json", action="store_true", help="非交互：输出候选 JSON（给 agent / 脚本用）")
    ap.add_argument("--dump", metavar="ID", help="输出某个会话的索引文本（id 前缀即可）")
    ap.add_argument("--tools", action="store_true", help="配合 --dump：也输出工具调用")
    ap.add_argument("--exclude", action="append", metavar="ID", help="排除某个会话 id（可重复）")
    args = ap.parse_args(argv)

    try:
        import readline  # noqa: F401  (line editing for input())
    except ImportError:
        pass

    if args.reindex and os.path.exists(index.DB_PATH):
        os.remove(index.DB_PATH)
    db = index.connect()
    sync(db, quiet=args.json or bool(args.dump))

    if args.dump:
        dump(db, args.dump, args.tools)
        return
    query = " ".join(args.query).strip()
    if args.json:
        if not query:
            sys.exit("sophon: --json 需要会话描述")
        cands, plan = find(db, query, args)
        import json
        print(json.dumps({"query": query, "plan": plan, "candidates": as_json(cands)},
                         ensure_ascii=False, indent=1))
        return
    # only the interactive jump uses it; a bad value mustn't break --json / the skill
    after = args.after or os.environ.get("SOPHON_AFTER", "stay").strip().lower()
    if after not in ("stay", "back"):
        sys.exit(f"sophon: SOPHON_AFTER 只能是 stay 或 back，当前是 {after!r}")
    back = after == "back"
    while True:
        if not query:
            query = ask(c(BOLD, "要找哪个会话？ ") )
            if not query or query.lower() in ("q", "quit", "exit"):
                return
        cands, _ = find(db, query, args)
        if not cands:
            print(c(YELLOW, "没找到匹配的会话。换个说法试试（具体的文件名、命令、报错信息最有效）。"))
            query = ""
            continue
        show_all = False
        shown = render(cands, show_all)
        while True:
            a = ask(c(DIM, HELP) + "\n" + c(BOLD, "> "))
            if not a:
                continue
            if a.lower() in ("q", "quit", "exit"):
                return
            if a.lower() == "a":
                show_all = True
                shown = render(cands, True)
                continue
            m = re.fullmatch(r"[vV]\s*(\d+)", a)
            if m and 1 <= int(m.group(1)) <= len(shown):
                detail(db, shown[int(m.group(1)) - 1])
                continue
            if a.isdigit():
                k = int(a)
                if 1 <= k <= len(shown):
                    if args.print_only:
                        print(resume_line(shown[k - 1], back)[0])
                        return
                    launch(shown[k - 1], back)
                print(c(RED, f"没有第 {k} 项"))
                continue
            query = a  # anything else = new description
            break


if __name__ == "__main__":
    main()
