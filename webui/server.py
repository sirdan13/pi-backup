#!/usr/bin/env python3
"""
server.py — Web UI leggera (zero dipendenze esterne, solo stdlib Python 3)
per la gestione di autobackup su Raspberry Pi / Linux con systemd.

Avvio manuale:
  python3 webui/server.py --host 127.0.0.1 --port 8045

Impostazione password (consigliata prima del primo accesso):
  python3 webui/server.py --set-password
  echo "MiaPasswordSicura" | python3 webui/server.py --password-stdin
"""
from __future__ import annotations

import argparse
import base64
import concurrent.futures
import datetime as dt
import fcntl
import getpass
import hashlib
import hmac
import ipaddress
import json
import mimetypes
import os
import pwd
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

# =============================================================================
# Costanti e percorsi
# =============================================================================
WEBUI_DIR = Path(__file__).resolve().parent
STATIC_DIR = WEBUI_DIR / "static"
SCRIPT_DIR = Path(os.environ.get("AUTOBACKUP_DIR", str(WEBUI_DIR.parent))).resolve()
CONFIG_FILE = Path(os.environ.get("BACKUP_CONFIG", str(SCRIPT_DIR / "config.env")))
BACKUP_SCRIPT = SCRIPT_DIR / "backup.sh"
STATE_DIR = Path(os.environ.get("STATE_DIR", str(SCRIPT_DIR)))
AUTH_FILE = STATE_DIR / "ui_auth.json"
RUNS_FILE = STATE_DIR / "runs.jsonl"
LAST_RUN_FILE = STATE_DIR / ".last_run"
LOCK_FILE = STATE_DIR / ".backup.lock"
UNIT_DIR = Path("/etc/systemd/system")
MANAGED_MARKER = "# Managed by autobackup install.sh"

SESSION_COOKIE = "autobackup_sid"
SESSION_TTL = 24 * 3600
MAX_SESSIONS = 32
PBKDF2_ITERATIONS = 200_000
LOGIN_MAX_ATTEMPTS = 5
LOGIN_WINDOW_SEC = 300
MAX_BODY_BYTES = 256 * 1024

SNAPSHOT_TS_RE = re.compile(r"(\d{4}-\d{2}-\d{2})_(\d{2})-(\d{2})$")
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_]+$")
SAFE_PREFIX_RE = re.compile(r"^[A-Za-z0-9._-]+$")
SAFE_UNIT_RE = re.compile(r"^[A-Za-z0-9_.@-]+$")
SAFE_SNAP_NAME_RE = re.compile(
    r"^(?:20\d{2}-\d{2}-\d{2}_\d{2}-\d{2}|[A-Za-z0-9._-]+_20\d{2}-\d{2}-\d{2}_\d{2}-\d{2})$"
)
EXFAT_BAD_CHARS = set('*?:<>|"\\')
TOKEN_MASK = "••••••••"

IGNORED_SCAN_DIRS = {".git", "node_modules", "venv", ".venv", "__pycache__", ".cache"}

_CACHE_LOCK = threading.Lock()
_CACHE: dict[str, tuple[float, Any]] = {}
_SIZE_CACHE: dict[str, tuple[float, int | None]] = {}
_REFRESH_LOCKS: dict[str, threading.Lock] = {}

_SESSION_LOCK = threading.Lock()
_SESSIONS: dict[str, dict[str, Any]] = {}
_LOGIN_FAILS: dict[str, list[float]] = {}

_RUN_LOCK = threading.Lock()
_MANUAL_PROC: subprocess.Popen[bytes] | None = None
_MANUAL_META: dict[str, Any] = {}


# =============================================================================
# Utilità di base
# =============================================================================
def cache_get(key: str, max_age: float) -> Any:
    with _CACHE_LOCK:
        entry = _CACHE.get(key)
        if entry and (time.monotonic() - entry[0]) < max_age:
            return entry[1]
    return None


def cache_set(key: str, value: Any) -> Any:
    with _CACHE_LOCK:
        _CACHE[key] = (time.monotonic(), value)
    return value


def cache_invalidate(prefix: str = "") -> None:
    with _CACHE_LOCK:
        if not prefix:
            _CACHE.clear()
            return
        for k in list(_CACHE.keys()):
            if k.startswith(prefix):
                _CACHE.pop(k, None)


def get_refresh_lock(key: str) -> threading.Lock:
    with _CACHE_LOCK:
        lock = _REFRESH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _REFRESH_LOCKS[key] = lock
        return lock


def _singleflight_cached(key: str, max_age: float, refresh: bool, compute: Any) -> Any:
    if not refresh:
        cached = cache_get(key, max_age)
        if cached is not None:
            return cached
    lock = get_refresh_lock(key)
    waited = False
    if not lock.acquire(blocking=False):
        waited = True
        lock.acquire()
    try:
        if not refresh:
            cached = cache_get(key, max_age)
            if cached is not None:
                return cached
        elif waited:
            # Coalesce concurrent forced refreshes triggered within the same burst.
            cached = cache_get(key, 2.0)
            if cached is not None:
                return cached
        return cache_set(key, compute())
    finally:
        lock.release()


def get_install_home_and_user() -> tuple[str, str]:
    """Determina HOME/utente di riferimento (evita /root quando si gira come root)."""
    env_home = os.environ.get("HOME", "")
    if env_home and env_home != "/root" and os.path.isdir(env_home):
        try:
            st = os.stat(env_home)
            return env_home, pwd.getpwuid(st.st_uid).pw_name
        except Exception:
            return env_home, os.environ.get("USER", "root")
    try:
        st = os.stat(SCRIPT_DIR)
        pw = pwd.getpwuid(st.st_uid)
        if pw.pw_uid != 0 and pw.pw_dir and os.path.isdir(pw.pw_dir):
            return pw.pw_dir, pw.pw_name
    except Exception:
        pass
    return env_home or "/root", "root"


def expand_cfg_path(raw: str) -> str:
    home, _ = get_install_home_and_user()
    s = raw.replace("${SCRIPT_DIR}", str(SCRIPT_DIR)).replace("$SCRIPT_DIR", str(SCRIPT_DIR))
    s = s.replace("${HOME}", home).replace("$HOME", home)
    return s


def is_safe_abs_dir(path_str: str) -> bool:
    if not path_str or not path_str.startswith("/") or path_str == "/":
        return False
    parts = Path(path_str).parts
    if ".." in parts:
        return False
    return True


def run_cmd(
    args: list[str],
    timeout: float = 10.0,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
        check=False,
    )


def run_cmd_safe(
    args: list[str],
    timeout: float = 10.0,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        return run_cmd(args, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 124, "", f"timeout dopo {timeout}s")
    except OSError as exc:
        return subprocess.CompletedProcess(args, 127, "", str(exc))


def format_bytes(num: int | None) -> str:
    if num is None:
        return "—"
    val = float(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if val < 1024.0 or unit == "TB":
            return f"{val:.1f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{num} B"


def tail_file(path: Path, max_lines: int = 200, max_bytes: int = 2 * 1024 * 1024) -> list[str]:
    """Legge le ultime max_lines righe senza caricare tutto il file in RAM."""
    if not path.is_file():
        return []
    max_lines = max(1, min(max_lines, 6000))
    block_size = 8192
    chunks: list[bytes] = []
    total_bytes = 0
    nl_count = 0
    try:
        with path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            pos = f.tell()
            while pos > 0 and nl_count <= max_lines:
                read_len = min(block_size, pos)
                pos -= read_len
                f.seek(pos)
                chunk = f.read(read_len)
                chunks.append(chunk)
                total_bytes += len(chunk)
                nl_count += chunk.count(b"\n")
                if total_bytes >= max_bytes:
                    break
    except OSError:
        return []
    chunks.reverse()
    data = b"".join(chunks)
    lines = data.decode("utf-8", errors="replace").splitlines()
    return lines[-max_lines:]


def parse_snapshot_ts(name: str) -> dt.datetime | None:
    m = SNAPSHOT_TS_RE.search(name)
    if not m:
        return None
    try:
        return dt.datetime.strptime(
            f"{m.group(1)} {m.group(2)}:{m.group(3)}:00", "%Y-%m-%d %H:%M:%S"
        )
    except ValueError:
        return None


def dir_size_fast(path: Path, max_files: int = 4000, timeout_sec: float = 2.0) -> int | None:
    """Somma st_size velocemente evitando scansioni lente su exFAT/node_modules."""
    deadline = time.monotonic() + timeout_sec
    total = 0
    seen = 0
    stack = [str(path)]
    while stack:
        if time.monotonic() > deadline:
            return None
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    seen += 1
                    if seen > max_files:
                        return None
                    if entry.is_symlink():
                        continue
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        continue
        except OSError:
            continue
    return total


# =============================================================================
# Autenticazione (PBKDF2-SHA256 + Session Cookie + CSRF)
# =============================================================================
def _hash_password(password: str, salt: bytes) -> str:
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return base64.b64encode(dk).decode("ascii")


def auth_is_initialized() -> bool:
    return AUTH_FILE.is_file()


def set_admin_password(password: str) -> None:
    if len(password) < 8:
        raise ValueError("La password deve avere almeno 8 caratteri.")
    salt = secrets.token_bytes(16)
    payload = {
        "algo": "pbkdf2_sha256",
        "iterations": PBKDF2_ITERATIONS,
        "salt": base64.b64encode(salt).decode("ascii"),
        "hash": _hash_password(password, salt),
        "updated_at": dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds"),
    }
    tmp = AUTH_FILE.with_suffix(".tmp")
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, AUTH_FILE)
    # Invalida tutte le sessioni esistenti
    with _SESSION_LOCK:
        _SESSIONS.clear()


def verify_admin_password(password: str) -> bool:
    if not AUTH_FILE.is_file():
        return False
    try:
        data = json.loads(AUTH_FILE.read_text(encoding="utf-8"))
        salt = base64.b64decode(data["salt"])
        expected = data["hash"]
        iters = int(data.get("iterations", PBKDF2_ITERATIONS))
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iters)
        actual = base64.b64encode(dk).decode("ascii")
        return hmac.compare_digest(actual, expected)
    except Exception:
        return False


def create_session() -> tuple[str, str]:
    sid = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(24)
    now = time.monotonic()
    with _SESSION_LOCK:
        expired = [k for k, v in _SESSIONS.items() if now - v["created"] > SESSION_TTL]
        for k in expired:
            _SESSIONS.pop(k, None)
        while len(_SESSIONS) >= MAX_SESSIONS:
            oldest = min(_SESSIONS.items(), key=lambda item: item[1]["created"])[0]
            _SESSIONS.pop(oldest, None)
        _SESSIONS[sid] = {"created": now, "csrf": csrf}
    return sid, csrf


def get_session(sid: str | None) -> dict[str, Any] | None:
    if not sid:
        return None
    now = time.monotonic()
    with _SESSION_LOCK:
        s = _SESSIONS.get(sid)
        if not s:
            return None
        if now - s["created"] > SESSION_TTL:
            _SESSIONS.pop(sid, None)
            return None
        return s


def delete_session(sid: str | None) -> None:
    if not sid:
        return
    with _SESSION_LOCK:
        _SESSIONS.pop(sid, None)


def check_rate_limit(client_ip: str) -> bool:
    now = time.monotonic()
    with _SESSION_LOCK:
        attempts = [t for t in _LOGIN_FAILS.get(client_ip, []) if now - t < LOGIN_WINDOW_SEC]
        _LOGIN_FAILS[client_ip] = attempts
        return len(attempts) < LOGIN_MAX_ATTEMPTS


def record_login_fail(client_ip: str) -> None:
    now = time.monotonic()
    with _SESSION_LOCK:
        attempts = [t for t in _LOGIN_FAILS.get(client_ip, []) if now - t < LOGIN_WINDOW_SEC]
        attempts.append(now)
        _LOGIN_FAILS[client_ip] = attempts


def clear_login_fails(client_ip: str) -> None:
    with _SESSION_LOCK:
        _LOGIN_FAILS.pop(client_ip, None)


# =============================================================================
# Parser e serializer sicuro di config.env
# =============================================================================
def _strip_bash_comment(line: str) -> str:
    in_sq = False
    in_dq = False
    esc = False
    for idx, ch in enumerate(line):
        if esc:
            esc = False
            continue
        if ch == "\\" and not in_sq:
            esc = True
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
        elif ch == '"' and not in_sq:
            in_dq = not in_dq
        elif ch == "#" and not in_sq and not in_dq:
            if idx == 0 or line[idx - 1].isspace():
                return line[:idx]
    return line


def _unquote_scalar(val: str) -> str:
    val = val.strip()
    if not val:
        return ""
    if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
        return val[1:-1]
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        inner = val[1:-1]
        out: list[str] = []
        i = 0
        while i < len(inner):
            ch = inner[i]
            if ch == "\\" and i + 1 < len(inner) and inner[i + 1] in ('"', "\\", "$", "`"):
                out.append(inner[i + 1])
                i += 2
            else:
                out.append(ch)
                i += 1
        return "".join(out)
    return val


def parse_config_raw(path: Path = CONFIG_FILE) -> dict[str, Any]:
    vars_map: dict[str, Any] = {}
    if not path.is_file():
        return vars_map
    text = path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        cleaned = _strip_bash_comment(lines[i]).strip()
        i += 1
        if not cleaned:
            continue
        m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", cleaned)
        if not m:
            continue
        key, rest = m.group(1), m.group(2).lstrip()
        if rest.startswith("("):
            buf = rest[1:]
            while ")" not in buf and i < len(lines):
                buf += " " + _strip_bash_comment(lines[i]).strip()
                i += 1
            if ")" in buf:
                inner = buf[: buf.index(")")]
            else:
                inner = buf
            try:
                vars_map[key] = shlex.split(inner, posix=True)
            except ValueError:
                vars_map[key] = [t for t in inner.split() if t]
        else:
            vars_map[key] = _unquote_scalar(rest)
    return vars_map


def _to_bool(val: Any, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return default
    return str(val).strip().lower() in ("true", "1", "yes", "s", "si")


def _to_int(val: Any, default: int) -> int:
    try:
        return int(str(val).strip())
    except Exception:
        return default


def load_config_structured(include_secret: bool = False) -> dict[str, Any]:
    raw = parse_config_raw(CONFIG_FILE)
    dest_ids = raw.get("DESTINATIONS", [])
    if isinstance(dest_ids, str):
        dest_ids = [dest_ids] if dest_ids else []
    destinations = []
    for did in dest_ids:
        if not did:
            continue
        prefix = f"DEST_{did}_"
        dtype = str(raw.get(prefix + "TYPE", "")).strip()
        entry: dict[str, Any] = {
            "id": did,
            "type": dtype,
            "name": str(raw.get(prefix + "NAME", did)),
        }
        if dtype == "ssh":
            entry.update(
                {
                    "host": str(raw.get(prefix + "HOST", "")),
                    "key": str(raw.get(prefix + "KEY", "")),
                    "base_path": str(raw.get(prefix + "BASE_PATH", "")),
                    "keep": _to_int(raw.get(prefix + "KEEP"), 4),
                }
            )
        elif dtype == "local":
            entry.update(
                {
                    "path": str(raw.get(prefix + "PATH", "")),
                    "keep_days": _to_int(raw.get(prefix + "KEEP_DAYS"), 30),
                    "require_mount": _to_bool(raw.get(prefix + "REQUIRE_MOUNT"), True),
                }
            )
        elif dtype == "rclone":
            entry.update(
                {
                    "remote": str(raw.get(prefix + "REMOTE", "")),
                }
            )
        destinations.append(entry)

    token = str(raw.get("NOTIFY_BOT_TOKEN", ""))
    masked_token = ""
    if token:
        masked_token = f"{TOKEN_MASK}{token[-4:]}" if len(token) >= 8 else TOKEN_MASK

    doc_paths = raw.get("DOCUMENT_PATHS", [])
    if isinstance(doc_paths, str):
        doc_paths = [doc_paths] if doc_paths else []
    doc_items = []
    for p in doc_paths:
        exp = expand_cfg_path(p)
        doc_items.append({"path": p, "expanded": exp, "exists": os.path.exists(exp)})

    def _as_list(key: str, default: list[str] | None = None) -> list[str]:
        v = raw.get(key)
        if v is None:
            return list(default or [])
        if isinstance(v, list):
            return [str(x) for x in v]
        return [str(v)] if v else []

    cfg_mode = None
    if CONFIG_FILE.is_file():
        cfg_mode = oct(os.stat(CONFIG_FILE).st_mode & 0o777)

    result: dict[str, Any] = {
        "exists": CONFIG_FILE.is_file(),
        "path": str(CONFIG_FILE),
        "permissions": cfg_mode,
        "destinations": destinations,
        "enable_notifications": _to_bool(raw.get("ENABLE_NOTIFICATIONS"), False),
        "has_notify_token": bool(token),
        "notify_bot_token_masked": masked_token,
        "notify_chat_id": str(raw.get("NOTIFY_CHAT_ID", "")),
        "backup_prefix": str(raw.get("BACKUP_PREFIX", "backup")),
        "min_interval_hours": _to_int(raw.get("MIN_INTERVAL_HOURS"), 12),
        "min_uptime_minutes": _to_int(raw.get("MIN_UPTIME_MINUTES"), 15),
        "require_time_sync": _to_bool(raw.get("REQUIRE_TIME_SYNC"), True),
        "schedule_window": str(raw.get("SCHEDULE_WINDOW", "")).strip(),
        "max_age_hours": _to_int(raw.get("MAX_AGE_HOURS"), 0),
        "backup_self": _to_bool(raw.get("BACKUP_SELF"), False),
        "log_file": str(raw.get("LOG_FILE", "$SCRIPT_DIR/backup.log")),
        "log_file_expanded": expand_cfg_path(str(raw.get("LOG_FILE", "$SCRIPT_DIR/backup.log"))),
        "promote_to_parent": _as_list("PROMOTE_TO_PARENT", ["backend", "api", "src"]),
        "exclude_project_paths": _as_list("EXCLUDE_PROJECT_PATHS", []),
        "document_paths": doc_paths,
        "document_paths_status": doc_items,
        "enable_db_dump": _to_bool(raw.get("ENABLE_DB_DUMP"), False),
        "db_names": _as_list("DB_NAMES", []),
        "db_credentials_file": str(raw.get("DB_CREDENTIALS_FILE", "$HOME/.my-backup.cnf")),
        "rsync_excludes": _as_list("RSYNC_EXCLUDES", []),
        "zip_excludes": _as_list("ZIP_EXCLUDES", []),
        "rclone_excludes": _as_list("RCLONE_EXCLUDES", []),
    }
    if include_secret:
        result["_notify_bot_token_raw"] = token
    return result


def _bash_dq(value: str, preserve_vars: bool = True) -> str:
    """Quota in doppi apici per bash, preservando solo $HOME/$SCRIPT_DIR opzionalmente."""
    if "\n" in value or "\r" in value or "\x00" in value:
        raise ValueError("Valore non valido: contiene newline o caratteri null.")
    s = value.replace("\\", "\\\\").replace('"', '\\"').replace("`", "\\`")
    if preserve_vars:
        # Escape di tutti i $ tranne $HOME, ${HOME}, $SCRIPT_DIR, ${SCRIPT_DIR}
        s = re.sub(r"\$(?!HOME\b|\{HOME\}|SCRIPT_DIR\b|\{SCRIPT_DIR\})", r"\\$", s)
    else:
        s = s.replace("$", "\\$")
    return f'"{s}"'


def _bash_array_item(item: str) -> str:
    return _bash_dq(item, preserve_vars=True)


def validate_and_render_config(payload: dict[str, Any], existing_token: str = "") -> str:
    if not isinstance(payload, dict):
        raise ValueError("Payload configurazione non valido.")

    dests = payload.get("destinations", [])
    if not isinstance(dests, list):
        raise ValueError("destinations deve essere una lista.")
    seen_ids: set[str] = set()
    normalized_dests: list[dict[str, Any]] = []
    for idx, d in enumerate(dests):
        if not isinstance(d, dict):
            raise ValueError(f"Destinazione #{idx + 1} non valida.")
        did = str(d.get("id", "")).strip()
        if not SAFE_ID_RE.match(did):
            raise ValueError(f"ID destinazione non valido: '{did}' (usa lettere, numeri, _).")
        if did in seen_ids:
            raise ValueError(f"ID destinazione duplicato: '{did}'.")
        seen_ids.add(did)
        dtype = str(d.get("type", "")).strip()
        if dtype not in ("ssh", "local", "rclone"):
            raise ValueError(f"Tipo non valido per '{did}': '{dtype}'.")
        name = str(d.get("name", did)).strip() or did
        item: dict[str, Any] = {"id": did, "type": dtype, "name": name}
        if dtype == "ssh":
            host = str(d.get("host", "")).strip()
            key = str(d.get("key", "")).strip()
            base_path = str(d.get("base_path", "")).strip()
            keep = int(d.get("keep", 4))
            if not host or any(c.isspace() for c in host) or host.startswith("-"):
                raise ValueError(f"[{did}] Host SSH non valido.")
            if not key:
                raise ValueError(f"[{did}] Percorso chiave SSH obbligatorio.")
            if not is_safe_abs_dir(expand_cfg_path(base_path)):
                raise ValueError(f"[{did}] BASE_PATH deve essere un percorso assoluto valido (diverso da /).")
            if keep < 1 or keep > 365:
                raise ValueError(f"[{did}] KEEP deve essere tra 1 e 365.")
            item.update({"host": host, "key": key, "base_path": base_path, "keep": keep})
        elif dtype == "local":
            path = str(d.get("path", "")).strip()
            keep_days = int(d.get("keep_days", 30))
            req_mount = _to_bool(d.get("require_mount"), True)
            if not is_safe_abs_dir(expand_cfg_path(path)):
                raise ValueError(f"[{did}] PATH deve essere un percorso assoluto valido (diverso da /).")
            if keep_days < 1 or keep_days > 3650:
                raise ValueError(f"[{did}] KEEP_DAYS deve essere tra 1 e 3650.")
            item.update({"path": path, "keep_days": keep_days, "require_mount": req_mount})
        elif dtype == "rclone":
            remote = str(d.get("remote", "")).strip()
            if not remote or ":" not in remote or remote.startswith("-"):
                raise ValueError(f"[{did}] Remote rclone non valido (formato 'nome:cartella').")
            item.update({"remote": remote})
        normalized_dests.append(item)

    backup_prefix = str(payload.get("backup_prefix", "backup")).strip()
    if not SAFE_PREFIX_RE.match(backup_prefix):
        raise ValueError("BACKUP_PREFIX non valido (usa solo lettere, numeri, ., _, -).")

    min_interval = int(payload.get("min_interval_hours", 12))
    min_uptime = int(payload.get("min_uptime_minutes", 15))
    require_time_sync = _to_bool(payload.get("require_time_sync"), True)
    schedule_window = str(payload.get("schedule_window", "")).strip()
    max_age_hours = int(payload.get("max_age_hours", 0))
    if not (0 <= min_interval <= 720):
        raise ValueError("MIN_INTERVAL_HOURS deve essere tra 0 e 720.")
    if not (0 <= min_uptime <= 240):
        raise ValueError("MIN_UPTIME_MINUTES deve essere tra 0 e 240.")
    if schedule_window and not re.match(
        r"^([01]\d|2[0-3]):[0-5]\d-([01]\d|2[0-3]):[0-5]\d$", schedule_window
    ):
        raise ValueError("SCHEDULE_WINDOW non valido (usa formato HH:MM-HH:MM, es. 02:45-03:55).")
    if not (0 <= max_age_hours <= 2160):
        raise ValueError("MAX_AGE_HOURS deve essere tra 0 e 2160.")

    log_file = str(payload.get("log_file", "$SCRIPT_DIR/backup.log")).strip()
    if not log_file:
        raise ValueError("LOG_FILE obbligatorio.")
    if not is_safe_abs_dir(expand_cfg_path(log_file)):
        raise ValueError("LOG_FILE deve essere un percorso assoluto valido.")

    # Token notifiche: preserva quello esistente se non viene esplicitamente cambiato/azzerato
    clear_token = _to_bool(payload.get("clear_notify_token"), False)
    submitted_token = payload.get("notify_bot_token")
    if clear_token:
        notify_token = ""
    elif submitted_token is None or str(submitted_token).strip() == "" or str(submitted_token).startswith(TOKEN_MASK):
        notify_token = existing_token
    else:
        notify_token = str(submitted_token).strip()

    enable_notif = _to_bool(payload.get("enable_notifications"), False)
    chat_id = str(payload.get("notify_chat_id", "")).strip()
    backup_self = _to_bool(payload.get("backup_self"), False)
    enable_db = _to_bool(payload.get("enable_db_dump"), False)
    db_creds = str(payload.get("db_credentials_file", "$HOME/.my-backup.cnf")).strip()

    def _clean_str_list(key: str) -> list[str]:
        val = payload.get(key, [])
        if not isinstance(val, list):
            raise ValueError(f"{key} deve essere una lista.")
        out = []
        for x in val:
            s = str(x).strip()
            if s:
                out.append(s)
        return out

    promote = _clean_str_list("promote_to_parent")
    exclude_proj = _clean_str_list("exclude_project_paths")
    doc_paths = _clean_str_list("document_paths")
    db_names = _clean_str_list("db_names")
    rsync_excl = _clean_str_list("rsync_excludes")
    zip_excl = _clean_str_list("zip_excludes")
    rclone_excl = _clean_str_list("rclone_excludes")

    now_str = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    lines = [
        f"# Aggiornato da autobackup Web UI il {now_str}",
        "",
        f"DESTINATIONS=({' '.join(d['id'] for d in normalized_dests)})",
        "",
    ]
    for d in normalized_dests:
        did = d["id"]
        lines.append(f"# ── {did} ──")
        lines.append(f"DEST_{did}_TYPE={_bash_dq(d['type'], False)}")
        lines.append(f"DEST_{did}_NAME={_bash_dq(d['name'], False)}")
        if d["type"] == "ssh":
            lines.append(f"DEST_{did}_HOST={_bash_dq(d['host'], False)}")
            lines.append(f"DEST_{did}_KEY={_bash_dq(d['key'], True)}")
            lines.append(f"DEST_{did}_BASE_PATH={_bash_dq(d['base_path'], True)}")
            lines.append(f'DEST_{did}_KEEP="{d["keep"]}"')
        elif d["type"] == "local":
            lines.append(f"DEST_{did}_PATH={_bash_dq(d['path'], True)}")
            lines.append(f'DEST_{did}_KEEP_DAYS="{d["keep_days"]}"')
            lines.append(f'DEST_{did}_REQUIRE_MOUNT="{"true" if d["require_mount"] else "false"}"')
        elif d["type"] == "rclone":
            lines.append(f"DEST_{did}_REMOTE={_bash_dq(d['remote'], False)}")
        lines.append("")

    lines += [
        f"ENABLE_NOTIFICATIONS={'true' if enable_notif else 'false'}",
        f"NOTIFY_BOT_TOKEN={_bash_dq(notify_token, False)}",
        f"NOTIFY_CHAT_ID={_bash_dq(chat_id, False)}",
        "",
        f"BACKUP_PREFIX={_bash_dq(backup_prefix, False)}",
        f"MIN_INTERVAL_HOURS={min_interval}",
        f"MIN_UPTIME_MINUTES={min_uptime}",
        f"REQUIRE_TIME_SYNC={'true' if require_time_sync else 'false'}",
        f"SCHEDULE_WINDOW={_bash_dq(schedule_window, False)}",
        f"MAX_AGE_HOURS={max_age_hours}",
        f"BACKUP_SELF={'true' if backup_self else 'false'}",
        f"LOG_FILE={_bash_dq(log_file, True)}",
        "",
        f"PROMOTE_TO_PARENT=({' '.join(_bash_array_item(x) for x in promote)})",
        "EXCLUDE_PROJECT_PATHS=(",
    ]
    for p in exclude_proj:
        lines.append(f"  {_bash_array_item(p)}")
    lines += [")", "", "DOCUMENT_PATHS=("]
    for p in doc_paths:
        lines.append(f"  {_bash_array_item(p)}")
    lines += [
        ")",
        "",
        f"ENABLE_DB_DUMP={'true' if enable_db else 'false'}",
        f"DB_NAMES=({' '.join(_bash_array_item(x) for x in db_names)})",
        f"DB_CREDENTIALS_FILE={_bash_dq(db_creds, True)}",
        "",
        f"RSYNC_EXCLUDES=({' '.join(_bash_array_item(x) for x in rsync_excl)})",
        f"ZIP_EXCLUDES=({' '.join(_bash_array_item(x) for x in zip_excl)})",
        f"RCLONE_EXCLUDES=({' '.join(_bash_array_item(x) for x in rclone_excl)})",
        "",
    ]
    return "\n".join(lines)


def write_config_atomic(content: str) -> None:
    # Verifica sintassi bash senza eseguire il file (bash -n)
    chk = subprocess.run(
        ["bash", "-n"],
        input=content,
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    if chk.returncode != 0:
        raise ValueError(f"Errore di sintassi bash nel config generato: {chk.stderr.strip()}")

    orig_uid, orig_gid = None, None
    if CONFIG_FILE.is_file():
        st = os.stat(CONFIG_FILE)
        orig_uid, orig_gid = st.st_uid, st.st_gid
        bak = CONFIG_FILE.with_name(CONFIG_FILE.name + ".bak")
        shutil.copy2(CONFIG_FILE, bak)
        os.chmod(bak, 0o600)

    tmp = CONFIG_FILE.with_name(CONFIG_FILE.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        f.write(content)
    os.chmod(tmp, 0o600)
    if orig_uid is not None and orig_gid is not None and os.geteuid() == 0:
        try:
            os.chown(tmp, orig_uid, orig_gid)
        except OSError:
            pass
    os.replace(tmp, CONFIG_FILE)
    cache_invalidate()


# =============================================================================
# Discovery unit systemd e progetti
# =============================================================================
def detect_unit_name() -> str:
    env_unit = os.environ.get("AUTOBACKUP_UNIT", "").strip()
    if env_unit and SAFE_UNIT_RE.match(env_unit):
        return env_unit
    if UNIT_DIR.is_dir():
        for f in sorted(UNIT_DIR.glob("*.service")):
            try:
                txt = f.read_text(encoding="utf-8", errors="replace")
                if str(BACKUP_SCRIPT) in txt:
                    return f.stem
            except OSError:
                continue
    return "autobackup"


def discover_projects_detailed(cfg: dict[str, Any] | None = None, refresh: bool = False) -> dict[str, Any]:
    def _compute() -> dict[str, Any]:
        active_cfg = cfg if cfg is not None else load_config_structured()
        promote = active_cfg["promote_to_parent"]
        excludes = active_cfg["exclude_project_paths"]
        backup_self = active_cfg["backup_self"]

        raw_units: list[str] = []
        if shutil.which("systemctl"):
            res = run_cmd_safe(
                ["systemctl", "list-units", "--type=service", "--all", "--no-legend", "--plain"],
                timeout=10,
            )
            if res.returncode == 0:
                for line in res.stdout.splitlines():
                    parts = line.split()
                    if parts:
                        raw_units.append(parts[0])

        unit_wds: list[dict[str, str]] = []
        if raw_units:
            # Chiamata unica in batch (molto più veloce di un loop per unit)
            res = run_cmd_safe(
                ["systemctl", "show", "-p", "Id", "-p", "WorkingDirectory", "--", *raw_units],
                timeout=12,
            )
            if res.returncode == 0:
                cur_id = ""
                cur_wd = ""
                for line in res.stdout.splitlines() + [""]:
                    if not line.strip():
                        if cur_id and cur_wd and cur_wd != "/" and not cur_wd.startswith("!"):
                            unit_wds.append({"unit": cur_id, "raw_wd": cur_wd})
                        cur_id, cur_wd = "", ""
                    elif line.startswith("Id="):
                        cur_id = line[3:].strip()
                    elif line.startswith("WorkingDirectory="):
                        cur_wd = line[17:].strip()

        candidates: dict[str, dict[str, Any]] = {}
        excluded_items: list[dict[str, Any]] = []

        for item in unit_wds:
            d = item["raw_wd"]
            promoted_from = None
            for suffix in promote:
                if suffix and d.endswith("/" + suffix):
                    promoted_from = d
                    d = os.path.dirname(d)
                    break
            reason = None
            if not backup_self and d == str(SCRIPT_DIR):
                reason = "BACKUP_SELF=false (cartella autobackup)"
            else:
                for excl in excludes:
                    if excl and excl in d:
                        reason = f"escluso da '{excl}'"
                        break
            if reason:
                excluded_items.append({"path": d, "unit": item["unit"], "reason": reason})
                continue
            entry = candidates.setdefault(
                d,
                {
                    "path": d,
                    "name": os.path.basename(d) or d,
                    "exists": os.path.isdir(d),
                    "units": [],
                    "promoted_from": None,
                    "deduped_under": None,
                },
            )
            if item["unit"] not in entry["units"]:
                entry["units"].append(item["unit"])
            if promoted_from:
                entry["promoted_from"] = promoted_from

        sorted_paths = sorted(candidates.keys())
        included: list[dict[str, Any]] = []
        deduped: list[dict[str, Any]] = []
        for p in sorted_paths:
            parent = next((o for o in sorted_paths if o != p and p.startswith(o.rstrip("/") + "/")), None)
            entry = candidates[p]
            if parent:
                entry["deduped_under"] = parent
                deduped.append(entry)
            else:
                included.append(entry)

        return {
            "projects": included,
            "excluded": excluded_items,
            "deduped": deduped,
            "count": len(included),
        }

    return _singleflight_cached("projects", 30.0, refresh, _compute)


# =============================================================================
# Gestione Timer & Service systemd
# =============================================================================
def parse_unit_file(path: Path) -> dict[str, str]:
    data: dict[str, str] = {}
    if not path.is_file():
        return data
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s.startswith("["):
            continue
        if "=" in s:
            k, v = s.split("=", 1)
            data[k.strip()] = v.strip()
    return data


def get_schedule_info(refresh: bool = False) -> dict[str, Any]:
    def _compute() -> dict[str, Any]:
        unit = detect_unit_name()
        service_file = UNIT_DIR / f"{unit}.service"
        timer_file = UNIT_DIR / f"{unit}.timer"
        timer_kv = parse_unit_file(timer_file)
        timer_raw = timer_file.read_text(encoding="utf-8", errors="replace") if timer_file.is_file() else ""
        managed = MANAGED_MARKER in timer_raw

        enabled = "unknown"
        active = "unknown"
        next_elapse = ""
        last_trigger = ""
        service_active = "unknown"

        if shutil.which("systemctl"):
            enabled = run_cmd_safe(["systemctl", "is-enabled", f"{unit}.timer"], timeout=5).stdout.strip() or "disabled"
            active = run_cmd_safe(["systemctl", "is-active", f"{unit}.timer"], timeout=5).stdout.strip() or "inactive"
            service_active = run_cmd_safe(["systemctl", "is-active", f"{unit}.service"], timeout=5).stdout.strip() or "inactive"
            show = run_cmd_safe(
                ["systemctl", "show", f"{unit}.timer", "-p", "NextElapseUSecRealtime", "-p", "LastTriggerUSec"],
                timeout=5,
            )
            for line in show.stdout.splitlines():
                if line.startswith("NextElapseUSecRealtime="):
                    next_elapse = line.split("=", 1)[1].strip()
                elif line.startswith("LastTriggerUSec="):
                    last_trigger = line.split("=", 1)[1].strip()

        calendar = timer_kv.get("OnCalendar", "")
        next_iterations: list[str] = []
        if calendar and shutil.which("systemd-analyze"):
            ana = run_cmd_safe(["systemd-analyze", "calendar", "--iterations=4", calendar], timeout=5)
            if ana.returncode == 0:
                for ln in ana.stdout.splitlines():
                    if "Next elapse:" in ln or "Iteration #" in ln:
                        next_iterations.append(ln.split(":", 1)[1].strip() if ":" in ln else ln.strip())

        return {
            "unit_name": unit,
            "service_exists": service_file.is_file(),
            "timer_exists": timer_file.is_file(),
            "managed": managed,
            "on_calendar": calendar,
            "persistent": timer_kv.get("Persistent", "false").lower() == "true",
            "randomized_delay_sec": timer_kv.get("RandomizedDelaySec", "0"),
            "enabled": enabled,
            "active": active,
            "service_active": service_active,
            "next_elapse": next_elapse,
            "last_trigger": last_trigger,
            "next_iterations": next_iterations,
        }

    return _singleflight_cached("schedule", 15.0, refresh, _compute)


def validate_calendar(expr: str) -> dict[str, Any]:
    expr = expr.strip()
    if not expr or not shutil.which("systemd-analyze"):
        return {"valid": False, "error": "Espressione vuota o systemd-analyze non disponibile."}
    res = run_cmd(["systemd-analyze", "calendar", "--iterations=5", expr], timeout=5)
    if res.returncode != 0:
        return {"valid": False, "error": (res.stderr or res.stdout).strip()}
    iterations = []
    normalized = ""
    for ln in res.stdout.splitlines():
        s = ln.strip()
        if s.startswith("Normalized form:"):
            normalized = s.split(":", 1)[1].strip()
        elif "Next elapse:" in s or "Iteration #" in s:
            iterations.append(s.split(":", 1)[1].strip())
    return {"valid": True, "normalized": normalized, "next_iterations": iterations}


def update_schedule(payload: dict[str, Any]) -> dict[str, Any]:
    unit = detect_unit_name()
    timer_file = UNIT_DIR / f"{unit}.timer"
    calendar = str(payload.get("on_calendar", "")).strip()
    persistent = _to_bool(payload.get("persistent"), False)
    delay_raw = str(payload.get("randomized_delay_sec", "300")).strip()
    if not re.match(r"^[0-9]+[smh]?$", delay_raw):
        raise ValueError("RandomizedDelaySec non valido (es. 300, 5m, 0).")

    val = validate_calendar(calendar)
    if not val["valid"]:
        raise ValueError(f"OnCalendar non valido: {val.get('error', '')}")

    content = (
        f"{MANAGED_MARKER}\n"
        f"[Unit]\n"
        f"Description=Pianificazione di {unit}.service\n\n"
        f"[Timer]\n"
        f"OnCalendar={calendar}\n"
        f"Persistent={'true' if persistent else 'false'}\n"
        f"RandomizedDelaySec={delay_raw}\n"
        f"Unit={unit}.service\n\n"
        f"[Install]\n"
        f"WantedBy=timers.target\n"
    )
    tmp = timer_file.with_suffix(".timer.tmp")
    tmp.write_text(content, encoding="utf-8")
    os.chmod(tmp, 0o644)
    os.replace(tmp, timer_file)

    r1 = run_cmd(["systemctl", "daemon-reload"], timeout=10)
    if r1.returncode != 0:
        raise RuntimeError(f"daemon-reload fallito: {r1.stderr.strip()}")
    enabled = run_cmd(["systemctl", "is-enabled", f"{unit}.timer"], timeout=5).stdout.strip()
    if enabled == "enabled":
        run_cmd(["systemctl", "restart", f"{unit}.timer"], timeout=10)
    cache_invalidate("schedule")
    cache_invalidate("overview")
    cache_invalidate("diag")
    return get_schedule_info(refresh=True)


def toggle_schedule(enable: bool) -> dict[str, Any]:
    unit = detect_unit_name()
    action = "enable" if enable else "disable"
    res = run_cmd(["systemctl", action, "--now", f"{unit}.timer"], timeout=10)
    if res.returncode != 0:
        raise RuntimeError(f"systemctl {action} fallito: {(res.stderr or res.stdout).strip()}")
    cache_invalidate("schedule")
    cache_invalidate("overview")
    return get_schedule_info(refresh=True)


# =============================================================================
# Stato esecuzione e avvio manuale
# =============================================================================
def is_lock_held() -> bool:
    if not LOCK_FILE.exists():
        return False
    try:
        with LOCK_FILE.open("a+") as f:
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
                return False
            except BlockingIOError:
                return True
    except OSError:
        return False


def get_run_status() -> dict[str, Any]:
    unit = detect_unit_name()
    svc_active = ""
    if shutil.which("systemctl"):
        svc_active = run_cmd_safe(["systemctl", "is-active", f"{unit}.service"], timeout=4).stdout.strip()
    manual_running = False
    manual_meta: dict[str, Any] = {}
    with _RUN_LOCK:
        if _MANUAL_PROC is not None:
            rc = _MANUAL_PROC.poll()
            if rc is None:
                manual_running = True
            else:
                _MANUAL_META["exit_code"] = rc
                _MANUAL_META["finished_at"] = dt.datetime.now().isoformat(timespec="seconds")
        manual_meta = dict(_MANUAL_META)

    lock_held = is_lock_held()
    running = manual_running or lock_held or svc_active in ("activating", "active", "reloading")
    cfg = load_config_structured()
    log_path = Path(cfg["log_file_expanded"])
    tail = tail_file(log_path, 40) if running or manual_meta else []
    return {
        "running": running,
        "lock_held": lock_held,
        "service_state": svc_active or "inactive",
        "manual_running": manual_running,
        "manual_meta": manual_meta,
        "tail": tail,
    }


def start_backup_run(force: bool = False, prune_only: bool = False) -> dict[str, Any]:
    st = get_run_status()
    if st["running"]:
        raise RuntimeError("Un backup è già in esecuzione.")
    if not BACKUP_SCRIPT.is_file():
        raise RuntimeError(f"backup.sh non trovato in {BACKUP_SCRIPT}")

    unit = detect_unit_name()
    service_file = UNIT_DIR / f"{unit}.service"
    home, _ = get_install_home_and_user()

    if not force and not prune_only and service_file.is_file() and shutil.which("systemctl"):
        res = run_cmd(["systemctl", "start", "--no-block", f"{unit}.service"], timeout=10)
        if res.returncode != 0:
            raise RuntimeError(f"Avvio systemd fallito: {(res.stderr or res.stdout).strip()}")
        with _RUN_LOCK:
            _MANUAL_META.clear()
            _MANUAL_META.update(
                {
                    "mode": "backup",
                    "force": False,
                    "via": "systemd",
                    "started_at": dt.datetime.now().isoformat(timespec="seconds"),
                }
            )
        cache_invalidate("overview")
        return {"started": True, "via": "systemd", "mode": "backup", "force": False}

    env = os.environ.copy()
    env["HOME"] = home
    env["BACKUP_CONFIG"] = str(CONFIG_FILE)
    env["STATE_DIR"] = str(STATE_DIR)
    env["FORCE"] = "1" if force else "0"
    env["PRUNE_ONLY"] = "1" if prune_only else "0"

    proc = subprocess.Popen(
        ["/bin/bash", str(BACKUP_SCRIPT)],
        cwd=str(SCRIPT_DIR),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    with _RUN_LOCK:
        global _MANUAL_PROC
        _MANUAL_PROC = proc
        _MANUAL_META.clear()
        _MANUAL_META.update(
            {
                "mode": "prune" if prune_only else "backup",
                "force": force,
                "via": "direct",
                "pid": proc.pid,
                "started_at": dt.datetime.now().isoformat(timespec="seconds"),
            }
        )
    cache_invalidate("overview")
    return {"started": True, "via": "direct", "pid": proc.pid, "mode": "prune" if prune_only else "backup", "force": force}


# =============================================================================
# Parsing storico esecuzioni (runs.jsonl + legacy backup.log)
# =============================================================================
def parse_legacy_runs_from_log(log_path: Path, limit: int = 80) -> list[dict[str, Any]]:
    if not log_path.is_file():
        return []
    runs: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    cur_dest: dict[str, Any] | None = None
    lines = tail_file(log_path, max_lines=6000, max_bytes=2 * 1024 * 1024)
    if not lines:
        return []

    for raw in lines:
        line = raw.rstrip("\n")
        m_start = re.match(
            r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) === (Backup avviato|Pulizia retention avviata) — ([\w-]+) ===",
            line,
        )
        if m_start:
            if cur:
                runs.append(cur)
            mode = "prune" if "retention" in m_start.group(2).lower() else "backup"
            cur = {
                "timestamp": m_start.group(3),
                "started_at": m_start.group(1),
                "finished_at": "",
                "duration_sec": None,
                "status": "running",
                "mode": mode,
                "message": m_start.group(2),
                "destinations": [],
                "errors": [],
                "source": "log",
            }
            cur_dest = None
            continue

        m_skip = re.match(
            r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) (Sistema acceso da meno di.*|Ultimo backup riuscito.*|Backup già in esecuzione.*)",
            line,
        )
        if m_skip and cur is None:
            ts = m_skip.group(1).replace(" ", "_").replace(":", "-")[:16]
            runs.append(
                {
                    "timestamp": ts,
                    "started_at": m_skip.group(1),
                    "finished_at": m_skip.group(1),
                    "duration_sec": 0,
                    "status": "skipped",
                    "mode": "backup",
                    "message": m_skip.group(2),
                    "destinations": [],
                    "errors": [],
                    "source": "log",
                }
            )
            continue

        if cur is None:
            continue

        m_dest = re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} === (?:Backup verso|Retention su) \[([^\]]+)\] \(([^)]*)\)", line)
        if m_dest:
            cur_dest = {"name": m_dest.group(1), "target": m_dest.group(2), "status": "ok", "detail": ""}
            cur["destinations"].append(cur_dest)
            continue

        if "ERRORE:" in line or "ERRORE " in line or line.startswith("rsync:"):
            msg = line
            m_msg = re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\s+(.*)$", line)
            if m_msg:
                msg = m_msg.group(1)
            cur["errors"].append(msg)
            if cur_dest:
                cur_dest["status"] = "error"
            continue

        m_done_d = re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\s+→ \[([^\]]+)\] (.*)$", line)
        if m_done_d and cur_dest:
            cur_dest["detail"] = m_done_d.group(2)
            continue

        m_end = re.match(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) === (.*) ===$", line)
        if m_end and ("completat" in m_end.group(2).lower()):
            cur["finished_at"] = m_end.group(1)
            cur["message"] = m_end.group(2)
            if "errori" in m_end.group(2).lower() or "⚠️" in m_end.group(2):
                cur["status"] = "error"
            else:
                cur["status"] = "ok"
            try:
                t1 = dt.datetime.strptime(cur["started_at"], "%Y-%m-%d %H:%M:%S")
                t2 = dt.datetime.strptime(cur["finished_at"], "%Y-%m-%d %H:%M:%S")
                cur["duration_sec"] = max(0, int((t2 - t1).total_seconds()))
            except Exception:
                pass
            runs.append(cur)
            cur = None
            cur_dest = None

    if cur:
        runs.append(cur)
    runs.reverse()
    return runs[:limit]


def _skip_reason_key(rec: dict[str, Any]) -> str:
    sr = str(rec.get("skip_reason") or "").strip()
    if sr:
        return sr
    msg = str(rec.get("message") or "").lower()
    if "uptime" in msg or "acceso da meno" in msg:
        return "low_uptime"
    if "ntp" in msg or "sincronizzato" in msg:
        return "ntp_unsynced"
    if "finestra" in msg:
        return "outside_window"
    if "intervallo" in msg or "min fa" in msg:
        return "min_interval"
    if "già in esecuzione" in msg:
        return "lock_busy"
    return msg


def coalesce_skipped_runs(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Raggruppa run consecutivi 'skipped' (lista ordinata dal più recente al più vecchio)."""
    out: list[dict[str, Any]] = []
    for r in runs:
        if r.get("status") == "skipped":
            key = _skip_reason_key(r)
            cnt = int(r.get("skip_count", 1))
            first = r.get("first_seen") or r.get("started_at") or r.get("timestamp")
            last = r.get("started_at") or r.get("timestamp")
            if (
                out
                and out[-1].get("status") == "skipped"
                and out[-1].get("mode") == r.get("mode")
                and out[-1].get("_skip_key") == key
            ):
                out[-1]["skip_count"] = int(out[-1].get("skip_count", 1)) + cnt
                out[-1]["first_seen"] = first
                continue
            item = dict(r)
            item["skip_count"] = cnt
            item["first_seen"] = first
            item["last_seen"] = last
            item["_skip_key"] = key
            out.append(item)
        else:
            out.append(r)
    for item in out:
        item.pop("_skip_key", None)
    return out


def get_runs_history_meta(
    limit: int = 80,
    status_filter: str = "",
    exclude_skipped: bool = False,
) -> dict[str, Any]:
    cfg = load_config_structured()
    log_path = Path(cfg["log_file_expanded"])
    structured: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    if RUNS_FILE.is_file():
        for ln in tail_file(RUNS_FILE, 200):
            try:
                rec = json.loads(ln)
            except Exception:
                continue
            dests = []
            for d in rec.get("destinations", []):
                if isinstance(d, str) and "|" in d:
                    parts = d.split("|", 4)
                    if len(parts) == 5:
                        dests.append(
                            {
                                "id": parts[0],
                                "name": parts[1],
                                "type": parts[2],
                                "status": parts[3],
                                "detail": parts[4],
                            }
                        )
                elif isinstance(d, dict):
                    dests.append(d)
            rec["destinations"] = dests
            rec["source"] = "runs.jsonl"
            structured.append(rec)
            seen_keys.add(f"{rec.get('timestamp','')}|{rec.get('mode','')}")
    structured.reverse()

    legacy = parse_legacy_runs_from_log(log_path, limit=250)
    merged = list(structured)
    for item in legacy:
        key = f"{item.get('timestamp','')}|{item.get('mode','')}"
        if key not in seen_keys:
            merged.append(item)
            seen_keys.add(key)

    merged.sort(key=lambda r: str(r.get("started_at") or r.get("timestamp") or ""), reverse=True)
    skipped_total = sum(int(r.get("skip_count", 1)) for r in merged if r.get("status") == "skipped")

    coalesced = coalesce_skipped_runs(merged)
    if exclude_skipped and not status_filter:
        filtered = [r for r in coalesced if r.get("status") != "skipped"]
    elif status_filter:
        sf = status_filter.lower()
        filtered = [r for r in coalesced if str(r.get("status", "")).lower() == sf]
    else:
        filtered = coalesced

    return {
        "runs": filtered[:limit],
        "skipped_total": skipped_total,
        "skipped_groups": sum(1 for r in coalesced if r.get("status") == "skipped"),
    }


def get_runs_history(limit: int = 80, status_filter: str = "", exclude_skipped: bool = False) -> list[dict[str, Any]]:
    return get_runs_history_meta(limit=limit, status_filter=status_filter, exclude_skipped=exclude_skipped)["runs"]


# =============================================================================
# Ispezione destinazioni, snapshot, retention, test & delete
# =============================================================================
def _ssh_probe(dest: dict[str, Any], with_sizes: bool = False) -> dict[str, Any]:
    host = dest["host"]
    key = expand_cfg_path(dest["key"])
    base_path = expand_cfg_path(dest["base_path"])
    keep = int(dest.get("keep", 4))

    info: dict[str, Any] = {
        "id": dest["id"],
        "name": dest["name"],
        "type": "ssh",
        "target": f"{host}:{base_path}",
        "host": host,
        "base_path": base_path,
        "keep": keep,
        "reachable": False,
        "error": None,
        "disk": None,
        "fstype": None,
        "snapshots": [],
        "expired_count": 0,
        "incomplete_count": 0,
        "mtime_drift_count": 0,
    }
    if not os.path.isfile(key):
        info["error"] = f"Chiave SSH non trovata: {key}"
        return info
    if not is_safe_abs_dir(base_path):
        info["error"] = f"BASE_PATH non valido: {base_path}"
        return info

    q_base = shlex.quote(base_path)
    size_snippet = ""
    if with_sizes:
        size_snippet = f"""
echo "===SIZES==="
timeout 12 du -sb --max-depth=1 {q_base} 2>/dev/null || true
"""
    remote_script = f"""
set -u
base={q_base}
if [ ! -d "$base" ]; then
  echo "ERR:MISSING_DIR"
  exit 0
fi
echo "===FSTYPE==="
findmnt -n -o FSTYPE,SOURCE,TARGET -T "$base" 2>/dev/null || true
echo "===DF==="
df -B1 --output=size,used,avail,pcent "$base" 2>/dev/null | tail -n 1 || true
echo "===DIRS==="
find "$base" -maxdepth 1 -mindepth 1 -type d -printf '%f|%T@|%p\\n' 2>/dev/null | LC_ALL=C sort -r
echo "===SUBDIRS==="
for d in "$base"/*/; do
  [ -d "$d" ] || continue
  bn=$(basename "$d")
  sub=$(ls -1A "$d" 2>/dev/null | paste -sd, -)
  echo "$bn|$sub"
done
{size_snippet}
"""
    ssh_args = [
        "ssh",
        "-i",
        key,
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=5",
        "-o",
        "ServerAliveInterval=3",
        "-o",
        "ServerAliveCountMax=1",
        "-o",
        "StrictHostKeyChecking=accept-new",
        host,
        "bash",
        "-c",
        remote_script,
    ]
    try:
        res = run_cmd(ssh_args, timeout=20 if with_sizes else 10)
    except subprocess.TimeoutExpired:
        info["error"] = "Timeout connessione SSH"
        return info
    if res.returncode != 0:
        info["error"] = (res.stderr or res.stdout or f"SSH exit {res.returncode}").strip()[:240]
        return info

    info["reachable"] = True
    section = ""
    subdirs_map: dict[str, set[str]] = {}
    sizes_map: dict[str, int] = {}
    raw_dirs: list[tuple[str, float]] = []

    for line in res.stdout.splitlines():
        if line == "ERR:MISSING_DIR":
            info["error"] = f"Cartella remota non trovata: {base_path}"
            return info
        if line.startswith("===") and line.endswith("==="):
            section = line.strip("=")
            continue
        if section == "FSTYPE" and line.strip():
            parts = line.split()
            info["fstype"] = parts[0]
        elif section == "DF" and line.strip():
            parts = line.split()
            if len(parts) >= 4:
                try:
                    total, used, avail = int(parts[0]), int(parts[1]), int(parts[2])
                    info["disk"] = {
                        "total_bytes": total,
                        "used_bytes": used,
                        "avail_bytes": avail,
                        "use_pct": parts[3],
                        "total_human": format_bytes(total),
                        "used_human": format_bytes(used),
                        "avail_human": format_bytes(avail),
                    }
                except ValueError:
                    pass
        elif section == "DIRS" and "|" in line:
            parts = line.split("|", 2)
            try:
                raw_dirs.append((parts[0], float(parts[1])))
            except ValueError:
                continue
        elif section == "SUBDIRS" and "|" in line:
            bn, sub = line.split("|", 1)
            subdirs_map[bn] = set(x for x in sub.split(",") if x)
        elif section == "SIZES" and "\t" in line:
            sz_s, path_s = line.split("\t", 1)
            bn = os.path.basename(path_s.rstrip("/"))
            if bn and path_s.rstrip("/") != base_path.rstrip("/"):
                try:
                    sizes_map[bn] = int(sz_s)
                    with _CACHE_LOCK:
                        _SIZE_CACHE[f"ssh:{dest['id']}:{bn}"] = (time.monotonic(), int(sz_s))
                except ValueError:
                    pass

    now_ts = time.time()
    # Confronto ordinamento per nome vs vecchio bug ls -1dt (mtime)
    snap_dirs = [x for x in raw_dirs if re.match(r"^20\d{2}-\d{2}-\d{2}_", x[0])]
    name_sorted = sorted(snap_dirs, key=lambda x: x[0], reverse=True)
    mtime_sorted = [x[0] for x in sorted(snap_dirs, key=lambda x: x[1], reverse=True)]
    mtime_kept = set(mtime_sorted[:keep])
    name_kept = set(x[0] for x in name_sorted[:keep])

    for idx, (dname, mtime) in enumerate(name_sorted):
        ts_dt = parse_snapshot_ts(dname)
        mtime_dt = dt.datetime.fromtimestamp(mtime)
        age_days = round((now_ts - (ts_dt.timestamp() if ts_dt else mtime)) / 86400.0, 1)
        drift = bool(ts_dt and abs(mtime - ts_dt.timestamp()) > 2 * 86400)
        subs = subdirs_map.get(dname, set())
        incomplete = not {"projects", "documents", "systemd"}.issubset(subs)
        expired = idx >= keep
        cache_key = f"ssh:{dest['id']}:{dname}"
        size_bytes = sizes_map.get(dname)
        if size_bytes is None:
            with _CACHE_LOCK:
                c = _SIZE_CACHE.get(cache_key)
                if c and (time.monotonic() - c[0]) < 600:
                    size_bytes = c[1]
        info["snapshots"].append(
            {
                "name": dname,
                "date_from_name": ts_dt.strftime("%Y-%m-%d %H:%M") if ts_dt else None,
                "mtime": mtime_dt.strftime("%Y-%m-%d %H:%M"),
                "age_days": age_days,
                "size_bytes": size_bytes,
                "size_human": format_bytes(size_bytes),
                "subdirs": sorted(subs),
                "incomplete": incomplete,
                "mtime_drift": drift,
                "expired": expired,
                "expired_reason": f"oltre ultimi {keep}" if expired else None,
                "would_survive_by_mtime": dname in mtime_kept and dname not in name_kept,
            }
        )

    info["expired_count"] = sum(1 for s in info["snapshots"] if s["expired"])
    info["incomplete_count"] = sum(1 for s in info["snapshots"] if s["incomplete"])
    info["mtime_drift_count"] = sum(1 for s in info["snapshots"] if s["mtime_drift"])
    info["snapshot_count"] = len(info["snapshots"])
    return info


def _local_probe(dest: dict[str, Any], backup_prefix: str, with_sizes: bool = False) -> dict[str, Any]:
    path_str = expand_cfg_path(dest["path"])
    keep_days = int(dest.get("keep_days", 30))
    req_mount = bool(dest.get("require_mount", True))
    backups_dir = Path(path_str) / "backups"

    info: dict[str, Any] = {
        "id": dest["id"],
        "name": dest["name"],
        "type": "local",
        "target": path_str,
        "path": path_str,
        "keep_days": keep_days,
        "require_mount": req_mount,
        "reachable": False,
        "mounted": None,
        "error": None,
        "disk": None,
        "fstype": None,
        "snapshots": [],
        "prefix_mismatch": [],
        "expired_count": 0,
        "incomplete_count": 0,
        "mtime_drift_count": 0,
    }
    if req_mount:
        if shutil.which("mountpoint"):
            mp = run_cmd_safe(["mountpoint", "-q", path_str], timeout=3)
            mounted = mp.returncode == 0
        else:
            mounted = os.path.ismount(path_str)
        info["mounted"] = mounted
        if not mounted:
            info["error"] = f"Mount point non montato: {path_str}"
            return info
    elif not os.path.isdir(path_str):
        info["error"] = f"Cartella non trovata: {path_str}"
        return info

    info["reachable"] = True
    # Filesystem & spazio disco
    if shutil.which("findmnt"):
        fm = run_cmd_safe(["findmnt", "-n", "-o", "FSTYPE", "-T", path_str], timeout=3)
        if fm.returncode == 0 and fm.stdout.strip():
            info["fstype"] = fm.stdout.strip().splitlines()[0]
    try:
        du = shutil.disk_usage(path_str)
        pct = f"{int(round((du.used / du.total) * 100))}%" if du.total else "0%"
        info["disk"] = {
            "total_bytes": du.total,
            "used_bytes": du.used,
            "avail_bytes": du.free,
            "use_pct": pct,
            "total_human": format_bytes(du.total),
            "used_human": format_bytes(du.used),
            "avail_human": format_bytes(du.free),
        }
    except OSError:
        pass

    if not backups_dir.is_dir():
        info["snapshot_count"] = 0
        return info

    now_ts = time.time()
    cutoff_ts = now_ts - keep_days * 86400
    meta_deadline = time.monotonic() + 6.0
    size_deadline = time.monotonic() + 8.0
    entries: list[dict[str, Any]] = []

    try:
        with os.scandir(backups_dir) as it:
            for e in it:
                if not e.is_dir(follow_symlinks=False):
                    continue
                dname = e.name
                if not dname.startswith(backup_prefix + "_"):
                    info["prefix_mismatch"].append(dname)
                    continue
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                ts_dt = parse_snapshot_ts(dname)
                mtime = st.st_mtime
                ref_ts = ts_dt.timestamp() if ts_dt else mtime
                age_days = round((now_ts - ref_ts) / 86400.0, 1)
                drift = bool(ts_dt and abs(mtime - ts_dt.timestamp()) > 2 * 86400)
                expired = ref_ts < cutoff_ts
                subs: set[str] = set()
                incomplete = False
                if time.monotonic() < meta_deadline:
                    try:
                        subs = set(os.listdir(e.path))
                        incomplete = not {"projects", "documents", "systemd"}.issubset(subs)
                    except OSError:
                        incomplete = True
                cache_key = f"local:{dest['id']}:{dname}"
                sz: int | None = None
                if with_sizes and time.monotonic() < size_deadline:
                    remaining = max(0.2, min(1.5, size_deadline - time.monotonic()))
                    sz = dir_size_fast(Path(e.path), max_files=2000, timeout_sec=remaining)
                    if sz is not None:
                        with _CACHE_LOCK:
                            _SIZE_CACHE[cache_key] = (time.monotonic(), sz)
                else:
                    with _CACHE_LOCK:
                        c = _SIZE_CACHE.get(cache_key)
                        if c and (time.monotonic() - c[0]) < 600:
                            sz = c[1]
                entries.append(
                    {
                        "name": dname,
                        "date_from_name": ts_dt.strftime("%Y-%m-%d %H:%M") if ts_dt else None,
                        "mtime": dt.datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M"),
                        "age_days": age_days,
                        "size_bytes": sz,
                        "size_human": format_bytes(sz),
                        "subdirs": sorted(subs),
                        "incomplete": incomplete,
                        "mtime_drift": drift,
                        "expired": expired,
                        "expired_reason": f"più vecchio di {keep_days}g" if expired else None,
                        "owner_uid": st.st_uid,
                    }
                )
    except OSError as exc:
        info["error"] = f"Impossibile leggere {backups_dir}: {exc}"
        return info

    entries.sort(key=lambda x: x["name"], reverse=True)
    info["snapshots"] = entries
    info["snapshot_count"] = len(entries)
    info["expired_count"] = sum(1 for s in entries if s["expired"])
    info["incomplete_count"] = sum(1 for s in entries if s["incomplete"])
    info["mtime_drift_count"] = sum(1 for s in entries if s["mtime_drift"])
    info["root_owned_count"] = sum(1 for s in entries if s.get("owner_uid") == 0)
    return info


def _rclone_probe(dest: dict[str, Any]) -> dict[str, Any]:
    remote = dest.get("remote", "")
    rclone_bin = shutil.which("rclone")
    info: dict[str, Any] = {
        "id": dest["id"],
        "name": dest["name"],
        "type": "rclone",
        "target": remote,
        "remote": remote,
        "reachable": False,
        "error": None,
        "disk": None,
        "snapshots": [],
        "snapshot_count": 0,
        "expired_count": 0,
        "incomplete_count": 0,
        "mtime_drift_count": 0,
    }
    if not rclone_bin:
        info["error"] = "rclone non installato"
        return info
    rname = remote.split(":", 1)[0] + ":"
    res = run_cmd_safe([rclone_bin, "listremotes"], timeout=6)
    if res.returncode == 0 and rname in res.stdout.splitlines():
        info["reachable"] = True
    else:
        info["error"] = f"Remote '{rname}' non trovato nella configurazione rclone"
    return info


def _probe_single_dest(dest: dict[str, Any], prefix: str, with_sizes: bool) -> dict[str, Any]:
    if dest["type"] == "ssh":
        return _ssh_probe(dest, with_sizes=with_sizes)
    if dest["type"] == "local":
        return _local_probe(dest, prefix, with_sizes=with_sizes)
    if dest["type"] == "rclone":
        return _rclone_probe(dest)
    return {
        "id": dest["id"],
        "name": dest["name"],
        "type": dest["type"],
        "reachable": False,
        "error": f"Tipo sconosciuto: {dest['type']}",
        "snapshots": [],
        "snapshot_count": 0,
        "expired_count": 0,
    }


def get_destinations_status(
    refresh: bool = False,
    with_sizes: bool = False,
    cfg: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    cache_key = f"dests:{'sz' if with_sizes else 'fast'}"

    def _compute() -> list[dict[str, Any]]:
        active_cfg = cfg if cfg is not None else load_config_structured()
        prefix = active_cfg["backup_prefix"]
        dests = active_cfg["destinations"]
        if len(dests) <= 1:
            return [_probe_single_dest(d, prefix, with_sizes) for d in dests]
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(dests))) as pool:
            return list(pool.map(lambda d: _probe_single_dest(d, prefix, with_sizes), dests))

    return _singleflight_cached(cache_key, 45.0, refresh, _compute)


def _find_dest(dest_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    cfg = load_config_structured()
    for d in cfg["destinations"]:
        if d["id"] == dest_id:
            return cfg, d
    raise ValueError(f"Destinazione non trovata: '{dest_id}'")


def test_destination(dest_id: str) -> dict[str, Any]:
    cfg, dest = _find_dest(dest_id)
    if dest["type"] == "ssh":
        res = _ssh_probe(dest, with_sizes=False)
        return {"ok": res["reachable"] and not res["error"], "result": res}
    if dest["type"] == "local":
        res = _local_probe(dest, cfg["backup_prefix"])
        return {"ok": res["reachable"] and not res["error"], "result": res}
    if dest["type"] == "rclone":
        res = _rclone_probe(dest)
        return {"ok": res["reachable"] and not res["error"], "result": res}
    return {"ok": False, "result": {"error": f"Tipo sconosciuto: {dest['type']}"}}


def _delete_ssh_snapshots(dest: dict[str, Any], names: list[str]) -> list[str]:
    base_path = expand_cfg_path(dest["base_path"])
    key = expand_cfg_path(dest["key"])
    if not is_safe_abs_dir(base_path):
        raise ValueError(f"BASE_PATH non sicuro: {base_path}")
    for n in names:
        if not SAFE_SNAP_NAME_RE.match(n) or "/" in n or ".." in n:
            raise ValueError(f"Nome snapshot non valido: '{n}'")
    if not names:
        return []
    q_base = shlex.quote(base_path)
    q_names = " ".join(shlex.quote(n) for n in names)
    cmd = f"""
set -e
base={q_base}
for n in {q_names}; do
  case "$n" in */*|..|.|"") exit 3 ;; esac
  target="$base/$n"
  if [ -d "$target" ]; then
    rm -rf -- "$target"
    echo "DELETED:$n"
  fi
done
"""
    res = run_cmd(
        ["ssh", "-i", key, "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", dest["host"], "bash", "-c", cmd],
        timeout=60,
    )
    if res.returncode != 0:
        raise RuntimeError(f"Rimozione remota fallita (rc={res.returncode}): {(res.stderr or res.stdout).strip()}")
    return [ln[8:] for ln in res.stdout.splitlines() if ln.startswith("DELETED:")]


def _delete_local_snapshots(dest: dict[str, Any], names: list[str]) -> list[str]:
    base_dir = Path(expand_cfg_path(dest["path"])) / "backups"
    if not is_safe_abs_dir(str(base_dir)) or not base_dir.is_dir():
        raise ValueError(f"Cartella backups non valida: {base_dir}")
    real_base = os.path.realpath(base_dir)
    deleted: list[str] = []
    for n in names:
        if not SAFE_SNAP_NAME_RE.match(n) or "/" in n or ".." in n:
            raise ValueError(f"Nome snapshot non valido: '{n}'")
        target = base_dir / n
        real_target = os.path.realpath(target)
        if os.path.dirname(real_target) != real_base:
            raise ValueError(f"Percorso fuori da {real_base}: '{n}'")
        if target.is_dir():
            shutil.rmtree(target)
            deleted.append(n)
    return deleted


def prune_destination(dest_id: str, dry_run: bool = True) -> dict[str, Any]:
    cfg, dest = _find_dest(dest_id)
    if dest["type"] == "ssh":
        probe = _ssh_probe(dest, with_sizes=False)
    elif dest["type"] == "local":
        probe = _local_probe(dest, cfg["backup_prefix"])
    else:
        return {"dry_run": dry_run, "candidates": [], "deleted": [], "message": "rclone non supporta rotazione automatica."}

    if probe.get("error"):
        raise RuntimeError(probe["error"])
    candidates = [s["name"] for s in probe.get("snapshots", []) if s.get("expired")]
    if dry_run or not candidates:
        return {"dry_run": dry_run, "candidates": candidates, "deleted": []}
    if dest["type"] == "ssh":
        deleted = _delete_ssh_snapshots(dest, candidates)
    else:
        deleted = _delete_local_snapshots(dest, candidates)
    cache_invalidate("dests:")
    cache_invalidate("diag")
    cache_invalidate("overview")
    return {"dry_run": False, "candidates": candidates, "deleted": deleted}


def delete_single_snapshot(dest_id: str, snapshot_name: str) -> dict[str, Any]:
    cfg, dest = _find_dest(dest_id)
    if not SAFE_SNAP_NAME_RE.match(snapshot_name):
        raise ValueError(f"Nome snapshot non valido: '{snapshot_name}'")
    if dest["type"] == "ssh":
        deleted = _delete_ssh_snapshots(dest, [snapshot_name])
    elif dest["type"] == "local":
        if not snapshot_name.startswith(cfg["backup_prefix"] + "_"):
            raise ValueError("Lo snapshot non corrisponde a BACKUP_PREFIX.")
        deleted = _delete_local_snapshots(dest, [snapshot_name])
    else:
        raise ValueError("Eliminazione manuale non supportata per rclone.")
    cache_invalidate("dests:")
    cache_invalidate("diag")
    cache_invalidate("overview")
    return {"deleted": deleted}


# =============================================================================
# Diagnostica approfondita
# =============================================================================
def _scan_project_issues(projects: list[dict[str, Any]], has_fat_ssh: bool) -> tuple[list[dict[str, str]], list[str], list[dict[str, Any]]]:
    bad_files: list[dict[str, str]] = []
    symlinks: list[str] = []
    big_backup_dirs: list[dict[str, Any]] = []
    deadline = time.monotonic() + 4.0

    for proj in projects:
        root = proj["path"]
        if not os.path.isdir(root):
            continue
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            if time.monotonic() > deadline:
                break
            dirnames[:] = [d for d in dirnames if d not in IGNORED_SCAN_DIRS]
            # Rileva cartelle 'backups' annidate pesanti
            if os.path.basename(dirpath).lower() in ("backups", "backup") and dirpath != root:
                total = 0
                cnt = 0
                try:
                    with os.scandir(dirpath) as it:
                        for e in it:
                            if cnt % 200 == 0 and time.monotonic() > deadline:
                                break
                            if e.is_file(follow_symlinks=False):
                                total += e.stat(follow_symlinks=False).st_size
                                cnt += 1
                except OSError:
                    pass
                if total >= 50 * 1024 * 1024:
                    big_backup_dirs.append(
                        {"path": dirpath, "size_bytes": total, "size_human": format_bytes(total), "files": cnt}
                    )
            for idx, name in enumerate(filenames + dirnames):
                if idx % 200 == 0 and time.monotonic() > deadline:
                    break
                full = os.path.join(dirpath, name)
                if any(ch in EXFAT_BAD_CHARS for ch in name) and len(bad_files) < 20:
                    bad_files.append({"path": full, "chars": "".join(sorted(set(name) & EXFAT_BAD_CHARS))})
                if has_fat_ssh and os.path.islink(full) and len(symlinks) < 25:
                    symlinks.append(full)
    return bad_files, symlinks, big_backup_dirs


def _read_reboot_crons() -> list[dict[str, str]]:
    _, target_user = get_install_home_and_user()
    results: list[dict[str, str]] = []
    checks = [("root", ["crontab", "-l"])]
    if target_user != "root":
        checks.append((target_user, ["crontab", "-u", target_user, "-l"]))
    for user, cmd in checks:
        res = run_cmd_safe(cmd, timeout=4)
        if res.returncode != 0:
            continue
        for ln in res.stdout.splitlines():
            s = ln.strip()
            if not s or s.startswith("#"):
                continue
            if re.search(r"\b(reboot|shutdown\s+-r)\b", s):
                parts = s.split(None, 5)
                if len(parts) >= 6:
                    results.append({"user": user, "schedule": " ".join(parts[:5]), "command": parts[5]})
    return results


def _extract_hours_from_cron(sched: str) -> set[int]:
    parts = sched.split()
    if len(parts) < 2:
        return set()
    hfield = parts[1]
    hours: set[int] = set()
    for tok in hfield.split(","):
        tok = tok.strip()
        if tok == "*":
            return set(range(24))
        if tok.isdigit():
            hours.add(int(tok))
        elif "/" in tok and tok.startswith("*/"):
            try:
                step = int(tok.split("/")[1])
                hours.update(range(0, 24, max(1, step)))
            except ValueError:
                pass
    return hours


def _extract_calendar_hours(cal: str) -> set[int]:
    m = re.search(r"\b(\d{2}):\d{2}:\d{2}\b", cal)
    if m:
        return {int(m.group(1))}
    return set()


def _detect_received_backups() -> list[dict[str, Any]]:
    """Individua eventuali cartelle di backup ricevuti da altri host (es. backups-omv)."""
    home, _ = get_install_home_and_user()
    roots = [Path(home), Path("/media/pi")]
    found: list[dict[str, Any]] = []
    seen: set[str] = set()

    candidates: list[Path] = []
    for r in roots:
        if not r.is_dir():
            continue
        try:
            for e in os.scandir(r):
                if e.is_dir(follow_symlinks=False) and e.name.startswith("backups-"):
                    candidates.append(Path(e.path))
                elif r == Path("/media/pi") and e.is_dir(follow_symlinks=False):
                    sub_dir = Path(e.path)
                    try:
                        for sub in os.scandir(sub_dir):
                            if sub.is_dir(follow_symlinks=False) and sub.name.startswith("backups-"):
                                candidates.append(Path(sub.path))
                    except OSError:
                        pass
        except OSError:
            pass

    now_ts = time.time()
    deadline = time.monotonic() + 4.0
    for c in candidates:
        if time.monotonic() > deadline:
            break
        rc = str(c.resolve())
        if rc in seen:
            continue
        seen.add(rc)
        snaps = []
        try:
            with os.scandir(c) as it:
                for e in it:
                    if time.monotonic() > deadline:
                        break
                    if not e.is_dir(follow_symlinks=False):
                        continue
                    st = e.stat(follow_symlinks=False)
                    ts_dt = parse_snapshot_ts(e.name)
                    subs = set()
                    try:
                        subs = set(os.listdir(e.path))
                    except OSError:
                        pass
                    snaps.append(
                        {
                            "name": e.name,
                            "mtime": dt.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
                            "age_days": round((now_ts - (ts_dt.timestamp() if ts_dt else st.st_mtime)) / 86400.0, 1),
                            "incomplete": not {"projects", "documents", "systemd"}.issubset(subs),
                            "mtime_drift": bool(ts_dt and abs(st.st_mtime - ts_dt.timestamp()) > 2 * 86400),
                        }
                    )
        except OSError:
            continue
        snaps.sort(key=lambda x: x["name"], reverse=True)
        found.append(
            {
                "path": str(c),
                "count": len(snaps),
                "oldest": snaps[-1]["name"] if snaps else None,
                "oldest_age_days": snaps[-1]["age_days"] if snaps else None,
                "newest": snaps[0]["name"] if snaps else None,
                "incomplete_count": sum(1 for s in snaps if s["incomplete"]),
                "mtime_drift_count": sum(1 for s in snaps if s["mtime_drift"]),
                "snapshots": snaps,
            }
        )
    return found


def _compute_diagnostics(
    refresh: bool = False,
    cfg: dict[str, Any] | None = None,
    dests: list[dict[str, Any]] | None = None,
    disc: dict[str, Any] | None = None,
    sched: dict[str, Any] | None = None,
    runs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    active_cfg = cfg if cfg is not None else load_config_structured()
    active_dests = (
        dests
        if dests is not None
        else get_destinations_status(refresh=refresh, with_sizes=False, cfg=active_cfg)
    )
    active_disc = disc if disc is not None else discover_projects_detailed(active_cfg, refresh=refresh)
    active_sched = sched if sched is not None else get_schedule_info(refresh=refresh)
    active_runs = runs if runs is not None else get_runs_history(limit=10)
    cfg = active_cfg
    dests = active_dests
    disc = active_disc
    sched = active_sched
    findings: list[dict[str, Any]] = []

    def add(severity: str, category: str, title: str, detail: str, suggestion: str = "") -> None:
        findings.append(
            {
                "severity": severity,  # critical | warning | info
                "category": category,
                "title": title,
                "detail": detail,
                "suggestion": suggestion,
            }
        )

    # 1. File incompatibili FAT/exFAT, symlink e cartelle backups annidate
    fat_dests = [d for d in dests if d.get("fstype") in ("exfat", "vfat", "msdos", "ntfs", "fuseblk")]
    has_fat_ssh = any(d["type"] == "ssh" and d.get("fstype") in ("exfat", "vfat", "msdos", "ntfs", "fuseblk") for d in dests)
    bad_files, symlinks, big_baks = _scan_project_issues(disc["projects"], has_fat_ssh)

    if bad_files:
        examples = ", ".join(f"{b['path']} ({b['chars']})" for b in bad_files[:5])
        add(
            "critical",
            "filesystem",
            f"{len(bad_files)} file con caratteri non validi per FAT/exFAT",
            f"Su destinazioni exFAT/FAT rsync fallisce con 'Invalid argument (22)': {examples}",
            "Rinomina o rimuovi questi file dal progetto sorgente (oppure escludili da rsync).",
        )

    if big_baks:
        for bb in big_baks:
            add(
                "warning",
                "spazio",
                f"Cartella backup annidata pesante: {bb['size_human']}",
                f"{bb['path']} contiene {bb['files']} file ({bb['size_human']}) che vengono ricopiati ad ogni snapshot di autobackup.",
                "Riduci la retention del backup interno del progetto o aggiungi un'esclusione mirata in RSYNC_EXCLUDES / ZIP_EXCLUDES.",
            )

    if symlinks and has_fat_ssh:
        add(
            "info",
            "filesystem",
            f"{len(symlinks)} symlink saltati su destinazione SSH exFAT/FAT",
            "Esempi: " + ", ".join(symlinks[:4]),
            "I filesystem exFAT non supportano symlink POSIX; rsync li salta automaticamente.",
        )

    # 2. DOCUMENT_PATHS mancanti
    missing_docs = [d["path"] for d in cfg["document_paths_status"] if not d["exists"]]
    if missing_docs:
        add(
            "warning",
            "config",
            f"{len(missing_docs)} percorsi in DOCUMENT_PATHS inesistenti",
            "Non trovati: " + ", ".join(missing_docs),
            "Rimuovi i percorsi obsoleti o ripristina i file mancanti dalla scheda Configurazione.",
        )

    # 3. Esclusioni rsync mancanti
    if any(d["type"] == "ssh" for d in dests) and not cfg["rsync_excludes"]:
        add(
            "warning",
            "spazio",
            "RSYNC_EXCLUDES è vuoto",
            "Senza esclusioni vengono copiati anche node_modules, venv, __pycache__ e .git (molto lenti e enormi su exFAT).",
            "Aggiungi le esclusioni consigliate nella scheda Configurazione.",
        )

    # 4. BACKUP_SELF=true
    if cfg["backup_self"]:
        add(
            "warning",
            "sicurezza",
            "BACKUP_SELF è attivo",
            "La cartella di autobackup contiene config.env (eventuali token/percorsi) e verrà inclusa negli snapshot.",
            "Disattiva BACKUP_SELF se non vuoi salvare config.env in chiaro nelle destinazioni.",
        )

    # 5. Permessi config.env
    if cfg["exists"] and cfg["permissions"] not in ("0o600", "0o400"):
        add(
            "warning",
            "sicurezza",
            f"Permessi larghi su config.env ({cfg['permissions']})",
            "config.env può contenere percorsi sensibili e token Telegram.",
            "Imposta permessi 600 (chmod 600 config.env).",
        )

    # 6. Stato destinazioni, retention e stima spazio
    for d in dests:
        if d.get("error"):
            add(
                "critical",
                "destinazioni",
                f"[{d['name']}] errore destinazione",
                str(d["error"]),
                "Verifica rete SSH, mount del disco esterno o configurazione rclone.",
            )
            continue
        if d.get("expired_count", 0) > 0:
            add(
                "warning",
                "retention",
                f"[{d['name']}] {d['expired_count']} snapshot oltre la retention",
                "Sono presenti backup più vecchi del limite dichiarato.",
                "Apri Destinazioni & Snapshot per vedere l'anteprima ed eseguire la pulizia.",
            )
        if d.get("incomplete_count", 0) > 0:
            add(
                "warning",
                "retention",
                f"[{d['name']}] {d['incomplete_count']} snapshot incompleti",
                "Alcune cartelle non contengono tutte le sottocartelle previste (projects/documents/systemd), possibile interruzione/reboot.",
                "Controlla i log ed elimina eventuali snapshot parziali.",
            )
        if d.get("mtime_drift_count", 0) > 0:
            add(
                "info",
                "retention",
                f"[{d['name']}] {d['mtime_drift_count']} snapshot con mtime diverso dal nome",
                "Su vecchie versioni di backup.sh (ls -1dt) questo poteva far sopravvivere backup più vecchi della retention.",
                "La nuova versione di backup.sh ordina e valuta per timestamp nel nome.",
            )
        if d.get("prefix_mismatch"):
            add(
                "warning",
                "retention",
                f"[{d['name']}] {len(d['prefix_mismatch'])} cartelle con prefisso diverso da '{cfg['backup_prefix']}_'",
                "Esempi: " + ", ".join(d["prefix_mismatch"][:5]),
                "Queste cartelle non vengono mai ruotate automaticamente dalla retention locale.",
            )
        if d["type"] == "ssh" and d.get("disk"):
            total_b = d["disk"]["total_bytes"]
            used_b = d["disk"]["used_bytes"]
            snaps = d.get("snapshots", [])
            if snaps and d.get("keep"):
                sizes = [s["size_bytes"] for s in snaps if s.get("size_bytes")]
                if sizes:
                    max_sz = max(sizes)
                    projected = max_sz * d["keep"]
                    if projected > total_b * 0.9:
                        add(
                            "critical",
                            "spazio",
                            f"[{d['name']}] rischio saturazione disco remoto",
                            f"Con KEEP={d['keep']} e snapshot fino a {format_bytes(max_sz)}, lo spazio richiesto (~{format_bytes(projected)}) supera il 90% del disco ({format_bytes(total_b)}).",
                            "Riduci KEEP oppure escludi cartelle pesanti/ridondanti (es. backup SQLite già compressi).",
                        )
            if total_b and used_b / total_b > 0.85:
                add(
                    "warning",
                    "spazio",
                    f"[{d['name']}] disco oltre l'85% ({d['disk']['use_pct']})",
                    f"Spazio libero: {d['disk']['avail_human']} su {d['disk']['total_human']}.",
                    "Libera spazio o riduci la retention.",
                )

    # 7. .last_run stantio o oltre MAX_AGE_HOURS (dead-man switch)
    runs = active_runs
    last_err_run = next((r for r in runs if r.get("status") == "error"), None)
    last_run_mtime = None
    max_age_h = int(cfg.get("max_age_hours") or 0)
    if LAST_RUN_FILE.is_file():
        last_run_mtime = dt.datetime.fromtimestamp(os.stat(LAST_RUN_FILE).st_mtime).strftime("%Y-%m-%d %H:%M")
        age_hours = (time.time() - os.stat(LAST_RUN_FILE).st_mtime) / 3600.0
        age_days = age_hours / 24.0
        if max_age_h > 0 and age_hours > max_age_h:
            add(
                "critical",
                "stato",
                f"Nessun backup riuscito da {int(age_hours)}h (max {max_age_h}h)",
                f"Ultimo successo completo (.last_run): {last_run_mtime}. Anche se i singoli trigger sono saltati, è stata superata la soglia di sicurezza.",
                "Verifica i log o forza un backup manuale dalla Panoramica.",
            )
        elif age_days > 14 and last_err_run:
            add(
                "critical",
                "stato",
                f".last_run fermo da {int(age_days)} giorni ({last_run_mtime})",
                "Nessun backup si è concluso senza errori di recente: il file .last_run viene aggiornato solo in caso di successo totale.",
                "Risolvi gli errori dell'ultima esecuzione per riallineare la protezione anti-doppi-run.",
            )
    elif max_age_h > 0:
        add(
            "warning",
            "stato",
            ".last_run assente (nessun backup completo registrato)",
            f"Con MAX_AGE_HOURS={max_age_h} verrà eseguito un catch-up automatico al primo avvio stabile.",
            "Esegui un backup completo per creare il riferimento .last_run.",
        )

    # 8. Collisioni con reboot programmati in crontab
    reboot_crons = _read_reboot_crons()
    cal_hours = _extract_calendar_hours(sched.get("on_calendar", ""))
    for rc in reboot_crons:
        rhours = _extract_hours_from_cron(rc["schedule"])
        collision = bool(cal_hours and rhours and (cal_hours & rhours or any((h + 1) % 24 in rhours for h in cal_hours)))
        if collision:
            add(
                "warning",
                "scheduling",
                f"Possibile collisione tra backup e reboot ({rc['user']})",
                f"Crontab '{rc['schedule']} {rc['command']}' vicino alla finestra del timer '{sched.get('on_calendar')}'.",
                "I reboot durante un backup interrompono rsync e saltano la pulizia della retention remota.",
            )
        elif "TEMP" in rc["command"] or len(rhours) >= 4:
            add(
                "info",
                "scheduling",
                f"Reboot frequenti rilevati nel crontab di {rc['user']}",
                f"{rc['schedule']} -> {rc['command']}",
                "I reboot frequenti possono interferire con backup remoti in entrata (es. da OMV verso questo Pi) e timer Persistent=true.",
            )

    # 9. Mega-cmd check se usato un path dlpi-backup / mega
    uses_mega = any(
        d["type"] == "local" and ("mega" in d.get("path", "").lower() or "dlpi-backup" in d.get("path", "").lower())
        for d in dests
    )
    if uses_mega and Path("/etc/systemd/system/mega-cmd.service").is_file():
        en = run_cmd_safe(["systemctl", "is-enabled", "mega-cmd.service"], timeout=4).stdout.strip()
        ac = run_cmd_safe(["systemctl", "is-active", "mega-cmd.service"], timeout=4).stdout.strip()
        if en != "enabled" or ac != "active":
            add(
                "warning",
                "destinazioni",
                "mega-cmd.service non attivo/abilitato",
                f"Stato: enabled={en or 'disabled'}, active={ac or 'inactive'}. I backup nella cartella locale MegaSync potrebbero non essere sincronizzati al cloud al riavvio.",
                "Se vuoi sincronizzazione automatica al boot: sudo systemctl enable --now mega-cmd.service.",
            )

    # 10. Copia legacy parallela (/home/pi/backup-dlpi)
    home, _ = get_install_home_and_user()
    legacy_dir = Path(home) / "backup-dlpi"
    if legacy_dir.is_dir() and legacy_dir.resolve() != SCRIPT_DIR:
        add(
            "info",
            "pulizia",
            f"Trovata vecchia copia non attiva: {legacy_dir}",
            "Contiene file duplicati (backup.sh, config.env, backup.log).",
            "Verifica se puoi archiviarla o rimuoverla per evitare confusione.",
        )

    # 11. Backup ricevuti da altri Pi/host su questa macchina (es. backups-omv)
    received = _detect_received_backups()
    for recv in received:
        if recv["incomplete_count"] > 0 or recv["mtime_drift_count"] > 0 or recv["count"] > 8:
            add(
                "warning",
                "ricevuti",
                f"Backup ricevuti anomali in {recv['path']} ({recv['count']} snapshot)",
                f"Più vecchio: {recv['oldest']} ({recv['oldest_age_days']}g), incompleti: {recv['incomplete_count']}, mtime alterato: {recv['mtime_drift_count']}.",
                "L'host mittente (es. OMV) potrebbe essere interrotto dai reboot di questo Pi o usare una vecchia versione di backup.sh senza ordinamento per nome.",
            )

    # 12. Check symlinks / nginx sites-enabled in DOCUMENT_PATHS
    if has_fat_ssh and any(d["path"] == "/etc/nginx/sites-enabled" for d in cfg["document_paths_status"]):
        add(
            "info",
            "config",
            "/etc/nginx/sites-enabled contiene symlink",
            "Su destinazioni SSH exFAT i symlink vengono saltati durante il backup.",
            "Valuta di aggiungere /etc/nginx/sites-available a DOCUMENT_PATHS.",
        )

    # Ordina severità: critical -> warning -> info
    order = {"critical": 0, "warning": 1, "info": 2}
    findings.sort(key=lambda x: order.get(x["severity"], 9))

    result = {
        "checked_at": dt.datetime.now().isoformat(timespec="seconds"),
        "counts": {
            "critical": sum(1 for f in findings if f["severity"] == "critical"),
            "warning": sum(1 for f in findings if f["severity"] == "warning"),
            "info": sum(1 for f in findings if f["severity"] == "info"),
        },
        "findings": findings,
        "reboot_crons": reboot_crons,
        "received_backups": received,
        "bad_files_count": len(bad_files),
        "fat_destinations": [d["name"] for d in fat_dests],
    }
    return result


def run_diagnostics(refresh: bool = False) -> dict[str, Any]:
    return _singleflight_cached("diag", 30.0, refresh, lambda: _compute_diagnostics(refresh=refresh))


# =============================================================================
# Metriche di sistema leggere
# =============================================================================
def get_system_metrics() -> dict[str, Any]:
    mem: dict[str, int] = {}
    try:
        for ln in Path("/proc/meminfo").read_text().splitlines():
            parts = ln.split()
            if len(parts) >= 2:
                mem[parts[0].rstrip(":")] = int(parts[1]) * 1024
    except OSError:
        pass
    mem_total = mem.get("MemTotal", 0)
    mem_avail = mem.get("MemAvailable", 0)
    swap_total = mem.get("SwapTotal", 0)
    swap_free = mem.get("SwapFree", 0)

    uptime_sec = 0
    try:
        uptime_sec = int(float(Path("/proc/uptime").read_text().split()[0]))
    except Exception:
        pass

    load = ""
    try:
        load = " ".join(Path("/proc/loadavg").read_text().split()[:3])
    except Exception:
        pass

    disk = None
    try:
        du = shutil.disk_usage("/")
        disk = {
            "total_human": format_bytes(du.total),
            "used_human": format_bytes(du.used),
            "avail_human": format_bytes(du.free),
            "use_pct": int(round(du.used / du.total * 100)) if du.total else 0,
        }
    except OSError:
        pass

    # RSS del processo UI corrente
    rss_bytes = 0
    try:
        for ln in Path("/proc/self/status").read_text().splitlines():
            if ln.startswith("VmRSS:"):
                rss_bytes = int(ln.split()[1]) * 1024
                break
    except Exception:
        pass

    return {
        "hostname": os.uname().nodename,
        "uptime_sec": uptime_sec,
        "load_avg": load,
        "mem_total_human": format_bytes(mem_total),
        "mem_used_human": format_bytes(max(0, mem_total - mem_avail)),
        "mem_avail_human": format_bytes(mem_avail),
        "mem_use_pct": int(round((mem_total - mem_avail) / mem_total * 100)) if mem_total else 0,
        "swap_used_human": format_bytes(max(0, swap_total - swap_free)),
        "swap_total_human": format_bytes(swap_total),
        "root_disk": disk,
        "ui_rss_human": format_bytes(rss_bytes),
    }


def get_overview(refresh: bool = False) -> dict[str, Any]:
    def _compute() -> dict[str, Any]:
        cfg = load_config_structured()
        runs_meta = get_runs_history_meta(limit=10, exclude_skipped=True)
        runs_10 = runs_meta["runs"]
        runs = runs_10[:8]
        last_run_mtime = None
        if LAST_RUN_FILE.is_file():
            last_run_mtime = dt.datetime.fromtimestamp(os.stat(LAST_RUN_FILE).st_mtime).isoformat(timespec="seconds")
        sched = get_schedule_info(refresh=refresh)
        run_st = get_run_status()
        dests = get_destinations_status(refresh=refresh, with_sizes=False, cfg=cfg)
        disc = discover_projects_detailed(cfg, refresh=refresh)
        diag = cache_set(
            "diag",
            _compute_diagnostics(
                refresh=refresh,
                cfg=cfg,
                dests=dests,
                disc=disc,
                sched=sched,
                runs=runs_10,
            ),
        )

        return {
            "system": get_system_metrics(),
            "schedule": sched,
            "run_status": {
                "running": run_st["running"],
                "lock_held": run_st["lock_held"],
                "service_state": run_st["service_state"],
            },
            "last_success_file": last_run_mtime,
            "recent_runs": runs,
            "skipped_total": runs_meta["skipped_total"],
            "latest_run": runs[0] if runs else None,
            "projects_count": disc["count"],
            "destinations": dests,
            "diagnostics_counts": diag["counts"],
            "top_findings": diag["findings"][:5],
            "config_summary": {
                "backup_prefix": cfg["backup_prefix"],
                "min_interval_hours": cfg["min_interval_hours"],
                "min_uptime_minutes": cfg["min_uptime_minutes"],
                "enable_notifications": cfg["enable_notifications"],
                "has_notify_token": cfg["has_notify_token"],
                "enable_db_dump": cfg["enable_db_dump"],
                "backup_self": cfg["backup_self"],
                "documents_count": len(cfg["document_paths"]),
            },
        }

    return _singleflight_cached("overview", 15.0, refresh, _compute)


def get_logs(source: str = "file", lines: int = 250, query: str = "") -> dict[str, Any]:
    lines = max(20, min(lines, 2000))
    cfg = load_config_structured()
    raw_lines: list[str]
    src_label: str
    if source == "journal" and shutil.which("journalctl"):
        unit = detect_unit_name()
        res = run_cmd(["journalctl", "-u", f"{unit}.service", "-n", str(lines), "--no-pager"], timeout=8)
        raw_lines = res.stdout.splitlines() if res.returncode == 0 else [res.stderr.strip() or "Errore lettura journalctl"]
        src_label = f"journalctl ({unit}.service)"
    else:
        log_path = Path(cfg["log_file_expanded"])
        raw_lines = tail_file(log_path, lines)
        src_label = str(log_path)

    if query:
        ql = query.lower()
        if ql == "error":
            raw_lines = [ln for ln in raw_lines if "errore" in ln.lower() or "error" in ln.lower() or "rsync:" in ln.lower() or "failed" in ln.lower()]
        elif ql == "warn":
            raw_lines = [ln for ln in raw_lines if "attenzione" in ln.lower() or "⚠" in ln or "skipping" in ln.lower()]
        else:
            raw_lines = [ln for ln in raw_lines if ql in ln.lower()]

    return {"source": src_label, "lines": raw_lines, "count": len(raw_lines)}


def send_test_telegram(payload: dict[str, Any]) -> dict[str, Any]:
    cfg = load_config_structured(include_secret=True)
    token = str(payload.get("notify_bot_token") or "").strip()
    if not token or token.startswith(TOKEN_MASK):
        token = cfg.get("_notify_bot_token_raw", "")
    chat_id = str(payload.get("notify_chat_id") or cfg.get("notify_chat_id") or "").strip()
    if not token or not chat_id:
        raise ValueError("Token bot e Chat ID sono obbligatori per il test.")
    msg = f"✅ Test notifica autobackup UI ({os.uname().nodename}) — {dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": msg}).encode("utf-8")
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=data,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
            if not body.get("ok"):
                raise RuntimeError(body.get("description", "Risposta Telegram negativa"))
            return {"ok": True, "message": "Notifica inviata con successo!"}
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Errore HTTP Telegram: {exc.code}")
    except Exception as exc:
        raise RuntimeError(f"Invio Telegram fallito: {exc}")


# =============================================================================
# Handler HTTP
# =============================================================================
class BackupUIHandler(BaseHTTPRequestHandler):
    server_version = "autobackup-ui/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        # Log essenziali solo in caso di errore (riduce scritture disco su SD)
        return

    def _client_ip(self) -> str:
        xff = self.headers.get("X-Forwarded-For", "")
        if xff:
            return xff.split(",")[0].strip()
        return self.client_address[0] if self.client_address else "unknown"

    def _cookie_path(self) -> str:
        prefix = self.headers.get("X-Forwarded-Prefix", "").strip()
        if prefix and prefix.startswith("/") and ".." not in prefix:
            return prefix if prefix.endswith("/") else prefix + "/"
        return "/"

    def _is_https(self) -> bool:
        return self.headers.get("X-Forwarded-Proto", "").lower() == "https"

    def _get_sid(self) -> str | None:
        raw = self.headers.get("Cookie", "")
        if not raw:
            return None
        jar = cookies.SimpleCookie()
        try:
            jar.load(raw)
        except Exception:
            return None
        morsel = jar.get(SESSION_COOKIE)
        return morsel.value if morsel else None

    def _send_security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")

    def _send_json(
        self,
        data: Any,
        status: int = 200,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._send_security_headers()
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_error(self, message: str, status: int = 400) -> None:
        self._send_json({"error": message}, status=status)

    def _read_json(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise ValueError("Content-Length non valido.")
        if length > MAX_BODY_BYTES:
            raise ValueError("Richiesta troppo grande.")
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            raise ValueError("JSON non valido.")
        if not isinstance(data, dict):
            raise ValueError("Il corpo JSON deve essere un oggetto.")
        return data

    def _require_auth(self, mutating: bool = False) -> dict[str, Any] | None:
        sid = self._get_sid()
        sess = get_session(sid)
        if not sess:
            self._send_error("Autenticazione richiesta.", 401)
            return None
        if mutating:
            csrf_hdr = self.headers.get("X-CSRF-Token", "")
            if not csrf_hdr or not hmac.compare_digest(csrf_hdr, sess["csrf"]):
                self._send_error("Token CSRF mancante o non valido.", 403)
                return None
        return sess

    def _serve_static(self, rel_path: str) -> None:
        if not rel_path or rel_path == "/":
            rel_path = "index.html"
        rel_path = rel_path.lstrip("/")
        if ".." in Path(rel_path).parts:
            self._send_error("Percorso non valido.", 400)
            return
        target = (STATIC_DIR / rel_path).resolve()
        try:
            target.relative_to(STATIC_DIR.resolve())
        except ValueError:
            self._send_error("Accesso negato.", 403)
            return
        if not target.is_file():
            # Fallback SPA su index.html per path non API senza estensione
            if "." not in Path(rel_path).name:
                target = STATIC_DIR / "index.html"
            else:
                self._send_error("File non trovato.", 404)
                return
        ctype, _ = mimetypes.guess_type(str(target))
        if target.suffix == ".js":
            ctype = "application/javascript; charset=utf-8"
        elif target.suffix == ".css":
            ctype = "text/css; charset=utf-8"
        elif target.suffix == ".html":
            ctype = "text/html; charset=utf-8"
        elif target.suffix == ".svg":
            ctype = "image/svg+xml"
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype or "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        cache_hdr = "no-cache" if target.suffix in (".html", ".js", ".css") else "public, max-age=86400"
        self.send_header("Cache-Control", cache_hdr)
        self._send_security_headers()
        self.end_headers()
        self.wfile.write(data)

    def _make_session_cookie_header(self, sid: str, clear: bool = False) -> str:
        parts = [f"{SESSION_COOKIE}={' ' if clear else sid}".strip()]
        if clear:
            parts = [f"{SESSION_COOKIE}="]
            parts.append("Max-Age=0")
        else:
            parts.append(f"Max-Age={SESSION_TTL}")
        parts.append(f"Path={self._cookie_path()}")
        parts.append("HttpOnly")
        parts.append("SameSite=Strict")
        if self._is_https():
            parts.append("Secure")
        return "; ".join(parts)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if not path.startswith("/api/"):
            self._serve_static(path)
            return

        if path == "/api/auth/status":
            init = auth_is_initialized()
            sess = get_session(self._get_sid())
            self._send_json(
                {
                    "initialized": init,
                    "authenticated": sess is not None,
                    "csrf_token": sess["csrf"] if sess else None,
                    "hostname": os.uname().nodename,
                }
            )
            return

        if not self._require_auth(mutating=False):
            return

        try:
            refresh = qs.get("refresh", ["0"])[0] == "1"
            if path == "/api/overview":
                self._send_json(get_overview(refresh=refresh))
            elif path == "/api/config":
                self._send_json(load_config_structured(include_secret=False))
            elif path == "/api/projects":
                self._send_json(discover_projects_detailed())
            elif path == "/api/destinations/status":
                with_sizes = qs.get("sizes", ["0"])[0] == "1"
                self._send_json({"destinations": get_destinations_status(refresh=refresh, with_sizes=with_sizes)})
            elif path == "/api/runs":
                limit = _to_int(qs.get("limit", ["80"])[0], 80)
                status_f = qs.get("status", [""])[0]
                excl_skip = qs.get("exclude_skipped", ["0"])[0] == "1"
                self._send_json(get_runs_history_meta(limit=min(limit, 200), status_filter=status_f, exclude_skipped=excl_skip))
            elif path == "/api/run/status":
                self._send_json(get_run_status())
            elif path == "/api/logs":
                source = qs.get("source", ["file"])[0]
                lines = _to_int(qs.get("lines", ["250"])[0], 250)
                q = qs.get("filter", [""])[0]
                self._send_json(get_logs(source=source, lines=lines, query=q))
            elif path == "/api/schedule":
                self._send_json(get_schedule_info())
            elif path == "/api/diagnostics":
                self._send_json(run_diagnostics(refresh=refresh))
            elif path == "/api/system":
                self._send_json(get_system_metrics())
            else:
                self._send_error("Endpoint non trovato.", 404)
        except ValueError as exc:
            self._send_error(str(exc), 400)
        except Exception as exc:
            self._send_error(str(exc), 500)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        ip = self._client_ip()

        try:
            if path == "/api/auth/setup":
                if auth_is_initialized():
                    self._send_error("Password già configurata.", 409)
                    return
                body = self._read_json()
                pwd_val = str(body.get("password", ""))
                set_admin_password(pwd_val)
                sid, csrf = create_session()
                self._send_json(
                    {"ok": True, "csrf_token": csrf},
                    extra_headers={"Set-Cookie": self._make_session_cookie_header(sid)},
                )
                return

            if path == "/api/auth/login":
                if not auth_is_initialized():
                    self._send_error("Configura prima la password iniziale.", 409)
                    return
                if not check_rate_limit(ip):
                    self._send_error("Troppi tentativi falliti. Attendi 5 minuti.", 429)
                    return
                body = self._read_json()
                pwd_val = str(body.get("password", ""))
                if not verify_admin_password(pwd_val):
                    record_login_fail(ip)
                    self._send_error("Password errata.", 401)
                    return
                clear_login_fails(ip)
                sid, csrf = create_session()
                self._send_json(
                    {"ok": True, "csrf_token": csrf},
                    extra_headers={"Set-Cookie": self._make_session_cookie_header(sid)},
                )
                return

            if path == "/api/auth/logout":
                delete_session(self._get_sid())
                self._send_json(
                    {"ok": True},
                    extra_headers={"Set-Cookie": self._make_session_cookie_header("", clear=True)},
                )
                return

            sess = self._require_auth(mutating=True)
            if not sess:
                return

            body = self._read_json()

            if path == "/api/auth/password":
                cur_pwd = str(body.get("current_password", ""))
                new_pwd = str(body.get("new_password", ""))
                if not verify_admin_password(cur_pwd):
                    self._send_error("Password attuale errata.", 401)
                    return
                set_admin_password(new_pwd)
                sid, csrf = create_session()
                self._send_json(
                    {"ok": True, "csrf_token": csrf},
                    extra_headers={"Set-Cookie": self._make_session_cookie_header(sid)},
                )
            elif path == "/api/config/preview":
                cfg_raw = load_config_structured(include_secret=True)
                rendered = validate_and_render_config(body, existing_token=cfg_raw.get("_notify_bot_token_raw", ""))
                # Maschera eventuale token nell'anteprima
                masked = re.sub(
                    r'(NOTIFY_BOT_TOKEN=)".*"',
                    lambda m: f'{m.group(1)}"{TOKEN_MASK}"' if m.group(0) != 'NOTIFY_BOT_TOKEN=""' else m.group(0),
                    rendered,
                )
                self._send_json({"preview": masked})
            elif path == "/api/run":
                force = _to_bool(body.get("force"), False)
                prune_only = _to_bool(body.get("prune_only"), False)
                self._send_json(start_backup_run(force=force, prune_only=prune_only))
            elif path == "/api/destinations/test":
                self._send_json(test_destination(str(body.get("id", ""))))
            elif path == "/api/destinations/prune":
                dry_run = _to_bool(body.get("dry_run"), True)
                self._send_json(prune_destination(str(body.get("id", "")), dry_run=dry_run))
            elif path == "/api/destinations/delete-snapshot":
                self._send_json(
                    delete_single_snapshot(str(body.get("id", "")), str(body.get("snapshot", "")))
                )
            elif path == "/api/schedule/validate":
                self._send_json(validate_calendar(str(body.get("on_calendar", ""))))
            elif path == "/api/schedule/toggle":
                self._send_json(toggle_schedule(_to_bool(body.get("enabled"), True)))
            elif path == "/api/notifications/test":
                self._send_json(send_test_telegram(body))
            elif path == "/api/cache/clear":
                cache_invalidate()
                self._send_json({"ok": True})
            else:
                self._send_error("Endpoint non trovato.", 404)
        except ValueError as exc:
            self._send_error(str(exc), 400)
        except RuntimeError as exc:
            self._send_error(str(exc), 409)
        except Exception as exc:
            self._send_error(str(exc), 500)

    def do_PUT(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if not self._require_auth(mutating=True):
            return
        try:
            body = self._read_json()
            if path == "/api/config":
                cfg_raw = load_config_structured(include_secret=True)
                rendered = validate_and_render_config(body, existing_token=cfg_raw.get("_notify_bot_token_raw", ""))
                write_config_atomic(rendered)
                self._send_json({"ok": True, "config": load_config_structured(include_secret=False)})
            elif path == "/api/schedule":
                self._send_json({"ok": True, "schedule": update_schedule(body)})
            else:
                self._send_error("Endpoint non trovato.", 404)
        except ValueError as exc:
            self._send_error(str(exc), 400)
        except RuntimeError as exc:
            self._send_error(str(exc), 409)
        except Exception as exc:
            self._send_error(str(exc), 500)


# =============================================================================
# CLI & main
# =============================================================================
def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Web UI leggera per autobackup")
    p.add_argument("--host", default=os.environ.get("UI_HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=int(os.environ.get("UI_PORT", "8045")))
    p.add_argument("--set-password", action="store_true", help="Imposta password admin in modo interattivo")
    p.add_argument("--password-stdin", action="store_true", help="Legge la nuova password admin da stdin")
    return p.parse_args()


def main() -> int:
    args = parse_args()
    if args.set_password:
        p1 = getpass.getpass("Nuova password UI (min 8 caratteri): ")
        p2 = getpass.getpass("Conferma password: ")
        if p1 != p2:
            print("ERRORE: le password non coincidono.", file=sys.stderr)
            return 1
        set_admin_password(p1)
        print(f"Password aggiornata in {AUTH_FILE}")
        return 0
    if args.password_stdin:
        p1 = sys.stdin.read().strip()
        set_admin_password(p1)
        print(f"Password aggiornata in {AUTH_FILE}")
        return 0

    try:
        ipaddress.ip_address(args.host)
    except ValueError:
        print(f"Host non valido: {args.host}", file=sys.stderr)
        return 2

    httpd = ThreadingHTTPServer((args.host, args.port), BackupUIHandler)
    httpd.daemon_threads = True

    def _shutdown(_signum: int, _frame: Any) -> None:
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    print(f"autobackup Web UI attiva su http://{args.host}:{args.port} (dir: {SCRIPT_DIR})", flush=True)
    try:
        httpd.serve_forever()
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
