"""Shared Feishu configuration, HTTP client, and private JSON stores (stdlib only)."""

import base64
from contextlib import contextmanager
import copy
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import time
from typing import Any, Dict, Optional
from urllib import error, parse, request

CONFIG_PATH = Path.home() / ".gemini" / "config" / "notify.json"
AGY_HOME = Path.home() / ".gemini" / "antigravity-cli"
TOKEN_CACHE_PATH = AGY_HOME / "feishu_token.json"
MESSAGE_MAP_PATH = AGY_HOME / "feishu_msg_map.json"
SESSION_THREADS_PATH = AGY_HOME / "feishu_session_threads.json"
LIVE_SESSIONS_PATH = AGY_HOME / "feishu_live_sessions.json"
INBOX_DIR = AGY_HOME / "feishu_inbox"
DOMAINS = {"feishu": "https://open.feishu.cn", "lark": "https://open.larksuite.com"}
DEFAULT_ANCHOR_SUMMARY_CHARS = 500
DEFAULT_QUESTION_ANCHOR_CHARS = 900
DEFAULT_ANCHOR_BUMP_SECONDS = 600
DEFAULT_MAX_BODY_CHARS = 4000
MAX_ANCHOR_SUMMARY_BYTES = 3000
MAX_QUESTION_ANCHOR_BYTES = 5000
MAX_CARD_BODY_BYTES = 20000
MAX_BODY_CHUNKS = 6
_OPEN_ID_RE = re.compile(r"^ou_[A-Za-z0-9_-]+$")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)(?:\s+#+)?\s*$")
_OPEN_FENCE_RE = re.compile(r"^\s{0,3}(`{3,})([^`]*)$")
_CLOSE_FENCE_RE = re.compile(r"^\s{0,3}(`{3,})\s*$")
DEFAULT_CONFIG = {
    "enabled": True,
    "min_turn_seconds": 20,
    "notify_on_question": True,
    "macos": {"enabled": True, "sound": "Glass", "activate_bundle_id": "com.microsoft.VSCode"},
    "feishu": {
        "enabled": False,
        "mode": "app",
        "delivery_mode": "thread",
        "domain": "feishu",
        "app_id": "",
        "app_secret": "",
        "default_chat_id": "",
        "allowed_open_ids": [],
        "auto_start_bridge": True,
        "notify_events": {"question": True, "error": True, "turn_done": True, "codex_worker": False},
        "bindings": {},
        "webhook_url": "",
        "secret": "",
    },
}


def read_json(path: Path) -> Dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def atomic_write_json(path: Path, data: Dict[str, Any]) -> None:
    """Replace a JSON file atomically; temporary and final files are private."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


@contextmanager
def json_lock(path: Path):
    """Lock a separate inode so replacing the data file preserves the lock."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".lock")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def load_config() -> Dict[str, Any]:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    raw = read_json(CONFIG_PATH)
    for key in ("enabled", "min_turn_seconds", "notify_on_question", "notify_subagents"):
        if key in raw:
            cfg[key] = raw[key]
    for section in ("macos", "feishu"):
        if isinstance(raw.get(section), dict):
            cfg[section].update(raw[section])
    fs = cfg["feishu"]
    raw_fs = raw.get("feishu") if isinstance(raw.get("feishu"), dict) else {}
    events = raw_fs.get("notify_events")
    fs["notify_events"] = dict(DEFAULT_CONFIG["feishu"]["notify_events"])
    if isinstance(events, dict):
        fs["notify_events"].update(events)
    if not isinstance(fs.get("bindings"), dict):
        fs["bindings"] = {}
    env_hook = os.environ.get("FEISHU_WEBHOOK_URL", "").strip()
    if env_hook and not fs.get("webhook_url"):
        fs.update(webhook_url=env_hook, enabled=True)
    if "mode" not in raw_fs:
        fs["mode"] = "webhook" if fs.get("webhook_url") and not fs.get("app_id") else "app"
    fs["delivery_mode"] = normalize_delivery_mode(fs.get("delivery_mode"))
    return cfg


def normalize_delivery_mode(value):
    return value if value in ("thread", "card_only", "stream") else "thread"


def resolve_feishu_route(cfg, project_root, conversation_id, chat_id_override="") -> Optional[str]:
    """Return a target ID, an empty string if unset, or None for a muted binding."""
    if chat_id_override:
        return chat_id_override
    fs = cfg.get("feishu") or {}
    bindings = fs.get("bindings") or {}
    for key in (f"conversation:{conversation_id}" if conversation_id else None,
                f"project:{project_root}" if project_root else None):
        binding = bindings.get(key)
        if isinstance(binding, dict):
            if binding.get("enabled") is False:
                return None
            if binding.get("chat_id"):
                return str(binding["chat_id"])
    return str(fs.get("default_chat_id") or "")


def should_notify_feishu_event(cfg, event_type) -> bool:
    fs = cfg.get("feishu") or {}
    if not cfg.get("enabled", True) or not fs.get("enabled"):
        return False
    if event_type == "test":
        return True
    defaults = DEFAULT_CONFIG["feishu"]["notify_events"]
    events = fs.get("notify_events") or {}
    return bool(events.get(event_type, defaults.get(event_type, False)))


def resolve_commander_info(project_root, conversation_id) -> Dict[str, Any]:
    if not project_root or not conversation_id:
        return {}
    workflow = read_json(Path(project_root) / ".agy-codex" / "workflow.json")
    commanders = workflow.get("commanders")
    if isinstance(commanders, list):
        for commander in commanders:
            if isinstance(commander, dict) and commander.get("conversation_id") == conversation_id:
                return {key: commander.get(key, "") for key in ("id", "title", "role", "status")}
    return {}


def resolve_session_title(project_root, conversation_id, fallback_title="") -> str:
    """Resolve a human-readable session title from workflow.json, fallback, or CLI DB."""
    commander = resolve_commander_info(project_root, conversation_id)
    for candidate in (commander.get("title"), fallback_title):
        title = " ".join(str(candidate or "").split())
        if title:
            return title
    if conversation_id:
        db = AGY_HOME / "conversation_summaries.db"
        if db.is_file():
            try:
                with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=1) as connection:
                    row = connection.execute(
                        "SELECT title FROM conversation_summaries WHERE conversation_id = ?",
                        (conversation_id,),
                    ).fetchone()
                if row and row[0]:
                    title = " ".join(str(row[0]).split())
                    if title:
                        return title
            except (sqlite3.Error, OSError, ValueError):
                pass
    return ""


def format_session_title(project_root, conversation_id, fallback_title="") -> str:
    """Format Feishu topic/card title as '<project> · <session_title>' without cmd-N."""
    project_name = (Path(project_root).name if project_root else "") or "Antigravity"
    session_title = resolve_session_title(project_root, conversation_id, fallback_title)
    return f"{project_name} · {session_title}" if session_title else project_name


def api_base(domain: str) -> str:
    if domain not in DOMAINS:
        raise ValueError("Unsupported Feishu domain (expected feishu or lark)")
    return DOMAINS[domain]


def _post_json(url, payload, token=""):
    return _request_json("POST", url, payload, token)


def _request_json(method, url, payload, token="", timeout=8):
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = request.Request(url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                          headers=headers, method=method)
    try:
        with request.urlopen(req, timeout=timeout) as response:
            result = json.loads(response.read().decode("utf-8"))
    except error.HTTPError as exc:
        raise RuntimeError(f"Feishu HTTP error {exc.code}") from None
    except (OSError, ValueError):
        raise RuntimeError("Feishu request failed or returned invalid JSON") from None
    if not isinstance(result, dict):
        raise RuntimeError("Invalid Feishu response")
    return result


def _check_response(result):
    code = result.get("code", result.get("StatusCode"))
    if code != 0:
        message = result.get("msg") or result.get("StatusMessage") or "Unknown Feishu API error"
        raise RuntimeError(f"Feishu API error {code}: {message}")


def get_tenant_access_token(app_id, app_secret, domain="feishu") -> str:
    if not app_id or not app_secret:
        raise ValueError("Feishu app_id and app_secret are required")
    base = api_base(domain)
    key = f"{domain}:{app_id}"
    with json_lock(TOKEN_CACHE_PATH):
        cache = read_json(TOKEN_CACHE_PATH)
        cached = cache.get(key)
        if isinstance(cached, dict):
            try:
                if cached.get("token") and float(cached.get("expires_at", 0)) > time.time() + 300:
                    return cached["token"]
            except (ValueError, TypeError):
                pass
        result = _post_json(f"{base}/open-apis/auth/v3/tenant_access_token/internal",
                            {"app_id": app_id, "app_secret": app_secret})
        _check_response(result)
        token = result.get("tenant_access_token")
        if not isinstance(token, str) or not token:
            raise RuntimeError("Feishu response has no tenant access token")
        try:
            expires_in = int(result.get("expire"))
        except (TypeError, ValueError):
            raise RuntimeError("Feishu response has invalid token expiry") from None
        if expires_in <= 0:
            raise RuntimeError("Feishu response has invalid token expiry")
        cache[key] = {"token": token, "expires_at": time.time() + expires_in}
        atomic_write_json(TOKEN_CACHE_PATH, cache)
        return token


def _positive_int(value, default, minimum, maximum):
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def _update_fence(line: str, fence_len: int, lang: str):
    if fence_len:
        close = _CLOSE_FENCE_RE.match(line)
        if close and len(close.group(1)) >= fence_len:
            return 0, "", True
        return fence_len, lang, False
    opened = _OPEN_FENCE_RE.match(line)
    if opened:
        info = opened.group(2).strip().split(maxsplit=1)
        return len(opened.group(1)), (info[0] if info else ""), True
    return 0, "", False


def format_feishu_markdown(text: str) -> str:
    """Convert ATX headings outside code fences to bold lines for Feishu Card v1."""
    if not text:
        return ""
    out = []
    fence_len, lang = 0, ""
    for line in str(text).replace("\r\n", "\n").splitlines():
        fence_len, lang, toggled = _update_fence(line, fence_len, lang)
        if toggled or fence_len:
            out.append(line)
            continue
        match = _HEADING_RE.match(line)
        if match:
            heading = match.group(1).strip()
            if heading and not (heading.startswith("**") and heading.endswith("**")):
                heading = f"**{heading}**"
            out.append(heading)
            continue
        out.append(line)
    return "\n".join(out).strip()


def _trim_utf8(text: str, max_chars: int, max_bytes: int) -> str:
    clipped = text[:max_chars]
    if len(clipped.encode("utf-8")) <= max_bytes:
        return clipped
    lo, hi = 0, len(clipped)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if len(clipped[:mid].encode("utf-8")) <= max_bytes:
            lo = mid
        else:
            hi = mid - 1
    return clipped[:lo]


def _fence_state(text: str):
    fence_len, lang = 0, ""
    for line in text.splitlines():
        fence_len, lang, _ = _update_fence(line, fence_len, lang)
    return fence_len, lang


def _clean_cut(text: str, max_chars: int, max_bytes: int):
    window = _trim_utf8(text, max_chars, max_bytes)
    if len(window) >= len(text):
        return window, ""
    half = len(window) // 2
    cut = -1
    for sep in ("\n\n", "\n"):
        pos = window.rfind(sep, half)
        if pos >= half:
            cut = pos
            break
    if cut <= 0:
        cut = len(window)
    head = text[:cut]
    tail = text[cut:].lstrip("\n")
    if not head:
        head = text[:1]
        tail = text[1:]
    return head, tail


def _clean_tail_cut(text: str, max_chars: int, max_bytes: int) -> str:
    """Return a clean trailing excerpt from text within char/byte limits."""
    if not text or max_chars <= 0 or max_bytes <= 0:
        return ""
    tail = text[-max_chars:]
    if len(tail.encode("utf-8")) > max_bytes:
        lo, hi = 0, len(tail)
        while lo < hi:
            mid = (lo + hi) // 2
            if len(tail[mid:].encode("utf-8")) <= max_bytes:
                hi = mid
            else:
                lo = mid + 1
        tail = tail[lo:]
    if len(tail) >= len(text):
        return tail.lstrip("\n")
    half = len(tail) // 2
    for sep in ("\n\n", "\n"):
        pos = tail.find(sep, 0, half)
        if pos != -1:
            candidate = tail[pos + len(sep):].lstrip("\n")
            if candidate:
                tail = candidate
                break
    return tail.strip()


def make_anchor_summary(text: str, max_chars: int = DEFAULT_ANCHOR_SUMMARY_CHARS,
                        max_bytes: int = MAX_ANCHOR_SUMMARY_BYTES, has_thread_detail: bool = True,
                        preserve_tail: bool = False):
    formatted = format_feishu_markdown(text)
    if len(formatted) <= max_chars and len(formatted.encode("utf-8")) <= max_bytes:
        return formatted, False
    suffix = f"\n\n> 📖 完整内容（共 {len(formatted)} 字）已折叠进话题回复" if has_thread_detail else ""
    reserve_chars = len(suffix) + 16
    reserve_bytes = len(suffix.encode("utf-8")) + 32
    avail_chars = max(1, max_chars - reserve_chars)
    avail_bytes = max(64, max_bytes - reserve_bytes)
    if preserve_tail and avail_chars >= 180 and avail_bytes >= 360:
        sep = "\n…\n\n"
        usable_chars = avail_chars - len(sep) - 12
        usable_bytes = avail_bytes - len(sep.encode("utf-8")) - 24
        head_chars = max(60, int(usable_chars * 0.35))
        head_bytes = max(120, int(usable_bytes * 0.35))
        head, rest = _clean_cut(formatted, head_chars, head_bytes)
        fence_len, _ = _fence_state(head)
        head_block = head.rstrip()
        if fence_len:
            head_block += "\n" + ("`" * fence_len)
        tail_chars = max(80, usable_chars - len(head_block))
        tail_bytes = max(160, usable_bytes - len(head_block.encode("utf-8")))
        tail_block = _clean_tail_cut(rest, tail_chars, tail_bytes)
        if tail_block:
            tail_pos = formatted.rfind(tail_block)
            entry_fence, entry_lang = _fence_state(formatted[:tail_pos]) if tail_pos > 0 else (0, "")
            if entry_fence:
                tail_block = ("`" * entry_fence) + entry_lang + "\n" + tail_block
            exit_fence, _ = _fence_state(tail_block)
            if exit_fence:
                tail_block = tail_block.rstrip() + "\n" + ("`" * exit_fence)
            combined = head_block + sep + tail_block + suffix
            if len(combined) <= max_chars and len(combined.encode("utf-8")) <= max_bytes:
                return combined, True
    head, _ = _clean_cut(formatted, avail_chars, avail_bytes)
    fence_len, _ = _fence_state(head)
    body = head.rstrip() + "…"
    if fence_len:
        body += "\n" + ("`" * fence_len)
    return body + suffix, True


def urgent_mention_prefix(cfg, chat_id: str, event_type: str) -> str:
    """Return Feishu Card v1 <at> tags for urgent events in group chats."""
    if event_type not in ("question", "error"):
        return ""
    if not chat_id or chat_id.startswith(("ou_", "user:")):
        return ""
    fs = cfg.get("feishu") or {}
    if not fs.get("mention_on_urgent", True):
        return ""
    open_ids = fs.get("allowed_open_ids")
    if not isinstance(open_ids, list):
        return ""
    seen = []
    for item in open_ids:
        uid = str(item or "").strip()
        if _OPEN_ID_RE.fullmatch(uid) and uid not in seen:
            seen.append(uid)
            if len(seen) >= 3:
                break
    return " ".join(f"<at id={uid}></at>" for uid in seen)


def split_body_chunks(text: str, max_chars: int = DEFAULT_MAX_BODY_CHARS,
                      max_bytes: int = MAX_CARD_BODY_BYTES, max_chunks: int = MAX_BODY_CHUNKS):
    formatted = format_feishu_markdown(text)
    if not formatted:
        return [""]
    chunks = []
    remaining = formatted
    safe_chars = max(1, max_chars - 64)
    safe_bytes = max(128, max_bytes - 192)
    while remaining:
        head, tail = _clean_cut(remaining, safe_chars, safe_bytes)
        if not tail:
            chunks.append(head.rstrip())
            break
        fence_len, lang = _fence_state(head)
        ticks = "`" * fence_len if fence_len else ""
        piece = head.rstrip() + (f"\n{ticks}" if fence_len else "")
        if len(chunks) + 1 >= max_chunks:
            piece += f"\n\n…（剩余约 {len(tail)} 字已省略，请在本地终端查看完整输出）"
            chunks.append(piece)
            break
        chunks.append(piece)
        remaining = (f"{ticks}{lang}\n" + tail) if fence_len else tail
    return chunks or [""]


def build_card(title, subtitle, body, template="blue", footer="") -> Dict[str, Any]:
    elements = [{"tag": "markdown", "content": (f"**{subtitle}**\n" if subtitle else "") + body}]
    if footer:
        elements.extend([{"tag": "hr"}, {"tag": "note", "elements": [{"tag": "plain_text", "content": footer}]}])
    return {"config": {"wide_screen_mode": True, "update_multi": True},
            "header": {"title": {"tag": "plain_text", "content": title}, "template": template},
            "elements": elements}


def build_session_anchor_card(title, subtitle, body, template="blue", history=None, footer="") -> Dict[str, Any]:
    card = build_card(title, subtitle, body, template)
    elements = card["elements"]
    if history and len(history) >= 2:
        elements.extend([{"tag": "hr"}, {"tag": "markdown", "content":
                         "**最近动态**\n" + "\n".join(f"- {line}" for line in history[-5:])}])
    if footer:
        elements.append({"tag": "note", "elements": [{"tag": "plain_text", "content": footer}]})
    return card


def commander_footer(commander_id, conversation_id, threaded=False):
    hint = "点下方「回复话题」或右上角回复即可转发给该 Commander" if threaded else "直接回复本条消息即可转发给该 Commander"
    return f"↩ {hint} · {commander_id or conversation_id[:8]}"


def _message_result(response):
    _check_response(response)
    message_id = (response.get("data") or {}).get("message_id")
    if not message_id:
        raise RuntimeError("Feishu response has no message_id")
    return {"ok": True, "message_id": message_id}


def send_app_card(token, chat_id, card, domain="feishu") -> Dict[str, Any]:
    try:
        if not chat_id:
            raise ValueError("No Feishu target configured")
        if chat_id.startswith("ou_"):
            receive_id_type = "open_id"
        elif chat_id.startswith("user:"):
            receive_id_type = "user_id"
            chat_id = chat_id[len("user:"):]
        else:
            receive_id_type = "chat_id"
        if not chat_id:
            raise ValueError("Empty Feishu receive_id")
        url = f"{api_base(domain)}/open-apis/im/v1/messages?receive_id_type={receive_id_type}"
        return _message_result(_post_json(url, {"receive_id": chat_id, "msg_type": "interactive",
                                                "content": json.dumps(card, ensure_ascii=False)}, token))
    except (RuntimeError, ValueError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


def update_app_card(token, message_id, card, domain="feishu") -> Dict[str, Any]:
    try:
        url = f"{api_base(domain)}/open-apis/im/v1/messages/{parse.quote(message_id, safe='')}"
        response = _request_json("PATCH", url, {"content": json.dumps(card, ensure_ascii=False)}, token)
        _check_response(response)
        return {"ok": True, "message_id": message_id}
    except (RuntimeError, ValueError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


def reply_app_message(token, message_id, content, msg_type="text", domain="feishu", reply_in_thread=False) -> Dict[str, Any]:
    try:
        content = {"text": content} if msg_type == "text" else content
        url = f"{api_base(domain)}/open-apis/im/v1/messages/{parse.quote(message_id, safe='')}/reply"
        payload = {"msg_type": msg_type, "content": json.dumps(content, ensure_ascii=False)}
        if reply_in_thread:
            payload["reply_in_thread"] = True
        return _message_result(_post_json(url, payload, token))
    except (RuntimeError, ValueError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


def reply_app_message_threaded(token, message_id, content, msg_type="text", domain="feishu") -> Dict[str, Any]:
    result = reply_app_message(token, message_id, content, msg_type, domain, reply_in_thread=True)
    if not result.get("ok"):
        result = reply_app_message(token, message_id, content, msg_type, domain, reply_in_thread=False)
    return result


def send_webhook_card(webhook_url, secret, title, subtitle, body, template="blue") -> Dict[str, Any]:
    try:
        if not webhook_url:
            raise ValueError("No Feishu webhook configured")
        safe_body, _ = make_anchor_summary(body, DEFAULT_MAX_BODY_CHARS, MAX_CARD_BODY_BYTES, has_thread_detail=False)
        payload = {"msg_type": "interactive", "card": build_card(title, subtitle, safe_body, template)}
        if secret:
            ts = str(int(time.time()))
            digest = hmac.new(f"{ts}\n{secret}".encode("utf-8"), digestmod=hashlib.sha256).digest()
            payload.update(timestamp=ts, sign=base64.b64encode(digest).decode("utf-8"))
        _check_response(_post_json(webhook_url, payload))
        return {"ok": True}
    except (RuntimeError, ValueError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


def record_message_route(message_id, info) -> None:
    if not message_id:
        return
    with json_lock(MESSAGE_MAP_PATH):
        routes = read_json(MESSAGE_MAP_PATH)
        routes.pop(message_id, None)
        routes[message_id] = info
        atomic_write_json(MESSAGE_MAP_PATH, dict(list(routes.items())[-500:]))


def lookup_message_route(message_id) -> Dict[str, Any]:
    info = read_json(MESSAGE_MAP_PATH).get(message_id)
    return info if isinstance(info, dict) else {}


def get_session_thread(chat_id, conversation_id) -> Dict[str, Any]:
    info = read_json(SESSION_THREADS_PATH).get(f"{chat_id}::{conversation_id}")
    return info if isinstance(info, dict) else {}


def _save_session_thread(chat_id, conversation_id, info):
    """Store a session while the caller holds the session-thread store lock."""
    key = f"{chat_id}::{conversation_id}"
    sessions = read_json(SESSION_THREADS_PATH)
    sessions.pop(key, None)
    sessions[key] = info
    atomic_write_json(SESSION_THREADS_PATH, dict(list(sessions.items())[-200:]))


def save_session_thread(chat_id, conversation_id, info) -> None:
    with json_lock(SESSION_THREADS_PATH):
        _save_session_thread(chat_id, conversation_id, info)


_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_MD_FENCE_TAG_RE = re.compile(r"```[A-Za-z0-9_+-]*")


def _thread_reply_title(subtitle: str, formatted_body: str, fallback_title: str) -> str:
    """Build a compact preview title for in-thread reply cards (sidebar line 2)."""
    lead = " ".join(str(subtitle or "").split())
    text = _MD_LINK_RE.sub(r"\1", str(formatted_body or ""))
    text = _MD_FENCE_TAG_RE.sub(" ", text)
    lines = []
    for raw_line in text.splitlines():
        cleaned = re.sub(r"^\s*(?:[>#*+-]+|\d+[.)])\s+", "", raw_line).strip()
        cleaned = cleaned.replace("**", "").replace("__", "").replace("`", "")
        if cleaned:
            lines.append(cleaned)
        if sum(len(item) for item in lines) >= 60:
            break
    snippet = " ".join(" ".join(lines).split())
    if len(snippet) > 36:
        snippet = snippet[:35].rstrip() + "…"
    if lead and snippet:
        return f"{lead} · {snippet}"
    return lead or snippet or fallback_title


def _chunk_card(title, subtitle, chunk, index, total, template, footer):
    chunk_title = f"{title} ({index}/{total})" if total > 1 else title
    chunk_subtitle = subtitle if index == 1 else ""
    chunk_footer = footer if index == total else f"第 {index}/{total} 段 · 续见下条"
    return build_card(chunk_title, chunk_subtitle, chunk, template, chunk_footer)


def deliver_session_card(cfg, token, chat_id, conversation_id, project_root, commander_id, commander_title,
                         title, subtitle, body, template, event_type, footer, reply_to_message_id="",
                         force_feishu=False, bump_anchor=False):
    fs = cfg.get("feishu") or {}
    mode = normalize_delivery_mode(fs.get("delivery_mode"))
    domain = fs.get("domain", "feishu")
    is_question = event_type == "question"
    default_anchor_chars = DEFAULT_QUESTION_ANCHOR_CHARS if is_question else DEFAULT_ANCHOR_SUMMARY_CHARS
    default_anchor_bytes = MAX_QUESTION_ANCHOR_BYTES if is_question else MAX_ANCHOR_SUMMARY_BYTES
    anchor_limit = _positive_int(fs.get("anchor_summary_chars"), default_anchor_chars, 120, 4000)
    anchor_bytes = max(default_anchor_bytes, anchor_limit * 4)
    chunk_limit = _positive_int(fs.get("max_body_chars"), DEFAULT_MAX_BODY_CHARS, 400, 8000)
    bump_after = _positive_int(fs.get("anchor_bump_seconds"), DEFAULT_ANCHOR_BUMP_SECONDS, 0, 86400)
    mention = urgent_mention_prefix(cfg, chat_id, event_type)
    route = {"conversation_id": conversation_id, "project_root": str(project_root),
             "commander_id": commander_id, "commander_title": commander_title, "chat_id": chat_id}
    formatted = format_feishu_markdown(body)
    chunks = split_body_chunks(formatted, chunk_limit, MAX_CARD_BODY_BYTES)
    if mode == "stream":
        first_id = ""
        last_result = {}
        for idx, chunk in enumerate(chunks, 1):
            piece = f"{mention}\n{chunk}" if (idx == 1 and mention) else chunk
            card = _chunk_card(title, subtitle, piece, idx, len(chunks), template, footer)
            target_reply = reply_to_message_id if idx == 1 else first_id
            result = reply_app_message(token, target_reply, card, "interactive", domain) if target_reply else {}
            if not result.get("ok"):
                result = send_app_card(token, chat_id, card, domain)
            if not result.get("ok"):
                return result
            record_message_route(result["message_id"], route)
            if idx == 1:
                first_id = result["message_id"]
            last_result = result
        return {**last_result, "root_message_id": first_id}

    if mode == "thread":
        anchor_body, was_summarized = make_anchor_summary(formatted, anchor_limit, anchor_bytes,
                                                          has_thread_detail=True, preserve_tail=is_question)
    else:
        anchor_body, was_summarized = make_anchor_summary(formatted, chunk_limit, MAX_CARD_BODY_BYTES,
                                                          has_thread_detail=False)

    # Serialize the entire anchor read/PATCH/create/write operation across hook
    # processes and bridge threads so simultaneous events cannot create two roots
    # or overwrite each other's history.
    with json_lock(SESSION_THREADS_PATH):
        sessions = read_json(SESSION_THREADS_PATH)
        key = f"{chat_id}::{conversation_id}"
        session = sessions.get(key) if isinstance(sessions.get(key), dict) else {}
        root_id = session.get("root_message_id", "")
        history = session.get("history", [])
        if not isinstance(history, list):
            history = []
        now = time.time()
        anchor_created_at = float(session.get("anchor_created_at") or 0)
        preview = " ".join(formatted.split())
        if len(preview) > 80:
            preview = preview[:79].rstrip() + "…"
        label = {"question": "❓ 提问", "error": "❌ 异常", "turn_done": "✅ 完成",
                 "codex_worker": "🔧 Codex"}.get(event_type, event_type)
        history = [*history, f"{time.strftime('%H:%M')} {label} · {preview}"][-5:]
        # Spawning a new top-level card creates a separate topic in Feishu's
        # sidebar/topic group and floods the chat list. Keep one persistent
        # topic per session by default: urgent updates patch the existing anchor
        # and post a threaded reply under root_id (which naturally floats the
        # existing topic to the top with an unread badge and @mention). Only
        # create a new root card on bump when explicitly opted in.
        bump_enabled = bool(fs.get("anchor_bump_enabled", False))
        bump_eligible = bump_enabled and mode == "thread" and (event_type in ("question", "error") or bump_anchor)
        buried_by_other = False
        if root_id and bump_eligible:
            prefix = f"{chat_id}::"
            buried_by_other = any(
                other_key != key and other_key.startswith(prefix) and isinstance(other_val, dict)
                and float(other_val.get("anchor_created_at") or 0) > anchor_created_at
                for other_key, other_val in sessions.items()
            )
        stale_anchor = bool(root_id and bump_eligible and (now - anchor_created_at) >= bump_after)
        should_bump = bool(root_id and bump_eligible and (buried_by_other or stale_anchor))
        patch_anchor = build_session_anchor_card(title, subtitle, anchor_body, template, history, footer)
        updated = False
        if root_id and not should_bump:
            updated = bool(update_app_card(token, root_id, patch_anchor, domain).get("ok"))
        if not updated:
            new_body = f"{mention}\n{anchor_body}" if mention else anchor_body
            new_anchor = build_session_anchor_card(title, subtitle, new_body, template, history, footer)
            result = send_app_card(token, chat_id, new_anchor, domain)
            if not result.get("ok"):
                return result
            root_id = result["message_id"]
            anchor_created_at = now
        _save_session_thread(chat_id, conversation_id, {
            "root_message_id": root_id,
            "history": history,
            "anchor_created_at": anchor_created_at,
        })
        record_message_route(root_id, route)

    urgent = event_type in ("question", "error") or force_feishu or bump_anchor
    if mode == "thread" and (was_summarized or (updated and urgent)):
        # Always post threaded updates under the session's root anchor so a
        # top-level quote-reply cannot spawn an orphan second thread.
        # Add @mention on chunk 1 only when the anchor was patched in-place
        # (a freshly created/bumped anchor already included the mention).
        thread_mention = mention if updated else ""
        reply_title = _thread_reply_title(subtitle, formatted, title)
        last_result = {}
        fallback_target = ""
        for idx, chunk in enumerate(chunks, 1):
            piece = f"{thread_mention}\n{chunk}" if (idx == 1 and thread_mention) else chunk
            card = _chunk_card(reply_title, subtitle, piece, idx, len(chunks), template, footer)
            if fallback_target:
                result = reply_app_message(token, fallback_target, card, "interactive", domain)
            else:
                result = reply_app_message_threaded(token, root_id, card, "interactive", domain)
                if not result.get("ok") and idx == 1 and reply_to_message_id and reply_to_message_id != root_id:
                    result = reply_app_message(token, reply_to_message_id, card, "interactive", domain)
                    if result.get("ok"):
                        fallback_target = reply_to_message_id
            if not result.get("ok"):
                return result
            record_message_route(result["message_id"], route)
            last_result = result
        return {**last_result, "root_message_id": root_id}
    if updated and mode == "card_only" and force_feishu:
        target_id = reply_to_message_id or root_id
        last_result = {}
        for idx, chunk in enumerate(chunks, 1):
            card = _chunk_card(title, subtitle, chunk, idx, len(chunks), template, footer)
            result = reply_app_message(token, target_id, card, "interactive", domain)
            if not result.get("ok") and reply_to_message_id and reply_to_message_id != root_id:
                result = reply_app_message(token, root_id, card, "interactive", domain)
            if not result.get("ok"):
                return result
            record_message_route(result["message_id"], route)
            last_result = result
        return {**last_result, "root_message_id": root_id}
    return {"ok": True, "message_id": root_id, "root_message_id": root_id}


def record_live_session(conversation_id, agy_pid, ancestor_pids, project_root) -> None:
    with json_lock(LIVE_SESSIONS_PATH):
        sessions = read_json(LIVE_SESSIONS_PATH)
        # A TUI can switch conversations without changing its process ID.
        sessions = {key: info for key, info in sessions.items()
                    if key != conversation_id and isinstance(info, dict) and info.get("agy_pid") != agy_pid}
        sessions[conversation_id] = {"agy_pid": agy_pid, "ancestor_pids": list(ancestor_pids),
                                     "project_root": str(project_root), "updated_at": time.time()}
        atomic_write_json(LIVE_SESSIONS_PATH, dict(list(sessions.items())[-100:]))


def lookup_live_session(conversation_id) -> Dict[str, Any]:
    info = read_json(LIVE_SESSIONS_PATH).get(conversation_id)
    return info if isinstance(info, dict) else {}


def discover_ancestor_pids(max_hops=8):
    """Discover the nearest Agy process and its enclosing terminal shell."""
    agy_pid = None
    ancestors = []
    if os.name != "posix":
        return agy_pid, ancestors
    pid = os.getpid()
    seen = {pid}
    for hop in range(max_hops + 1):
        try:
            result = subprocess.run(["ps", "-o", "ppid=,comm=", "-p", str(pid)],
                                    capture_output=True, text=True, check=True, timeout=1)
            parent, command = result.stdout.strip().split(maxsplit=1)
            if hop and agy_pid is None and os.path.basename(command) == "agy":
                agy_pid = pid
            parent_pid = int(parent)
        except (OSError, ValueError, subprocess.SubprocessError):
            break
        if hop == max_hops or parent_pid <= 0 or parent_pid in seen:
            break
        ancestors.append(parent_pid)
        seen.add(parent_pid)
        pid = parent_pid
    return agy_pid, ancestors


def is_live_agy_pid(pid) -> bool:
    if os.name != "posix" or type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        result = subprocess.run(["ps", "-p", str(pid), "-o", "comm="],
                                capture_output=True, text=True, check=True, timeout=1)
        return os.path.basename(result.stdout.strip()) == "agy"
    except (OSError, ValueError, OverflowError, subprocess.SubprocessError):
        return False
