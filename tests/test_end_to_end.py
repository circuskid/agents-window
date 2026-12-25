#!/usr/bin/env python3
"""agents_feed.py --once against a made-up home folder and real processes: a
`node` standing in for Claude Code, with a `codex` under it."""
import json, os, shutil, subprocess, sys, tempfile, time, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import agents_feed

NODE = shutil.which("node")
PARENT = """const c = require('child_process').spawn(process.execPath, [process.argv[2], 'exec', 'review'], {stdio: 'ignore'});
process.stdin.on('data', () => { c.kill(); process.exit(); }); console.log('up');"""


@unittest.skipUnless(NODE and shutil.which("git"), "needs node and git")
class OneSession(unittest.TestCase):
    def test_a_live_session_and_its_codex_run(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) if sys.version_info >= (3, 10) \
                else tempfile.TemporaryDirectory() as d:
            home = Path(d).resolve() / "home"
            # Not under the temp folder's name: that is one bucket, not a repo.
            repo = home / "alpha"
            repo.mkdir(parents=True)
            subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
            (home / "claude.js").write_text(PARENT)
            (home / "codex.js").write_text("setInterval(() => {}, 1000)")
            p = subprocess.Popen([NODE, str(home / "claude.js"), str(home / "codex.js")], cwd=repo,
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            try:
                self.assertEqual(p.stdout.readline().strip(), b"up")
                self.check(home, repo, p.pid)
            finally:
                p.communicate(b"stop\n", timeout=20)

    def check(self, home, repo, pid):
        env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home), "APPDATA": str(home / "AppData/Roaming"),
               "LOCALAPPDATA": str(home / "AppData/Local")}
        for k in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "GH_TOKEN", "GITHUB_TOKEN"):
            env.pop(k, None)
        desk = home / ("AppData/Local/Packages/Claude_abc/LocalCache/Roaming/Claude" if agents_feed.WINDOWS
                       else "Library/Application Support/Claude" if agents_feed.MAC else ".config/Claude")
        ms = int(time.time() * 1000)

        def put(path, text):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        put(desk / "claude-code-sessions/a/b/local_1.json", json.dumps(
            {"cliSessionId": "s1", "sessionId": "local_1", "title": "Fix the thing ✓", "cwd": str(repo), "lastActivityAt": ms}))
        put(home / f".claude/sessions/{pid}.json", json.dumps(
            {"pid": pid, "sessionId": "s1", "cwd": str(repo), "status": "waiting", "statusUpdatedAt": ms}))
        put(home / ".claude/projects" / agents_feed.slug(str(repo)) / "s1.jsonl", json.dumps(
            {"type": "assistant", "timestamp": "2026-01-01T00:00:00Z", "cwd": str(repo),
             "message": {"id": "m1", "usage": {"input_tokens": 3, "output_tokens": 5},
                         "content": [{"type": "text", "text": "Hallo – fertig"}]}}, ensure_ascii=False) + "\n")
        out = subprocess.run([sys.executable, str(ROOT / "agents_feed.py"), "--once"], env=env, check=True,
                             stdout=subprocess.PIPE, timeout=90).stdout
        d = json.loads(out)
        s = d["sessions"][0]
        self.assertEqual((s["title"], s["state"], s["live"], s["text"]), ("Fix the thing ✓", "waiting", True, "Hallo – fertig"))
        self.assertEqual(s["tokens"]["out"], 5)
        runs = [r for r in d["offload"] if r["parent"] == "s1"]
        self.assertEqual([(r["tool"], r["what"], os.path.basename(r["cwd"])) for r in runs], [("codex", "exec review", "alpha")])
        self.assertEqual([(r["path"], r["main"]["dirty"], r["worktrees"]) for r in d["repos"]],
                         [(agents_feed.canon(str(repo)), 0, [])])


if __name__ == "__main__":
    unittest.main()
