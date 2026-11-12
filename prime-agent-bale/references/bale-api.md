# Bale Bot API as used by the bridge

Base: `https://tapi.bale.ai/bot<TOKEN>/<method>` (Telegram-compatible shape).

| method | use |
|---|---|
| `getMe` | startup sanity check (bot username/id) |
| `getUpdates` | long polling: `offset`, `timeout=30`, `allowed_updates=["message"]` |
| `sendMessage` | replies, chunked to `BALE_MAX_CHUNK` (4000) characters |
| `sendChatAction` | `typing` indicator, refreshed while a turn runs |
| `getFile` | resolve a downloaded file path from `message.document/photo/voice` |
| `sendPhoto` / `sendDocument` | deliver artifacts the agent produced |

File download:

```
getFile -> {"result": {"file_path": "..."}}
GET https://tapi.bale.ai/file/bot<TOKEN>/<file_path>
```

Limits and quirks:

- ~4000 characters per message; longer answers are split on paragraph boundaries.
- Uploads above ~50 MB are rejected with HTTP 413; send a link instead.
- Long polling keeps the offset in memory; on restart the bridge re-reads from the
  stored offset if present, otherwise it may replay the last update once.
- Voice messages arrive as `voice` (OGG/Opus) and are not transcribed by the
  bridge — that belongs to the voice gateway (`prime-agent-voice`).
- Group chats: the bot only sees messages it is allowed to see; the owner gate
  (`BALE_OWNER_ID`) still decides who may drive the agent.

## Message fields the bridge reads

```
update.update_id
update.message.chat.id
update.message.from.id
update.message.text
update.message.photo[]        (largest last)
update.message.document.file_id / file_name
update.message.voice.file_id
```

## Safety

- The token is a bearer credential: `.env`, mode 600, never committed or pasted.
- Replies go to the chat that asked, never to a hard-coded destination.
- Anything that writes to the outside world (files, repos, messages) should be
  confirmed or bounded by the agent's own rules; the bridge only transports text
  and files.
