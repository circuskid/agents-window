# Agents page

A live web page of the coding agents running on your PC: every Claude Code
session, its subagents, and any `codex` or `agy` run, with the git state, open
PRs, issues and CI of the repos they work in, and tokens used today.

It is for Windows, macOS and Linux. So far it has only been used for real on Linux. On Windows
and macOS the tests pass with a made-up Claude session, but nobody has run it
beside a real one yet. If a running session is missing or shows as "ended"
there, please open an issue.

At the top is a map of who started whom. A link's width is the tokens spent
through it, and dots run along it while the far end is working. Click a session
to jump to its card, or a PR to open it on GitHub.

## Run it

You need [Python](https://www.python.org/downloads/) 3.9 or newer; there is
nothing else to install. For git state you need `git`, and for PRs, issues and
CI a signed-in [`gh`](https://cli.github.com) (`gh auth login`).

On Windows:

```
py agents.py
```

On macOS and Linux:

```
python3 agents.py
```

It opens http://127.0.0.1:8765/ in your browser. Ctrl+C stops it. `--port 9000`
picks another port, and `--no-browser` leaves the browser alone.

## What it reads, and who can see it

It reads Claude's own files in your user folder and the process list, and runs
`git` and `gh` for the repos your sessions are in. It changes nothing and sends
nothing anywhere else. Only your own PC can open the page.

The page does show session titles and the last thing each agent said, so look
before you share a screenshot.

## Change it

| File | What it is |
|---|---|
| `index.html` | The page: plain HTML, CSS and JavaScript, no build step. The colours are at the top. Save it and reload |
| `agents_feed.py` | Collects everything into one JSON object. Its first lines list every source |
| `agents.py` | The small server between the two |
| `tests/` | `python -m unittest discover -s tests` |

The page and the collector share only that JSON, so either can be replaced. To
see it: `python agents_feed.py --once`.

**Plan usage** shows up only if some other program keeps
`~/.cache/claude-usage-widget/usage.json`, with times in epoch seconds. `kind`
is `session` for the five-hour limit, and `model` is optional:

```json
{ "fetched_at": 1766650000,
  "limits": [ { "kind": "session", "percent": 40, "resets_at": 1766660000 },
              { "kind": "weekly", "model": "Opus", "percent": 25, "resets_at": 1767000000 } ] }
```

## Licence

MIT, see [LICENSE](LICENSE).
