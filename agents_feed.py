#!/usr/bin/env python3
"""What every Claude Code session, codex and agy run on this PC is doing, and the
repos they work in. Standard library only; Windows, macOS and Linux.

    agents_feed.py           one JSON object per line, until killed
    agents_feed.py --once    one object, for a look from the terminal

agents.py serves the same objects to the page. While streaming (not on
Windows), a line on stdin steers it: `pause` stops every tick, `resume` ticks at
once.

Sources, every one read fail-soft (a missing one empties its section):
- <the Claude desktop app's data>/claude-code-sessions/*/*/*.json  its session
  records: title, cwd, last activity. Kept after a session ends, so they are
  the "recently ended" rows too. desk_dirs() has the folder for each system.
- ~/.claude/sessions/<pid>.json  one per RUNNING Claude Code process, desktop
  or terminal, with `status` busy/idle/waiting. A dead pid's file is stale.
- ~/.claude/projects/<slug>/<sid>.jsonl  transcripts: the last tool call, the
  tokens. Read incrementally from a remembered offset.
- <sid>/subagents/agent-<id>.meta.json  each subagent's type and task.
- the process list, for codex and agy.
- git and gh, for the repos those sessions and runs are in: open PRs and
  issues, and GitHub Actions runs -- the default branch's (the repo's `ci`)
  and recent pushed branches' (a session's `ci` when its branch has no PR).
  A red run's failing job names come from `gh run view`, once per run id.
- ~/.local/state/hypr/claude-activity.json  optional: a second source for
  "waiting on you", if a Claude Code hook of yours writes it.
- ~/.cache/claude-usage-widget/usage.json  optional: the plan gauges, if some
  other program keeps them there. This script never asks the API itself.

`graph` is the same picture as links, laid out for the page's map: repo →
session → subagent or codex/agy run, session → the session it started
(`spawnedFrom`), session → the session it sent a message (SendMessage), and
session → each open PR it owns (`prs`: the one on its branch, and any PR
URL it wrote, in any repo, looked up with gh for state and CI). Rows are in node
heights; the page only scales them.

🔴 Tokens are counted ONCE PER message.id: Claude Code writes one transcript
record per content block and repeats the message's usage on each, so summing
records counts a three-block reply three times.
"""
from __future__ import annotations

import datetime as dt
import glob
import json
import os
import re
import select
import subprocess
import sys
import threading
import time
from pathlib import Path

WINDOWS = os.name == "nt"
MAC = sys.platform == "darwin"
HOME = Path.home()
LIVE = HOME / ".claude/sessions"
PROJECTS = HOME / ".claude/projects"
STATE = Path(os.environ.get("XDG_STATE_HOME") or HOME / ".local/state")
ACTIVITY = STATE / "hypr/claude-activity.json"
USAGE = Path(os.environ.get("XDG_CACHE_HOME") or HOME / ".cache") / "claude-usage-widget/usage.json"



def desk_dirs() -> list[Path]:
    """Where the Claude desktop app keeps its session records."""
    if MAC:
        roots = [HOME / "Library/Application Support/Claude"]
    elif WINDOWS:
        roots = [Path(os.environ.get("APPDATA") or HOME / "AppData/Roaming") / "Claude"]
        # The packaged (MSIX) install: Windows moves its writes to %APPDATA%
        # into the package's own folder.
        local = Path(os.environ.get("LOCALAPPDATA") or HOME / "AppData/Local")
        roots += [Path(p) for p in glob.glob(str(local / "Packages/Claude_*/LocalCache/Roaming/Claude"))]
    else:
        roots = [Path(os.environ.get("XDG_CONFIG_HOME") or HOME / ".config") / "Claude"]
    return [r / "claude-code-sessions" for r in roots]


TICK_S = 2            # sessions, transcripts, processes
PS_WINDOWS_S = 10     # the process list on Windows, where asking takes a PowerShell
GIT_S = 10            # git status of each repo and worktree
GH_S = 120            # gh issues and PRs: the API is the slow, rate-limited one
HEARTBEAT_S = 30
RECENT_H = 6          # an ended session idle longer than this is not listed
HOOK_FRESH_S = 600    # a hook state older than this says nothing about now
SUBAGENT_S = 30       # a subagent transcript written this recently is at work
OFFLOAD = ("codex", "agy")
AGENT_KEEP_S = 600    # a finished subagent stays on the map this long
AGENT_MAX = 5         # subagents drawn per session; the rest are a count
PEER_S = 600          # a SendMessage this recent is a link on the map
PR_URL = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)")
PR_KEEP = 6           # PR URLs remembered per transcript, newest
PR_MAX = 4            # open PRs shown per session
RUNS_N = 40           # recent Actions runs read per repo, for branch CI
FAILED_MAX = 3        # failing check or job names kept per PR or run
FAIL_WORDS = ("FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE")
PASS_WORDS = ("SUCCESS", "NEUTRAL", "SKIPPED")


def run(argv: list[str], cwd: str | None = None, timeout: float = 5) -> str | None:
    try:
        p = subprocess.run(argv, cwd=cwd, capture_output=True,
                           encoding="utf-8", errors="replace",
                           timeout=timeout, stdin=subprocess.DEVNULL,
                           # Or a console window flashes up for every git and gh.
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.TimeoutExpired):
        return None
    return p.stdout if p.returncode == 0 else None


def read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def slug(cwd: str) -> str:
    """Claude Code's transcript folder name for a cwd."""
    return re.sub(r"[^A-Za-z0-9]", "-", cwd)


def base(path: str) -> str:
    """A path's last part, with either system's separators."""
    return path.replace("\\", "/").rstrip("/").split("/")[-1]


TEMP = re.compile(r"(?:/private)?/tmp(?:/|$)|(?:/private)?/var/folders/|[A-Za-z]:/Users/[^/]+/AppData/Local/Temp(?:/|$)", re.I)


def repo_of(cwd: str) -> str:
    """The repo a path belongs to, by name: a session worktree
    (<repo>/.claude/worktrees/<name>) counts as its repo."""
    cwd = cwd.replace("\\", "/")
    # Scratch dirs (a build's, a test's mkdtemp) are one bucket, not a repo each.
    if TEMP.match(cwd):
        return "tmp"
    return base(cwd.split("/.claude/worktrees/")[0]) or "?"


def worktree_of(cwd: str) -> str:
    cwd = cwd.replace("\\", "/")
    return base(cwd) if "/.claude/worktrees/" in cwd else ""


def canon(path: str) -> str:
    """One spelling per folder: git says C:/x where Claude says c:\\x."""
    path = os.path.normpath(path)
    return path[0].upper() + path[1:] if path[1:2] == ":" else path


def one_line(s, n: int) -> str:
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def plain(s: str) -> str:
    """Markdown down to what a plain-text line shows: link text, no backticks
    or emphasis."""
    s = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", s)
    return re.sub(r"[`*]+", "", s)


# --- transcripts ---------------------------------------------------------------

def tool_detail(name: str, inp: dict) -> str:
    """The few words that say what a tool call is about."""
    if not isinstance(inp, dict):
        return ""
    for key in ("description", "file_path", "pattern", "query", "url", "prompt", "command"):
        v = inp.get(key)
        if isinstance(v, str) and v.strip():
            if key == "file_path":
                return base(v)
            return one_line(v, 70)
    return ""


class Transcript:
    """One transcript, read forward from where the last read stopped."""

    def __init__(self, path: Path):
        self.path = path
        self.offset = 0
        self.size = -1
        self.msgs: dict[str, tuple] = {}   # message.id -> (ts, in, out, cacheRead, cacheWrite)
        self.ctx = 0
        self.model = ""
        self.tool = ""          # the newest tool call, "Name: detail"
        self.tool_at = 0.0
        self.text = ""          # the newest assistant prose
        self.cwd = ""
        self.sends: list[dict] = []   # SendMessage calls: to, summary, at
        self.prs: list[str] = []      # PR URLs it wrote, oldest first

    def update(self) -> bool:
        try:
            size = self.path.stat().st_size
        except OSError:
            return False
        if size == self.size:
            return False
        if size < self.offset:          # rewritten: start over
            self.__init__(self.path)
        start = self.offset
        try:
            with self.path.open("rb") as f:
                f.seek(self.offset)
                # Line by line, never the whole file: a first read of a long
                # transcript as one chunk peaked past 100 MB, and the heap
                # never shrank back.
                for line in f:
                    if not line.endswith(b"\n"):
                        break       # still being written
                    self.offset += len(line)
                    # Only assistant records carry usage, tool calls and prose;
                    # the substring test skips parsing the rest (most of the bytes).
                    if b'"assistant"' not in line:
                        continue
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(r, dict) and r.get("type") == "assistant":
                        self.take(r)
        except OSError:
            return self.offset > start
        if self.offset == start:
            return False
        self.size = size
        return True

    def take(self, r: dict):
        m = r.get("message") or {}
        ts = stamp(r.get("timestamp"))
        self.cwd = r.get("cwd") or self.cwd
        u = m.get("usage")
        if isinstance(u, dict) and m.get("id"):
            self.msgs[m["id"]] = (ts, int(u.get("input_tokens") or 0), int(u.get("output_tokens") or 0),
                                  int(u.get("cache_read_input_tokens") or 0),
                                  int(u.get("cache_creation_input_tokens") or 0))
            self.ctx = sum(int(u.get(k) or 0) for k in
                           ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
        if m.get("model") and not str(m["model"]).startswith("<"):
            self.model = m["model"]
        for c in m.get("content") or []:
            if not isinstance(c, dict):
                continue
            if c.get("type") == "tool_use":
                d = tool_detail(c.get("name", ""), c.get("input"))
                self.tool = c.get("name", "") + (": " + d if d else "")
                self.tool_at = ts
                if c.get("name") == "SendMessage" and isinstance(c.get("input"), dict):
                    to = c["input"].get("to")
                    if isinstance(to, str) and to:
                        self.sends = (self.sends + [{"to": to, "at": int(ts),
                                      "summary": one_line(c["input"].get("summary") or "", 60)}])[-20:]
            elif c.get("type") == "text" and str(c.get("text", "")).strip():
                self.text = one_line(plain(c["text"]), 160)
                for m_ in PR_URL.finditer(c["text"]):
                    url = f"https://github.com/{m_.group(1)}/pull/{m_.group(2)}"
                    self.prs = ([u for u in self.prs if u != url] + [url])[-PR_KEEP:]

    def total(self) -> int:
        return sum(self.tokens().values())

    def tokens(self, since: float = 0) -> dict:
        t = {"in": 0, "out": 0, "cacheRead": 0, "cacheWrite": 0}
        for ts, i, o, cr, cw in self.msgs.values():
            if ts < since:
                continue
            t["in"] += i
            t["out"] += o
            t["cacheRead"] += cr
            t["cacheWrite"] += cw
        return t


def stamp(iso) -> float:
    try:
        return dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


# --- processes -----------------------------------------------------------------

def pid_alive(pid) -> bool:
    """Is this Claude process running? 🔴 Never os.kill(pid, 0) on Windows:
    there it does not ask, it sends Ctrl+C."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if WINDOWS:
        return windows_claude(pid)
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except (OSError, OverflowError):
        return False
    return True


def windows_claude(pid: int) -> bool:
    """Windows hands a dead process's number to the next one soon, so the
    program's name has to fit too."""
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = wintypes.HANDLE
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    k.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                             ctypes.POINTER(wintypes.DWORD)]
    h = k.OpenProcess(0x1000, False, pid)     # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    try:
        code = wintypes.DWORD()
        if not k.GetExitCodeProcess(h, ctypes.byref(code)) or code.value != 259:   # STILL_ACTIVE
            return False
        buf = ctypes.create_unicode_buffer(32768)
        n = wintypes.DWORD(len(buf))
        if not k.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
            return True
        return any(w in base(buf.value).lower() for w in ("claude", "node", "bun"))
    finally:
        k.CloseHandle(h)


def etime(s: str) -> int:
    """ps's [[dd-]hh:]mm:ss in seconds (macOS has no etimes)."""
    days, _, rest = s.rpartition("-")
    n = 0
    for part in rest.split(":"):
        n = n * 60 + int(part)
    return n + int(days or 0) * 86400


WINDOWS_PS = """[Console]::OutputEncoding = [Text.Encoding]::UTF8
$now = Get-Date
Get-CimInstance Win32_Process | Where-Object { $_.CreationDate } | ForEach-Object {
  $a = if ($_.CommandLine) { $_.CommandLine -replace '\\s+', ' ' } else { $_.Name }
  '{0} {1} {2} {3}' -f $_.ProcessId, $_.ParentProcessId, [int]($now - $_.CreationDate).TotalSeconds, $a
}"""


def processes() -> str | None:
    """Every process, a line each: pid, parent pid, age in seconds, command line."""
    if WINDOWS:
        return run(["powershell", "-NoProfile", "-NonInteractive", "-Command", WINDOWS_PS], timeout=20)
    if not MAC:
        return run(["ps", "-eo", "pid=,ppid=,etimes=,args="])
    out = []
    for line in (run(["ps", "-axo", "pid=,ppid=,etime=,args="]) or "").splitlines():
        parts = line.split(None, 3)
        if len(parts) == 4:
            out.append(f"{parts[0]} {parts[1]} {etime(parts[2])} {parts[3]}")
    return "\n".join(out)


def words(args: str, windows: bool = WINDOWS) -> list[str]:
    """A command line's words. Only Windows keeps the quotes in it."""
    if not windows:
        return args.split()
    return [a or b for a, b in re.findall(r'"([^"]*)"|(\S+)', args)]


def offload_runs(ps: str | None, windows: bool = WINDOWS) -> list[dict]:
    """Running codex/agy processes, the outermost of each tree only."""
    rows, matched = [], {}
    for line in (ps or "").splitlines():
        parts = line.split(None, 3)
        if len(parts) < 4:
            continue
        pid, ppid, secs, args = int(parts[0]), int(parts[1]), int(parts[2]), parts[3]
        argv = words(args, windows)
        # `codex` runs as `node /usr/bin/codex …`, agy as its own binary.
        names = [re.sub(r"\.(exe|js|cmd)$", "", base(a), flags=re.I) for a in argv[:2]]
        tool = next((t for t in OFFLOAD if t in names), None)
        if tool:
            i = names.index(tool) + 1
            matched[pid] = (ppid, {"tool": tool, "pid": pid, "secs": secs,
                                   "what": one_line(" ".join(argv[i:i + 4]), 60)})
    for pid, (ppid, row) in matched.items():
        if ppid in matched:
            continue
        # Linux only; elsewhere the run takes its session's (Feed.snapshot).
        try:
            row["cwd"] = os.readlink(f"/proc/{pid}/cwd")
        except OSError:
            row["cwd"] = ""
        row["repo"] = repo_of(row["cwd"]) if row["cwd"] else "?"
        rows.append(row)
    rows.sort(key=lambda r: r["secs"])
    return rows


def ppid_map(ps: str | None) -> dict[int, int]:
    out = {}
    for line in (ps or "").splitlines():
        parts = line.split(None, 2)
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            out[int(parts[0])] = int(parts[1])
    return out


def owner(pid: int, ppids: dict[int, int], claude: dict[int, str]) -> str:
    """The session whose Claude process a pid descends from (codex runs as
    claude → shell → codex), or ""."""
    seen = set()
    while pid and pid not in seen:
        if pid in claude:
            return claude[pid]
        seen.add(pid)
        pid = ppids.get(pid, 0)
    return ""


# --- git and gh ----------------------------------------------------------------

def git_status(path: str) -> dict | None:
    out = run(["git", "-C", path, "status", "--porcelain=v1", "-b"])
    if out is None:
        return None
    lines = out.splitlines()
    head = lines[0][3:] if lines and lines[0].startswith("## ") else ""
    m = re.match(r"([^. ]+)(?:\.\.\.\S+)?(?: \[(.*)\])?", head)
    branch = m.group(1) if m else head
    ahead = behind = 0
    for part in ((m.group(2) or "") if m else "").split(", "):
        if part.startswith("ahead "):
            ahead = int(part[6:])
        elif part.startswith("behind "):
            behind = int(part[7:])
    return {"branch": branch, "dirty": len(lines) - 1, "ahead": ahead, "behind": behind}


def main_checkout(cwd: str) -> str | None:
    common = run(["git", "-C", cwd, "rev-parse", "--path-format=absolute", "--git-common-dir"])
    if not common:
        return None
    common = common.strip()
    return canon(os.path.dirname(common)) if common.endswith("/.git") else None


def github_slug(path: str) -> str | None:
    url = run(["git", "-C", path, "remote", "get-url", "origin"])
    m = re.search(r"github\.com[:/]([^/]+/[^/\s]+?)(?:\.git)?\s*$", url or "")
    return m.group(1) if m else None


def check_state(c: dict) -> str:
    return (c.get("conclusion") or c.get("state") or c.get("status") or "").upper()


def checks(rollup) -> str:
    """One word for a PR's checks: pass, fail, pending or none."""
    states = [check_state(c) for c in rollup or []]
    if not states:
        return "none"
    if any(s in FAIL_WORDS for s in states):
        return "fail"
    if all(s in PASS_WORDS for s in states):
        return "pass"
    return "pending"


def failed_checks(rollup) -> list[str]:
    """The names of a PR's failing checks: a CheckRun's `name`, a status's `context`."""
    out = []
    for c in rollup or []:
        n = c.get("name") or c.get("context") or ""
        if check_state(c) in FAIL_WORDS and n and n not in out:
            out.append(n)
    return out[:FAILED_MAX]


def runs_ci(runs: list[dict]) -> dict | None:
    """One branch's CI from its Actions runs, newest first: the latest run of
    each workflow counts. None when there are none."""
    latest: dict[str, dict] = {}
    for r in runs:
        latest.setdefault(r.get("workflowName") or r.get("name") or "", r)
    if not latest:
        return None
    rows = list(latest.values())
    states = [(r.get("conclusion") if r.get("status") == "completed" else r.get("status") or "").upper()
              for r in rows]
    word = ("fail" if any(s in FAIL_WORDS for s in states)
            else "pass" if all(s in PASS_WORDS for s in states) else "pending")
    red = [r for r, s in zip(rows, states) if s in FAIL_WORDS]
    pick = red[0] if red else next((r for r, s in zip(rows, states) if s not in PASS_WORDS), rows[0])
    return {"checks": word, "url": pick.get("url", ""), "at": int(stamp(pick.get("createdAt"))),
            "runs": [r["databaseId"] for r in red if r.get("databaseId")],
            "failed": [r.get("workflowName") or "?" for r in red][:FAILED_MAX]}


def gh_ci(slug_: str, default: str) -> tuple[dict | None, dict[str, dict]] | None:
    """A repo's Actions CI: the default branch's, then every other branch
    pushed lately. A pull_request run belongs to its PR (the PR row says it),
    so only pushes, dispatches and schedules count. None when gh failed."""
    fields = "databaseId,headBranch,status,conclusion,workflowName,url,event,createdAt"
    main = run(["gh", "run", "list", "-R", slug_, "-b", default, "--limit", "10", "--json", fields], timeout=25)
    recent = run(["gh", "run", "list", "-R", slug_, "--limit", str(RUNS_N), "--json", fields], timeout=25)
    try:
        main_runs = [r for r in json.loads(main) if r.get("event") != "pull_request"]
        by_branch: dict[str, list[dict]] = {}
        for r in json.loads(recent):
            if r.get("event") != "pull_request" and r.get("headBranch") not in (None, "", default):
                by_branch.setdefault(r["headBranch"], []).append(r)
    except (ValueError, TypeError, KeyError):
        return None
    return runs_ci(main_runs), {b: c for b, c in ((b, runs_ci(rs)) for b, rs in by_branch.items()) if c}


def failed_jobs(slug_: str, run_id: int) -> list[str] | None:
    """A finished run's failing job names, None when gh failed."""
    out = run(["gh", "run", "view", str(run_id), "-R", slug_, "--json", "jobs"], timeout=25)
    try:
        return [j["name"] for j in json.loads(out)["jobs"]
                if (j.get("conclusion") or "").upper() in FAIL_WORDS] if out is not None else None
    except (ValueError, TypeError, KeyError):
        return None


def default_branch(path: str) -> str:
    ref = run(["git", "-C", path, "symbolic-ref", "--short", "refs/remotes/origin/HEAD"])
    return ref.strip().split("/", 1)[-1] if ref and "/" in ref else "main"


def gh_work(slug_: str) -> dict:
    out = {}
    prs = run(["gh", "pr", "list", "-R", slug_, "--state", "open", "--limit", "20", "--json",
               "number,title,headRefName,isDraft,reviewDecision,mergeable,statusCheckRollup"],
              timeout=25)
    issues = run(["gh", "issue", "list", "-R", slug_, "--state", "open", "--limit", "20",
                  "--json", "number,title,labels"], timeout=25)
    try:
        out["prs"] = [pr_row(p) for p in json.loads(prs)] if prs is not None else None
    except (ValueError, TypeError, KeyError):
        out["prs"] = None
    try:
        out["issues"] = [{"number": i["number"], "title": one_line(i["title"], 90),
                          "labels": [lab.get("name", "") for lab in i.get("labels") or []]}
                         for i in json.loads(issues)] if issues is not None else None
    except (ValueError, TypeError, KeyError):
        out["issues"] = None
    out["at"] = int(time.time())
    return out


def gh_pr(url: str) -> dict | None:
    """One PR by URL, any repo: None when gh failed, else its state and CI."""
    out = run(["gh", "pr", "view", url, "--json",
               "number,title,state,isDraft,reviewDecision,mergeable,statusCheckRollup"], timeout=25)
    try:
        p = json.loads(out) if out is not None else None
        return pr_row(p, state=p.get("state", "")) if p else None
    except (ValueError, TypeError, KeyError, AttributeError):
        return None


def pr_row(p: dict, **extra) -> dict:
    return dict({"number": p["number"], "title": one_line(p["title"], 90),
                 "branch": p.get("headRefName", ""), "draft": bool(p.get("isDraft")),
                 "review": p.get("reviewDecision") or "",
                 "conflicting": p.get("mergeable") == "CONFLICTING",
                 "checks": checks(p.get("statusCheckRollup")),
                 "failed": failed_checks(p.get("statusCheckRollup"))}, **extra)


def session_prs(s: dict, repos: list[dict], seen: dict[str, dict]) -> list[dict]:
    """The open PRs a session owns, newest first: the one on its branch, then
    the PR URLs it wrote. A URL into a repo whose open PRs we list is open only
    if listed; any other is what `seen` (gh pr view) said, unknown until then."""
    listed: dict[str, dict | None] = {}
    by_branch = {}
    for r in repos:
        if not r.get("slug"):
            continue
        base = f"https://github.com/{r['slug']}/pull/"
        known = r.get("prs")
        listed[r["slug"].lower()] = None if known is None else {base + str(p["number"]): p for p in known}
        if r["name"] == s.get("repo"):
            for p in known or []:
                if p.get("branch"):
                    by_branch[p["branch"]] = (base + str(p["number"]), p, r["slug"])
    out, urls = [], []
    br = session_branch(s)
    if br in by_branch:
        url, p, slug_ = by_branch[br]
        out.append(dict(p, url=url, repo=slug_.split("/")[-1]))
        urls.append(url)
    for url in reversed(s.get("prUrls") or []):
        if url in urls:
            continue
        slug_ = PR_URL.match(url).group(1)
        opn = listed.get(slug_.lower())
        p = opn.get(url) if opn is not None else seen.get(url)
        if p is None or p.get("state", "OPEN") != "OPEN":
            continue
        out.append(dict(p, url=url, repo=slug_.split("/")[-1]))
        urls.append(url)
    return out[:PR_MAX]


def session_branch(s: dict) -> str:
    return s.get("branch") or ("claude/" + s["worktree"] if s.get("worktree") else "")


def session_ci(s: dict, repos: list[dict]) -> dict | None:
    """CI on a session's own branch, when no open PR of its shows it already."""
    br = session_branch(s)
    if not br or any(p.get("branch") == br for p in s.get("prs") or []):
        return None
    for r in repos:
        if r["name"] == s.get("repo") and br in (r.get("branchCi") or {}):
            return dict(r["branchCi"][br], branch=br)
    return None


# --- the map -------------------------------------------------------------------

PEER_HOT_S = 120      # a message this recent still has dots running on its link


def graph(sessions: list[dict], runs: list[dict], repos: list[dict], now: float | None = None) -> dict:
    """The links between everything on the feed, laid out in three columns:
    0 repos and their PRs, 1 sessions, 2 subagents and codex/agy runs. A
    node's `row` is in node heights from the top; a session sits in the middle
    of its children, a repo at the top of its sessions.

    A session is drawn when it is live, or when a link joins it to one that is
    (the session that started a live one, the one a live one wrote to)."""
    now = time.time() if now is None else now
    by_host = {s["hostId"]: s for s in sessions if s.get("hostId")}
    by_title = {s["title"].lower(): s for s in sessions}
    edges = []

    def resolve(to: str):
        return by_host.get(to) or by_title.get(to.lower())

    links = []          # (kind, from session, to session, extra)
    for s in sessions:
        parent = by_host.get(s.get("spawnedFrom") or "")
        if parent and parent is not s:
            links.append(("spawn", parent, s, {}))
        last = {}
        for m in s.get("sends") or []:
            dst = resolve(m["to"])
            if dst and dst is not s:
                last[dst["id"]] = (dst, m)   # one link per pair, the newest message
        for dst, m in last.values():
            links.append(("peer", s, dst, {"label": m["summary"], "at": m["at"],
                                           "active": now - m["at"] < PEER_HOT_S}))
    shown = {s["id"] for s in sessions if s["live"]}
    for _, a, b, _ in links:
        if a["id"] in shown or b["id"] in shown:
            shown |= {a["id"], b["id"]}

    repo_by_name = {r["name"]: r for r in repos}
    groups: dict[str, dict] = {}
    for s in sessions:
        if s["id"] in shown:
            groups.setdefault(s["repo"], {"sessions": [], "runs": []})["sessions"].append(s)
    for r in runs:
        if r.get("parent") not in shown:
            groups.setdefault(r["repo"], {"sessions": [], "runs": []})["runs"].append(r)

    nodes, row = [], 0.0
    for name, grp in groups.items():
        start = row
        repo = repo_by_name.get(name) or {}
        rid = "repo:" + name
        m = repo.get("main") or {}
        nodes.append({"id": rid, "kind": "repo", "col": 0, "row": start, "label": name,
                      "detail": (m.get("branch", "") + (f" ↓{m['behind']}" if m.get("behind") else "")
                                 + (f" · {m['dirty']} changed" if m.get("dirty") else "")) if m else "",
                      "state": "behind" if m.get("behind") else "",
                      "url": "https://github.com/" + repo["slug"] if repo.get("slug") else ""})
        pr_rows, pr_urls = [], set()
        for s in grp["sessions"]:
            kids = []
            for a in (s.get("subagents") or [])[:AGENT_MAX]:
                kids.append(({"id": f"agent:{s['id']}:{a['id']}", "kind": "agent", "col": 2,
                               "label": a["type"], "detail": a["desc"] or a["tool"],
                               "state": "working" if a["working"] else "done", "ref": s["id"]},
                              {"kind": "agent", "weight": a["tokens"], "active": a["working"]}))
            for r in runs:
                if r.get("parent") == s["id"]:
                    kids.append(({"id": f"run:{r['pid']}", "kind": "offload", "col": 2,
                                   "label": r["tool"], "detail": r["what"], "state": "working",
                                   "secs": r["secs"], "ref": s["id"]},
                                  {"kind": "offload", "weight": 0, "active": True}))
            h = max(1, len(kids))
            sid = "session:" + s["id"]
            more = max(0, len(s.get("subagents") or []) - AGENT_MAX)
            nodes.append({"id": sid, "kind": "session", "col": 1, "row": row + (h - 1) / 2,
                          "label": s["title"], "detail": s["tool"] or s["state"],
                          "state": s["state"], "ref": s["id"], "more": more,
                          "ctx": s["ctx"]})
            tok = sum((s.get("tokens") or {}).values())
            edges.append({"from": rid, "to": sid, "kind": "repo", "weight": tok,
                          "active": s["state"] == "working"})
            for i, (n, e) in enumerate(kids):
                nodes.append(dict(n, row=row + i))
                edges.append(dict(e, **{"from": sid, "to": n["id"]}))
            for p in s.get("prs") or []:
                if p["url"] not in pr_urls:
                    pr_urls.add(p["url"])
                    pr_rows.append((p, sid))
            row += h
        for r in grp["runs"]:
            nodes.append({"id": f"run:{r['pid']}", "kind": "offload", "col": 2, "row": row,
                          "label": r["tool"], "detail": r["what"], "state": "working",
                          "secs": r["secs"]})
            edges.append({"from": rid, "to": f"run:{r['pid']}", "kind": "offload",
                          "weight": 0, "active": True})
            row += 1
        for i, (p, sid) in enumerate(pr_rows):
            pid = f"pr:{p['repo']}#{p['number']}"
            nodes.append({"id": pid, "kind": "pr", "col": 0, "row": start + 1 + i,
                          "label": ("" if p["repo"] == name else p["repo"] + " ") + f"PR #{p['number']}",
                          "detail": p["title"], "checks": p["checks"],
                          "state": "conflict" if p["conflicting"] else p["checks"],
                          "url": p["url"]})
            edges.append({"from": sid, "to": pid, "kind": "pr", "weight": 0,
                          "active": False})
        row = max(row, start + 1 + len(pr_rows)) + 0.5
    for kind, a, b, extra in links:
        if a["id"] in shown and b["id"] in shown:
            edges.append(dict({"from": "session:" + a["id"], "to": "session:" + b["id"],
                               "kind": kind, "weight": 0,
                               "active": b["state"] == "working" if kind == "spawn" else False},
                              **extra))
    return {"nodes": nodes, "edges": edges, "rows": max(0.0, row - 0.5)}


# --- the feed ------------------------------------------------------------------

class Feed:
    def __init__(self):
        self.transcripts: dict[str, Transcript] = {}
        self.desk_cache: dict[str, tuple[float, dict]] = {}   # path -> (mtime, record)
        self.meta_cache: dict[str, tuple[float, dict]] = {}   # subagent meta path -> (mtime, meta)
        self.claude_pids: dict[int, str] = {}                 # live Claude pid -> session id
        self.roots: dict[str, str | None] = {}                # cwd -> main checkout
        self.git: dict[str, dict | None] = {}
        self.gh: dict[str, dict] = {}
        self.pr_seen: dict[str, dict] = {}                    # PR URL outside our repos -> gh pr view
        self.jobs: dict[int, list[str]] = {}                  # red run id -> its failing jobs (immutable)
        self.used: set[str] = set()                           # paths this snapshot read
        self.gh_busy = False
        self.ps: str | None = None
        self.ps_at = 0.0
        self.git_at = 0.0
        self.gh_at = 0.0
        self.lock = threading.Lock()

    def tail(self, f: str) -> Transcript:
        """The transcript at f, read up to date and marked used this snapshot."""
        self.used.add(f)
        t = self.transcripts.get(f)
        if t is None:
            t = self.transcripts[f] = Transcript(Path(f))
        t.update()
        return t

    def forget_unused(self):
        """Drop what this snapshot never read: a session past RECENT_H, a
        subagent past AGENT_KEEP_S, yesterday's transcripts after midnight.
        Without it the feed grows for as long as the page stays open."""
        for cache in (self.transcripts, self.desk_cache, self.meta_cache):
            for k in [k for k in cache if k not in self.used]:
                del cache[k]
        self.used = set()

    def transcript(self, cwd: str, sid: str) -> Transcript | None:
        p = PROJECTS / slug(cwd) / f"{sid}.jsonl"
        if not p.exists():
            hits = glob.glob(str(PROJECTS / "*" / f"{sid}.jsonl"))
            if not hits:
                return None
            p = Path(hits[0])
        return self.tail(str(p))

    def subagents(self, t: Transcript, now: float) -> list[dict]:
        """A session's subagents still worth drawing: at work, or finished
        within AGENT_KEEP_S. Newest first."""
        out = []
        for f in glob.glob(str(t.path.with_suffix("") / "subagents" / "agent-*.jsonl")):
            try:
                mtime = os.path.getmtime(f)
            except OSError:
                continue
            if now - mtime > AGENT_KEEP_S:
                continue
            mp = f[: -len(".jsonl")] + ".meta.json"
            try:
                mm = os.path.getmtime(mp)
            except OSError:
                mm = -1
            self.used.add(mp)
            hit = self.meta_cache.get(mp)
            if hit is None or hit[0] != mm:
                d = read_json(Path(mp)) if mm >= 0 else None
                hit = self.meta_cache[mp] = (mm, d if isinstance(d, dict) else {})
            meta = hit[1]
            st = self.tail(f)
            out.append({"id": os.path.basename(f)[len("agent-"):-len(".jsonl")],
                        "type": meta.get("agentType") or "agent",
                        "desc": one_line(meta.get("description") or "", 60),
                        "working": now - mtime < SUBAGENT_S and not meta.get("finished"),
                        "tokens": st.total(), "tool": st.tool, "last": int(mtime)})
        out.sort(key=lambda a: -a["last"])
        return out

    def desk_records(self, now: float) -> list[dict]:
        out = []
        for f in [f for d in desk_dirs() for f in glob.glob(str(d / "*/*/*.json"))]:
            try:
                mtime = os.path.getmtime(f)
            except OSError:
                continue
            if now - mtime > RECENT_H * 3600:
                continue
            self.used.add(f)
            hit = self.desk_cache.get(f)
            if hit is None or hit[0] != mtime:
                d = read_json(Path(f))
                if not isinstance(d, dict):
                    continue
                hit = self.desk_cache[f] = (mtime, d)
            out.append(hit[1])
        return out

    def sessions(self, now: float) -> list[dict]:
        live = {}
        for f in glob.glob(str(LIVE / "*.json")):
            d = read_json(Path(f))
            if isinstance(d, dict) and d.get("sessionId") and pid_alive(d.get("pid")):
                live[d["sessionId"]] = d
        hook = read_json(ACTIVITY)
        hook = hook if isinstance(hook, dict) else {}

        rows, seen = [], set()

        def row(sid, title, cwd, last_ms, extra):
            seen.add(sid)
            lv = live.get(sid)
            t = self.transcript(cwd, sid) if cwd else None
            h = hook.get(sid) if isinstance(hook.get(sid), dict) else {}
            h_fresh = now - float(h.get("at") or 0) < HOOK_FRESH_S
            if not lv:
                state = "ended"
            elif lv.get("status") == "waiting" or h_fresh and h.get("state") == "waiting":
                state = "waiting"
            elif lv.get("status") == "busy":
                state = "working"
            else:
                state = "idle"
            last = max(last_ms / 1000 if last_ms else 0,
                       float((lv or {}).get("statusUpdatedAt") or 0) / 1000,
                       t.tool_at if t else 0)
            subs = self.subagents(t, now) if t else []
            agents = sum(a["working"] for a in subs)
            r = {"id": sid, "title": one_line(title, 80), "cwd": cwd, "repo": repo_of(cwd),
                 "worktree": worktree_of(cwd),
                 "state": state, "live": bool(lv), "pid": (lv or {}).get("pid"),
                 "doing": h.get("doing", "") if h_fresh and state == "working" else "",
                 "tool": t.tool if t else "", "toolAt": int(t.tool_at) if t else 0,
                 "text": t.text if t else "", "last": int(last),
                 "model": (t.model if t and t.model else "") or extra.get("model", ""),
                 "ctx": t.ctx if t else 0, "tokens": t.tokens() if t else None,
                 "agents": agents, "subagents": subs,
                 "sends": [x for x in (t.sends if t else []) if now - x["at"] < PEER_S],
                 "prUrls": list(t.prs) if t else [],
                 "hostId": (lv or {}).get("hostSessionId") or ""}
            r.update({k: v for k, v in extra.items() if k not in r})
            rows.append(r)

        for d in self.desk_records(now):
            sid = d.get("cliSessionId")
            if not sid or sid in seen or d.get("isArchived"):
                continue
            if sid not in live and now - float(d.get("lastActivityAt") or 0) / 1000 > RECENT_H * 3600:
                continue
            sf = d.get("spawnedFrom") if isinstance(d.get("spawnedFrom"), dict) else {}
            row(sid, d.get("title") or "untitled", d.get("cwd") or "", d.get("lastActivityAt"),
                {"kind": "desktop", "model": d.get("model") or "", "branch": d.get("branch") or "",
                 "hostId": d.get("sessionId") or "", "spawnedFrom": sf.get("sessionId") or ""})
        for sid, lv in live.items():
            if sid in seen:
                continue
            cwd = lv.get("cwd") or ""
            row(sid, lv.get("name") or base(cwd) or "claude", cwd, lv.get("updatedAt"),
                {"kind": lv.get("entrypoint") or lv.get("kind") or "cli"})
        order = {"waiting": 0, "working": 1, "idle": 2, "ended": 3}
        rows.sort(key=lambda r: (order[r["state"]], -r["last"]))
        self.claude_pids = {lv["pid"]: sid for sid, lv in live.items() if isinstance(lv.get("pid"), int)}
        return rows

    def today(self, now: float) -> dict:
        """Tokens since local midnight, by repo, over EVERY transcript written
        today -- subagents' too, since they spend the same budget."""
        midnight = dt.datetime.combine(dt.date.today(), dt.time()).timestamp()
        by_repo: dict[str, dict] = {}
        for f in glob.glob(str(PROJECTS / "*/*.jsonl")) + glob.glob(str(PROJECTS / "*/*/subagents/*.jsonl")):
            try:
                if os.path.getmtime(f) < midnight:
                    continue
            except OSError:
                continue
            t = self.tail(f)
            tok = t.tokens(midnight)
            if not any(tok.values()):
                continue
            repo = repo_of(t.cwd) if t.cwd else "?"
            acc = by_repo.setdefault(repo, {"in": 0, "out": 0, "cacheRead": 0, "cacheWrite": 0})
            for k, v in tok.items():
                acc[k] += v
        return dict(sorted(by_repo.items(), key=lambda kv: -sum(kv[1].values())))

    def refresh_git(self, cwds: set[str]):
        for c in cwds:
            if c not in self.roots:
                self.roots[c] = main_checkout(c) if os.path.isdir(c) else None
        paths = {c for c in cwds if self.roots.get(c)} | {r for r in self.roots.values() if r}
        self.git = {p: git_status(p) for p in paths}

    def refresh_gh(self, roots: set[str], urls: set[str] = frozenset()):
        try:
            got = {}
            for r in roots:
                s = github_slug(r)
                if s:
                    got[r] = dict(gh_work(s), slug=s)
                    default = default_branch(r)
                    ci = gh_ci(s, default)
                    if ci is None:
                        got[r]["ci"] = got[r]["branchCi"] = None
                        continue
                    got[r]["ci"] = dict(ci[0], branch=default) if ci[0] else None
                    got[r]["branchCi"] = ci[1]
                    for c in [got[r]["ci"], *ci[1].values()]:
                        if not c:
                            continue
                        for rid in c["runs"]:
                            if rid not in self.jobs:
                                jobs = failed_jobs(s, rid)
                                if jobs is not None:
                                    self.jobs[rid] = jobs
                        named = [j for rid in c["runs"] for j in self.jobs.get(rid, [])]
                        if named:
                            c["failed"] = list(dict.fromkeys(named))[:FAILED_MAX]
            # Keep only the runs still red, so the cache lives as long as the page.
            red = {rid for g in got.values() for c in [g.get("ci"), *(g.get("branchCi") or {}).values()]
                   if c for rid in c["runs"]}
            self.jobs = {k: v for k, v in self.jobs.items() if k in red}
            slugs = {g["slug"].lower() for g in got.values()}
            seen = {}
            for url in sorted(urls):
                if PR_URL.match(url).group(1).lower() not in slugs:
                    p = gh_pr(url)
                    if p is not None:
                        seen[url] = p
            with self.lock:
                self.gh.update(got)
                self.pr_seen.update(seen)
        finally:
            self.gh_busy = False

    def repos(self, cwds: set[str]) -> list[dict]:
        out = []
        roots = sorted({self.roots[c] for c in cwds if self.roots.get(c)})
        with self.lock:
            gh = dict(self.gh)
        for root in roots:
            wts = []
            for c in sorted(cwds):
                if self.roots.get(c) == root and canon(c) != root and self.git.get(c):
                    wts.append(dict(self.git[c], path=c, name=base(c)))
            g = gh.get(root, {})
            out.append({"name": base(root), "path": root, "slug": g.get("slug", ""),
                        "main": self.git.get(root), "worktrees": wts,
                        "prs": g.get("prs"), "issues": g.get("issues"), "ghAt": g.get("at", 0),
                        "ci": g.get("ci"), "branchCi": g.get("branchCi") or {}})
        return out

    def snapshot(self) -> dict:
        now = time.time()
        sess = self.sessions(now)
        if not WINDOWS or now - self.ps_at >= PS_WINDOWS_S:
            self.ps, self.ps_at = processes(), now
        runs = offload_runs(self.ps)
        ppids = ppid_map(self.ps)
        by_id = {s["id"]: s for s in sess}
        for r in runs:
            r["parent"] = owner(r["pid"], ppids, self.claude_pids)
            if not r["cwd"] and r["parent"] in by_id:
                r["cwd"] = by_id[r["parent"]]["cwd"]
                r["repo"] = repo_of(r["cwd"]) if r["cwd"] else "?"
        cwds = {s["cwd"] for s in sess if s["cwd"]} | {r["cwd"] for r in runs if r["cwd"]}
        if now - self.git_at >= GIT_S:
            self.git_at = now
            self.refresh_git(cwds)
        if now - self.gh_at >= GH_S and not self.gh_busy:
            self.gh_at = now
            self.gh_busy = True
            roots = {r for r in self.roots.values() if r}
            urls = {u for s in sess if s["live"] for u in s["prUrls"]}
            threading.Thread(target=self.refresh_gh, args=(roots, urls), daemon=True).start()
        usage = read_json(USAGE)
        usage = usage if isinstance(usage, dict) else {}
        repos = self.repos(cwds)
        with self.lock:
            seen = dict(self.pr_seen)
        for s in sess:
            s["prs"] = session_prs(s, repos, seen)
            s["ci"] = session_ci(s, repos)
            del s["prUrls"]
        for r in repos:
            del r["branchCi"]
        snap = {"sessions": sess, "offload": runs, "repos": repos, "graph": graph(sess, runs, repos),
                "usage": {"gauges": usage.get("gauges") or {}, "limits": usage.get("limits") or [],
                          "at": usage.get("fetched_at") or 0},
                "today": self.today(now)}
        self.forget_unused()
        return snap


class Steering:
    """stdin's `pause` and `resume`. Closed stdin, as under a pipe with nothing
    to say, is just a plain sleep: it never pauses and never ends the feed."""

    def __init__(self, fd: int = 0):
        self.fd = fd
        self.open = True
        self.paused = False
        self.buf = b""

    def take(self) -> None:
        data = os.read(self.fd, 4096)
        if not data:
            # The reader is gone or never spoke; a broken pipe ends us, so a
            # pause must not outlive it.
            self.open = False
            self.paused = False
            return
        *lines, self.buf = (self.buf + data).split(b"\n")
        for line in lines:
            if line.strip() in (b"pause", b"resume"):
                self.paused = line.strip() == b"pause"

    def wait(self, seconds: float) -> None:
        """Sleep, for as long as paused, and wake early on `resume`."""
        if WINDOWS:         # select() takes only sockets there
            time.sleep(seconds)
            return
        end = time.monotonic() + seconds
        while True:
            left = end - time.monotonic()
            if not self.paused and left <= 0:
                return
            if not self.open:
                time.sleep(left)
                return
            ready, _, _ = select.select([self.fd], [], [], None if self.paused else left)
            if not ready:
                return
            was = self.paused
            self.take()
            if was and not self.paused:
                return


def main() -> int:
    feed = Feed()
    if "--once" in sys.argv[1:]:
        feed.gh_busy = True       # the first snapshot finds the repos, without a gh thread
        snap = feed.snapshot()
        feed.refresh_gh({r["path"] for r in snap["repos"]},
                        {u for t in feed.transcripts.values() for u in t.prs})
        print(json.dumps(feed.snapshot(), indent=1))
        return 0
    last, last_at = "", 0.0
    steering = Steering()
    while True:
        snap = feed.snapshot()
        body = json.dumps(snap, separators=(",", ":"), sort_keys=True)
        now = time.time()
        if body != last or now - last_at >= HEARTBEAT_S:
            try:
                sys.stdout.write(json.dumps(dict(snap, at=int(now)), separators=(",", ":")) + "\n")
                sys.stdout.flush()
            except BrokenPipeError:
                return 0
            last, last_at = body, now
        # A broken pipe ends us.
        steering.wait(TICK_S)


if __name__ == "__main__":
    sys.exit(main())
