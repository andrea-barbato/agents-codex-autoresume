---
name: codex-autoresume
description: Install or manage the service that automatically resumes Codex sessions blocked by the usage limit, one minute after the reset, with a Telegram notice.
---

A user service (systemd on Linux, launchd on macOS) that runs code only, with no model waiting. It reads the new lines of the `~/.codex/sessions` rollouts and, on every `task_complete` with `codex_error_info: usage_limit_exceeded`, schedules the resume:
- one minute after the latest `resets_at` among the full `rate_limits` windows (≥95%);
- if missing, at the "try again at …" time in the error message;
- otherwise after one hour.

At the scheduled time it queues the resume prompt (`PROMPT` in `scripts/autoresume.py`) through Codex's local app-server (`thread/queue/add`) and starts it (`thread/queue/start` if the chat does not start it on its own).

Closed chats: the app-server unloads a chat one minute after its last client (terminal, VS Code) disconnects, and an unloaded chat does not drain its queue. With `--resume-closed` the service reloads it (`thread/resume`) and resumes it anyway; without it, it leaves the chat alone (queues nothing) and only sends a notice. Open chats are always resumed.

```bash
python3 scripts/autoresume.py plan --since YYYY-MM-DD        # dry run: what it would schedule, without sending anything
python3 scripts/autoresume.py install --since YYYY-MM-DD [--resume-closed] [--telegram-config ~/.local/state/codex-telegram/bot-*/config.json]
python3 scripts/autoresume.py status                          # latest blocks and their state
python3 scripts/autoresume.py cancel ID_OR_PREFIX             # cancel a scheduled resume
python3 scripts/autoresume.py now ID_OR_PREFIX                # resume right away (even if the chat is closed)
codex-autoresume --list                                       # numbered list; in a terminal, asks which one to switch
codex-autoresume off N_OR_ID / codex-autoresume on N_OR_ID    # switch a resume off, or on again with its time
```

`codex-autoresume` (`bin/`, linked into `~/.local/bin` by install.sh) runs `scripts/autoresume.py`. `list`, `on`
and `off` take `--json`: the Telegram bridge's `/autoresume` and the ⏸/▶️ buttons of the block notice run them,
in code. `on` works only for a resume switched off (`cancelled`); a later successful turn marks it `done`.

Rules:
- Only blocks from the `--since` date count.
- Sub-agent sessions are excluded: they resume with the main session.
- If a turn succeeds in the meantime, the resume is cancelled; if a turn is running, nothing is added.
- Existing queued work keeps FIFO order, across all pages; add a resume prompt only if empty. An unused prompt added during a concurrent user turn is removed.
- Scheduler, `now` and `cancel` share a per-session lock. `now`/`cancel` require a full UUID or a unique prefix of at least eight characters; wildcards and ambiguous prefixes are rejected.
- If the session is blocked again right after a resume, the service waits at least 15 minutes; after 12 attempts it stops.
- The helper never approves or declines command requests. If approval is required, reopen a normal client to handle it; the service does not bypass that policy.
- Notices go through the agent-telegram-bridge bot (separate repo, optional: `--telegram-config`; its `telegram-bridge send` executable, else the Python version's scripts) and end with the session as `/chats` shows it (`/chat_<prefix>`, project, title). Without the bridge the resume still works, without notices.

State in `~/.local/state/codex-autoresume/state.sqlite3`. Tests: `cd scripts && python3 -m unittest test_autoresume test_appserver`.
