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
import subprocess
import tempfile
import time
from typing import Any, Dict, Optional
from urllib import error, parse, request

CONFIG_PATH = Path.home() / ".gemini" / "config" / "notify.json"
AGY_HOME = Path.home() / ".gemini" / "antigravity-cli"
TOKEN_CACHE_PATH = AGY_HOME / "feishu_token.json"
MESSAGE_MAP_PATH = AGY_HOME / "feishu_msg_map.json"
LIVE_SESSIONS_PATH = AGY_HOME / "feishu_live_sessions.json"
INBOX_DIR = AGY_HOME / "feishu_inbox"
DOMAINS = {"feishu": "https://open.feishu.cn", "lark": "https://open.larksuite.com"}
DEFAULT_CONFIG = {
    "enabled": True,
    "min_turn_seconds": 20,
    "notify_on_question": True,
    "macos": {"enabled": True, "sound": "Glass", "activate_bundle_id": "com.microsoft.VSCode"},
    "feishu": {
        "enabled": False,
        "mode": "app",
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
    for key in ("enabled", "min_turn_seconds", "notify_on_question"):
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
    return cfg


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


def api_base(domain: str) -> str:
    if domain not in DOMAINS:
        raise ValueError("Unsupported Feishu domain (expected feishu or lark)")
    return DOMAINS[domain]


def _post_json(url, payload, token=""):
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = request.Request(url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                          headers=headers, method="POST")
    try:
        with request.urlopen(req, timeout=8) as response:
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


def build_card(title, subtitle, body, template="blue", footer="") -> Dict[str, Any]:
    elements = [{"tag": "markdown", "content": (f"**{subtitle}**\n" if subtitle else "") + body}]
    if footer:
        elements.extend([{"tag": "hr"}, {"tag": "note", "elements": [{"tag": "plain_text", "content": footer}]}])
    return {"header": {"title": {"tag": "plain_text", "content": title}, "template": template},
            "elements": elements}


def commander_footer(commander_id, conversation_id):
    return f"💬 直接回复本条消息即可转发给该 Commander · {commander_id or conversation_id[:8]}"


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


def reply_app_message(token, message_id, text_or_card, msg_type="text", domain="feishu") -> Dict[str, Any]:
    try:
        content = {"text": text_or_card} if msg_type == "text" else text_or_card
        url = f"{api_base(domain)}/open-apis/im/v1/messages/{parse.quote(message_id, safe='')}/reply"
        return _message_result(_post_json(url, {"msg_type": msg_type,
                                                "content": json.dumps(content, ensure_ascii=False)}, token))
    except (RuntimeError, ValueError, OSError) as exc:
        return {"ok": False, "error": str(exc)}


def send_webhook_card(webhook_url, secret, title, subtitle, body, template="blue") -> Dict[str, Any]:
    try:
        if not webhook_url:
            raise ValueError("No Feishu webhook configured")
        payload = {"msg_type": "interactive", "card": build_card(title, subtitle, body, template)}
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
