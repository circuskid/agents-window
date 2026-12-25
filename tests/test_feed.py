#!/usr/bin/env python3
"""agents_feed.py's parsers, on fixed input: no sessions, git or gh of this PC
are read."""
import json, os, subprocess, sys, tempfile, threading, time, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agents_feed as dash


def assistant(mid, ts, out, content=(), **usage):
    return json.dumps({"type": "assistant", "timestamp": ts, "cwd": "/w",
                       "message": {"id": mid, "model": "claude-opus-5-5",
                                   "usage": {"output_tokens": out, **usage},
                                   "content": list(content)}}) + "\n"


class RepoOf(unittest.TestCase):
    def test_worktree_is_its_repo(self):
        self.assertEqual(dash.repo_of("/h/Projects/alpha/.claude/worktrees/x-1/shell"), "alpha")

    def test_plain_dir(self):
        self.assertEqual(dash.repo_of("/h/Projects/beta/"), "beta")

    def test_tmp_is_one_bucket(self):
        self.assertEqual(dash.repo_of("/tmp/build123"), "tmp")
        self.assertEqual(dash.repo_of("/tmpfoo"), "tmpfoo")
        self.assertEqual(dash.repo_of("C:\\Users\\me\\AppData\\Local\\Temp\\x"), "tmp")
        self.assertEqual(dash.repo_of("/private/var/folders/ab/T/x"), "tmp")

    def test_windows_paths(self):
        wt = "C:\\code\\alpha\\.claude\\worktrees\\x-1"
        self.assertEqual((dash.repo_of(wt), dash.worktree_of(wt)), ("alpha", "x-1"))
        self.assertEqual((dash.repo_of("C:\\code\\alpha\\"), dash.worktree_of("C:\\code\\alpha")), ("alpha", ""))
        self.assertEqual(dash.slug("C:\\code\\my.app"), "C--code-my-app")
        self.assertEqual(dash.tool_detail("Read", {"file_path": "C:\\a\\b.rs"}), "b.rs")


class Processes(unittest.TestCase):
    def test_etime(self):
        self.assertEqual([dash.etime(s) for s in ("00:09", "01:02:03", "2-00:00:01")], [9, 3723, 172801])

    def test_windows_command_lines(self):
        ps = ('100 1 42 "C:\\Program Files\\nodejs\\node.exe" "C:\\npm\\codex\\bin\\codex.js" exec "review this"\n'
              '101 100 41 C:\\npm\\codex.exe exec\n'
              '200 1 7 "C:\\Program Files\\agy\\agy.exe" -p sweep\n')
        rows = dash.offload_runs(ps, windows=True)
        self.assertEqual([(r["tool"], r["pid"], r["what"]) for r in rows],
                         [("agy", 200, "-p sweep"), ("codex", 100, "exec review this")])

    def test_this_pc_lists_itself(self):
        # The real process list, on whatever system runs the tests.
        ps = dash.processes()
        self.assertEqual(dash.ppid_map(ps).get(os.getpid()), os.getppid())

    def test_pid_alive(self):
        p = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
        # On Windows the program must be Claude's, and python is not.
        self.assertEqual(dash.pid_alive(p.pid), not dash.WINDOWS)
        p.communicate(b"\n")
        self.assertFalse(dash.pid_alive(p.pid))
        self.assertFalse(dash.pid_alive(None))


class Plain(unittest.TestCase):
    def test_markdown_link_keeps_text(self):
        self.assertEqual(dash.plain("in [#769](https://x/769), `land` **now**"), "in #769, land now")


class TranscriptTokens(unittest.TestCase):
    def test_usage_counted_once_per_message_id(self):
        # The transcript repeats a message's usage on every content block.
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "s.jsonl"
            p.write_text(
                assistant("m1", "2026-10-20T10:00:00Z", 5, [{"type": "text", "text": "hi"}], input_tokens=10)
                + assistant("m1", "2026-10-20T10:00:00Z", 5,
                            [{"type": "tool_use", "name": "Read", "input": {"file_path": "/a/b.rs"}}],
                            input_tokens=10)
                + json.dumps({"type": "user", "message": {"content": "assistant"}}) + "\n"
                + assistant("m2", "2026-10-20T11:00:00Z", 7, [], input_tokens=1,
                            cache_read_input_tokens=100))
            t = dash.Transcript(p)
            self.assertTrue(t.update())
            self.assertEqual(t.tokens(), {"in": 11, "out": 12, "cacheRead": 100, "cacheWrite": 0})
            self.assertEqual(t.tool, "Read: b.rs")
            self.assertEqual(t.ctx, 101)
            # since: only m2.
            self.assertEqual(t.tokens(dash.stamp("2026-10-20T10:30:00Z"))["out"], 7)

    def test_partial_line_waits(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "s.jsonl"
            line = assistant("m1", "2026-10-20T10:00:00Z", 5)
            p.write_text(line[:20])
            t = dash.Transcript(p)
            t.update()
            self.assertEqual(t.tokens()["out"], 0)
            p.write_text(line)
            self.assertTrue(t.update())
            self.assertEqual(t.tokens()["out"], 5)


class FeedForgets(unittest.TestCase):
    def test_unread_transcript_is_dropped(self):
        with tempfile.TemporaryDirectory() as d:
            a, b = Path(d) / "a.jsonl", Path(d) / "b.jsonl"
            for p in (a, b):
                p.write_text(assistant("m1", "2026-10-20T10:00:00Z", 5))
            feed = dash.Feed()
            feed.tail(str(a)), feed.tail(str(b))
            feed.forget_unused()
            self.assertEqual(set(feed.transcripts), {str(a), str(b)})
            feed.tail(str(a))
            feed.forget_unused()
            self.assertEqual(set(feed.transcripts), {str(a)})


class Checks(unittest.TestCase):
    def test_words(self):
        self.assertEqual(dash.checks([]), "none")
        self.assertEqual(dash.checks([{"conclusion": "SUCCESS"}, {"state": "SKIPPED"}]), "pass")
        self.assertEqual(dash.checks([{"conclusion": "SUCCESS"}, {"status": "IN_PROGRESS"}]), "pending")
        self.assertEqual(dash.checks([{"conclusion": "FAILURE"}, {"status": "IN_PROGRESS"}]), "fail")


    def test_failed_names(self):
        self.assertEqual(dash.failed_checks([{"name": "lint", "conclusion": "FAILURE"},
                                             {"context": "ci/x", "state": "ERROR"},
                                             {"name": "ok", "conclusion": "SUCCESS"},
                                             {"name": "lint", "conclusion": "FAILURE"}]), ["lint", "ci/x"])
        self.assertEqual(dash.failed_checks(None), [])


def run_(rid, wf, status="completed", conclusion="success", at="2026-10-29T10:00:00Z"):
    return {"databaseId": rid, "workflowName": wf, "status": status, "conclusion": conclusion,
            "url": f"u/{rid}", "createdAt": at}


class RunsCi(unittest.TestCase):
    def test_none(self):
        self.assertIsNone(dash.runs_ci([]))

    def test_latest_run_of_each_workflow_counts(self):
        # Newest first: CI's newest passed after an older failure; Lint is red.
        got = dash.runs_ci([run_(3, "CI"), run_(2, "Lint", conclusion="failure"), run_(1, "CI", conclusion="failure")])
        self.assertEqual((got["checks"], got["runs"], got["failed"], got["url"]), ("fail", [2], ["Lint"], "u/2"))

    def test_pass_and_pending(self):
        self.assertEqual(dash.runs_ci([run_(1, "CI")])["checks"], "pass")
        got = dash.runs_ci([run_(2, "CI", status="in_progress", conclusion=""), run_(1, "Lint")])
        self.assertEqual((got["checks"], got["url"]), ("pending", "u/2"))


class SessionCi(unittest.TestCase):
    repos = [{"name": "alpha", "branchCi": {"claude/a": {"checks": "fail", "failed": ["x"]}}}]

    def test_branch_without_pr(self):
        s = {"repo": "alpha", "worktree": "a", "prs": []}
        self.assertEqual(dash.session_ci(s, self.repos), {"checks": "fail", "failed": ["x"], "branch": "claude/a"})

    def test_a_pr_on_the_branch_says_it_instead(self):
        s = {"repo": "alpha", "worktree": "a", "prs": [{"branch": "claude/a"}]}
        self.assertIsNone(dash.session_ci(s, self.repos))

    def test_other_repo_or_no_runs(self):
        self.assertIsNone(dash.session_ci({"repo": "beta", "worktree": "a"}, self.repos))
        self.assertIsNone(dash.session_ci({"repo": "alpha", "worktree": "b"}, self.repos))


class GitStatus(unittest.TestCase):
    def test_branch_ahead_dirty(self):
        with tempfile.TemporaryDirectory() as d:
            env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
            g = lambda *a, cwd=d: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a],
                                                 cwd=cwd, env=env, check=True, capture_output=True)
            up, wt = Path(d) / "up", Path(d) / "wt"
            up.mkdir()
            g("init", "-q", "-b", "main", cwd=up)
            g("commit", "-q", "--allow-empty", "-m", "a", cwd=up)
            g("clone", "-q", str(up), str(wt))
            g("commit", "-q", "--allow-empty", "-m", "b", cwd=wt)
            (wt / "x").write_text("x")
            self.assertEqual(dash.git_status(str(wt)),
                             {"branch": "main", "dirty": 1, "ahead": 1, "behind": 0})


class Offload(unittest.TestCase):
    def test_outermost_only(self):
        ps = ("100 1 42 node /usr/bin/codex exec --sandbox read-only review this\n"
              "101 100 41 /usr/lib/codex/codex-linux exec\n"
              "200 1 7 agy -p sweep the logs\n"
              "300 1 9 vim codex.md\n")
        rows = dash.offload_runs(ps, windows=False)
        self.assertEqual([(r["tool"], r["pid"]) for r in rows], [("agy", 200), ("codex", 100)])
        self.assertEqual(rows[1]["what"], "exec --sandbox read-only review")

    def test_owner_walks_up_to_claude(self):
        ps = "10 1 9 claude\n20 10 5 zsh\n30 20 4 node /usr/bin/codex exec\n40 1 3 node /usr/bin/codex\n"
        ppids = dash.ppid_map(ps)
        self.assertEqual(dash.owner(30, ppids, {10: "s1"}), "s1")
        self.assertEqual(dash.owner(40, ppids, {10: "s1"}), "")


def session(sid, repo="alpha", state="idle", live=True, **kw):
    return {"id": sid, "title": sid.upper(), "repo": repo, "state": state, "live": live,
            "tool": "", "ctx": 0, "tokens": {"in": 1, "out": 2}, "worktree": "", "hostId": "local_" + sid,
            "subagents": [], "sends": [], **kw}


class Graph(unittest.TestCase):
    def test_links_and_layout(self):
        now = 1000
        sess = [session("a", state="working", subagents=[
                    {"id": "x", "type": "Explore", "desc": "find", "tool": "", "working": True, "tokens": 9},
                    {"id": "y", "type": "verifier", "desc": "", "tool": "Bash", "working": False, "tokens": 3}],
                    sends=[{"to": "local_b", "summary": "old", "at": 900},
                           {"to": "B", "summary": "new", "at": 950}],
                    prs=[{"number": 5, "repo": "alpha", "url": "https://github.com/o/alpha/pull/5",
                          "title": "t", "conflicting": False, "checks": "pass"}]),
                session("b", live=False),
                session("c", live=False, spawnedFrom="local_a"),
                session("d", repo="beta", live=False)]
        runs = [{"tool": "codex", "pid": 7, "what": "exec", "secs": 3, "repo": "alpha", "parent": "a"},
                {"tool": "agy", "pid": 8, "what": "-p", "secs": 3, "repo": "beta", "parent": ""}]
        repos = [{"name": "alpha", "slug": "o/alpha", "main": {"branch": "main", "behind": 0, "dirty": 0},
                  "prs": [{"number": 5, "branch": "claude/a", "title": "t", "conflicting": False, "checks": "pass"}]}]
        g = dash.graph(sess, runs, repos, now)
        n = {x["id"]: x for x in g["nodes"]}
        # b (written to) and c (started by a) are drawn although ended; d is not.
        self.assertIn("session:b", n)
        self.assertIn("session:c", n)
        self.assertNotIn("session:d", n)
        # a sits in the middle of its three children (two subagents, one codex).
        self.assertEqual(n["session:a"]["row"], 1.0)
        self.assertEqual([n[k]["row"] for k in ("agent:a:x", "agent:a:y", "run:7")], [0, 1, 2])
        e = {(x["from"], x["to"], x["kind"]): x for x in g["edges"]}
        self.assertTrue(e[("session:a", "agent:a:x", "agent")]["active"])
        self.assertEqual(e[("session:a", "agent:a:x", "agent")]["weight"], 9)
        # One peer link per pair, the newest message, resolved by title.
        peers = [x for x in g["edges"] if x["kind"] == "peer"]
        self.assertEqual([(p["to"], p["label"], p["active"]) for p in peers], [("session:b", "new", True)])
        self.assertIn(("session:a", "session:c", "spawn"), e)
        self.assertIn(("session:a", "pr:alpha#5", "pr"), e)
        self.assertEqual(n["pr:alpha#5"]["url"], "https://github.com/o/alpha/pull/5")
        self.assertEqual(n["pr:alpha#5"]["state"], "pass")
        # An orphan run hangs off its repo.
        self.assertIn(("repo:beta", "run:8", "offload"), e)


class SessionPrs(unittest.TestCase):
    def test_branch_then_written_urls_open_only(self):
        pr = lambda n, br="": {"number": n, "title": f"t{n}", "branch": br, "draft": False,
                               "review": "", "conflicting": False, "checks": "pending"}
        repos = [{"name": "alpha", "slug": "o/alpha", "prs": [pr(5, "claude/a"), pr(6)]},
                 {"name": "beta", "slug": "o/beta", "prs": None}]
        s = session("a", worktree="a", prUrls=[
            "https://github.com/o/alpha/pull/6",     # open: listed
            "https://github.com/o/alpha/pull/4",     # merged: not listed
            "https://github.com/up/gamma/pull/59", # elsewhere: as gh pr view said
            "https://github.com/up/gamma/pull/58",
            "https://github.com/o/alpha/pull/5"])    # the branch's, once
        seen = {"https://github.com/up/gamma/pull/59": dict(pr(59), state="OPEN", checks="fail"),
                "https://github.com/up/gamma/pull/58": dict(pr(58), state="MERGED")}
        got = dash.session_prs(s, repos, seen)
        self.assertEqual([(p["repo"], p["number"], p["checks"]) for p in got],
                         [("alpha", 5, "pending"), ("gamma", 59, "fail"), ("alpha", 6, "pending")])

    def test_transcript_keeps_pr_urls(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "s.jsonl"
            p.write_text(assistant("m1", "2026-10-20T10:00:00Z", 1, [{"type": "text", "text":
                         "Opened [#9](https://github.com/o/r/pull/9) and https://github.com/o/r/pull/9/files"}]))
            t = dash.Transcript(p)
            t.update()
            self.assertEqual(t.prs, ["https://github.com/o/r/pull/9"])


@unittest.skipIf(dash.WINDOWS, "stdin steering is not on Windows")
class Steering(unittest.TestCase):
    def setUp(self):
        self.r, self.w = os.pipe()
        self.addCleanup(os.close, self.r)
        self.steer = dash.Steering(self.r)

    def say(self, text):
        os.write(self.w, text.encode())

    def hang_up(self):
        os.close(self.w)

    def test_a_plain_tick_sleeps_its_time(self):
        self.addCleanup(self.hang_up)
        t0 = time.monotonic()
        self.steer.wait(0.05)
        self.assertGreaterEqual(time.monotonic() - t0, 0.05)

    def test_pause_outlasts_the_tick_and_resume_ends_it_at_once(self):
        self.addCleanup(self.hang_up)
        self.say("pause\n")
        threading.Timer(0.2, self.say, ["resume\n"]).start()
        t0 = time.monotonic()
        self.steer.wait(0.01)
        took = time.monotonic() - t0
        self.assertGreaterEqual(took, 0.2)
        self.assertLess(took, 2)
        self.assertFalse(self.steer.paused)

    def test_a_command_split_across_reads(self):
        self.addCleanup(self.hang_up)
        self.say("pau")
        self.steer.take()
        self.assertFalse(self.steer.paused)
        self.say("se\n")
        self.steer.take()
        self.assertTrue(self.steer.paused)

    def test_a_closed_stdin_ends_a_pause(self):
        self.say("pause\n")
        self.steer.take()
        threading.Timer(0.05, self.hang_up).start()
        self.steer.wait(0.01)
        self.assertFalse(self.steer.paused)
        self.assertFalse(self.steer.open)

    def test_a_closed_stdin_still_sleeps(self):
        self.hang_up()
        self.steer.wait(0.01)
        t0 = time.monotonic()
        self.steer.wait(0.05)
        self.assertGreaterEqual(time.monotonic() - t0, 0.04)


if __name__ == "__main__":
    unittest.main()
