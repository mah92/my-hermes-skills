#!/usr/bin/env python3
"""Bale  <->  Prime Agent bridge.

Long-polls the Bale Bot API (Telegram-compatible at tapi.bale.ai) and runs
`prime-agent` headless for every incoming message, one session per chat:

    ~/AI/prime-work/chats/<chat_id>/.sessions/<session>.jsonl

The first message in a chat starts a session, later messages resume it with
`prime-agent -c`, so the agent remembers the conversation. Commands:

    /start  hello + usage        /help  usage
    /new    forget the session   /status  model, queue, uptime

The token never lives in this file: it is read from BALE_TOKEN, which
run.sh takes from ~/AI/prime-bale/.env (mode 600, git-ignored).
"""
from __future__ import annotations
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://tapi.bale.ai/bot{token}/{method}"
TOKEN = os.environ.get("BALE_TOKEN", "").strip()
AGENT = os.path.expanduser(os.environ.get("PA_BIN",
                                          "~/.local/bin/prime-agent"))
WORKDIR = os.path.expanduser(os.environ.get("PA_WORKDIR", "~/AI/prime-work"))
REGISTRY = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "models.json")
DEFAULT_MODEL_ID = os.environ.get("PA_MODEL_ID", "")
AGENT_TIMEOUT = int(os.environ.get("PA_TIMEOUT", "900"))
OWNER_CHAT = int(os.environ.get("BALE_OWNER_ID", "0") or 0)
PROGRESS_AFTER = int(os.environ.get("PA_PROGRESS_AFTER", "25"))
MAX_SESSION_TOKENS = int(os.environ.get("PA_MAX_SESSION_TOKENS", "24000"))
DEBUG = os.environ.get("BRIDGE_DEBUG", "") not in ("", "0", "false")
MAX_CHUNK = int(os.environ.get("BALE_MAX_CHUNK", "4000"))
LOG = os.environ.get("BRIDGE_LOG", os.path.expanduser("~/AI/prime-bale/bridge.log"))

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


NOISE = ("setting up python kernel", "Python 3.11 is already installed",
         "Using CPython", "Creating virtual environment", "Activate with",
         " + ", "Using ")



def registry() -> dict:
    try:
        with open(REGISTRY) as f:
            return json.load(f)
    except Exception as e:                                # noqa: BLE001
        log(f"model registry unreadable: {e}")
        return {"default": "", "models": []}


def models() -> list:
    return [m for m in (registry().get("models") or []) if m.get("id")]


def model_by_id(mid: str):
    for m in models():
        if m["id"] == mid:
            return m
    return None


def state_path(chat_id: int) -> str:
    return os.path.join(chat_dir(chat_id), ".model")


def current_model(chat_id: int) -> dict:
    mid = ""
    try:
        with open(state_path(chat_id)) as f:
            mid = f.read().strip()
    except OSError:
        pass
    mid = mid or DEFAULT_MODEL_ID or registry().get("default") or ""
    return model_by_id(mid) or (models()[0] if models() else {})


def set_model(chat_id: int, mid: str):
    m = model_by_id(mid)
    if not m:
        return None
    with open(state_path(chat_id), "w") as f:
        f.write(mid)
    return m


def model_health(m: dict) -> str:
    url = m.get("health")
    if not url:
        return "cloud"
    try:
        with urllib.request.urlopen(url, timeout=4) as r:
            return "up" if "ok" in r.read().decode() else "unexpected answer"
    except Exception as e:                                # noqa: BLE001
        return f"down ({e.__class__.__name__})"


def _run_cmd(parts: list, wait: int = 180) -> str:
    """Run a local control command (lfm3/gemma start|stop) with a timeout."""
    if not parts:
        return ""
    exe = parts[0]
    if not (os.path.isabs(exe) or shutil.which(exe)):
        return f"{exe}: not installed"
    try:
        p = subprocess.run(parts, capture_output=True, text=True, timeout=wait)
        return (p.stdout or p.stderr or "").strip()[-300:]
    except Exception as e:                                # noqa: BLE001
        return f"{exe} failed: {e}"



VRAM_NEEDED_MIB = int(os.environ.get("PA_VRAM_NEEDED_MIB", "6300"))


def free_vram_mib() -> int:
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=memory.total,memory.used",
                              "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=20).stdout
        total, used = [int(x) for x in out.strip().splitlines()[0].split(",")]
        return total - used
    except Exception:                                      # noqa: BLE001
        return 99999


def ensure_model(m: dict) -> str:
    """Make sure the model's local server answers; start/stop as configured."""
    if not m.get("health"):
        return "cloud"
    state = model_health(m)
    if state == "up":
        return "up"
    notes = []
    other = m.get("stop")
    if other:
        # "stop" is either one command or a list of commands: every other local
        # model has to let go of the GPU, not just one of them.
        cmds = other if isinstance(other[0], list) else [other]
        for cmd in cmds:
            notes.append(_run_cmd(cmd, wait=90))   # free the GPU first
        # The stop command returns before the driver has released the memory;
        # starting immediately after it fails with "failed to create context".
        for _ in range(30):
            if free_vram_mib() >= VRAM_NEEDED_MIB:
                break
            time.sleep(1)
        log(f"after stop: free VRAM {free_vram_mib()} MiB")
    start = m.get("start")
    if start:
        notes.append(_run_cmd(start, wait=240))
    state = model_health(m)
    if state != "up":
        log(f"model {m.get('id')} did not come up: {notes}")
    return state


def model_listing(chat_id: int) -> str:
    cur = current_model(chat_id).get("id")
    lines = ["Models (send /model <number> or <id> to switch):"]
    for i, m in enumerate(models(), 1):
        mark = "→" if m["id"] == cur else " "
        lines.append(f"{mark} {i}) {m['id']} — {m.get('label', m['model'])}")
    lines.append(f"current: {cur}")
    return "\n".join(lines)


IMPROVE = re.compile(
    r"(?i)(i (?:would |could )?(?:suggest|recommend)|suggestion:|improvement:|"
    r"better approach|i should (?:have|instead)|refine (?:the|this) harness|"
    r"a (?:small|worthwhile) (?:improvement|change)|harness update|"
    r"پیشنهاد|بهبود|می‌توانم بهتر|باید اصلاح)")

RUN_STATS: dict[int, list] = {}


def improvement_snippets(reply: str) -> list:
    """Lines of a reply that look like a self-improvement proposal."""
    out = []
    for line in (reply or "").splitlines():
        if IMPROVE.search(line) and len(line.strip()) > 12:
            out.append(line.strip()[:300])
        if len(out) >= 3:
            break
    return out


def notify_owner(text: str, chat_id: int = 0) -> None:
    """Send a side note to the owner (Ali). Never fails a run."""
    if not OWNER_CHAT:
        return
    try:
        send(OWNER_CHAT, text)
        log(f"notify owner ({len(text)}B) from chat={chat_id}")
    except Exception as e:                                # noqa: BLE001
        log(f"owner notify failed: {e}")


MEDIA_IMG = (".png", ".jpg", ".jpeg", ".webp", ".gif")
MEDIA_DOC = (".pdf", ".csv", ".txt", ".md", ".json", ".excalidraw", ".svg")
MEDIA_MAX_BYTES = 45 * 1024 * 1024


def _multipart(fields: dict, file_field: str, path: str):
    """Build a multipart/form-data body for one file plus simple text fields."""
    boundary = "----bale" + str(int(time.time() * 1000))
    out = []
    for k, v in fields.items():
        out.append(f"--{boundary}\r\nContent-Disposition: form-data; "
                   f"name=\"{k}\"\r\n\r\n{v}\r\n".encode())
    name = os.path.basename(path)
    with open(path, "rb") as f:
        blob = f.read()
    out.append((f"--{boundary}\r\nContent-Disposition: form-data; "
                f"name=\"{file_field}\"; filename=\"{name}\"\r\n"
                f"Content-Type: application/octet-stream\r\n\r\n").encode())
    out.append(blob)
    out.append(f"\r\n--{boundary}--\r\n".encode())
    return b"".join(out), f"multipart/form-data; boundary={boundary}"


def send_file(chat_id: int, path: str, caption: str = "") -> bool:
    """Upload an image (sendPhoto) or any other file (sendDocument) to Bale."""
    path = os.path.expanduser(path)
    if not os.path.isfile(path):
        log(f"send_file: missing {path}")
        return False
    size = os.path.getsize(path)
    if size > MEDIA_MAX_BYTES:
        send(chat_id, f"⚠ {os.path.basename(path)} is {size // 1048576} MB, "
                      f"over the 45 MB upload limit. Path: {path}")
        return False
    ext = os.path.splitext(path)[1].lower()
    if ext in MEDIA_IMG:
        method, field = "sendPhoto", "photo"
    else:
        method, field = "sendDocument", "document"
    fields = {"chat_id": chat_id}
    if caption:
        fields["caption"] = caption[:900]
    body, ctype = _multipart(fields, field, path)
    url = API.format(token=TOKEN, method=method)
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, data=body,
                                         headers={"Content-Type": ctype})
            with urllib.request.urlopen(req, timeout=180) as r:
                out = json.loads(r.read().decode())
            if out.get("ok"):
                log(f"sent {method} chat={chat_id} {os.path.basename(path)} "
                    f"({size // 1024} KB)")
                return True
            log(f"{method} not ok: {out.get('description')}")
            return False
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
            if attempt == 2:
                log(f"{method} failed for {path}: {e}")
                return False
            time.sleep(2 * (attempt + 1))
    return False


def media_from_reply(reply: str) -> list:
    """Absolute paths of existing image/file artefacts mentioned in a reply."""
    found = []
    for m in re.finditer(r"(!?\[[^\]]*\]\()?((?:~|/)[^\s)\]'\"`*]+)", reply or ""):
        cand = os.path.expanduser(m.group(2).rstrip(".,:;`*'\"!?"))
        if os.path.splitext(cand)[1].lower() in MEDIA_IMG + MEDIA_DOC and \
                os.path.isfile(cand):
            found.append(cand)
    return list(dict.fromkeys(found))


def _sent_path(chat_id: int) -> str:
    return os.path.join(chat_dir(chat_id), ".sent_media.json")


def sent_media(chat_id: int) -> set:
    try:
        with open(_sent_path(chat_id)) as f:
            return set(json.load(f))
    except Exception:                                      # noqa: BLE001
        return set()


def mark_sent(chat_id: int, paths: list) -> None:
    done = sent_media(chat_id)
    done.update(paths)
    try:
        with open(_sent_path(chat_id), "w") as f:
            json.dump(sorted(done)[-200:], f)
    except Exception as e:                                 # noqa: BLE001
        log(f"could not record sent media: {e}")


def media_from_run(chat_id: int, since: float) -> list:
    """Images/files the agent wrote into its workspace during this run."""
    base = chat_dir(chat_id)
    done = sent_media(chat_id)
    out = []
    for root, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if d not in (".sessions", "__pycache__")]
        for name in files:
            if os.path.splitext(name)[1].lower() not in MEDIA_IMG:
                continue
            full = os.path.join(root, name)
            try:
                # new/changed during this run, OR never sent to this chat yet
                if os.path.getmtime(full) >= since or full not in done:
                    out.append(full)
            except OSError:
                pass
    return sorted(out, key=lambda p: -os.path.getmtime(p))[:8]



def session_files(chat_id: int) -> list:
    d = model_session_dir(chat_id)
    try:
        names = [n for n in os.listdir(d) if n.endswith(".jsonl")]
    except OSError:
        return []
    return [os.path.join(d, n) for n in names]


def session_tokens(chat_id: int) -> int:
    """Rough size of the chat's session: ~4 characters per token."""
    total = 0
    for f in session_files(chat_id):
        try:
            total += os.path.getsize(f)
        except OSError:
            pass
    return total // 4


def typing_loop(chat_id: int, stop: "threading.Event", started: float) -> None:
    """Keep the 'typing…' indicator alive; Bale drops it after a few seconds."""
    while not stop.wait(4):
        try:
            typing(chat_id)
        except Exception:                                  # noqa: BLE001
            pass



# --- prime-agent's own commands -------------------------------------------
# These run inside prime-agent and answer without touching the model, so the
# bridge forwards them verbatim (verified in print mode, 0.10.2).
AGENT_CMDS_OK = {
    "/context":     "context/​token usage (alias /usage)",
    "/usage":       "same as /context",
    "/session":     "session id, log path, depth, goal",
    "/goal":        "show/set the persistent goal (pause|resume|clear)",
    "/compact":     "compact the session context ([instructions])",
    "/refine":      "refine harness notes/skills/memory ([--global] [text])",
    "/autonomous":  "autonomous mode on/off with budgets",
    "/telemetry":   "usage telemetry status",
    "/changelog":   "prime-agent changelog",
}
# Recognised by the interactive TUI only; forwarding them costs a model call and
# produces invented answers, so the bridge answers with a pointer instead.
AGENT_CMDS_TUI = {
    "/settings": "menu", "/model": "model picker", "/effort": "thinking level",
    "/thinking": "thinking level", "/fast": "OpenAI fast mode", "/tier": "service tier",
    "/export": "export session", "/import": "import session", "/share": "gist share",
    "/copy": "copy last reply", "/btw": "side question", "/side": "side question",
    "/name": "rename session", "/rename": "rename session", "/logs": "log paths",
    "/traces": "traces menu", "/hotkeys": "keyboard shortcuts", "/fork": "fork",
    "/clone": "clone session", "/tree": "session tree", "/login": "provider auth",
    "/logout": "provider auth", "/mcp": "MCP menu", "/plugins": "browse plugins",
    "/reload": "reload skills/themes", "/speed": "tok/s readout", "/system-prompt":
    "exact system prompt", "/update": "update build", "/nightly": "nightly channel",
    "/factory": "factory gate", "/rlm-max-depth": "RLM depth", "/heartbeat":
    "heartbeat", "/heartbeats": "heartbeats", "/resume": "resume session", "/quit": "quit",
}

AGENT_HELP = """
prime-agent commands (forwarded from here):
  /context  /usage  /session  /goal  /compact  /refine  /autonomous
  /telemetry  /changelog
In the interactive TUI only (not forwarded, they need the terminal UI):
  /settings /model /effort /thinking /fast /tier /export /import /share /copy
  /btw /side /name /rename /logs /traces /hotkeys /fork /clone /tree /login
  /logout /mcp /plugins /reload /speed /system-prompt /update /nightly
  /factory /rlm-max-depth /heartbeat /heartbeats /resume /quit
"""

# Harness notices that are not an answer to the user's question.
NOISE_PATTERNS = (
    "Auto-compaction skipped",
    "Session is too short to compact",
    "compaction threshold is at",
)


def clean_reply(text: str) -> str:
    """Keep harness notices but label them, so they are not read as the answer.

    They are useful diagnostics: "Auto-compaction skipped" means the harness
    thought the context was at the compaction threshold and asked for a
    compaction, but had nothing to summarise at that instant. It is not
    truncation of the reply, but it does mean the context is near the limit.
    """
    kept, tagged = [], 0
    for line in (text or "").splitlines():
        if any(p.lower() in line.lower() for p in NOISE_PATTERNS):
            kept.append("[harness notice] " + line.strip())
            tagged += 1
        else:
            kept.append(line)
    if tagged:
        log(f"labelled {tagged} harness notice line(s)")
    return "\n".join(kept).strip()



def skills_listing() -> str:
    """Installed prime-agent skills, read straight from disk (no model call)."""
    root = os.path.expanduser("~/.prime/agent/skills")
    rows = []
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return "no skills directory at " + root
    for name in names:
        path = os.path.join(root, name, "SKILL.md")
        desc = ""
        try:
            with open(path, encoding="utf-8") as f:
                lines = f.read().splitlines()
        except OSError:
            lines = []
        for i, line in enumerate(lines[:40]):
            if line.lower().startswith("description:"):
                desc = line.split(":", 1)[1].strip()
                if desc in (">", "|", ">-", "|-", ">+", "|+"):
                    # YAML block scalar: join the indented lines that follow.
                    parts = []
                    for nxt in lines[i + 1:]:
                        if not nxt.strip() or not nxt.startswith((" ", "\t")):
                            break
                        parts.append(nxt.strip())
                        if len(" ".join(parts)) > 110:
                            break
                    desc = " ".join(parts)
                break
        rows.append(f"- {name}" + (f" — {desc[:90]}" if desc else ""))
    return (f"skills in {root} ({len(rows)}):\n" + "\n".join(rows) +
            "\n\nUse one by asking for it by name, e.g. 'use the grill-me skill on "
            "this plan'.")


def mcp_listing() -> str:
    """The MCP servers configured for prime-agent."""
    path = os.path.expanduser("~/.prime/agent/settings.json")
    try:
        with open(path, encoding="utf-8") as f:
            servers = (json.load(f).get("mcpServers") or {})
    except Exception as e:                                 # noqa: BLE001
        return f"could not read {path}: {e}"
    if not servers:
        return "no MCP servers configured"
    out = [f"MCP servers ({len(servers)}):"]
    for name, cfg in servers.items():
        cmd = " ".join([cfg.get("command", "")] + list(cfg.get("args") or []))
        out.append(f"- {name}: {cmd}")
    out.append("\nAsk for one by name, e.g. 'list the notes in my Obsidian vault'.")
    return "\n".join(out)



INVENTORY_START = "<!-- inventory:start -->"
INVENTORY_END = "<!-- inventory:end -->"


def skill_names() -> list:
    root = os.path.expanduser("~/.prime/agent/skills")
    try:
        return sorted(n for n in os.listdir(root)
                      if os.path.isfile(os.path.join(root, n, "SKILL.md")))
    except OSError:
        return []


def mcp_names() -> list:
    path = os.path.expanduser("~/.prime/agent/settings.json")
    try:
        with open(path, encoding="utf-8") as f:
            return sorted(json.load(f).get("mcpServers") or {})
    except Exception:                                      # noqa: BLE001
        return []


def regenerate_inventory() -> None:
    """Keep the chit-chat inventory in AGENTS.md, so the model never has to guess.

    A 1.7B model will happily invent module names instead of looking at the
    filesystem, so the answer to "what skills/MCP tools do we have" is written
    into its context by the bridge instead of being discovered at runtime.
    """
    path = os.path.join(os.path.dirname(os.path.dirname(chat_dir(0))), "AGENTS.md")
    skills = skill_names()
    mcps = mcp_names()
    block = (f"{INVENTORY_START}\n"
             f"## Current inventory (maintained by the bridge -- do not guess)\n"
             f"Skills ({len(skills)}): {', '.join(skills) or 'none'}\n"
             f"MCP servers ({len(mcps)}): {', '.join(mcps) or 'none'}\n"
             f"{INVENTORY_END}\n")
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        text = ""
    if INVENTORY_START in text and INVENTORY_END in text:
        head, rest = text.split(INVENTORY_START, 1)
        _, tail = rest.split(INVENTORY_END, 1)
        text = head + block + tail.lstrip("\n")
    else:
        text = block + "\n" + text
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        log(f"inventory refreshed: {len(skills)} skills, {len(mcps)} MCP servers")
    except OSError as e:
        log(f"could not write inventory: {e}")



def system_addendum() -> str:
    """Facts the model must not guess: the live inventory and REPL rules.

    AGENTS.md discovery was not picking the file up in these chat directories,
    so the same facts are appended to the system prompt explicitly.
    """
    skills = ", ".join(skill_names()) or "none"
    mcps = ", ".join(mcp_names()) or "none"
    return (
        "Environment facts (authoritative, do not guess or invent module names):\n"
        f"- Installed skills: {skills}. Each is ~/.prime/agent/skills/<name>/SKILL.md"
        " (+ .py when the skill ships code).\n"
        f"- MCP servers configured: {mcps} (~/.prime/agent/settings.json).\n"
        "- In the python_repl kernel only these helpers exist: bash(), stdout, rename;"
        " the RLM API is rlm.spawn/find_models/collect/list_subagents/"
        "delete_subagent/create_session/progress_note, agent_message.send,"
        " agent_observe, compact, goal, refine, attach_image. All of them are async"
        " -- call them with await. There is no dist_app_skills or skills module.\n"
        "- Images: to see one, call `await attach_image('/abs/path.png')` in the"
        " python_repl first (only models that declare image input can see it).\n"
        "- The user is on Bale: plain text only, no markdown tables. Save an image in"
        " the working directory to show a chart/table."
    )



IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
PA_IMAGE_AUTO_SWITCH = os.environ.get("PA_IMAGE_AUTO_SWITCH", "1") not in ("0", "false")


def download_bale_file(file_id: str, dest: str) -> bool:
    """Fetch a photo/document the user sent (Bale getFile + file URL)."""
    try:
        out = api("getFile", file_id=file_id)
        path = (out.get("result") or {}).get("file_path")
        if not path:
            log(f"getFile gave no file_path for {file_id}")
            return False
        base = API.split("/bot", 1)[0]          # https://tapi.bale.ai
        url = f"{base}/file/bot{TOKEN}/{path}"
        with urllib.request.urlopen(url, timeout=180) as r, open(dest, "wb") as f:
            f.write(r.read())
        log(f"downloaded {os.path.basename(dest)} ({os.path.getsize(dest)} B)")
        return True
    except Exception as e:                                 # noqa: BLE001
        log(f"download failed: {e}")
        return False


def _ocr_xiaomi(path: str) -> str:
    try:
        r = subprocess.run([os.path.expanduser("~/.local/bin/xiaomiocr"), "ocr",
                            path], capture_output=True, text=True, timeout=300)
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception as e:                                 # noqa: BLE001
        log(f"xiaomiocr failed: {e}")
        return ""


def _ocr_gemma(path: str) -> str:
    try:
        import base64
        b64 = base64.b64encode(open(path, "rb").read()).decode()
        body = {"model": "gemma-4-e2b", "temperature": 0, "max_tokens": 1200,
                "messages": [{"role": "user", "content": [
                    {"type": "text", "text": "Transcribe every line of text in "
                     "this image exactly, keeping all digits and punctuation."},
                    {"type": "image_url",
                     "image_url": {"url": "data:image/png;base64," + b64}}]}]}
        req = urllib.request.Request(
            "http://127.0.0.1:8081/v1/chat/completions",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=300) as r:
            out = json.loads(r.read().decode())
        return (out["choices"][0]["message"].get("content") or "").strip()
    except Exception as e:                                 # noqa: BLE001
        log(f"gemma vision failed: {e}")
        return ""


def _ocr_lfm3vl(path: str, lang: str = "en") -> str:
    """LFM3-VL-2B (LiquidAI vision) through its llama.cpp server on :1252."""
    try:
        import base64
        b64 = base64.b64encode(open(path, "rb").read()).decode()
        prompt = ("Transcribe every line of text in this image exactly, keeping "
                  "all digits and punctuation.")
        body = {"model": "lfm3-vl-2b", "temperature": 0.1, "top_k": 50,
                "max_tokens": 900, "messages": [{"role": "user", "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url",
                     "image_url": {"url": "data:image/png;base64," + b64}}]}]}
        req = urllib.request.Request(
            "http://127.0.0.1:1252/v1/chat/completions",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=600) as r:
            out = json.loads(r.read().decode())
        return (out["choices"][0]["message"].get("content") or "").strip()
    except Exception as e:                                 # noqa: BLE001
        log(f"lfm3-vl vision failed: {e}")
        return ""


def ocr_text(path: str) -> tuple:
    """Read an image. Latin pages: Xiaomi-OCR. Persian pages: Gemma-4-E2B vision.

    Measured on properly shaped Persian (pango/Vazirmatn): Xiaomi mangles Persian
    digits (۲۵۰۰۰۰ -> ۲۵۰۰۰۰۰, ۱۴۰۵-۲۲۱ -> ۱۴۵۰۵-۲۳۱) while Gemma gets them right;
    on Latin both are exact and Xiaomi is ~2.5x faster.
    """
    engine = os.environ.get("PA_IMAGE_ENGINE", "auto").lower()
    if engine == "xiaomi":
        return _ocr_xiaomi(path), "xiaomi-ocr"
    if engine == "gemma":
        return _ocr_gemma(path), "gemma-4-e2b vision"
    if engine == "lfm3vl":
        return _ocr_lfm3vl(path), "lfm3-vl-2b"
    x = _ocr_xiaomi(path)
    if x and not re.search(r"[\u0600-\u06FF]", x):
        # Latin page: prefer the LFM vision model when it is resident, fall back
        # to Xiaomi (measured equal accuracy, Xiaomi ~1.7x faster).
        v = _ocr_lfm3vl(path)
        if v:
            return v, "lfm3-vl-2b (LiquidAI vision)"
        return x, "xiaomi-ocr"
    g = _ocr_gemma(path)
    if g:
        return g, "gemma-4-e2b vision (Persian page)"
    return x, "xiaomi-ocr"


def image_prompt(chat_id: int, path: str, caption: str) -> str:
    """Turn an incoming image into a prompt the current model can act on."""
    m = current_model(chat_id) or {}
    supports_image = "image" in (m.get("input") or ["text"])
    note = f"The user sent an image, saved at {path}."
    if caption:
        note += f" Caption/request from the user: {caption}"
    if supports_image:
        return (note + "\nFirst run this in the Python REPL: "
                f"await attach_image('{path}') -- then answer from what you see "
                "in the image.")
    # A Persian page needs the vision model; Xiaomi mangles Persian digits.
    if PA_IMAGE_AUTO_SWITCH:
        x = _ocr_xiaomi(path)
        if x and re.search(r"[\u0600-\u06FF]", x) and m.get("id") != "gemma":
            target = model_by_id("gemma")
            if target and set_model(chat_id, "gemma"):
                note_engine = ensure_model(target)
                log(f"image: persian text found, switched chat {chat_id} to "
                    f"gemma ({note_engine})")
                return (note + "\nFirst run this in the Python REPL: "
                        f"await attach_image('{path}') -- then answer from what "
                        "you see in the image. (The chat was switched to the "
                        "vision model because this looks like Persian, whose "
                        "digits a small OCR model gets wrong; switch back with "
                        "/model lfm3.)")
        text = x
        engine = "xiaomi-ocr"
    else:
        text, engine = ocr_text(path)
    if text:
        return (note + f"\nThe text extracted from the image ({engine}):\n"
                f"---\n{text}\n---\nAnswer the user from this text.")
    return (note + "\nNo OCR engine could read it (nothing was extracted). Tell "
            "the user that, and suggest switching model with /model gemma, which "
            "can see images.")


def log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    print(line, flush=True)
    try:
        with open(LOG, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def api(method: str, **params):
    if not TOKEN:
        raise SystemExit("BALE_TOKEN is not set")
    url = API.format(token=TOKEN, method=method)
    data = urllib.parse.urlencode(
        {k: v for k, v in params.items() if v is not None}).encode()
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, data=data)
            with urllib.request.urlopen(req, timeout=90) as r:
                out = json.loads(r.read().decode())
            if not out.get("ok"):
                log(f"api {method} not ok: {out.get('description')}")
            return out
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
            if attempt == 2:
                log(f"api {method} failed: {e}")
                return {"ok": False}
            time.sleep(2 * (attempt + 1))
    return {"ok": False}


def send(chat_id: int, text: str) -> None:
    text = text or "(empty reply)"
    for i in range(0, len(text), MAX_CHUNK):
        api("sendMessage", chat_id=chat_id, text=text[i:i + MAX_CHUNK])


def typing(chat_id: int) -> None:
    api("sendChatAction", chat_id=chat_id, action="typing")


def clean(out: str) -> str:
    lines = []
    for raw in ANSI.sub("", out).splitlines():
        s = raw.rstrip()
        if not s.strip():
            continue
        if any(s.lstrip().startswith(n) or s.startswith(n) for n in NOISE):
            continue
        lines.append(s)
    return "\n".join(lines).strip()


def chat_dir(chat_id: int) -> str:
    d = os.path.join(WORKDIR, "chats", str(chat_id))
    os.makedirs(os.path.join(d, ".sessions"), exist_ok=True)
    return d


def session_root(chat_id: int) -> str:
    return os.path.join(chat_dir(chat_id), ".sessions")


def model_session_dir(chat_id: int, model: dict = None) -> str:
    """Each model gets its own history: switching models must not replay a
    session that is too large for the other model's context window."""
    m = model or current_model(chat_id) or {}
    d = os.path.join(session_root(chat_id), str(m.get("id", "_")))
    os.makedirs(d, exist_ok=True)
    return d


def has_session(chat_id: int) -> bool:
    try:
        return any(n.endswith(".jsonl") for n in os.listdir(
            model_session_dir(chat_id)))
    except OSError:
        return False


REPL_TOOLS = {"python_repl", "bash", "terminal"}
LAST_TOOL_ERROR: dict = {}
REPL_NOTICES = os.environ.get("PA_REPL_NOTICES", "1") not in ("0", "false", "")
REPL_NOTICE_MAX = int(os.environ.get("PA_REPL_NOTICE_MAX", "10"))


def _tool_notice(kind: str, name: str, payload: dict, seconds=None) -> str:
    """One short line about a REPL/tool execution."""
    if kind == "start":
        args = payload.get("args") or {}
        snippet = (args.get("code") or args.get("command") or "").strip()
        snippet = " ".join(snippet.split())
        if len(snippet) > 110:
            snippet = snippet[:107] + "..."
        return f"▶ {name} started: {snippet}" if snippet else f"▶ {name} started"
    res = payload.get("result") or {}
    details = res.get("details") or {}
    out = (details.get("stdout") or "").strip() or (res.get("content") or [{}])[0].get("text", "")
    out = " ".join(str(out).split())
    if len(out) > 110:
        out = out[:107] + "..."
    failed = payload.get("isError") or details.get("status") not in (None, "ok")
    dur = details.get("durationMs")
    if dur is None and seconds is not None:
        dur = int(seconds * 1000)
    head = f"⏹ {name} {'failed' if failed else 'finished'}"
    if dur is not None:
        head += f" ({dur / 1000:.2f}s)"
    return head + (f": {out}" if out else "")


def ask_agent(chat_id: int, text: str, raw_command: bool = False) -> str:
    d = chat_dir(chat_id)
    m = current_model(chat_id)
    if not m:
        return "⚠ no model configured (see ~/AI/prime-bale/models.json)"
    # Slash commands are client-side: passing --provider/--model makes
    # prime-agent treat them as plain text and hand them to the model, so the
    # command path gets no model override.
    if not raw_command:
        # A previously used model may have taken the GPU (one resident model at a
        # time), so make sure this model's server is the one running.
        state = ensure_model(m)
        if state not in ("up", "cloud"):
            return (f"⚠ the {m['id']} server is not running ({state}). Try "
                    f"/model to pick another model, or /status.")
    cmd = [AGENT, "--offline", "-p"]
    if not raw_command:
        cmd += ["--provider", m["provider"], "--model", m["model"],
                "--mode", "json"]
    key_env = m.get("api_key_env")
    if key_env:
        key = os.environ.get(key_env, "").strip()
        if not key:
            return (f"⚠ {m['id']} needs the env var {key_env} and it is empty; "
                    f"switch back with /model")
        cmd += ["--api-key", key]
    if not raw_command:
        cmd += ["--append-system-prompt", system_addendum()]
    cmd += ["--cwd", d, "--session-dir", model_session_dir(chat_id, m)]
    if has_session(chat_id) and not raw_command:
        cmd.append("-c")
    cmd += ["--", text]

    log(f"agent start chat={chat_id} model={m['id']} "
        f"resume={has_session(chat_id)} chars={len(text)} mode="
        f"{'json' if not raw_command else 'text'}")
    t0 = time.time()
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, bufsize=1)
    except Exception as e:                                # noqa: BLE001
        log(f"agent error chat={chat_id}: {e}")
        return f"⚠ agent failed to start: {e}"

    plain, answers, notices = [], [], 0
    tool_starts, stderr_chunks = {}, []
    timed_out = False
    for line in iter(p.stdout.readline, ""):
        if time.time() - t0 > AGENT_TIMEOUT:
            p.kill()
            timed_out = True
            break
        line = line.rstrip("\n")
        if not line.strip():
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            plain.append(line)
            continue
        kind = ev.get("type")
        if kind == "tool_execution_start":
            name = ev.get("toolName") or "?"
            tool_starts[ev.get("toolCallId")] = time.time()
            if REPL_NOTICES and name in REPL_TOOLS and notices < REPL_NOTICE_MAX:
                notices += 1
                log(f"repl start chat={chat_id} tool={name}")
                send(chat_id, _tool_notice("start", name, ev))
        elif kind == "tool_execution_end":
            name = ev.get("toolName") or "?"
            if ev.get("isError"):
                res = ev.get("result") or {}
                text = (res.get("content") or [{}])[0].get("text", "")
                LAST_TOOL_ERROR[chat_id] = f"{name}: {str(text).strip()[:400]}"
            started = tool_starts.pop(ev.get("toolCallId"), None)
            if REPL_NOTICES and name in REPL_TOOLS and notices < REPL_NOTICE_MAX:
                notices += 1
                secs = (time.time() - started) if started else None
                log(f"repl end chat={chat_id} tool={name} "
                    f"err={bool(ev.get('isError'))}")
                send(chat_id, _tool_notice("end", name, ev, secs))
        elif kind in ("message_end", "turn_end"):
            msg = ev.get("message") or {}
            if msg.get("role") == "assistant":
                chunk = "".join(b.get("text", "") for b in
                                (msg.get("content") or [])
                                if isinstance(b, dict) and b.get("type") == "text")
                if chunk.strip():
                    answers.append(chunk.strip())
    try:
        p.wait(timeout=30)
    except subprocess.TimeoutExpired:
        p.kill()
        timed_out = True
    err = clean(p.stderr.read() or "") if p.stderr else ""
    p.stdout.close()
    if p.stderr:
        p.stderr.close()
    dt = time.time() - t0
    if timed_out:
        log(f"agent TIMEOUT chat={chat_id} after {dt:.0f}s")
        return ("⏱ The agent took too long and was stopped. Try a smaller "
                "request, or /new to start fresh.")

    # message_end and turn_end both carry the assistant text; the last one is
    # the complete answer, so take it instead of concatenating (which repeated
    # the same paragraph twice).
    out = ""
    for chunk in reversed(answers):
        if chunk.strip():
            out = chunk.strip()
            break
    out = out or "\n".join(plain).strip()
    log(f"agent done chat={chat_id} model={m['id']} in {dt:.1f}s "
        f"exit={p.returncode} out={len(out)}B err={len(err)}B "
        f"repl_notices={notices} session="
        f"{'resumed' if has_session(chat_id) else 'new'}")
    if err.strip() and p.returncode not in (0, None):
        log(f"agent stderr tail: {err.strip()[-500:]!r}")
    RUN_STATS.setdefault(chat_id, []).append(
        {"model": m["id"], "seconds": round(dt, 1), "exit": p.returncode,
         "out_bytes": len(out), "at": time.time()})
    del RUN_STATS[chat_id][:-20]
    snippets = improvement_snippets(out)
    if snippets and chat_id != OWNER_CHAT:
        notify_owner("💡 improvement proposed in chat " + str(chat_id) +
                     " (model " + m["id"] + "):\n\n" +
                     "\n".join("- " + x for x in snippets), chat_id)
    if p.returncode != 0 and not out:
        return "⚠ agent error:\n" + (err[-1500:] or f"exit {p.returncode}")
    if not out and err:
        return err[-1500:]
    return out or "(no reply)"


HELP = (
    "Prime Agent روی بله.\n"
    "هر درخواستی بنویس؛ ایجنت در پوشه‌ی مخصوص همین چت کار می‌کند و گفتگو را "
    "به یاد می‌آورد.\n"
    "\n"
    "— دستورهای این پل —\n"
    "/help            همین راهنما\n"
    "/status          مدل، سرور مدل، صف، تاریخچه\n"
    "/model           فهرست مدل‌ها\n"
    "/model <n|id>    سوییچ مدل (lfm3 | gemma | sani)\n"
    "/new             نشست را پاک کن و از نو شروع کن\n"
    "\n"
    "— دستورهای خود prime-agent (از اینجا هم کار می‌کنند) —\n"
    "/context         مصرف context و توکن (alias: /usage)\n"
    "/session         شناسه‌ی نشست، مسیر لاگ، عمق، هدف\n"
    "/goal [متن]      هدف پایدار را ببین/بگذار (pause|resume|clear)\n"
    "/compact [راهنما] فشرده‌سازی context همین نشست\n"
    "/refine [--global] [متن]  اصلاح یادداشت‌ها/اسکیل‌ها/حافظه‌ی هارنس\n"
    "/autonomous      حالت خودکار و بودجه‌اش\n"
    "/telemetry       وضعیت تلمتری\n"
    "/changelog       تغییرات نسخه‌های prime-agent\n"
    "\n"
    "— فقط در TUI تعاملی (اینجا فرستاده نمی‌شوند) —\n"
    "/settings /model /effort /thinking /fast /tier /export /import /share\n"
    "/copy /btw /side /name /rename /logs /traces /hotkeys /fork /clone\n"
    "/tree /login /logout /plugins /reload /speed /system-prompt\n"
    "/update /nightly /factory /rlm-max-depth /heartbeat /heartbeats\n"
    "/resume /quit\n"
    "برای این‌ها در ترمینال prime-agent را باز کن.\n"
    "\n"
    "تصویرها و فایل‌هایی که ایجنت در workspace بنویسد، خودکار همین‌جا "
    "فرستاده می‌شوند (png/jpg/webp/gif به‌صورت عکس، بقیه به‌صورت فایل).\n"
    "موفق‌ترین نتیجه با درخواست انگلیسی است؛ مدل محلی در فارسی ضعیف‌تر است."
)


def reset_chat(chat_id: int) -> None:
    root = session_root(chat_id)
    for base, _dirs, files in os.walk(root):
        for name in files:
            try:
                os.remove(os.path.join(base, name))
            except OSError:
                pass
    log(f"session reset chat={chat_id} (all models)")


def healthy() -> str:
    rel = os.environ.get("PA_HEALTH", "http://127.0.0.1:1250/health")
    try:
        with urllib.request.urlopen(rel, timeout=4) as r:
            return "up" if "ok" in r.read().decode() else "unexpected answer"
    except Exception as e:                                # noqa: BLE001
        return f"down ({e.__class__.__name__})"


def MODEL_LABEL(chat_id: int) -> str:
    return current_model(chat_id).get("id", "?")


def worker(q: "queue.Queue") -> None:
    while True:
        chat_id, text = q.get()
        try:
            if text in ("/start", "/help"):
                send(chat_id, HELP)
            elif text == "/model" or text.startswith("/model "):
                arg = text[len("/model"):].strip()
                if not arg:
                    send(chat_id, model_listing(chat_id))
                else:
                    target = None
                    if arg.isdigit():
                        idx = int(arg) - 1
                        ms = models()
                        target = ms[idx]["id"] if 0 <= idx < len(ms) else None
                    else:
                        target = arg if model_by_id(arg) else None
                    m = set_model(chat_id, target) if target else None
                    if not m:
                        send(chat_id, "unknown model. " + model_listing(chat_id))
                    else:
                        note = ensure_model(m)
                        send(chat_id, f"model switched to {m['id']} "
                                      f"({m.get('label', m['model'])})\n"
                                      f"server: {note}")
            elif text in ("/skills", "/skill"):
                regenerate_inventory()
                send(chat_id, skills_listing())
            elif text in ("/mcp", "/mcps"):
                regenerate_inventory()
                send(chat_id, mcp_listing())
            elif text == "/status":
                cur = current_model(chat_id)
                send(chat_id, f"model: {cur.get('id')} ({cur.get('provider')}"
                              f"/{cur.get('model')})\n"
                              f"model server: {model_health(cur)}\n"
                              f"session: {'yes' if has_session(chat_id) else 'new'}\n"
                              f"queue: {q.qsize()} waiting\n"
                              f"last runs: " + str(RUN_STATS.get(chat_id, [])[-1:]))
            elif text == "/new":
                reset_chat(chat_id)
                send(chat_id, "Session cleared. Send the next request.")
            elif text.split()[0].lower() in AGENT_CMDS_OK and len(text) > 1:
                cmd = text.split()[0].lower()
                out = ask_agent(chat_id, text, raw_command=True)
                send(chat_id, clean_reply(out) or f"{cmd}: no output")
            elif text.split()[0].lower() in AGENT_CMDS_TUI and len(text) > 1:
                cmd = text.split()[0].lower()
                send(chat_id, f"{cmd} only exists inside the interactive TUI "
                              f"({AGENT_CMDS_TUI[cmd]}). Send it in the terminal "
                              f"with `prime-agent`, or use /help here.")
            else:
                tokens = session_tokens(chat_id)
                if tokens > MAX_SESSION_TOKENS:
                    reset_chat(chat_id)
                    send(chat_id, f"(history reached ~{tokens} tokens, close to "
                                  f"the model window, so I started a fresh "
                                  f"session; the old one is still on disk)")
                    log(f"auto-reset session chat={chat_id} tokens={tokens}")

                typing(chat_id)
                started = time.time()
                stop_typing = threading.Event()
                threading.Thread(target=typing_loop,
                                 args=(chat_id, stop_typing, started),
                                 daemon=True).start()
                notice = threading.Timer(
                    PROGRESS_AFTER,
                    lambda: send(chat_id,
                                 f"still working ({MODEL_LABEL(chat_id)}, "
                                 f"{PROGRESS_AFTER}s+) - long step, not stuck"))
                notice.start()
                try:
                    reply = ask_agent(chat_id, text)
                finally:
                    stop_typing.set()
                    notice.cancel()

                media = list(dict.fromkeys(
                    media_from_run(chat_id, started - 1) +
                    media_from_reply(reply)))
                sent_now = []
                for path in media[:6]:
                    if send_file(chat_id, path, caption="from the agent"):
                        sent_now.append(path)
                if sent_now:
                    mark_sent(chat_id, sent_now)
                if media:
                    log(f"uploaded {len(sent_now)} artefact(s) chat={chat_id}")
                reply = clean_reply(reply)
                if not (reply or "").strip():
                    tail = LAST_TOOL_ERROR.get(chat_id, "")
                    reply = ("the model returned no text this time"
                             + (f". Last tool output:\n{tail}" if tail else
                                " (empty output; usually the context was "
                                "exhausted). Try again, or /new."))
                send(chat_id, reply)
        except Exception as e:                            # noqa: BLE001
            log(f"worker error chat={chat_id}: {e}")
            try:
                send(chat_id, f"⚠ internal error: {e}")
            except Exception:                             # noqa: BLE001
                pass
        finally:
            q.task_done()


def main() -> int:
    regenerate_inventory()
    if not TOKEN:
        print("BALE_TOKEN missing (source ~/AI/prime-bale/.env)", file=sys.stderr)
        return 2
    os.makedirs(WORKDIR, exist_ok=True)
    me = api("getMe").get("result", {})
    ms = models()
    log(f"bridge start as @{me.get('username')} (id {me.get('id')}), "
        f"agent={AGENT}, models={[m['id'] for m in ms]}, "
        f"default={registry().get('default')}")

    q: "queue.Queue" = queue.Queue()
    threading.Thread(target=worker, args=(q,), daemon=True).start()

    offset = None
    while True:
        out = api("getUpdates", offset=offset, timeout=50,
                  allowed_updates=json.dumps(["message"]))
        for upd in out.get("result", []) or []:
            offset = upd["update_id"] + 1
            msg = upd.get("message") or {}
            chat_id = (msg.get("chat") or {}).get("id")
            text = (msg.get("text") or "").strip()
            if not chat_id:
                continue
            if not text:
                photo = msg.get("photo") or []
                doc = msg.get("document") or {}
                file_id = None
                name = msg.get("caption") or ""
                if isinstance(photo, list) and photo:
                    file_id = (photo[-1] or {}).get("file_id")
                elif doc.get("file_id") and str(doc.get("mime_type", "")).startswith("image/"):
                    file_id = doc["file_id"]
                if not file_id:
                    send(chat_id, "Send text, or an image file (png/jpg) and I "
                                  "will read it.")
                    continue
                dest = os.path.join(chat_dir(chat_id),
                                    f"incoming_{int(time.time())}.png")
                if not download_bale_file(file_id, dest):
                    send(chat_id, "I could not download that file from Bale.")
                    continue
                text = image_prompt(chat_id, dest, name)
                log(f"recv chat={chat_id} image={os.path.basename(dest)} "
                    f"caption={name[:60]!r}")
            log(f"recv chat={chat_id} {text[:80]!r}")
            q.put((chat_id, text))
        if not (out.get("result") or []):
            time.sleep(1)


if __name__ == "__main__":
    sys.exit(main())
