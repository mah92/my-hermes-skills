---
name: prime-agent-bale
description: Use when putting Prime Agent on Bale (long-poll bot bridge, per-chat sessions, model switching, file/image delivery).
version: 1.0.0
category: software-development
metadata:
  hermes:
    tags: [prime-agent, bale, bot, bridge, long-polling, sessions, tts, files]
    related_skills: [prime-agent-harness, prime-agent-voice, bale-standalone-bot]
---

# Prime Agent on Bale

A self-contained bridge: Bale Bot API long-polling in, `prime-agent -p` out, one
persistent Prime Agent session per chat. Standard library only — no pip installs.

```
Bale getUpdates (offset long-poll)
   -> one worker thread + queue (a slow turn never blocks the poller)
   -> prime-agent --offline -p --provider <p> --model <m> \
        --cwd chats/<chat_id> --session-dir chats/<chat_id>/.sessions/<model> [-c] -- "<text>"
   -> clean ANSI/kernel noise, chunk to 4000 chars, sendMessage
```

Everything lives in `scripts/`: `bridge.py`, `run.sh`, `start.sh`, `models.json`
(model registry), `.env.example`, `install.sh`, `systemd/`.

## Install

```bash
cd <skill>/scripts
./install.sh                 # -> ~/AI/prime-bale, .env created with mode 600
./install.sh --service       # + systemd --user unit, enabled
PREFIX=/opt/prime-bale ./install.sh
```

Then edit `.env`:

```
BALE_TOKEN=<token from @BotFather>
BALE_OWNER_ID=<your numeric chat id>
PA_PROVIDER=lfm3            # or avalai
PA_MODEL=lfm3-1.7b          # or deepseek-flash
```

`BALE_OWNER_ID=0` makes the bridge refuse to start: the owner gate is what turns
"a bot someone can message" into "a bot only you can drive".

Run: `./run.sh` (foreground) or `./start.sh` (also starts the local model server
when `PA_HEALTH` is set and `lfm3` is on PATH).

## Start on boot (survives reboot)

```bash
./install.sh --service            # unit + daemon-reload + enable --now
systemctl --user is-enabled prime-agent-bale   # enabled
loginctl enable-linger "$USER"    # boot without an interactive login
```

`Restart=always` in the unit means a crashed bridge or a provider outage is
retried every 10 s; the token lives in `.env`, so nothing has to be re-entered
after a reboot. Verify with `journalctl --user -u prime-agent-bale -n 20`.

## Chat commands

`/help` `/new` `/status` `/model [id|number]` `/skills` `/mcp`.

`/model` is a deterministic bridge command: it lists the registry in
`models.json`, marks the current entry and switches the chat by starting/stopping
local servers. Sessions are kept **per chat per model** — replaying a 25k-token
session into a smaller-window model returns `exceed_context_size_error` and an
empty answer that looks like "the model is broken".

`/skills` and `/mcp` answer from disk (`~/.prime/agent/skills/*/SKILL.md`
frontmatter, `mcpServers` in settings), never from the model — a small model
invents its inventory.

## Behaviour worth knowing

- **Long polling with an offset**, one poller thread; agent turns run in a worker
  so the bot keeps receiving. A per-chat lock prevents two turns interleaving.
- **Typing refresh**: `sendChatAction: typing` expires in seconds; the bridge
  re-sends it every few seconds and posts a progress note past ~25 s, otherwise a
  60 s turn looks dead.
- **Slash commands are client-side.** Only session/engine commands
  (`compact`, `refine`, `goal`, `autonomous`, `context`, `session`, `telemetry`,
  `changelog`) may be forwarded to `prime-agent` *without* `--provider/--model`.
  With model flags prime-agent treats `/context` as a prompt and the model
  invents an answer. TUI-only commands are answered with a pointer instead.
- **Artifacts**: after a turn the bridge uploads file/image paths that appeared
  in the answer or were written into the chat workspace (`sendPhoto` for images,
  `sendDocument` otherwise), remembering what it already sent. Bale rejects files
  over 50 MB (HTTP 413) — publish a link instead.
- **Model registry** (`models.json`) holds id, label, provider+model, optional
  `health`, `start`/`stop` commands and `api_key_env`. No keys in the file; keys
  are read from the environment at call time. `~/.prime/agent/models.json` must
  contain the same provider+model pair.

## Pitfalls

- **Token hygiene**: `.env` is 600 and git-ignored; never paste a token into the
  repo, a SKILL.md, or a chat message.
- **One session dir per model**, else context-size errors masquerade as model bugs.
- **`contextWindow` must equal the server's real `-c`**; a mismatch makes
  compaction bookkeeping wrong and answers come back empty.
- **Empty answers are usually the completion budget**: reasoning tokens count
  toward `maxTokens`; keep it ≥ 4096.
- **Stop the sibling model before starting another on one GPU**, then poll until
  VRAM is actually free (the stop command returns before memory is released).
- **Never send "(no reply)"**: keep the last failing `tool_execution_end` snippet
  so the user sees whether the model flailed or the context was exhausted.
- **Do not forward TUI-only slash commands**; the text falls through to the model.
- **`pkill -f <pattern>`** from a shell whose own command line contains the
  pattern kills that shell — iterate PIDs instead.

## References

- `references/bale-api.md` — endpoints, limits, upload flow.
- `prime-agent-harness` skill — headless invocation, event schema, skill/MCP
  inventory, model registry details.
