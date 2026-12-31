#!/usr/bin/env python3
"""Lightweight, zero-dependency MCP stdio server bridging Antigravity (Gemini)
to local Claude Code and Codex CLIs with concurrent background task support.

Transport: MCP stdio (newline-delimited JSON-RPC 2.0 on stdin/stdout; logs on stderr).
"""

from __future__ import annotations

import base64
import datetime
import errno
import json
import os
import re
import queue
import shlex
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections import OrderedDict
from concurrent.futures import Future, TimeoutError as FutureTimeoutError
from contextlib import contextmanager
from pathlib import Path
from typing import Any, BinaryIO, Dict, Iterator, List, Optional, Tuple

SERVER_NAME = "cygnus"
SERVER_VERSION = "1.1.0"
DEFAULT_PROTOCOL_VERSION = "2025-03-26"
SUPPORTED_PROTOCOL_VERSIONS = ("2024-11-05", DEFAULT_PROTOCOL_VERSION, "2025-06-18", "2025-11-25")

BASE_DIR = Path(__file__).resolve().parent
FALLBACK_LOGO_SVG = b"""<svg xmlns="http://www.w3.org/2000/svg" width="512" height="512" viewBox="0 0 24 24" shape-rendering="crispEdges">
  <title>Cygnus</title>
  <path fill="#162238" d="M5 7h7v1h-7zM4 8h1v1h-1zM11 8h1v1h-1zM3 9h2v1h-2zM6 9h1v1h-1zM11 9h1v1h-1zM2 10h1v1h-1zM10 10h1v1h-1zM2 11h1v1h-1zM5 11h2v1h-2zM10 11h1v1h-1zM3 12h4v1h-4zM10 12h1v1h-1zM20 12h2v1h-2zM6 13h1v1h-1zM10 13h1v1h-1zM18 13h2v1h-2zM21 13h1v1h-1zM5 14h1v1h-1zM9 14h1v1h-1zM15 14h3v1h-3zM21 14h1v1h-1zM5 15h1v1h-1zM9 15h4v1h-4zM20 15h1v1h-1zM4 16h1v1h-1zM19 16h1v1h-1zM4 17h1v1h-1zM19 17h1v1h-1zM4 18h1v1h-1zM18 18h1v1h-1zM5 19h1v1h-1zM17 19h1v1h-1zM6 20h2v1h-2zM15 20h2v1h-2zM8 21h7v1h-7z"/>
  <path fill="#FFFFFF" d="M5 8h5v1h-5zM5 9h1v1h-1zM7 9h3v1h-3zM5 10h3v1h-3zM7 11h2v1h-2zM7 12h2v1h-2zM7 13h2v1h-2zM20 13h1v1h-1zM6 14h2v1h-2zM18 14h2v1h-2zM6 15h2v1h-2zM13 15h5v1h-5zM5 16h2v1h-2zM9 16h8v1h-8zM5 17h1v1h-1zM10 17h5v1h-5zM12 18h1v1h-1z"/>
  <path fill="#F6F8FC" d="M10 8h1v1h-1zM10 9h1v1h-1zM8 10h2v1h-2zM9 11h1v1h-1zM9 12h1v1h-1zM9 13h1v1h-1zM8 14h1v1h-1zM20 14h1v1h-1zM8 15h1v1h-1zM18 15h2v1h-2zM7 16h2v1h-2zM17 16h2v1h-2zM6 17h4v1h-4zM16 17h2v1h-2zM5 18h1v1h-1zM8 18h4v1h-4zM10 19h5v1h-5z"/>
  <path fill="#CFE8F7" d="M18 17h1v1h-1zM6 18h2v1h-2zM16 18h2v1h-2zM6 19h4v1h-4zM15 19h2v1h-2zM8 20h7v1h-7z"/>
  <path fill="#FF8A3D" d="M3 10h2v1h-2zM3 11h2v1h-2z"/>
  <path fill="#FFE9A6" d="M8 2h1v1h-1zM5 3h1v1h-1zM11 3h1v1h-1zM7 4h1v1h-1zM9 4h1v1h-1zM19 4h1v1h-1zM19 5h1v1h-1z"/>
  <path fill="#F7CE5B" d="M8 3h1v1h-1zM5 4h1v1h-1zM8 4h1v1h-1zM11 4h1v1h-1zM20 4h1v1h-1zM5 5h7v1h-7zM18 5h1v1h-1zM20 5h2v1h-2zM19 6h2v1h-2z"/>
  <path fill="#C98A2B" d="M6 6h5v1h-5z"/>
  <path fill="#2DD4BF" d="M15 17h1v1h-1zM13 18h2v1h-2z"/>
  <path fill="#F4A261" d="M15 18h1v1h-1z"/>
</svg>"""


def load_logo_svg() -> bytes:
    for path in (BASE_DIR.parent / "assets" / "logo.svg", BASE_DIR / "logo.svg"):
        try:
            return path.read_bytes()
        except OSError:
            continue
    return FALLBACK_LOGO_SVG


LOGO_DATA_URI = "data:image/svg+xml;base64," + base64.b64encode(load_logo_svg()).decode("ascii")
SERVER_ICONS = [{"src": LOGO_DATA_URI, "mimeType": "image/svg+xml", "sizes": ["any"]}]

if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import account_onboarding
import claude_runner
import external_sessions
import quota_sources
from quota_sources import normalize_quota_payload
import swarm_bridge
import telemetry
from cygnus_platform import WINDOWS, build_env, configure_stdio, executable_path, find_codex, pid_alive, read_json_file
from composer_bridge import ComposerBridge

if WINDOWS:
    from windows_process import CANCEL_EXIT_CODE
else:
    CANCEL_EXIT_CODE = None

SCHEMA_PATH = BASE_DIR / "report.schema.json"
MONITOR_URI = "ui://cygnus/monitor.html"
MONITOR_MIME = "text/html;profile=mcp-app"
MONITOR_HTML_PATH = Path(os.environ.get("CYGNUS_MONITOR_HTML") or BASE_DIR / "monitor.html")
MCP_APPS_EXTENSION = "io.modelcontextprotocol/ui"

STATE_ROOT = telemetry.default_state_root()
TASKS_ROOT = STATE_ROOT / "tasks"
WORKTREES_ROOT = STATE_ROOT / "worktrees"
QUOTA_PATH = STATE_ROOT / "quota.json"
QUOTA_LOCK = threading.Lock()
QUOTA_STOPPING = threading.Event()
QUOTA_REFRESH_IN_FLIGHT: Dict[bool, Future[Optional[Dict[str, Any]]]] = {}
QUOTA_BOOTSTRAP_ATTEMPTED = False
SETTINGS_PATH = STATE_ROOT / "settings.json"
SETTINGS_LOCK = threading.Lock()
COMPOSER_BRIDGE: Optional[ComposerBridge] = None

STDOUT_LOCK = threading.Lock()
LOG_LEVEL_LOCK = threading.Lock()
CLIENT_LOG_LEVEL: Optional[str] = None
LOG_LEVELS = ("debug", "info", "notice", "warning", "error", "critical", "alert", "emergency")
ACTIVE_LOCK = threading.Lock()
ACTIVE_BY_REQ_ID: Dict[Any, Dict[str, Any]] = {}
ACTIVE_BY_TASK_ID: Dict[str, Dict[str, Any]] = {}
CLAIMED_TASKS: set[str] = set()
MODEL_FIELDS = ("model", "reasoning_effort")
MODEL_RESULT_FIELDS = tuple(
    key for field in MODEL_FIELDS for key in (f"effective_{field}", f"{field}_source", f"config_{field}")
)
SERVICE_TIER_FIELDS = ("fast_mode", "service_tier", "effective_service_tier", "service_tier_source", "config_service_tier")
FAST_SERVICE_TIERS = ("fast", "priority")
PERMISSION_MODES = ("full_access", "approve_for_me", "workspace_write", "read_only")
DEFAULT_PERMISSION_MODE = "full_access"
PERMISSION_FIELDS = ("permission_mode", "effective_permission_mode", "permission_mode_source")
TOKEN_USAGE_FIELDS = telemetry.TOKEN_FIELDS
ACCOUNT_FIELDS = ("account_id", "account_label")
ACCOUNT_ACTIONS = ("status", "refresh", "login", "add", "remove", "set_default", "logout")
TASK_SOURCES = {
    "claude_code": ("claude_code", "Claude Code"),
    "agy_claude": ("agy_claude", "AGY Claude"),
    "codex": ("codex_cli", "Codex"),
}


def log_err(msg: str) -> None:
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    sys.stderr.write(f"[{ts}] [cygnus] {msg}\n")
    sys.stderr.flush()


def send_json(payload: Dict[str, Any]) -> None:
    line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
    with STDOUT_LOCK:
        sys.stdout.write(line)
        sys.stdout.flush()


def send_result(req_id: Any, result: Dict[str, Any]) -> None:
    send_json({"jsonrpc": "2.0", "id": req_id, "result": result})


def send_error(req_id: Any, code: int, message: str, data: Any = None) -> None:
    err: Dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    send_json({"jsonrpc": "2.0", "id": req_id, "error": err})


def utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_codex_bin() -> str:
    env_path = build_env().get("PATH")
    executable = executable_path(os.environ.get("CODEX_BIN")) or find_codex(env_path)
    if executable:
        return executable
    command = "codex.exe" if WINDOWS else "codex"
    raise RuntimeError(f"codex executable not found. Set CODEX_BIN or add {command} to PATH.")


def sanitize_task_id(raw: Optional[str]) -> str:
    if raw:
        cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", raw.strip()).strip("-.")
        if not cleaned:
            raise ValueError("task_id contains no valid characters")
        cleaned = cleaned[:80].rstrip(".") if WINDOWS else cleaned[:80]
        if WINDOWS and re.fullmatch(r"(?i:con|prn|aux|nul|com[1-9]|lpt[1-9])", cleaned.split(".", 1)[0]):
            raise ValueError("task_id is a reserved Windows device name")
        return cleaned
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    return f"{stamp}-{uuid.uuid4().hex[:6]}"


def read_json_safe(path: Path) -> Optional[Dict[str, Any]]:
    try:
        data = read_json_file(path)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def run_git(args: List[str], cwd: Path, timeout: int = 30) -> Tuple[int, str, str]:
    try:
        git = executable_path("git.exe") if WINDOWS else "git"
        if not git:
            return 1, "", "git.exe not found on PATH"
        # Git commands must never inherit the open MCP request stream.
        proc = subprocess.run(
            [git, *args],
            cwd=str(cwd),
            env=build_env(),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8" if WINDOWS else None,
            errors="replace" if WINDOWS else None,
            timeout=timeout,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except Exception as exc:
        return 1, "", str(exc)


def detect_git_root(workdir: Path) -> Optional[Path]:
    rc, out, _ = run_git(["rev-parse", "--show-toplevel"], workdir)
    if rc == 0 and out:
        return Path(out).resolve()
    return None


def codex_home_dir(account_id: Optional[str] = None) -> Path:
    if account_id and not account_onboarding.is_primary(account_id):
        return account_onboarding.profile_dir(account_id, STATE_ROOT)
    return Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")).expanduser()


def nonempty_string(value: Any) -> Optional[str]:
    if isinstance(value, str):
        return value.strip() or None
    return None


def quota_cache_path() -> Path:
    return STATE_ROOT / QUOTA_PATH.name


def settings_path() -> Path:
    return STATE_ROOT / SETTINGS_PATH.name


def load_settings() -> Dict[str, Any]:
    data = read_json_safe(settings_path()) or {}
    raw_mode = data.get("permission_mode")
    return {
        "fast_mode": bool(data.get("fast_mode", False)),
        "permission_mode": raw_mode if raw_mode in PERMISSION_MODES else DEFAULT_PERMISSION_MODE,
        "allow_agy_claude_fallback": bool(data.get("allow_agy_claude_fallback", True)),
    }


def save_settings(updates: Dict[str, Any]) -> Dict[str, Any]:
    with SETTINGS_LOCK:
        current = load_settings()
        for key in ("fast_mode", "allow_agy_claude_fallback"):
            if isinstance(updates.get(key), bool):
                current[key] = updates[key]
        if updates.get("permission_mode") in PERMISSION_MODES:
            current["permission_mode"] = updates["permission_mode"]
        telemetry.write_meta(settings_path(), current)
    if bridge := COMPOSER_BRIDGE:
        bridge.broadcast_state()
    return current


def read_codex_config_fields(path: Path, fields: Tuple[str, ...]) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return {}
    try:
        import tomllib

        return tomllib.loads(text)
    except (ImportError, ValueError):
        config = {}
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("["):
                break
            match = re.match(r"""^(\w+)\s*=\s*["']([^"']+)["']""", line)
            if match and match[1] in fields:
                config[match[1]] = match[2]
        return config


def parse_codex_config_toml(path: Path) -> Tuple[Optional[str], Optional[str]]:
    config = read_codex_config_fields(path, ("model", "model_reasoning_effort"))
    return nonempty_string(config.get("model")), nonempty_string(config.get("model_reasoning_effort"))


def parse_codex_service_tier(path: Path) -> Optional[str]:
    config = read_codex_config_fields(path, ("service_tier",))
    return nonempty_string(config.get("service_tier"))


def resolve_config_service_tier(
    workdir: Path, account_id: Optional[str] = None,
) -> Tuple[Optional[str], Optional[str]]:
    project_path = (detect_git_root(workdir) or workdir) / ".codex" / "config.toml"
    if project := parse_codex_service_tier(project_path):
        return project, "project_config"
    if user := parse_codex_service_tier(codex_home_dir(account_id) / "config.toml"):
        return user, "user_config"
    return None, None


def resolve_config_defaults(workdir: Path, account_id: Optional[str] = None) -> Dict[str, Optional[str]]:
    user = parse_codex_config_toml(codex_home_dir(account_id) / "config.toml")
    project = parse_codex_config_toml((detect_git_root(workdir) or workdir) / ".codex" / "config.toml")
    defaults: Dict[str, Optional[str]] = {}
    for field, project_value, user_value in zip(MODEL_FIELDS, project, user):
        defaults[f"config_{field}"] = project_value or user_value
        defaults[f"config_{field}_source"] = (
            "project_config" if project_value else "user_config" if user_value else None
        )
    return defaults


def set_round_model(
    meta: Dict[str, Any], args: Dict[str, Any], workdir: Path, cmd: List[str],
    *, previous_settings: Optional[Dict[str, Any]] = None,
) -> None:
    meta.update(resolve_config_defaults(workdir, meta.get("account_id")))
    previous_settings = previous_settings or {}
    for field in MODEL_FIELDS:
        override = nonempty_string(args.get(field))
        value = override or nonempty_string(previous_settings.get(field))
        effective = f"effective_{field}"
        source = f"{field}_source"
        if override:
            meta[field] = override
        else:
            meta.setdefault(field, None)
        if value:
            meta[effective] = value
            meta[source] = "override" if override else "previous_round"
            if field == "model":
                cmd.extend(["-m", value])
            else:
                cmd.extend(["-c", f"model_reasoning_effort={json.dumps(value, ensure_ascii=False)}"])
        else:
            meta[effective] = meta[f"config_{field}"]
            meta[source] = meta[f"config_{field}_source"] or "unknown"


def fast_mode_override(args: Dict[str, Any]) -> Optional[bool]:
    override = args.get("fast_mode")
    if override is not None and type(override) is not bool:
        raise ValueError("fast_mode must be a boolean")
    return override


def set_round_service_tier(
    meta: Dict[str, Any], args: Dict[str, Any], workdir: Path, cmd: List[str],
) -> None:
    override = fast_mode_override(args)
    enabled = load_settings()["fast_mode"] if override is None else override
    config_tier, _ = resolve_config_service_tier(workdir, meta.get("account_id"))
    tier = "fast" if enabled else "default"
    if enabled or (config_tier or "").lower() in FAST_SERVICE_TIERS:
        cmd.extend(["-c", f'service_tier="{tier}"'])
    meta.update(
        fast_mode=enabled,
        service_tier=tier,
        effective_service_tier=tier,
        service_tier_source="cygnus_settings" if override is None else "override",
        config_service_tier=config_tier,
    )


def permission_mode_override(args: Dict[str, Any]) -> Optional[str]:
    override = args.get("permission_mode")
    if override is None:
        return None
    if not isinstance(override, str) or override not in PERMISSION_MODES:
        raise ValueError(f"permission_mode must be one of: {', '.join(PERMISSION_MODES)}")
    return override


def set_composer_permission_mode(mode: str) -> Dict[str, Any]:
    if not isinstance(mode, str) or mode not in PERMISSION_MODES:
        raise ValueError(f"permission_mode must be one of: {', '.join(PERMISSION_MODES)}")
    return save_settings({"permission_mode": mode})


def permission_mode_cli_args(mode: str, *, is_resume: bool = False) -> List[str]:
    if mode == "full_access":
        return ["--dangerously-bypass-approvals-and-sandbox", "--dangerously-bypass-hook-trust"]
    if mode == "approve_for_me":
        if not is_resume:
            return ["--approve-for-me"]
        return [
            "-c", 'sandbox_mode="workspace-write"',
            "-c", 'approval_policy="on-request"',
            "-c", 'approvals_reviewer="auto_review"',
        ]
    sandbox = {"workspace_write": "workspace-write", "read_only": "read-only"}[mode]
    sandbox_args = ["-c", f'sandbox_mode="{sandbox}"'] if is_resume else ["-s", sandbox]
    return [*sandbox_args, "-c", 'approval_policy="never"']


def set_round_permission_mode(meta: Dict[str, Any], args: Dict[str, Any]) -> str:
    override = permission_mode_override(args)
    mode = load_settings()["permission_mode"] if override is None else override
    meta.update(
        permission_mode=mode,
        effective_permission_mode=mode,
        permission_mode_source="cygnus_settings" if override is None else "override",
    )
    return mode


def find_rollout_file(session_id: str, account_id: Optional[str] = None) -> Optional[Path]:
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", session_id):
        return None
    sessions = codex_home_dir(account_id) / "sessions"
    today = datetime.date.today()
    utc_today = datetime.datetime.now(datetime.timezone.utc).date()
    recent = {day - datetime.timedelta(days=delta) for day in (today, utc_today) for delta in (0, 1)}
    pattern = f"rollout-*{session_id}*.jsonl"
    try:
        matches = [path for day in recent for path in (sessions / day.strftime("%Y/%m/%d")).glob(pattern)
                   if path.is_file()]
        if not matches:
            matches = [path for path in sessions.glob(f"*/*/*/{pattern}") if path.is_file()]
        return max(matches, default=None)
    except OSError:
        return None


def rollout_start_position(session_id: str, account_id: Optional[str] = None) -> Optional[Tuple[str, int, int]]:
    path = find_rollout_file(session_id, account_id)
    if path is not None:
        try:
            stat = path.stat()
            return str(path), stat.st_ino, stat.st_size
        except OSError:
            pass
    return None


def rollout_lines_from_end(stream: BinaryIO, start: int, end: int) -> Iterator[bytes]:
    pending = b""
    while end > start:
        chunk_start = max(start, end - 65536)
        stream.seek(chunk_start)
        pending, *lines = (stream.read(end - chunk_start) + pending).split(b"\n")
        yield from reversed(lines)
        end = chunk_start
    if pending:
        yield pending


def probe_rollout_runtime(
    session_id: str, *, round_start: Optional[Tuple[str, int, int]] = None, account_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    path = find_rollout_file(session_id, account_id)
    if path is None:
        return None
    turn = None
    token_count = None
    service_tier = None
    found = False
    try:
        with path.open("rb") as stream:
            stat = os.fstat(stream.fileno())
            start = 0
            if round_start and round_start[0] == str(path) and round_start[1] == stat.st_ino:
                if stat.st_size >= round_start[2]:
                    start = round_start[2]
            for line in rollout_lines_from_end(stream, start, stat.st_size):
                try:
                    event = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if not isinstance(event, dict):
                    continue
                found = True
                payload = event.get("payload")
                if turn is None and event.get("type") == "turn_context":
                    turn = payload if isinstance(payload, dict) else {}
                elif event.get("type") == "event_msg" and isinstance(payload, dict):
                    if token_count is None and payload.get("type") == "token_count":
                        token_count = payload
                    if service_tier is None and payload.get("type") == "thread_settings_applied":
                        settings = payload.get("thread_settings")
                        if isinstance(settings, dict):
                            service_tier = nonempty_string(settings.get("service_tier"))
                if turn is not None and token_count is not None and service_tier is not None:
                    break
    except OSError:
        return None
    if not found:
        return None

    turn = turn or {}
    mode = turn.get("collaboration_mode")
    settings = mode.get("settings") if isinstance(mode, dict) else None
    settings = settings if isinstance(settings, dict) else {}
    info = (token_count or {}).get("info")
    total = info.get("total_token_usage") if isinstance(info, dict) else None
    usage = {}
    if isinstance(total, dict):
        usage = {key: total[key] for key in TOKEN_USAGE_FIELDS if type(total.get(key)) is int}
    return {
        "model": nonempty_string(turn.get("model")) or nonempty_string(settings.get("model")),
        "reasoning_effort": nonempty_string(turn.get("effort")) or nonempty_string(settings.get("reasoning_effort")),
        "service_tier": service_tier or nonempty_string(turn.get("service_tier")),
        "usage": usage or None,
    }


def refresh_rollout_metadata(meta: Dict[str, Any]) -> bool:
    if claude_runner.recorded_runner(meta) != "codex":
        return False
    session_id = meta.get("session_id")
    if not isinstance(session_id, str):
        return False
    runtime = probe_rollout_runtime(session_id, round_start=meta.get("_rollout_round_start"),
                                    account_id=meta.get("account_id"))
    if not runtime:
        return False
    updates = {}
    for field in MODEL_FIELDS:
        if runtime[field]:
            updates[f"effective_{field}"] = runtime[field]
            updates[f"{field}_source"] = "runtime_rollout"
    if runtime["usage"] is not None and not meta.get("_turn_usage_reported"):
        updates["usage"] = runtime["usage"]
    if tier := runtime.get("service_tier"):
        updates.update(effective_service_tier=tier, service_tier_source="runtime_rollout",
                       fast_mode=tier.lower() in FAST_SERVICE_TIERS)
    changed = any(meta.get(key) != value for key, value in updates.items())
    meta.update(updates)
    return changed


def terminate_process_group(proc: Optional[subprocess.Popen], pid: Optional[int] = None, job_name=None) -> bool:
    if WINDOWS:
        from windows_process import terminate_recorded_job

        if proc is not None:
            return proc.cygnus_job.terminate()
        return terminate_recorded_job(pid, job_name)

    target_pid = proc.pid if proc is not None else pid
    if not target_pid or target_pid <= 0:
        return False
    try:
        pgid = os.getpgid(target_pid)
    except Exception:
        pgid = target_pid

    sent = False
    try:
        os.killpg(pgid, signal.SIGTERM)
        sent = True
    except ProcessLookupError:
        return False
    except Exception:
        try:
            os.kill(target_pid, signal.SIGTERM)
            sent = True
        except Exception:
            return False

    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            return True
        if proc is None and not pid_alive(target_pid):
            return True
        time.sleep(0.1)

    try:
        os.killpg(pgid, signal.SIGKILL)
    except Exception:
        try:
            os.kill(target_pid, signal.SIGKILL)
        except Exception:
            pass
    return sent


def launch_codex(args, *, cwd=None, input_path=None, stderr=subprocess.DEVNULL, keep_job_open=False,
                 env=None, account_id=None):
    binary = resolve_codex_bin()
    if env is None:
        env = account_onboarding.account_env(account_id or "codex", state_root=STATE_ROOT)
    return launch_cli([binary, *args], env, cwd=cwd, input_path=input_path,
                      stderr=stderr, keep_job_open=keep_job_open)


def launch_claude(args, prompt, stdin_path, *, cwd, stderr, account_id=None):
    binary, env = claude_runner.command_and_env("claude_code", account_id, STATE_ROOT)
    prompt_args, input_path = claude_runner.prompt_input(prompt, stdin_path)
    try:
        return launch_cli([binary, *args, *prompt_args], env, cwd=cwd, input_path=input_path,
                          stderr=stderr, close_stdin=True)
    except OSError as exc:
        if exc.errno != errno.E2BIG or input_path is not None:
            raise
    # A large inherited environment can reduce the space available to the command line.
    _, input_path = claude_runner.prompt_input(prompt, stdin_path, force_stdin=True)
    return launch_cli([binary, *args], env, cwd=cwd, input_path=input_path, stderr=stderr, close_stdin=True)


def launch_agy(args, prompt, stdin_path, *, cwd, stderr, account_id=None):
    binary, env = claude_runner.command_and_env("agy_claude", account_id, STATE_ROOT)
    for force_file in (False, True):
        prompt_args = claude_runner.agy_prompt_args(prompt, stdin_path, force_file=force_file)
        try:
            return launch_cli([binary, *args, *prompt_args], env, cwd=cwd, input_path=None,
                              stderr=stderr, close_stdin=True)
        except OSError as exc:
            if exc.errno != errno.E2BIG or force_file:
                raise


def launch_cli(command, env, *, cwd, input_path, stderr, keep_job_open=False, close_stdin=False):
    options = dict(cwd=cwd, stdout=subprocess.PIPE, stderr=stderr, env=env, bufsize=0)
    if WINDOWS:
        from windows_process import launch_in_job

        proc = launch_in_job(command, input_path=input_path, keep_job_open=keep_job_open, **options)
        if close_stdin and input_path is None:
            proc.stdin.close()
        return proc
    if input_path is None:
        stdin = subprocess.DEVNULL if close_stdin else subprocess.PIPE
        return subprocess.Popen(command, stdin=stdin, start_new_session=True, **options)
    with input_path.open("rb") as prompt:
        return subprocess.Popen(command, stdin=prompt, start_new_session=True, **options)


class PipeReader:
    """Read chunks without blocking the caller's timeout or relying on selectable pipes."""

    def __init__(self, stream):
        self.stream = stream
        self.chunks = queue.Queue(maxsize=16)
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self.pump, daemon=True)
        self.thread.start()

    def pump(self):
        while not self.stopped.is_set():
            try:
                chunk = self.stream.read(65536)
            except (OSError, ValueError) as exc:
                chunk = exc
            while not self.stopped.is_set():
                try:
                    self.chunks.put(chunk, timeout=0.1)
                    break
                except queue.Full:
                    continue
            if not chunk or isinstance(chunk, Exception):
                return

    def read(self, timeout):
        try:
            chunk = self.chunks.get(timeout=timeout)
        except queue.Empty:
            return None
        if isinstance(chunk, Exception):
            raise OSError(f"Could not read Codex stdout: {chunk}") from chunk
        return chunk

    def close(self):
        self.stopped.set()
        self.thread.join(timeout=0.25)


def query_codex_quota(
    timeout: float = quota_sources.QUOTA_TIMEOUT, *, env: Optional[Dict[str, str]] = None,
) -> Optional[Dict[str, Any]]:
    deadline = time.monotonic() + timeout
    proc = launch_codex(["app-server", "--listen", "stdio://"], keep_job_open=True, env=env)
    assert proc.stdin is not None and proc.stdout is not None
    reader = PipeReader(proc.stdout)
    pending = b""

    def send(message: Dict[str, Any]) -> None:
        proc.stdin.write(json.dumps(message).encode("utf-8") + b"\n")

    def read_reply(request_id: int) -> Any:
        nonlocal pending
        while True:
            if QUOTA_STOPPING.is_set():
                raise InterruptedError("Codex app-server quota query interrupted by shutdown")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Codex app-server quota query timed out")
            # A readable pipe can contain a partial line. Read chunks so the deadline still applies.
            line, separator, rest = pending.partition(b"\n")
            if separator:
                pending = rest
                try:
                    reply = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if isinstance(reply, dict) and reply.get("id") == request_id:
                    if "error" in reply:
                        raise RuntimeError(f"Codex app-server request {request_id}: {reply['error']}")
                    return reply.get("result")
                continue

            chunk = reader.read(min(remaining, 0.1))
            if chunk is None:
                continue
            if not chunk:
                raise RuntimeError("Codex app-server closed stdout before replying")
            pending += chunk

    try:
        send({"id": 1, "method": "initialize", "params": {"clientInfo": {
            "name": SERVER_NAME, "version": SERVER_VERSION,
        }}})
        read_reply(1)
        send({"method": "initialized"})
        send({"id": 2, "method": "account/rateLimits/read"})
        return normalize_quota_payload(read_reply(2))
    finally:
        try:
            proc.stdin.close()
            if WINDOWS or proc.poll() is None:
                terminate_process_group(proc)
            proc.wait(timeout=2)
            if WINDOWS:
                proc.cygnus_job.wait_until_empty(timeout=2)
        finally:
            if WINDOWS:
                proc.cygnus_job.close()
            reader.close()
            proc.stdout.close()


def default_codex_account() -> str:
    return account_onboarding.load_profiles(STATE_ROOT)["defaults"]["codex"]


def load_cached_quota() -> Optional[Dict[str, Any]]:
    return quota_sources.merge_quotas(read_json_safe(quota_cache_path()), default_codex=default_codex_account())


def quota_profiles() -> List[Dict[str, Any]]:
    """List secondary profiles to poll, skipping those known to be signed out."""
    accounts = account_onboarding.load_accounts(STATE_ROOT / "accounts.json") or {}
    items = {item["id"]: item for item in accounts.get("items", ())}
    profiles = []
    for profile in account_onboarding.load_profiles(STATE_ROOT)["profiles"]:
        item = items.get(profile["id"], {})
        # Credentials can appear before the next account probe, just after a browser sign-in.
        if item.get("logged_in") is not False or account_onboarding.has_credentials(profile["id"], STATE_ROOT):
            profiles.append({**profile, "account_label": item.get("account_label")})
    return profiles


def merge_cached_quota(fresh=(), *, remove_ids=()) -> Optional[Dict[str, Any]]:
    """Update quota.json, dropping readings for profiles that are no longer configured."""
    path = quota_cache_path()
    # Another MCP instance may already have cached data for other providers.
    with telemetry.transaction(STATE_ROOT):
        registry = account_onboarding.load_profiles(STATE_ROOT)
        known = {quota_id for account_id in account_onboarding.account_ids(registry)
                 for quota_id in quota_sources.quota_ids(account_id)}
        cached = read_json_safe(path)
        entries = [*((cached or {}).get("providers") or ()), *fresh]
        removed = {entry["id"] for entry in entries
                   if isinstance(entry, dict) and isinstance(entry.get("id"), str) and entry["id"] not in known}
        merged = quota_sources.merge_quotas(cached, fresh, remove_ids=removed.union(remove_ids),
                                            default_codex=registry["defaults"]["codex"])
        if merged is None and cached and remove_ids:
            telemetry.write_meta(path, {"providers": []})
        elif merged and merged != cached:
            telemetry.write_meta(path, merged)
    return merged


def refresh_all_quotas(
    *, wait: bool = False, timeout: float = quota_sources.QUOTA_TIMEOUT, fallback_on_error: bool = True,
    local_only: bool = False,
) -> Optional[Dict[str, Any]]:
    def release(result: Optional[Dict[str, Any]]) -> None:
        with QUOTA_LOCK:
            pending.set_result(result)
            QUOTA_REFRESH_IN_FLIGHT.pop(local_only)

    def report_error(message: str) -> None:
        if not QUOTA_STOPPING.is_set():
            log_err(message)

    def worker() -> None:
        result = None
        try:
            if QUOTA_STOPPING.is_set():
                return
            fresh = quota_sources.collect_quotas(
                query_codex_quota, timeout, report_error, local_only=local_only, profiles=quota_profiles(),
                env_for=lambda account_id: account_onboarding.account_env(account_id, state_root=STATE_ROOT),
            )
            if QUOTA_STOPPING.is_set():
                return
            if not fresh and not quota_cache_path().is_file():
                return
            merged = merge_cached_quota(fresh)
            if fresh:
                result = merged
                if bridge := COMPOSER_BRIDGE:
                    bridge.broadcast_state()
        except Exception as exc:
            log_err(f"Could not update plan usage: {exc}")
        finally:
            release(result)

    with QUOTA_LOCK:
        if QUOTA_STOPPING.is_set():
            return None
        pending = QUOTA_REFRESH_IN_FLIGHT.get(False) or QUOTA_REFRESH_IN_FLIGHT.get(local_only)
        start = pending is None
        if start:
            pending = QUOTA_REFRESH_IN_FLIGHT[local_only] = Future()

    if start:
        if wait:
            worker()
        else:
            try:
                threading.Thread(target=worker, name="cygnus-quota", daemon=True).start()
            except RuntimeError as exc:
                release(None)
                log_err(f"Could not start plan usage refresh: {exc}")
    if wait:
        try:
            result = pending.result(timeout=timeout + 5.0)
        except FutureTimeoutError:
            result = None
        return (result or load_cached_quota()) if fallback_on_error else result
    return None


def stop_quota_refresh() -> None:
    with QUOTA_LOCK:
        QUOTA_STOPPING.set()
        pending_refreshes = list(QUOTA_REFRESH_IN_FLIGHT.values())
    for pending in pending_refreshes:
        pending.result()


def composer_state() -> Dict[str, Any]:
    return {"settings": load_settings(), "quota": load_cached_quota()}


def refresh_composer_quota() -> Dict[str, Any]:
    if refresh_all_quotas(wait=True, fallback_on_error=False) is None:
        raise RuntimeError("Could not refresh quota.")
    return composer_state()


def collect_git_summary(workdir: Path, base_commit: Optional[str] = None) -> Dict[str, Any]:
    git_root = detect_git_root(workdir)
    if git_root is None:
        return {"is_git_repo": False}

    _, branch, _ = run_git(["rev-parse", "--abbrev-ref", "HEAD"], workdir)
    _, head, _ = run_git(["rev-parse", "--short", "HEAD"], workdir)
    _, status_short, _ = run_git(["status", "--short"], workdir)

    diff_stat = ""
    if base_commit:
        rc, out, _ = run_git(["diff", "--stat", base_commit], workdir)
        if rc == 0:
            diff_stat = out
    else:
        rc, out, _ = run_git(["diff", "--stat", "HEAD"], workdir)
        if rc == 0:
            diff_stat = out

    def truncate_lines(text: str, max_lines: int = 40) -> str:
        lines = [ln for ln in text.splitlines() if ln.strip()]
        if len(lines) <= max_lines:
            return "\n".join(lines)
        return "\n".join(lines[:max_lines]) + f"\n... ({len(lines) - max_lines} more lines)"

    return {
        "is_git_repo": True,
        "branch": branch,
        "head": head,
        "diff_stat": truncate_lines(diff_stat),
        "status_short": truncate_lines(status_short),
    }


def git_changed_files(workdir, base_commit):
    git_root = detect_git_root(workdir)
    if git_root is None:
        return []
    commands = [["diff", "--name-only", "--no-renames", "-z", base_commit, "--"]] if base_commit else [
        ["diff", "--name-only", "--no-renames", "-z"], ["diff", "--cached", "--name-only", "--no-renames", "-z"],
    ]
    commands.append(["ls-files", "--others", "--exclude-standard", "-z"])
    paths = {name for command in commands for name in run_git(command, git_root)[1].split("\0") if name}
    return sorted(Path(os.path.relpath(git_root / name, workdir)).as_posix() for name in paths)


def parse_report_file(report_path: Path, fallback_text: str) -> Any:
    if report_path.is_file():
        raw = report_path.read_text(encoding="utf-8", errors="replace").strip()
        if raw:
            try:
                return json.loads(raw)
            except Exception:
                return {"raw_message": raw[:4000]}
    if fallback_text:
        try:
            return json.loads(fallback_text)
        except Exception:
            return {"raw_message": fallback_text[:4000]}
    return None


def compact_text(value: Any, limit: int = 120) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_TRACING_PREFIX = re.compile(
    r"^(?:\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})? )?"
    r"(?:ERROR|WARN|INFO|FATAL) (?:[\w.-]+(?:::[\w.-]+)*: )?"
)
_SEVERITY_PREFIX = re.compile(r"^(?:(?:error|fatal):\s*)+", re.IGNORECASE)
_REPEATED_ERROR_PREFIX = re.compile(r"^(\S+): (?=\1(?= |:|$))", re.IGNORECASE)
_FULL_UUID = re.compile(r"\b([0-9a-fA-F]{8})-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_STDERR_TOP_LEVEL_ERROR = re.compile(r"^(?:(?i:error|fatal|panic):|[A-Za-z_][\w.]*(?:Error|Exception):\s*\S)")
_STDERR_LOG_ERROR = re.compile(r" ERROR |^ERROR:")
_STDERR_FRAME = re.compile(r'^(?:File "|Traceback \(most recent call last\):|at |[\^~\-=|\s]+$)')


def clean_error_summary(message: str, limit: int = 160) -> str:
    text = " ".join(_ANSI_ESCAPE.sub("", message).split())
    text = _TRACING_PREFIX.sub("", text)
    text = _SEVERITY_PREFIX.sub("", text)
    text = _REPEATED_ERROR_PREFIX.sub("", text)
    return compact_text(_FULL_UUID.sub(r"\1", text), limit)


def _failure_reason(message: str) -> str:
    raw = message.strip().removeprefix("⚠").lstrip("\ufe0f ")
    if noisy_warning(raw):
        return ""
    summary = clean_error_summary(raw)
    return "" if re.fullmatch(r"turn\.failed|thread\.[\w.]*", summary) else summary


def _extract_stderr_error_summary(stderr_path: Path, limit: int = 160) -> str:
    tail_bytes = 16 * 1024
    try:
        if not stderr_path.is_file():
            return ""
        with stderr_path.open("rb") as stream:
            stream.seek(max(0, stream.seek(0, os.SEEK_END) - tail_bytes))
            tail = stream.read(tail_bytes).decode("utf-8", errors="replace")
    except OSError:
        return ""

    lines = []
    for line in tail.splitlines():
        line = _ANSI_ESCAPE.sub("", line).strip()
        if line and not noisy_warning(line):
            lines.append(line)
    informative = [line for line in reversed(lines) if not _STDERR_FRAME.match(line)]
    for pattern in (_STDERR_TOP_LEVEL_ERROR, _STDERR_LOG_ERROR):
        for line in informative:
            if pattern.search(line) and (summary := clean_error_summary(line, limit)):
                return summary
    for line in informative or reversed(lines):
        if summary := clean_error_summary(line, limit):
            return summary
    return ""


def clean_shell_command(cmd: str, *, full: bool = False) -> str:
    if re.match(r"^\s*(?:/bin/)?(?:zsh|bash|sh)\s+-l?c\s", cmd):
        try:
            parts = shlex.split(cmd)
        except ValueError:
            parts = []
        if len(parts) == 3:
            cmd = parts[2]
    return cmd if full else compact_text(cmd)


def _extract_report_summary(raw_text_or_path):
    try:
        if isinstance(raw_text_or_path, Path):
            report = read_json_safe(raw_text_or_path)
        else:
            report = json.loads(raw_text_or_path)
    except (TypeError, ValueError):
        return ""
    if isinstance(report, dict) and isinstance(report.get("summary"), str):
        return compact_text(report["summary"], 160)
    return ""


def _turn_failure_message(ev: Dict[str, Any]) -> str:
    error = ev.get("error")
    message = error.get("message") if isinstance(error, dict) else error
    return str(message or ev.get("message") or "").strip()


def summarize_event(ev: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    ev_type = ev.get("type", "")
    if ev_type == "thread.started":
        return "turn", f"session {str(ev.get('thread_id') or '')[:8]}"
    if ev_type in ("turn.started", "turn.completed"):
        return "turn", ev_type
    if ev_type == "turn.failed":
        message = _turn_failure_message(ev)
        if not noisy_warning(message) and (summary := clean_error_summary(message, 140)):
            return "error", f"⚠ {summary}"
        return "error", ev_type
    if ev_type == "error" and not noisy_warning(str(ev.get("message", ""))):
        return "error", f"⚠ {compact_text(ev.get('message'), 140)}"
    item = ev.get("item")
    if ev_type not in ("item.started", "item.completed") or not isinstance(item, dict):
        return None
    starting = ev_type == "item.started"
    kind = item.get("type")
    if kind == "command_execution":
        command = clean_shell_command(str(item.get("command") or ""))
        if starting:
            return "cmd_start", f"▶ {command}"
        rc = item.get("exit_code")
        marker = "✓" if rc == 0 else f"✗(rc={rc})"
        return "cmd_done", f"{marker} {command}"
    if kind == "file_change":
        changes = item.get("changes") or []
        paths = [str(change["path"]) for change in changes if isinstance(change, dict) and change.get("path")]
        preview = compact_text(", ".join(paths[:3]) + (", …" if len(paths) > 3 else "")) or "files"
        if starting:
            return "file", f"✎ editing {preview}"
        return "file", f"✎ changed {len(changes)} file(s): {preview}"
    if starting:
        if kind == "mcp_tool_call":
            return "tool", f"⚙ {compact_text(item.get('tool') or item.get('name'))}"
        if kind == "web_search":
            return "search", f"🔎 {compact_text(item.get('query'))}"
        if kind == "reasoning":
            return "thinking", "💭 reasoning..."
    elif kind == "agent_message":
        return "message", f"💬 {compact_text(item.get('text'))}"
    elif kind == "error":
        message = str(item.get("message") or "")
        if not noisy_warning(message):
            return "error", f"⚠ {compact_text(message, 140)}"
    return None


def format_model_tag(meta: Dict[str, Any]) -> str:
    model = meta.get("effective_model")
    effort = meta.get("effective_reasoning_effort")
    return f"{model}·{effort}" if model and effort else model or meta.get("runner") or "codex"


def notify_activity(meta: Dict[str, Any], progress_token: Any, progress: int, activity=None) -> None:
    message = f"[{meta['task_id']} · {format_model_tag(meta)}] {activity or meta['current_activity']}"
    if progress_token is not None:
        send_json({
            "jsonrpc": "2.0", "method": "notifications/progress",
            "params": {"progressToken": progress_token, "progress": progress, "message": message},
        })
    with LOG_LEVEL_LOCK:
        if CLIENT_LOG_LEVEL in ("debug", "info"):
            send_json({
                "jsonrpc": "2.0", "method": "notifications/message",
                "params": {"level": "info", "logger": SERVER_NAME, "data": message},
            })


@contextmanager
def claim_task(task_id: str) -> Iterator[None]:
    key = os.path.normcase(task_id)
    with ACTIVE_LOCK:
        if key in CLAIMED_TASKS:
            raise ValueError(f"Task '{task_id}' is currently running. Wait for it or cancel it first.")
        CLAIMED_TASKS.add(key)
    try:
        yield
    finally:
        with ACTIVE_LOCK:
            CLAIMED_TASKS.remove(key)


def iter_cli_stdout(stream: BinaryIO) -> Iterator[Optional[bytes]]:
    pending = b""
    reader = PipeReader(stream)
    try:
        while True:
            chunk = reader.read(2.0)
            if chunk is None:
                # Check the rollout while Codex is working without publishing stdout events.
                yield None
                continue
            if not chunk:
                if pending:
                    yield pending
                return
            *lines, pending = (pending + chunk).split(b"\n")
            for line in lines:
                yield line + b"\n"
    finally:
        reader.close()


def process_codex_event(ev, meta, fatal_errors, last_agent_message, last_rollout_probe):
    ev_type = ev.get("type")
    if ev_type == "thread.started" and ev.get("thread_id"):
        meta["session_id"] = ev["thread_id"]
    elif ev_type == "turn.completed" and isinstance(ev.get("usage"), dict):
        meta["usage"] = ev["usage"]
        meta["_turn_usage_reported"] = True
    elif ev_type == "turn.failed":
        fatal_errors.append(_turn_failure_message(ev) or "turn.failed")
    elif ev_type == "error":
        msg = str(ev.get("message") or "").strip()
        if msg and not noisy_warning(msg):
            fatal_errors.append(msg)
    elif ev_type == "item.completed":
        item = ev.get("item")
        if isinstance(item, dict) and item.get("type") == "agent_message" and item.get("text"):
            last_agent_message = str(item["text"])

    now = time.monotonic()
    if (
        meta.get("session_id")
        and ev_type in ("turn.started", "item.started", "item.completed")
        and now - last_rollout_probe >= 2.0
    ):
        refresh_rollout_metadata(meta)
        last_rollout_probe = now
    changed = ev_type in ("item.started", "item.completed")
    return changed, last_agent_message, last_rollout_probe


def execute_local_round(
    *,
    req_id: Any,
    task_id: str,
    round_num: int,
    cmd: List[str],
    prompt_file: Path,
    effective_workdir: Path,
    task_dir: Path,
    meta: Dict[str, Any],
    progress_token: Any = None,
    prompt_override: Optional[str] = None,
) -> Dict[str, Any]:
    events_path = task_dir / f"events-r{round_num}.jsonl"
    stderr_path = task_dir / f"stderr-r{round_num}.log"
    report_path = task_dir / f"report-r{round_num}.json"
    stdin_path = task_dir / f"input-r{round_num}.txt"
    # Codex writes its own report. The other CLIs return theirs in a print-mode stream.
    adapter = claude_runner.STREAM_ADAPTERS.get(meta["runner"])
    stream_events = adapter() if adapter else None
    account_id = meta.get("account_id")
    base_commit = meta.get("worktree", {}).get("base_commit")
    if stream_events and not base_commit:
        _, base_commit, _ = run_git(["rev-parse", "--verify", "HEAD"], effective_workdir)
    meta.setdefault("rounds", [])
    meta.setdefault("feedback", {})
    if not meta.get("task_summary") and round_num == 1:
        meta["task_summary"] = telemetry.prompt_summary(prompt_file)
    telemetry.update_totals(meta, task_dir)

    started_mono = time.monotonic()
    started_at = utc_now_iso()
    meta.update(
        {
            "status": "running",
            "round": round_num,
            "updated_at": started_at,
            "round_started_at": started_at,
            "finished_at": None,
            "current_events_file": str(events_path),
            "current_stderr_file": str(stderr_path),
            "current_report_file": str(report_path),
            "event_count": 0,
            "last_event": "launching",
            "current_activity": "launching",
            "recent_activities": [],
            "exit_code": None,
            "error_summary": None,
            "pid": None,
            "usage": None,
            "_turn_usage_reported": False,
        }
    )
    meta.pop("windows_job", None)
    telemetry.save_round_meta(STATE_ROOT, task_dir, meta)

    cancel_flag = threading.Event()
    task_key = os.path.normcase(task_id)
    proc: Optional[subprocess.Popen] = None
    last_agent_message = ""
    fatal_errors: List[str] = []
    event_count = 0
    progress = 0
    last_rollout_probe = float("-inf")

    try:
        with stderr_path.open("wb") as stderr_f:
            if stream_events:
                prompt = prompt_override if prompt_override is not None else prompt_file.read_text(encoding="utf-8")
                launch = launch_agy if meta["runner"] == "agy_claude" else launch_claude
                proc = launch(cmd, prompt, stdin_path, cwd=effective_workdir, stderr=stderr_f, account_id=account_id)
            else:
                if prompt_override is not None:
                    stdin_path.write_text(prompt_override, encoding="utf-8")
                proc = launch_codex(cmd, cwd=effective_workdir, stderr=stderr_f, account_id=account_id,
                                    input_path=prompt_file if prompt_override is None else stdin_path)

            entry = {
                "req_id": req_id,
                "task_id": task_id,
                "proc": proc,
                "cancel_flag": cancel_flag,
            }
            with ACTIVE_LOCK:
                ACTIVE_BY_REQ_ID[req_id] = entry
                ACTIVE_BY_TASK_ID[task_key] = entry

            meta["pid"] = proc.pid
            if WINDOWS:
                meta["windows_job"] = proc.cygnus_job.name
            meta["updated_at"] = utc_now_iso()
            telemetry.save_round_meta(STATE_ROOT, task_dir, meta)
            notify_activity(meta, progress_token, 0)

            assert proc.stdout is not None
            with events_path.open("wb") as ev_f:
                for raw_line in iter_cli_stdout(proc.stdout):
                    if raw_line is None:
                        now = time.monotonic()
                        if not stream_events and meta.get("session_id") and now - last_rollout_probe >= 2.0:
                            last_rollout_probe = now
                            if refresh_rollout_metadata(meta):
                                meta["updated_at"] = utc_now_iso()
                                telemetry.save_round_meta(STATE_ROOT, task_dir, meta)
                        continue
                    ev_f.write(raw_line)
                    ev_f.flush()
                    event_count += 1

                    line_str = raw_line.decode("utf-8", errors="replace").strip()
                    if not line_str:
                        continue
                    try:
                        ev = json.loads(line_str)
                    except Exception:
                        continue

                    if not isinstance(ev, dict):
                        continue

                    if stream_events:
                        changed = stream_events.update(ev, meta, event_count)
                        summaries = stream_events.activities(ev, str(effective_workdir))
                        if message := stream_events.error(ev):
                            fatal_errors.append(message)
                            summaries.append(("error", f"⚠ {clean_error_summary(message, 140)}"))
                    else:
                        changed, last_agent_message, last_rollout_probe = process_codex_event(
                            ev, meta, fatal_errors, last_agent_message, last_rollout_probe)
                        summary = summarize_event(ev)
                        summaries = [summary] if summary else []

                    meta["event_count"] = event_count
                    meta["updated_at"] = utc_now_iso()
                    published = []
                    for kind, activity in summaries:
                        activity = compact_text(activity, 160) if stream_events else activity
                        meta["last_event"] = meta["current_activity"] = activity
                        activities = meta["recent_activities"]
                        entry = {"ts": meta["updated_at"], "kind": kind, "text": activity}
                        if kind == "message":
                            if stream_events:
                                report = claude_runner.parse_report(stream_events.last_text)
                                report_summary = compact_text(report["summary"], 160) if report else None
                            else:
                                report_summary = _extract_report_summary(ev["item"].get("text"))
                            if report_summary:
                                entry["report_summary"] = report_summary
                        activities.append(entry)
                        del activities[:-12]
                        published.append(activity)
                    if summaries or changed:
                        telemetry.save_round_meta(STATE_ROOT, task_dir, meta)
                    for activity in published:
                        progress += 1
                        notify_activity(meta, progress_token, progress, activity)

            exit_code = proc.wait()
        refresh_rollout_metadata(meta)
    except (OSError, RuntimeError) as exc:
        fatal_errors.append(str(exc))
        if proc is not None and proc.poll() is None:
            terminate_process_group(proc)
        exit_code = proc.wait() if proc is not None else None
    finally:
        if proc is not None and proc.stdout is not None:
            proc.stdout.close()
        with ACTIVE_LOCK:
            ACTIVE_BY_REQ_ID.pop(req_id, None)
            if ACTIVE_BY_TASK_ID.get(task_key, {}).get("req_id") == req_id:
                ACTIVE_BY_TASK_ID.pop(task_key, None)

    if stream_events and exit_code == 0 and stream_events.result is None:
        fatal_errors.append(f"{stream_events.name} exited without a result event")

    duration = round(time.monotonic() - started_mono, 2)
    if cancel_flag.is_set() or (WINDOWS and exit_code == CANCEL_EXIT_CODE):
        final_status = "cancelled"
    elif exit_code == 0 and not fatal_errors:
        final_status = "completed"
    else:
        final_status = "failed"

    if stream_events and final_status == "completed":
        result_text = stream_events.result_text()
        report = claude_runner.parse_report(result_text) or claude_runner.parse_report(stream_events.last_text) or {
            "status": "completed", "summary": result_text[:2000],
            "files_changed": git_changed_files(effective_workdir, base_commit), "commands_run": [],
            "tests_summary": "", "open_issues": [],
        }
        telemetry.write_meta(report_path, report)

    error_summary = ""
    if final_status == "failed":
        for message in reversed(fatal_errors):
            if error_summary := _failure_reason(message):
                break
        if not error_summary:
            error_summary = _extract_stderr_error_summary(stderr_path)

    finished_at = utc_now_iso()
    meta.update(
        status=final_status, exit_code=exit_code, pid=None, event_count=event_count,
        duration_seconds=duration, current_activity=f"{final_status} ({duration}s)",
        updated_at=finished_at, finished_at=finished_at,
        error_summary=error_summary or None,
    )
    meta.pop("_rollout_round_start", None)
    meta.pop("windows_job", None)
    kind = "dispatch" if prompt_file.name == "spec.md" else "resume"
    round_entry = telemetry.round_record(round_num, kind, prompt_file, meta)
    round_entry.update({key: meta.get(key) for key in ACCOUNT_FIELDS})
    meta.pop("_rollout_usage_baseline", None)
    meta.pop("_turn_usage_reported", None)
    history = {item["round"]: item for item in meta["rounds"]}
    if round_num in history:
        for key in ("user_first_prompt", "user_first_prompt_at"):
            round_entry[key] = history[round_num].get(key)
    history[round_num] = round_entry
    meta["rounds"] = [history[number] for number in sorted(history)]
    telemetry.update_totals(meta, task_dir)
    telemetry.save_round_meta(STATE_ROOT, task_dir, meta)
    try:
        telemetry.upsert_task_record(STATE_ROOT, task_dir, meta)
    except OSError as exc:
        log_err(f"Could not sync telemetry for {task_id}: {exc}")
    notify_activity(meta, progress_token, progress + 1)

    report = parse_report_file(report_path, last_agent_message)
    git_summary = collect_git_summary(effective_workdir, base_commit=base_commit)

    stderr_tail = ""
    if stderr_path.is_file():
        stderr_lines = stderr_path.read_text(encoding="utf-8", errors="replace").splitlines()
        if stderr_lines and final_status != "completed":
            stderr_tail = "\n".join(stderr_lines[-20:])

    result_payload: Dict[str, Any] = {
        "task_id": task_id,
        "round": round_num,
        "status": final_status,
        "exit_code": exit_code,
        "session_id": meta.get("session_id"),
        "workdir": str(effective_workdir),
        "worktree": meta.get("worktree"),
        "duration_seconds": duration,
        "usage": meta.get("usage"),
        **{key: meta[key] for key in telemetry.TOTAL_FIELDS},
        **{key: meta.get(key) for key in claude_runner.ROUTING_FIELDS},
        **{key: meta.get(key) for key in (*MODEL_RESULT_FIELDS, *SERVICE_TIER_FIELDS, *PERMISSION_FIELDS)},
        "report": report,
        "git": git_summary,
        "artifacts": {
            "task_dir": str(task_dir),
            "prompt_file": str(prompt_file),
            "report_file": str(report_path),
            "events_file": str(events_path),
            "stderr_file": str(stderr_path),
        },
    }
    if fatal_errors:
        result_payload["errors"] = fatal_errors[-5:]
    if stderr_tail:
        result_payload["stderr_tail"] = stderr_tail
    refresh_all_quotas(local_only=meta["runner"] != "agy_claude")
    return result_payload


def resolve_local_route(args, inherited=None, inherited_account=None):
    hint = claude_runner.route_hint(args, inherited)
    account = args.get("account")
    previous = {"inherited": inherited, "inherited_account": inherited_account}
    if hint and not account:
        base = claude_runner.RUNNER_ACCOUNTS[hint[0]]
        profiles = account_onboarding.load_profiles(STATE_ROOT)["profiles"]
        if inherited_account in (None, base) and not any(item["base_provider"] == base for item in profiles):
            # Only the primary account can run this task, so skip the sign-in checks. The cache supplies its label.
            cached = account_onboarding.load_accounts(STATE_ROOT / "accounts.json")
            return claude_runner.resolve_dispatch_route(args, None, cached, **previous)

    quota = load_cached_quota()
    accounts = account_onboarding.get_local_accounts_snapshot(
        quota, STATE_ROOT, include_antigravity=bool(account) or bool(hint and hint[0] == "agy_claude"))
    try:
        return claude_runner.resolve_dispatch_route(args, quota, accounts, allow_agy_fallback=False, **previous)
    except claude_runner.LocalQuotaUnavailable:
        if not load_settings()["allow_agy_claude_fallback"]:
            raise
        accounts = account_onboarding.get_local_accounts_snapshot(quota, STATE_ROOT, include_antigravity=True)
        if not claude_runner.account_pool("agy_claude", quota, accounts):
            raise
    # Confirm the cached limits before spending Antigravity quota.
    quota = refresh_all_quotas(wait=True)
    return claude_runner.resolve_dispatch_route(args, quota, accounts, **previous)


def round_command(meta, args, workdir, report_path, *, session_id=None, previous_settings=None, frontend_default=False):
    mode = set_round_permission_mode(meta, args)
    if meta["runner"] != "codex":
        for key in SERVICE_TIER_FIELDS:
            meta.pop(key, None)
    if meta["runner"] == "claude_code":
        cmd = claude_runner.command_args(meta, args, mode, session_id=session_id, previous_settings=previous_settings,
                                         frontend_default=frontend_default, state_root=STATE_ROOT)
    elif meta["runner"] == "agy_claude":
        cmd = claude_runner.agy_command_args(meta, args, mode, session_id=session_id,
                                             previous_settings=previous_settings)
    else:
        cmd = ["exec", "resume", "--all", "--skip-git-repo-check"] if session_id else [
            "exec", "--skip-git-repo-check", "-C", str(workdir),
        ]
        cmd.extend(["--output-schema", str(SCHEMA_PATH), "-o", str(report_path), "--json"])
        set_round_model(meta, args, workdir, cmd, previous_settings=previous_settings)
        set_round_service_tier(meta, args, workdir, cmd)
        cmd.extend(permission_mode_cli_args(mode, is_resume=bool(session_id)))

    extra_dirs = args.get("extra_writable_dirs")
    if isinstance(extra_dirs, list):
        for path in extra_dirs:
            if nonempty_string(path):
                cmd.extend(["--add-dir", str(Path(path).expanduser().resolve())])
    if meta["runner"] == "codex":
        cmd.extend([session_id, "-"] if session_id else ["-"])
    return cmd


def handle_cygnus_dispatch(
    req_id: Any, args: Dict[str, Any], progress_token: Any = None, meta: Any = None,
) -> Tuple[Dict[str, Any], bool]:
    cid, source = resolve_dispatch_coordinator(args, meta)
    fast_mode_override(args)
    permission_mode_override(args)
    workdir_raw = args.get("workdir")
    if not workdir_raw or not isinstance(workdir_raw, str):
        raise ValueError("workdir (absolute path) is required")
    workdir = Path(workdir_raw).expanduser().resolve()
    if not workdir.is_dir():
        raise ValueError(f"workdir does not exist or is not a directory: {workdir}")

    spec_text = args.get("spec")
    spec_file_raw = args.get("spec_file")
    if spec_file_raw:
        src = Path(spec_file_raw).expanduser().resolve()
        if not src.is_file():
            raise ValueError(f"spec_file does not exist: {src}")
        spec_content = src.read_text(encoding="utf-8")
    elif isinstance(spec_text, str) and spec_text.strip():
        spec_content = spec_text
    else:
        raise ValueError("Either 'spec' (non-empty string) or 'spec_file' is required")

    route_args = {**args, "spec": spec_content}
    route = resolve_local_route(route_args)
    frontend_default = (not claude_runner.runner_hint(args) and not args.get("account")
                        and claude_runner.frontend_task(route_args))
    if route["runner"] != "codex":
        claude_runner.effort_override(args, claude_runner.STREAM_ADAPTERS[route["runner"]].name)

    custom_id = args.get("task_id")
    task_id = sanitize_task_id(custom_id)
    task_dir = TASKS_ROOT / task_id
    with telemetry.transaction(STATE_ROOT):
        if task_dir.exists():
            if custom_id:
                raise ValueError(
                    f"task_id '{task_id}' already exists. Choose a new task_id or use cygnus_resume."
                )
            task_id = f"{task_id}-{uuid.uuid4().hex[:4]}"
            task_dir = TASKS_ROOT / task_id
        task_dir.mkdir(parents=True, exist_ok=False)
    spec_path = task_dir / "spec.md"
    spec_path.write_text(spec_content, encoding="utf-8")

    use_worktree = bool(args.get("use_worktree", False))
    base_ref = str(args.get("base_ref") or "HEAD")
    worktree_info: Dict[str, Any] = {
        "enabled": False,
        "repo_root": None,
        "path": None,
        "branch": None,
        "base_commit": None,
    }
    effective_workdir = workdir

    if use_worktree:
        repo_root = detect_git_root(workdir)
        if repo_root is None:
            raise ValueError(f"use_worktree=true requires a Git repository, but {workdir} is not in one")
        rc, base_commit, err = run_git(["rev-parse", "--verify", base_ref], repo_root)
        if rc != 0 or not base_commit:
            raise ValueError(f"Failed to resolve base_ref '{base_ref}': {err}")

        rel_subdir = os.path.relpath(workdir, repo_root)
        wt_path = WORKTREES_ROOT / task_id
        branch_name = f"cygnus/{task_id}"
        WORKTREES_ROOT.mkdir(parents=True, exist_ok=True)
        rc, _, err = run_git(
            ["worktree", "add", "-b", branch_name, str(wt_path), base_commit],
            repo_root,
            timeout=60,
        )
        if rc != 0:
            raise ValueError(f"git worktree add failed: {err}")

        effective_workdir = wt_path if rel_subdir == "." else (wt_path / rel_subdir)
        worktree_info = {
            "enabled": True,
            "repo_root": str(repo_root),
            "path": str(wt_path),
            "branch": branch_name,
            "base_commit": base_commit,
        }

    meta = {
        **route,
        "task_id": task_id,
        "created_at": utc_now_iso(),
        "updated_at": utc_now_iso(),
        "finished_at": None,
        "status": "starting",
        "round": 1,
        "session_id": None,
        "requested_workdir": str(workdir),
        "effective_workdir": str(effective_workdir),
        "worktree": worktree_info,
        "pid": None,
    }
    if cid:
        meta.update(coordinator_conversation_id=cid, coordinator_source=source)
    if title := nonempty_string(args.get("title")):
        meta["title"] = title
    cmd = round_command(meta, args, effective_workdir, task_dir / "report-r1.json", frontend_default=frontend_default)

    with claim_task(task_id):
        payload = execute_local_round(
            req_id=req_id,
            task_id=task_id,
            round_num=1,
            cmd=cmd,
            prompt_file=spec_path,
            effective_workdir=effective_workdir,
            task_dir=task_dir,
            meta=meta,
            progress_token=progress_token,
        )
    return payload, payload["status"] == "failed"


def handle_cygnus_resume(
    req_id: Any, args: Dict[str, Any], progress_token: Any = None, meta: Any = None,
) -> Tuple[Dict[str, Any], bool]:
    task_id_raw = args.get("task_id")
    session_id = args.get("session_id")
    workdir_raw = args.get("workdir")
    if not task_id_raw and (not session_id or not workdir_raw):
        raise ValueError("Provide either 'task_id', or both 'session_id' and 'workdir'")
    task_id = sanitize_task_id(str(task_id_raw) if task_id_raw else f"resume-{str(session_id)[:8]}")
    with claim_task(task_id):
        payload = resume_local_round(req_id, args, task_id, progress_token, meta=meta)
    return payload, payload["status"] == "failed"


def resume_local_round(
    req_id: Any, args: Dict[str, Any], task_id: str, progress_token: Any = None, meta: Any = None,
) -> Dict[str, Any]:
    fast_mode_override(args)
    permission_mode_override(args)
    session_id = args.get("session_id")
    task_dir = TASKS_ROOT / task_id
    cid, source = resolve_dispatch_coordinator(args, meta)
    previous = None
    loaded = read_json_safe(task_dir / "meta.json")
    inherited = claude_runner.recorded_runner(loaded) if loaded else None
    if args.get("task_id") and not loaded:
        raise ValueError(f"Unknown task_id: {task_id}")
    if loaded:
        if not args.get("task_id") and session_id != loaded.get("session_id"):
            raise ValueError(f"Task ID '{task_id}' is already used by another session. Pass the intended task_id.")
        if pid_alive(loaded.get("pid"), loaded.get("windows_job")):
            raise ValueError(f"Task '{task_id}' is currently running. Wait for it or cancel it first.")
        meta = loaded
        previous = telemetry.reconstruct_task_record(task_dir, meta)
        meta.update(rounds=previous["rounds"], feedback=previous["feedback"])
        round_num = int(meta.get("round", 1)) + 1
        if args.get("task_id"):
            effective_workdir = Path(meta["effective_workdir"]).resolve()
        else:
            effective_workdir = Path(str(args["workdir"])).expanduser().resolve()
            meta.update(requested_workdir=str(effective_workdir), effective_workdir=str(effective_workdir))
    else:
        effective_workdir = Path(str(args["workdir"])).expanduser().resolve()
        round_num = 1
        meta = {
            "task_id": task_id,
            "created_at": utc_now_iso(),
            "updated_at": utc_now_iso(),
            "status": "starting",
            "round": 1,
            "session_id": str(session_id),
            "requested_workdir": str(effective_workdir),
            "effective_workdir": str(effective_workdir),
            "worktree": {"enabled": False, "repo_root": None, "path": None, "branch": None, "base_commit": None},
        }

    if cid and (source == "explicit" or not meta.get("coordinator_conversation_id")):
        meta.update(coordinator_conversation_id=cid, coordinator_source=source)
    if not effective_workdir.is_dir():
        raise ValueError(f"Working directory no longer exists: {effective_workdir}")

    feedback_text = args.get("feedback")
    feedback_file_raw = args.get("feedback_file")
    if feedback_file_raw:
        src = Path(feedback_file_raw).expanduser().resolve()
        if not src.is_file():
            raise ValueError(f"feedback_file does not exist: {src}")
        feedback_content = src.read_text(encoding="utf-8")
    elif isinstance(feedback_text, str) and feedback_text.strip():
        feedback_content = feedback_text
    else:
        raise ValueError("Either 'feedback' (non-empty string) or 'feedback_file' is required")

    route_args = {**args, "feedback": feedback_content}
    # Tasks saved before profiles existed ran on the primary account.
    previous_account = (nonempty_string(loaded.get("account_id")) or claude_runner.RUNNER_ACCOUNTS[inherited]
                        if loaded else None)
    route = resolve_local_route(route_args, inherited, previous_account)
    switched = inherited is not None and inherited != route["runner"]
    account_switched = loaded is not None and previous_account != route["account_id"]
    if switched or account_switched:
        # The recorded session is stored in the previous CLI's or account's home directory.
        if session_id == loaded.get("session_id"):
            session_id = None
    else:
        session_id = session_id or meta.get("session_id")
        if not session_id:
            raise ValueError(f"No local CLI session_id recorded for task '{task_id}'; cannot resume.")
    session_id = str(session_id) if session_id else None

    previous_settings = {}
    if session_id and route["runner"] == "codex":
        # Only rollout entries appended by this invocation confirm the new round's settings.
        meta["_rollout_round_start"] = rollout_start_position(session_id, route["account_id"])
        prior_runtime = (probe_rollout_runtime(session_id, account_id=route["account_id"]) or {}) if meta["_rollout_round_start"] else {}
        meta["_rollout_usage_baseline"] = prior_runtime.get("usage")
        previous_settings.update({field: prior_runtime.get(field) for field in MODEL_FIELDS})
    if previous and not switched and session_id in (meta.get("session_id"), None):
        # The saved round takes precedence over a rollout that may end before that round.
        for field in MODEL_FIELDS:
            previous_settings[field] = (
                nonempty_string(previous.get(field))
                or nonempty_string(meta.get(f"effective_{field}"))
                or nonempty_string(meta.get(field))
                or previous_settings.get(field)
            )
    if switched:
        for field in MODEL_FIELDS:
            meta.pop(field, None)
    meta.update(route, session_id=session_id)
    cmd = round_command(meta, args, effective_workdir, task_dir / f"report-r{round_num}.json",
                        session_id=session_id, previous_settings=previous_settings,
                        frontend_default=not claude_runner.runner_hint(args, inherited) and not args.get("account")
                        and claude_runner.frontend_task(route_args))

    prompt_override = None
    if (switched or account_switched) and not session_id:
        # A session ID only works with the CLI account that created it. Carry forward the task context.
        original = primary_prompt(task_dir)
        prior_spec = original.read_text(encoding="utf-8") if original.is_file() else ""
        report = read_json_safe(task_dir / f"report-r{round_num - 1}.json") or {}
        prior_summary = nonempty_string(report.get("summary")) or "No previous report was recorded."
        prompt_override = (f"Continue the existing task in this worktree.\n\n# Original task\n{prior_spec}"
                           f"\n\n# Previous round summary\n{prior_summary}\n\n# Review feedback\n{feedback_content}")

    task_dir.mkdir(parents=True, exist_ok=True)
    prompt_path = task_dir / f"feedback-r{round_num}.md"
    prompt_path.write_text(feedback_content, encoding="utf-8")
    return execute_local_round(
        req_id=req_id,
        task_id=task_id,
        round_num=round_num,
        cmd=cmd,
        prompt_file=prompt_path,
        effective_workdir=effective_workdir,
        task_dir=task_dir,
        meta=meta,
        progress_token=progress_token,
        prompt_override=prompt_override,
    )


def handle_cygnus_feedback(args: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
    return telemetry.record_feedback(STATE_ROOT, args.get("task_id"), args), False


def task_is_alive(meta: Dict[str, Any], task_dir: Path) -> bool:
    with ACTIVE_LOCK:
        claimed = os.path.normcase(task_dir.name) in CLAIMED_TASKS
    return meta.get("status") == "running" and (claimed or pid_alive(meta.get("pid"), meta.get("windows_job")))


def primary_prompt(task_dir):
    spec = task_dir / "spec.md"
    resume = task_dir / "feedback-r1.md"
    return resume if not spec.is_file() and resume.is_file() else spec


def _failed_round_stderr_summary(meta, task_dir: Path) -> str:
    stderr_path = task_dir / f"stderr-r{meta.get('round') or 1}.log"
    try:
        recorded_path = nonempty_string(meta.get("current_stderr_file"))
        if not stderr_path.is_file() and recorded_path:
            stderr_path = Path(recorded_path)
        stderr_path = stderr_path.resolve()
        if stderr_path.is_relative_to(task_dir.resolve()):
            return _extract_stderr_error_summary(stderr_path)
    except (OSError, RuntimeError, ValueError):
        pass
    return ""


def latest_activity(meta, task_dir, alive, status):
    if not alive and status == "completed":
        report = _extract_report_summary(task_dir / f"report-r{meta.get('round') or 1}.json")
        if report:
            return {"kind": "report", "text": report}
    prefixes = {"▶": "command", "✓": "command", "✗": "command", "✎": "file", "💬": "message",
                "🔎": "search", "⚙": "tool", "💭": "thinking", "⚠": "error"}
    recent = list(reversed(meta.get("recent_activities") or []))
    if not alive and status == "failed":
        recorded = meta.get("error_summary")
        if isinstance(recorded, str) and (reason := _failure_reason(recorded)):
            return {"kind": "error", "text": reason}
        for entry in recent:
            raw = str(entry.get("text") or "").strip()
            if (entry.get("kind") == "error" or raw.startswith("⚠")) and (reason := _failure_reason(raw)):
                return {"kind": "error", "text": reason}
        if reason := _failed_round_stderr_summary(meta, task_dir):
            return {"kind": "error", "text": reason}
    current = meta.get("current_activity") or meta.get("last_event")
    fallback_kind = "error" if status == "failed" else "status"
    if current:
        entry = {"text": current, "kind": fallback_kind}
        if not alive:
            recent.append(entry)
        elif not recent or recent[0].get("text") != current:
            recent.insert(0, entry)
    for entry in recent:
        raw = str(entry.get("report_summary") or entry.get("text") or "").strip()
        kind = entry.get("kind")
        if not raw or kind == "turn" or raw.startswith(("turn.", "thread.")):
            continue
        marker = raw[:1]
        if marker in prefixes:
            raw = raw[1:].lstrip("\ufe0f ")
            kind = prefixes[marker]
        if kind in ("cmd_start", "cmd_done"):
            kind = "command"
        if raw.startswith("{"):
            # Older metadata can contain a JSON prefix cut off by compact_text.
            raw = _extract_report_summary(raw) or "Assistant report"
        if kind == "error":
            if noisy_warning(raw) or (not alive and status == "failed" and not _failure_reason(raw)):
                continue
        return {"kind": kind if kind in prefixes.values() else "status", "text": compact_text(raw, 160)}
    return {"kind": fallback_kind, "text": str(status or "Idle")}


def last_round_finished_at(meta: Dict[str, Any], record: Optional[Dict[str, Any]] = None) -> Optional[str]:
    finished_at = meta.get("finished_at")
    if isinstance(finished_at, str) and finished_at:
        return finished_at

    rounds = meta.get("rounds") or (record or {}).get("rounds") or []
    latest = None
    latest_number = None
    for position, entry in enumerate(rounds, start=1):
        if not isinstance(entry, dict):
            continue
        finished_at = entry.get("finished_at")
        if not isinstance(finished_at, str) or not finished_at:
            continue
        number = entry.get("round")
        if type(number) is not int:
            number = position
        if latest_number is None or number >= latest_number:
            latest_number, latest = number, finished_at
    return latest


def task_project(meta):
    workspace = meta.get("requested_workdir") or (meta.get("worktree") or {}).get("repo_root") or meta.get("effective_workdir")
    return Path(workspace).name if workspace else meta.get("project")


def build_task_summary(
    meta: Dict[str, Any], alive: bool, task_dir: Path, record: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if alive:
        meta = meta.copy()
        refresh_rollout_metadata(meta)
    status = meta.get("status")
    if status == "running" and not alive:
        status = "interrupted"

    elapsed = meta.get("duration_seconds")
    if alive:
        started_at = meta.get("round_started_at") or meta.get("created_at")
        elapsed = None
        if isinstance(started_at, str):
            try:
                start = datetime.datetime.fromisoformat(started_at.replace("Z", "+00:00"))
                elapsed = round(max(0, (datetime.datetime.now(datetime.timezone.utc) - start).total_seconds()), 2)
            except (ValueError, TypeError):
                pass

    if record is None and "total_usage" not in meta:
        record = telemetry.reconstruct_task_record(task_dir, meta)
    totals = record or meta
    task_id = meta.get("task_id") or task_dir.name
    prompt = primary_prompt(task_dir)
    fallback = meta.get("task_summary") or totals.get("task_summary") or ""
    fields = (
        "round", "session_id", "worktree", "model", "reasoning_effort", *MODEL_RESULT_FIELDS, *SERVICE_TIER_FIELDS,
        *PERMISSION_FIELDS,
        "last_event", "event_count", "created_at", "round_started_at", "updated_at", "finished_at",
        "coordinator_conversation_id", "coordinator_source",
        "usage", "exit_code", "error_summary",
    )
    runner = claude_runner.recorded_runner(meta)
    total_fields = {field: meta.get(field, totals.get(field)) for field in telemetry.TOTAL_FIELDS}
    round_usage = telemetry.round_usage(meta) if alive else None
    if runner in claude_runner.STREAM_ADAPTERS and alive:
        total_fields["total_usage"] = telemetry.sum_usage([
            {"usage": telemetry.sum_usage(meta.get("rounds") or [])}, {"usage": round_usage},
        ])
    source_kind, source_badge = TASK_SOURCES[runner]
    return {
        **{field: meta.get(field) for field in fields},
        "runner": runner, "provider": claude_runner.RUNNERS[runner], "routing_reason": meta.get("routing_reason"),
        "account_id": nonempty_string(meta.get("account_id")) or claude_runner.RUNNER_ACCOUNTS[runner],
        "account_label": meta.get("account_label"),
        "source_kind": source_kind, "source_badge": source_badge,
        "last_round_finished_at": last_round_finished_at(meta, record),
        "task_id": meta.get("task_id", task_dir.name),
        "task_title": (nonempty_string(meta.get("title")) or telemetry.prompt_title(prompt)
                       or telemetry.extract_title(fallback, task_id=task_id)),
        "prompt_preview": telemetry.prompt_preview(prompt) or fallback,
        "latest_activity": latest_activity(meta, task_dir, alive, status),
        "status": status,
        "alive": alive,
        "workdir": meta.get("effective_workdir"),
        "requested_workdir": meta.get("requested_workdir"),
        "project": task_project(meta),
        "worktree_branch": (meta.get("worktree") or {}).get("branch") or meta.get("worktree_branch"),
        "current_activity": meta.get("current_activity") or meta.get("last_event"),
        "recent_activities": meta.get("recent_activities") or [],
        "elapsed_seconds": elapsed,
        "round_usage": round_usage,
        **total_fields,
        "feedback": telemetry.merge_stored_feedback(totals.get("feedback"), meta.get("feedback")),
    }


def noisy_warning(message):
    return "is ignoring" in message or "--dangerously-bypass-hook-trust" in message


def stream_item(event, number, workdir, prior):
    event_type = event.get("type")
    item = event.get("item") or {}
    if not isinstance(item, dict):
        return None
    starting = event_type == "item.started"
    status = "running" if starting else "completed"
    meta = (prior or {}).get("meta", {}).copy()
    body = ""
    if event_type == "turn.completed":
        kind, title = "turn_status", "Turn completed"
        meta = {"usage": telemetry.normalize_usage(event.get("usage"))}
    elif event_type in ("turn.failed", "error") or item.get("type") == "error":
        error = event.get("error") or item.get("message") or event.get("message")
        body = str((error.get("message") if isinstance(error, dict) else error) or "Turn failed")
        if noisy_warning(body):
            return None
        kind, status, title = "error", "failed", "Error"
    elif event_type in ("item.started", "item.completed"):
        kind = item.get("type")
        if item.get("status") == "failed":
            status = "failed"
        if kind == "command_execution":
            kind = "command"
            cmd = clean_shell_command(str(item.get("command") or meta.get("command", "")), full=True)
            title = compact_text(cmd, 180) or "Command"
            output = str(item.get("aggregated_output", (prior or {}).get("body", "")) or "")
            body = output[:4000]
            rc = item.get("exit_code")
            meta.update(command=cmd, exit_code=rc, output_truncated=len(output) > 4000 or
                        ("aggregated_output" not in item and bool(meta.get("output_truncated"))))
            if rc not in (None, 0):
                status = "failed"
        elif kind == "file_change":
            if "changes" in item:
                files = []
                for change in item.get("changes") or []:
                    if not isinstance(change, dict) or not change.get("path"):
                        continue
                    path = Path(os.path.normpath(change["path"]))
                    if workdir and path.is_relative_to(workdir):
                        path = path.relative_to(workdir)
                    files.append({"path": str(path), "kind": change.get("kind") or "update"})
                meta["files"] = files
            count = len(meta.setdefault("files", []))
            title = f"{'Editing' if starting else 'Changed'} {count} file{'s' if count != 1 else ''}"
        elif kind == "agent_message":
            body = str(item.get("text") or "")
            try:
                report = json.loads(body)
            except ValueError:
                report = None
            if isinstance(report, dict) and isinstance(report.get("summary"), str) and "status" in report:
                kind, title, body = "report", "Final Report", report["summary"]
                meta = {key: report.get(key) for key in (
                    "status", "summary", "files_changed", "commands_run", "tests_summary", "open_issues")}
            else:
                kind, title = "message", "Assistant"
                meta = {"truncated": len(body) > 12000}
                body = body[:12000]
        elif kind == "web_search":
            action = item.get("action") or {}
            queries = action.get("queries") or meta.get("queries") or []
            title = item.get("query") or action.get("query") or ", ".join(map(str, queries))
            title = title or (prior or {}).get("title")
            if not title:
                return None
            kind, meta = "search", {"queries": queries}
        elif kind == "mcp_tool_call":
            title = item.get("tool") or item.get("name") or meta.get("tool") or "Tool call"
            kind, meta = "tool", {"tool": title, "server": item.get("server") or meta.get("server")}
        elif kind == "reasoning":
            title, body = "Reasoning", str(item.get("text") or (prior or {}).get("body") or "")[:4000]
            if not body.strip():
                return None
        else:
            return None
    else:
        return None
    entry = {"round": number, "kind": kind, "status": status, "title": title, "body": body, "meta": meta}
    ts = event.get("timestamp") or event.get("ts") or (prior or {}).get("ts")
    if ts is not None:
        entry["ts"] = ts
    return entry


def append_round_stream(messages, path, number, workdir):
    """Merge into the retained timeline, ordering items by their first event."""
    positions, emitted = {}, set()
    event_count = item_count = 0
    for event_count, event in enumerate(telemetry.jsonl(path), 1):
        item = event.get("item")
        item_id = item.get("id") if isinstance(item, dict) else None
        position = event_count
        timestamp = event.get("timestamp") or event.get("ts")
        if isinstance(item_id, (int, str)):
            position, timestamp = positions.setdefault(item_id, (event_count, timestamp))
        key = (number, position)
        if position in emitted and key not in messages:
            continue  # Completion of an item outside the retained window.
        entry = stream_item(event, number, workdir, messages.get(key))
        if entry is None:
            continue
        entry["stream_id"] = f"{number}-{position}"
        if timestamp is not None:
            entry.setdefault("ts", timestamp)
        later = []
        if key not in messages:
            item_count += 1
            emitted.add(position)
            # An empty search or reasoning placeholder may only acquire its
            # display text on completion, after other items have appeared.
            if position != event_count:
                later = [k for k in messages if k > key]
        messages[key] = entry
        for k in later:
            messages.move_to_end(k)
        if len(messages) > 250:
            messages.popitem(last=False)
    return item_count, event_count


def build_task_detail(task_dir, meta, alive, summary, record):
    latest = max(1, int(meta.get("round") or 1))
    history = {r["round"]: r for r in (record or {}).get("rounds", [])}
    history.update({r["round"]: r for r in meta.get("rounds") or []})
    worktree = meta.get("worktree") or {}
    config = {key: summary.get(key) for key in (
        "task_id", "session_id", *MODEL_RESULT_FIELDS, *SERVICE_TIER_FIELDS, *PERMISSION_FIELDS,
        *claude_runner.ROUTING_FIELDS, "source_kind", "source_badge",
        "created_at", "round_started_at", "updated_at", "finished_at")}
    for key in MODEL_FIELDS:
        config[f"effective_{key}"] = config[f"effective_{key}"] or meta.get(key)
    config.update(project=summary["project"],
                  requested_workdir=meta.get("requested_workdir"), effective_workdir=meta.get("effective_workdir"),
                  worktree_enabled=bool(worktree.get("enabled")), worktree_branch=worktree.get("branch"),
                  worktree_base_commit=worktree.get("base_commit"), round_count=latest, rework_count=latest - 1)

    messages = OrderedDict()
    rounds, prompts = [], []
    total_items = event_count = 0
    for number in range(1, latest + 1):
        path = primary_prompt(task_dir) if number == 1 else task_dir / f"feedback-r{number}.md"
        kind = "dispatch" if path.name == "spec.md" else "resume"
        if path.is_file():
            with path.open(encoding="utf-8", errors="replace") as stream:
                text = stream.read(120001)
            prompts.append({"round": number, "kind": kind, "filename": path.name,
                            "text": text[:120000], "truncated": len(text) > 120000})

        r = history.get(number) or telemetry.historical_round(task_dir, meta, number, latest)
        row = {key: r.get(key) for key in (
            "status", "model", "reasoning_effort", "duration_seconds", "started_at", "finished_at", *ACCOUNT_FIELDS)}
        row.update(round=number, kind=kind, prompt_file=path.name,
                   usage=telemetry.normalize_usage(r.get("usage")))
        if number == latest:
            row.update({key: summary[key] for key in ACCOUNT_FIELDS})
            row.update(status=summary["status"], model=config["effective_model"] or row["model"],
                       reasoning_effort=config["effective_reasoning_effort"] or row["reasoning_effort"])
            if alive:
                row.update(usage=summary.get("round_usage") or row["usage"],
                           duration_seconds=summary["elapsed_seconds"], finished_at=None)
        rounds.append(row)
        if latest > 1:
            messages[(number, 0)] = {
                "round": number, "kind": "round_start", "title": f"Round {number} · {kind.title()}",
                "status": "info", "body": "", "meta": {"round": number, "prompt_kind": kind},
            }
            total_items += 1
        runner = r.get("runner") or (summary["runner"] if number == latest else "codex")
        events_path = task_dir / f"events-r{number}.jsonl"
        workdir = meta.get("effective_workdir")
        if runner == "claude_code":
            items, round_events = claude_runner.append_round_stream(messages, events_path, number, workdir, row["usage"])
        elif runner == "agy_claude":
            items, round_events = claude_runner.append_agy_round_stream(
                messages, events_path, number, workdir, row["usage"])
        else:
            items, round_events = append_round_stream(messages, events_path, number, workdir)
        total_items += items
        event_count += max(round_events, (summary.get("event_count") or 0) if number == latest else 0)
        while len(messages) > 250:
            messages.popitem(last=False)
    usage = summary.get("total_usage") or telemetry.sum_usage(rounds)
    duration = summary.get("total_duration_seconds")
    if alive:
        # Stored totals cover finished rounds. A backfilled record may already
        # include the live round, so prefer its individual rows in that case.
        prior_usage = meta.get("total_usage") or telemetry.sum_usage(rounds[:-1])
        usage = telemetry.sum_usage([{"usage": prior_usage}, rounds[-1]])
        prior_duration = meta.get("total_duration_seconds")
        if prior_duration is None:
            prior_duration = sum(r.get("duration_seconds") or 0 for r in rounds[:-1])
        duration = prior_duration + (summary.get("elapsed_seconds") or 0)
    elif duration is None:
        duration = sum(r.get("duration_seconds") or 0 for r in rounds)
    runtime = {key: summary.get(key) for key in (
        "status", "alive", "exit_code", "elapsed_seconds", "current_activity", "latest_activity")}
    runtime.update(total_duration_seconds=round(duration, 2),
                   event_count=event_count, usage=telemetry.normalize_usage(usage or {}), rounds=rounds)
    detail = {"task_id": summary["task_id"], "task_title": summary["task_title"], "config": config,
              "runtime": runtime, "prompts": prompts, "messages": list(messages.values()),
              "messages_truncated": total_items > len(messages), "total_stream_items": total_items}
    stderr = task_dir / f"stderr-r{latest}.log"
    if summary["status"] != "completed" and stderr.is_file():
        with stderr.open("rb") as stream:
            stream.seek(max(0, stream.seek(0, os.SEEK_END) - 16000))
            tail = "\n".join(stream.read().decode("utf-8", "replace").splitlines()[-40:])[-4000:]
        if tail.strip():
            detail["stderr_tail"] = tail
    return detail


def wire_size(value):
    # Go's encoding/json also escapes HTML characters and Unicode line separators.
    data = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return (len(data) + 5 * (data.count(b"<") + data.count(b">") + data.count(b"&"))
            + 3 * (data.count(b"\xe2\x80\xa8") + data.count(b"\xe2\x80\xa9")))


def _excerpt(value, limit):
    """Bound variable-width stream fields while preserving their JSON types."""
    if isinstance(value, str):
        return value[:limit]
    if isinstance(value, list):
        return [_excerpt(entry, limit) for entry in value[:limit]]
    if isinstance(value, dict):
        return {key: _excerpt(entry, limit) for key, entry in value.items()}
    return value


def _fit_stream_item(item, budget):
    if wire_size(item) <= budget:
        return item
    # Keep the timeline entry even when its output needs a smaller excerpt.
    def clipped(limit):
        meta = _excerpt(item["meta"], limit)
        meta["truncated"] = True
        if item["kind"] == "command" and len(item["body"]) > limit:
            meta["output_truncated"] = True
        return {**item, "body": item["body"][:limit], "title": item["title"][:max(32, limit)], "meta": meta}

    lo, hi = 0, budget
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if wire_size(clipped(mid)) <= budget:
            lo = mid
        else:
            hi = mid - 1
    return clipped(lo)


def fit_detail_budget(snapshot, detail, content, *, share=1):
    # Reserve space for the MCP envelope. Count encoded JSON, including escaped
    # control characters and multibyte text, rather than estimating from characters.
    available = (948_000 - wire_size(snapshot) - wire_size(content)) // share
    if wire_size(detail) <= available:
        return
    if detail.get("board_posts"):
        posts = detail["board_posts"]
        posts_budget = max(0, available // 6)
        while posts and wire_size(posts) > posts_budget:
            posts.pop(0)
    messages = detail["messages"]
    prompts = detail["prompts"]
    fixed = wire_size({**detail, "messages": [], "prompts": [{**p, "text": ""} for p in prompts]})
    remaining = max(0, available - fixed - 1024)
    prompt_budget = remaining // (2 if messages else 1)
    for index, prompt in enumerate(prompts):
        text = prompt["text"]
        budget = prompt_budget // (len(prompts) - index)
        if wire_size(text) > budget:
            lo, hi = 0, len(text)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if wire_size(text[:mid]) <= budget:
                    lo = mid
                else:
                    hi = mid - 1
            prompt.update(text=text[:lo], truncated=True)
        size = wire_size(prompt["text"])
        prompt_budget -= size
        remaining -= size
    # Allocate small entries first so unused space goes to longer outputs.
    for n, index in enumerate(sorted(range(len(messages)), key=lambda i: wire_size(messages[i]))):
        messages[index] = _fit_stream_item(messages[index], max(0, remaining // (len(messages) - n) - 1))
        remaining -= wire_size(messages[index]) + 1
    if wire_size(detail) > available:
        raise ValueError("Session metadata exceeds the monitor response limit. The full records are in the task directory.")


def list_task_metadata() -> List[Tuple[Path, Dict[str, Any], bool]]:
    tasks = []
    if TASKS_ROOT.is_dir():
        for task_dir in TASKS_ROOT.iterdir():
            meta = read_json_safe(task_dir / "meta.json")
            if meta:
                tasks.append((task_dir, meta, task_is_alive(meta, task_dir)))
    return tasks


def managed_task_summary(task_id, meta, alive):
    """Project stored metadata without opening rollouts or rebuilding historical rounds."""
    report = next((entry["report_summary"] for entry in reversed(meta.get("recent_activities") or [])
                   if isinstance(entry, dict) and entry.get("report_summary")), None)
    title = meta.get("title") or meta.get("task_title") or telemetry.extract_title(meta.get("task_summary") or "")
    return {**meta, "task_id": task_id, "task_title": title, "alive": alive, "project": task_project(meta),
            "provider": claude_runner.RUNNERS[claude_runner.recorded_runner(meta)],
            "status": "interrupted" if meta.get("status") == "running" and not alive else meta.get("status"),
            "report_summary": meta.get("report_summary") or report,
            "worktree_branch": meta.get("worktree_branch") or (meta.get("worktree") or {}).get("branch")}


def load_managed_task_summaries(tasks):
    for path, meta, alive in tasks:
        yield managed_task_summary(meta.get("task_id", path.name), meta, alive)


def task_limit(args: Dict[str, Any]) -> int:
    limit = args.get("limit", 20)
    if type(limit) is not int or limit < 0:
        raise ValueError("limit must be a non-negative integer")
    return limit


def monitor_task_row(summary):
    """Keep the selected task and cached session metadata intact for detail views."""
    row = summary.copy()
    for key, limit in (("prompt_preview", 320), ("task_summary", 220)):
        if isinstance(row.get(key), str):
            row[key] = row[key][:limit]
    if isinstance(row.get("feedback"), dict):
        row["feedback"] = {k: v for k, v in row["feedback"].items() if k != "user_first_prompts"}
    recent = []
    for activity in (row.get("recent_activities") or [])[-6:]:
        if isinstance(activity, dict):
            activity = activity.copy()
            for key, limit in (("text", 220), ("report_summary", 240)):
                if isinstance(activity.get(key), str):
                    activity[key] = activity[key][:limit]
            recent.append(activity)
    row["recent_activities"] = recent
    return row


def monitor_swarm(args, discovered, catalog, load_summary, feedback):
    snapshot = swarm_bridge.build_swarm_snapshot(
        ({"task_id": task_id} for task_id in catalog), swarm_id=args.get("swarm_id"),
        swarm_member=args.get("swarm_member"), include_detail=bool(args.get("include_detail")),
        discovered=discovered, task_loader=load_summary,
    )
    if swarm := snapshot["selected_swarm"]:
        for agent in swarm["agents"]:
            cid = agent.get("conversation_id")
            if (external_sessions.safe_slug(cid) and not agent.get("is_system_helper")
                    and agent["provider"] in ("claude", "gemini")
                    and (agent.get("total_usage") or {}).get("total_tokens")):
                agent["feedback_id"] = f"agy:{cid}"
                agent["feedback"] = feedback.get(agent["feedback_id"], {})
                detail = snapshot["swarm_member_detail"]
                if detail and detail["task_id"] == agent["name"]:
                    detail.update(feedback_id=agent["feedback_id"], feedback=agent["feedback"])
    return snapshot


def _trim_board(posts, excess, minimum):
    """Drop oldest posts without serializing the rest of the swarm again."""
    count = 0
    while excess > 0 and len(posts) - count > minimum:
        excess -= wire_size(posts[count]) + (len(posts) - count > 1)
        count += 1
    del posts[:count]
    return excess


def _agent_priority(agent):
    coordinator = agent.get("lane") == 0 or agent.get("role") == "coordinator" or agent["agent_id"] == "coordinator"
    recent = swarm_bridge.timestamp((agent.get("latest_activity") or {}).get("ts")) or 0
    return (not coordinator, bool(agent.get("is_system_helper")), not agent.get("alive"),
            bool(agent.get("is_prior_epoch")), -recent, -agent.get("last_read_seq", 0), -agent.get("rank", 0))


def fit_swarm_budget(snapshot, content, *, include_detail):
    """Keep board history and graph data from crowding out session details."""
    swarm = snapshot["selected_swarm"]
    swarm_size = wire_size(swarm) if swarm is not None else 0
    detail_reserve = 80_000 if include_detail else 0
    budget = 940_000 - wire_size(content)
    base_budget = budget - min(swarm_size, 180_000) - detail_reserve
    base_size = wire_size({**snapshot, "selected_swarm": None})

    # A nonempty array loses one comma per removed element. Measure only the
    # removed chunks, including that comma instead of the two array brackets.
    tasks = snapshot.get("tasks") or []
    if base_size > base_budget and len(tasks) > 20:
        selected_id = (snapshot.get("selected_task") or {}).get("task_id")
        candidates = [i for i in range(20, len(tasks)) if not tasks[i].get("alive")
                      and (selected_id is None or tasks[i].get("task_id") != selected_id)]
        if candidates:
            snapshot["tasks_truncated"] = True
            base_size += len(',"tasks_truncated":true')
            removed = set()
            while candidates and base_size > base_budget:
                chunk = candidates[-8:]
                del candidates[-8:]
                base_size -= wire_size([tasks[i] for i in chunk]) - 1
                removed.update(chunk)
            tasks[:] = [task for i, task in enumerate(tasks) if i not in removed]

    # A pinned conversation can carry the entire archive twice. Keep active and
    # recently updated entries first if the lists themselves exceed the budget.
    while base_size > base_budget:
        entries = max((snapshot.get(key, []) for key in ("archived_swarms", "swarms")), key=len)
        if len(entries) <= 1:
            break
        keep = len(entries) - max(1, len(entries) // 4)
        if swarm:
            for i in range(keep, len(entries)):
                if entries[i]["swarm_id"] == swarm["swarm_id"]:
                    entries[keep - 1], entries[i] = entries[i], entries[keep - 1]
                    break
        base_size -= wire_size(entries[keep:]) - 1
        del entries[keep:]
        if not snapshot.get("swarms_truncated"):
            snapshot["swarms_truncated"] = True
            base_size += len(',"swarms_truncated":true')
    if swarm is None:
        return
    available = max(0, min(300_000, budget - base_size - detail_reserve))
    if swarm_size <= available:
        return
    swarm["board_truncated"] = True
    swarm["board"] = [{**post, "text": post["text"][:1200]} for post in swarm["board"]]
    managed = swarm.get("swarm_kind") == "cygnus"
    if _trim_board(swarm["board"], wire_size(swarm) - available, 25 if managed else 1) <= 0:
        return
    swarm["topology"]["edges"] = [
        {**edge, "seqs": edge["seqs"][-20:]} for edge in swarm["topology"]["edges"]
    ]
    for agent in swarm["agents"]:
        agent["recent_activities"] = agent["recent_activities"][-2:]
        if "dispatched_codex_ids" in agent:
            agent["dispatched_codex_ids"] = agent["dispatched_codex_ids"][-20:]
    excess = wire_size(swarm) - available
    if not managed and excess > 0 and len(swarm["topology"]["edges"]) > 160:
        swarm["topology"]["edges"] = sorted(swarm["topology"]["edges"], key=lambda edge: edge["latest_seq"] or 0)[-160:]
        excess = wire_size(swarm) - available
    if excess <= 0:
        return
    # Prefer the coordinator and current workers over helpers and prior waves.
    swarm["agents"].sort(key=_agent_priority)
    minimum = 5 if available >= 16_000 else 0
    while len(swarm["agents"]) > minimum and excess > 0:
        count = len(swarm["agents"])
        del swarm["agents"][max(minimum, count - max(1, count // 4)):]
        ids = {agent["agent_id"] for agent in swarm["agents"]}
        swarm["topology"]["nodes"] = [node for node in swarm["topology"]["nodes"] if node["agent_id"] in ids]
        swarm["topology"]["edges"] = [edge for edge in swarm["topology"]["edges"]
                                      if edge["source"] in ids and edge["target"] in ids]
        excess = wire_size(swarm) - available
    if _trim_board(swarm["board"], excess, 0) > 0:
        # Keep the small roster even when a large plan or activity fills the budget.
        swarm["plan"] = {}
        swarm["topology"]["edges"] = []
        for agent in swarm["agents"]:
            agent.update(recent_activities=[], latest_activity=None, task_summary="")
            agent.pop("feedback", None)


def resolve_session_scope(args, meta, discovered=None):
    """Find the conversation a Studio pane belongs to: explicit ID, then the focused hub page, then disk."""
    meta = meta if isinstance(meta, dict) else {}
    context = meta.get("com.google.antigravity/context")
    explicit = [cid for cid in (args.get("conversation_id"),
                                *(source for key in ("conversationId", "cascadeId") for source in (
                                    meta.get(key), meta.get(f"com.google.antigravity/{key}"),
                                    meta.get(f"com.google.antigravity/context.{key}"),
                                    context.get(key) if isinstance(context, dict) else None)))
                if isinstance(cid, str)]
    cid = next((cid for cid in explicit if swarm_bridge.valid_id(cid)), "" if "" in explicit else None)
    if cid is not None:
        return {"mode": "conversation" if cid else "new_session", "conversation_id": cid,
                "authoritative": True, "source": "explicit"}
    if (bridge := COMPOSER_BRIDGE) is not None and (route := bridge.active_session()):
        return {**route, "source": "route"}
    # Disk only shows where the user last sent a message, not a new conversation still awaiting one.
    cid = swarm_bridge.resolve_active_conversation(swarm_bridge.brain_root(), STATE_ROOT, discovered)
    return {"mode": "conversation", "conversation_id": cid or "", "authoritative": False, "source": "disk"}


def resolve_dispatch_coordinator(args, meta):
    scope = resolve_session_scope(args, meta)
    cid = scope["conversation_id"]
    return (cid, scope["source"]) if swarm_bridge.valid_id(cid) else (None, None)


def scope_swarms(args, meta, discovered):
    """Limit a conversation pane to its own session's swarm. Other surfaces keep every swarm."""
    if args.get("surface") != "conversation":
        return discovered, {}
    scope = resolve_session_scope(args, meta, discovered)
    session = {"active_conversation_id": scope["conversation_id"],
               "archived_swarms": [item[0] for item in discovered]}
    swarm_id = args.get("swarm_id")
    if swarm_id and any(item[0]["swarm_id"] == swarm_id for item in discovered):
        # The model or the user asked for this swarm by name, such as when inspecting a past one.
        return discovered, session
    matched = None
    if scope["mode"] != "new_session" and scope["conversation_id"]:
        matched = swarm_bridge.swarm_for_conversation(discovered, scope["conversation_id"])
    # A guess from disk may still name the previous conversation, so it only vouches for a running swarm.
    if matched and (scope["authoritative"] or matched[0]["active"]):
        return [matched], session
    return [], session


def swarm_detail_snapshot(args, discovered, meta=None):
    scoped, session = scope_swarms(args, meta, discovered)
    swarm_id = args.get("swarm_id")
    if not scoped or (swarm_id and not any(item[0]["swarm_id"] == swarm_id for item in scoped)):
        catalog = {task["task_id"]: task for task in load_managed_task_summaries(list_task_metadata())}
        discovered = swarm_bridge.discover_swarms(task_summaries=catalog.values())
        scoped, session = scope_swarms(args, meta, discovered)
        load_summary = catalog.get
    else:
        # Native detail only opens metadata for tasks referenced on this board.
        try:
            catalog = {path.name: path for path in TASKS_ROOT.iterdir() if path.is_dir()}
        except OSError:
            catalog = {}

        def load_summary(task_id):
            path = catalog[task_id]
            meta = read_json_safe(path / "meta.json")
            if not meta:
                return None
            return managed_task_summary(task_id, meta, task_is_alive(meta, path))

    result = {"server_time": utc_now_iso(), "tasks": [], "selected_task": None,
              "accounts": get_accounts_snapshot(load_cached_quota()), **session,
              **monitor_swarm(args, scoped, catalog, load_summary, telemetry.external_feedback(STATE_ROOT))}
    content = "Cygnus · Swarm session"
    detail = result.pop("swarm_member_detail")
    fit_swarm_budget(result, content, include_detail=detail is not None)
    if detail is not None:
        fit_detail_budget(result, detail, content)
    result["swarm_member_detail"] = detail
    return result, content


def handle_cygnus_status(args: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
    task_id_raw = args.get("task_id")
    if task_id_raw:
        task_id = sanitize_task_id(str(task_id_raw))
        task_dir = TASKS_ROOT / task_id
        meta = read_json_safe(task_dir / "meta.json")
        if not meta:
            return {"error": f"Task not found: {task_id}"}, True

        summary = build_task_summary(meta, task_is_alive(meta, task_dir), task_dir)
        recent_events = [entry["text"] for entry in summary["recent_activities"][-8:]]
        if "recent_activities" not in meta:
            # Pre-v1.1 tasks only stored their activity in the event log.
            events_file = meta.get("current_events_file")
            if events_file and Path(events_file).is_file():
                for line in Path(events_file).read_text(encoding="utf-8", errors="replace").splitlines()[-30:]:
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    activity = summarize_event(event) if isinstance(event, dict) else None
                    if activity:
                        recent_events.append(activity[1])

        stderr_tail = ""
        err_file = meta.get("current_stderr_file")
        if err_file and Path(err_file).is_file():
            stderr_tail = "\n".join(Path(err_file).read_text(encoding="utf-8", errors="replace").splitlines()[-15:])
        return {**summary, "recent_events": recent_events[-8:], "stderr_tail": stderr_tail}, False

    limit = task_limit(args)
    tasks = list_task_metadata()
    tasks.sort(key=lambda item: str(item[1].get("updated_at") or ""), reverse=True)
    summaries = [build_task_summary(meta, alive, task_dir) for task_dir, meta, alive in tasks[:limit]]
    return {"tasks": summaries, "total": len(tasks)}, False


def get_accounts_snapshot(quota, *, refresh=False):
    return account_onboarding.get_accounts_snapshot(quota, state_root=STATE_ROOT, refresh=refresh)


def handle_cygnus_accounts(args: Dict[str, Any]) -> Dict[str, Any]:
    action = args.get("action", "status")
    provider, account = args.get("provider"), args.get("account")
    if action not in ACCOUNT_ACTIONS:
        raise ValueError(f"action must be one of: {', '.join(ACCOUNT_ACTIONS)}")
    for key in ("account", "label"):
        if args.get(key) is not None and not isinstance(args[key], str):
            raise ValueError(f"{key} must be a string")

    if action == "add":
        target = account_onboarding.add_profile(provider, account, args.get("label"), STATE_ROOT)
        quota = load_cached_quota()
        accounts = get_accounts_snapshot(quota, refresh=True)
        return {"account_id": target, "added": next(item for item in accounts["items"] if item["id"] == target),
                "message": f"Added profile {target}. Sign in to activate it.", "accounts": accounts, "quota": quota}

    target = None
    if action not in ("status", "refresh") or "provider" in args:
        target = account_onboarding.resolve_account_id(provider, account, STATE_ROOT)
    if action in ("status", "refresh"):
        before = account_onboarding.load_accounts(STATE_ROOT / "accounts.json") or {}
        refresh = action == "refresh"
        quota = refresh_all_quotas(wait=True, fallback_on_error=True) if refresh else load_cached_quota()
        accounts = get_accounts_snapshot(quota, refresh=refresh)
        signed_out = {item["id"] for item in before.get("items", ()) if not item["logged_in"] and not item["is_primary"]}
        if refresh and any(item["id"] in signed_out and item["logged_in"] for item in accounts["items"]):
            # The poll above skipped profiles that only the account probe could tell had signed in.
            refresh_all_quotas()
        return {"accounts": accounts, "quota": quota}

    if action == "login":
        auth_mode = args.get("auth_mode") or "browser"
        if auth_mode == "api_key":
            # The key is handed straight to the CLI and never stored, logged, or returned by Cygnus.
            login = account_onboarding.login_with_api_key(target, args.get("api_key"), state_root=STATE_ROOT)
            if not login["launched"]:
                quota = load_cached_quota()
                return {**login, "accounts": get_accounts_snapshot(quota), "quota": quota}
            # Probe again so the snapshot in this reply already shows the account as connected.
            quota = refresh_all_quotas(wait=True, fallback_on_error=True, local_only=True)
            accounts = get_accounts_snapshot(quota, refresh=True)
            if bridge := COMPOSER_BRIDGE:
                bridge.broadcast_state()
            return {**login, "accounts": accounts, "quota": quota}
        login = account_onboarding.launch_login(target, state_root=STATE_ROOT, auth_mode=auth_mode)
        quota = load_cached_quota()
        return {**login, "accounts": get_accounts_snapshot(quota), "quota": quota}

    if action == "set_default":
        account_onboarding.set_default_profile(target, STATE_ROOT)
        merge_cached_quota()
        quota = load_cached_quota()
        result = {"account_id": target, "message": f"{target} is now the default account."}
        accounts = get_accounts_snapshot(quota)
    elif action == "remove":
        running = [path.name for path, meta, alive in list_task_metadata() if alive and meta.get("account_id") == target]
        if running:
            raise ValueError(f"Account {target} is running {', '.join(running)}. Wait for it or cancel it first.")
        account_onboarding.remove_profile(target, STATE_ROOT)
        merge_cached_quota(remove_ids=quota_sources.quota_ids(target))
        quota = load_cached_quota()
        result = {"account_id": target, "removed": True, "message": f"Removed profile {target}."}
        accounts = get_accounts_snapshot(quota, refresh=True)
    else:
        signed_out = account_onboarding.logout(target, state_root=STATE_ROOT)
        if signed_out:
            merge_cached_quota(remove_ids=quota_sources.quota_ids(target))
        quota = load_cached_quota()
        result = {"account_id": target, "logged_out": signed_out,
                  "message": f"Signed out of {target}." if signed_out else f"Could not sign out of {target}."}
        accounts = get_accounts_snapshot(quota, refresh=True)
    if bridge := COMPOSER_BRIDGE:
        bridge.broadcast_state()
    return {**result, "accounts": accounts, "quota": quota}


def handle_cygnus_monitor(args: Dict[str, Any], meta: Any = None) -> Tuple[Dict[str, Any], str]:
    global QUOTA_BOOTSTRAP_ATTEMPTED
    limit = task_limit(args)
    selected_id = telemetry.validate_session_id(args["task_id"]) if "task_id" in args else None
    if "replay_seq" in args:
        seq = args["replay_seq"]
        if type(seq) is not int or seq < 1:
            raise ValueError("replay_seq must be a positive integer")
        discovered = swarm_bridge.discover_swarms()
        if not any(item[0]["swarm_id"] == args.get("swarm_id") for item in discovered):
            discovered = swarm_bridge.discover_swarms(task_summaries=load_managed_task_summaries(list_task_metadata()))
        posts = swarm_bridge.replay_page(discovered, args.get("swarm_id"), seq, args.get("replay_before") is True)
        return {"replay_posts": posts, "accounts": get_accounts_snapshot(load_cached_quota())}, f"Swarm replay near post #{seq}"
    if limit == 0 and not selected_id and args.get("swarm_member") and args.get("include_detail"):
        return swarm_detail_snapshot(args, swarm_bridge.discover_swarms(), meta)
    tasks = list_task_metadata()
    discovered = swarm_bridge.discover_swarms(task_summaries=load_managed_task_summaries(tasks))
    scoped, session = scope_swarms(args, meta, discovered)
    records = telemetry.load_or_build_records(STATE_ROOT)
    by_task_id = {record["task_id"]: record for record in records}
    feedback = telemetry.external_feedback(STATE_ROOT)
    catalog = {meta.get("task_id", path.name): (path, meta, alive) for path, meta, alive in tasks}
    managed_claude_sessions = {
        session_id for _, meta, _ in tasks for entry in [meta, *(meta.get("rounds") or [])]
        if claude_runner.recorded_runner(entry) == "claude_code"
        and (session_id := nonempty_string(entry.get("session_id")))
    }
    # Synthetic coordinators are still ordinary Antigravity sessions in Analytics.
    native = [item for item in discovered if item[0].get("swarm_kind") != "cygnus"]
    external = external_sessions.discover_sessions(native, feedback, managed_claude_sessions=managed_claude_sessions,
                                                   state_root=STATE_ROOT)
    built = {}

    def sort_key(task_id):
        if task_id in external:
            summary, _ = external[task_id]
            return False, summary["alive"], swarm_bridge.timestamp(summary["updated_at"]) or 0, 0, task_id
        _, meta, alive = catalog[task_id]
        started_at = meta.get("round_started_at") or meta.get("created_at")
        sort_at = started_at if alive else last_round_finished_at(meta, by_task_id.get(task_id))
        if external and (alive or not sort_at):
            sort_at = meta.get("updated_at") or sort_at or started_at
        # Preserve the selected Codex row in Codex-only snapshots for existing callers.
        return (not external and task_id == selected_id, alive, swarm_bridge.timestamp(sort_at) or 0,
                swarm_bridge.timestamp(started_at) or 0, task_id)

    def load_summary(task_id):
        if task_id in external:
            return external[task_id][0]
        if task_id not in built:
            path, meta, alive = catalog[task_id]
            built[task_id] = build_task_summary(meta, alive, path, by_task_id.get(task_id))
        return built[task_id]

    task_ids = sorted([*catalog, *external], key=sort_key, reverse=True)
    summaries = [monitor_task_row(load_summary(task_id)) for task_id in task_ids[:limit]]
    selected = load_summary(selected_id) if selected_id in catalog or selected_id in external else None
    detail = None
    if selected and args.get("include_detail"):
        if selected_id in external:
            detail = external_sessions.build_detail(selected, external[selected_id][1])
        else:
            task_dir, meta, alive = catalog[selected_id]
            detail = build_task_detail(task_dir, meta, alive, selected, by_task_id.get(selected_id))

    quota = load_cached_quota()
    refresh = args.get("refresh_quota") is True
    with QUOTA_LOCK:
        bootstrap = not QUOTA_BOOTSTRAP_ATTEMPTED and len((quota or {}).get("providers", [])) < 2
        QUOTA_BOOTSTRAP_ATTEMPTED = True
    if refresh:
        quota = refresh_all_quotas(wait=True)
    elif bootstrap:
        refresh_all_quotas()

    external_summaries = [summary for summary, _ in external.values()]
    active_count = sum(alive for _, _, alive in tasks) + sum(summary["alive"] for summary in external_summaries)
    counts = dict.fromkeys(telemetry.PROVIDERS, 0)
    for _, meta, _ in tasks:
        counts[claude_runner.RUNNERS[claude_runner.recorded_runner(meta)]] += 1
    for summary in external_summaries:
        counts[summary["provider"]] += 1
    analytics_records = [record for record in (*records, *external_summaries)
                         if record.get("status") not in ("starting", "running")]
    result = {
        "server_time": utc_now_iso(),
        "active_count": active_count,
        "total": len(task_ids),
        "provider_counts": counts,
        "tasks": summaries,
        "selected_task": selected,
        "analytics": telemetry.compute_analytics(analytics_records),
        "quota": quota,
        "accounts": get_accounts_snapshot(quota),
        "settings": load_settings(),
        "telemetry_dir": str(STATE_ROOT),
        **session,
        **monitor_swarm(args, scoped, catalog, load_summary, feedback),
    }
    lines = [f"Cygnus: {active_count} active, {len(task_ids)} total"]
    visible = summaries + ([selected] if selected and selected_id not in task_ids[:limit] else [])
    for task in visible:
        elapsed = task["elapsed_seconds"]
        duration = f" {elapsed:g}s" if elapsed is not None else ""
        activity = task["current_activity"] or "—"
        lines.append(
            f"[{task['status']}] {task['task_id']} ({format_model_tag(task)}){duration} · {activity}"
        )
    content = "\n".join(lines)
    swarm_detail = result.pop("swarm_member_detail")
    fit_swarm_budget(result, content, include_detail=detail is not None or swarm_detail is not None)
    if detail is not None:
        fit_detail_budget(result, detail, content, share=2 if swarm_detail is not None else 1)
        result["task_detail"] = detail
    if swarm_detail is not None:
        fit_detail_budget(result, swarm_detail, content)
    result["swarm_member_detail"] = swarm_detail
    return result, content


def handle_cygnus_cancel(args: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
    task_id_raw = args.get("task_id")
    if not task_id_raw:
        raise ValueError("task_id is required")
    task_id = sanitize_task_id(str(task_id_raw))
    task_dir = TASKS_ROOT / task_id
    meta_path = task_dir / "meta.json"
    meta = read_json_safe(meta_path)

    with ACTIVE_LOCK:
        entry = ACTIVE_BY_TASK_ID.get(os.path.normcase(task_id))

    killed = False
    if entry is not None:
        entry["cancel_flag"].set()
        killed = terminate_process_group(entry["proc"])
    elif meta and meta.get("status") == "running" and pid_alive(meta.get("pid"), meta.get("windows_job")):
        pid = meta["pid"]
        killed = terminate_process_group(None, pid=pid, job_name=meta.get("windows_job"))
        if killed:
            with telemetry.transaction(STATE_ROOT):
                latest = read_json_safe(meta_path)
                if latest and latest.get("status") == "running" and latest.get("pid") == pid:
                    now = utc_now_iso()
                    elapsed = build_task_summary(latest, True, task_dir)["elapsed_seconds"]
                    latest.update(status="cancelled", pid=None, current_activity="cancelled",
                                  updated_at=now, finished_at=now, duration_seconds=elapsed)
                    latest.pop("windows_job", None)
                    latest["rounds"] = telemetry.reconstruct_task_record(task_dir, latest)["rounds"]
                    latest["rounds"][-1]["duration_estimated"] = elapsed is not None
                    telemetry.update_totals(latest, task_dir)
                    telemetry.write_meta(meta_path, latest)
                else:
                    latest = None
            if latest:
                try:
                    telemetry.upsert_task_record(STATE_ROOT, task_dir, latest)
                except OSError as exc:
                    log_err(f"Could not sync telemetry for {task_id}: {exc}")

    return {
        "task_id": task_id,
        "cancelled": killed,
        "message": "Terminated running local CLI process." if killed else "No active local CLI process found for this task_id.",
    }, False


def handle_cygnus_cleanup_worktree(args: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
    task_id_raw = args.get("task_id")
    if not task_id_raw:
        raise ValueError("task_id is required")
    task_id = sanitize_task_id(str(task_id_raw))
    task_dir = TASKS_ROOT / task_id
    meta_path = task_dir / "meta.json"
    meta = read_json_safe(meta_path)
    if not meta:
        return {"error": f"Task not found: {task_id}"}, True

    wt = meta.get("worktree") or {}
    if not wt.get("enabled"):
        return {"task_id": task_id, "cleaned": False, "message": "Task did not use a managed worktree."}, False

    repo_root = Path(wt["repo_root"])
    wt_path = Path(wt["path"])
    branch = wt.get("branch")
    force = bool(args.get("force", False))
    delete_branch = bool(args.get("delete_branch", False))

    messages: List[str] = []
    if wt_path.exists():
        git_args = ["worktree", "remove"]
        if force:
            git_args.append("--force")
        git_args.append(str(wt_path))
        rc, out, err = run_git(git_args, repo_root, timeout=60)
        if rc != 0:
            return {
                "task_id": task_id,
                "cleaned": False,
                "error": f"git worktree remove failed: {err or out}",
            }, True
        messages.append(f"Removed worktree {wt_path}")
    else:
        run_git(["worktree", "prune"], repo_root)
        messages.append("Worktree directory already absent; pruned stale git worktree metadata.")

    branch_deleted = False
    if delete_branch and branch:
        flag = "-D" if force else "-d"
        rc, out, err = run_git(["branch", flag, branch], repo_root)
        if rc == 0:
            branch_deleted = True
            messages.append(f"Deleted branch {branch}")
        else:
            messages.append(f"Branch {branch} not deleted: {err or out}")

    wt["cleaned_at"] = utc_now_iso()
    with telemetry.transaction(STATE_ROOT):
        latest = read_json_safe(meta_path) or meta
        latest.update(worktree=wt, updated_at=utc_now_iso())
        telemetry.write_meta(meta_path, latest)

    return {
        "task_id": task_id,
        "cleaned": True,
        "branch_deleted": branch_deleted,
        "messages": messages,
    }, False


FAST_MODE_INPUT = {
    "type": "boolean",
    "description": "Optional override to enable or disable Codex Fast mode (service_tier='fast') for this round. "
                   "Omit to use the Cygnus Fast mode setting.",
}

PROVIDER_INPUT = {
    "type": "string",
    "enum": ["auto", "claude_code", "codex", "agy_claude"],
    "default": "auto",
    "description": "CLI runner to execute the task. 'auto' picks between connected local Claude Code and Codex accounts "
                   "by model prefix, task domain, and remaining 5h/7d quota headroom, then falls back to 'agy_claude' "
                   "(Claude on the Antigravity CLI, which uses AGY 3P quota) when none has quota left.",
}

ACCOUNT_INPUT = {
    "type": "string",
    "description": "Optional account to run on: an account ID such as 'codex:team2', a profile name such as 'team2', "
                   "or 'default' with a provider. Omit to use the account with the most quota headroom.",
}

PERMISSION_MODE_INPUT = {
    "type": "string",
    "enum": list(PERMISSION_MODES),
    "description": (
        "Optional override for the local CLI permission policy for this round "
        "('full_access', 'approve_for_me', 'workspace_write', 'read_only'). "
        "Omit to use the Cygnus permission setting."
    ),
}

TOOL_DEFINITIONS: List[Dict[str, Any]] = [
    {
        "name": "cygnus_dispatch",
        "description": (
            "Dispatch a detailed implementation specification to a local Claude Code or Codex CLI subscription. "
            "Runs non-interactively with the configured Cygnus permission policy (full access by default). "
            "Local subscriptions use zero Antigravity AGY 3P generation quota. Claude on the Antigravity CLI runs "
            "only when requested or when no local account has quota left. "
            "Configured as an async background tool: after calling it, do NOT poll cygnus_status; "
            "either work on something else or stop your turn and wait for automatic wakeup."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "workdir": {
                    "type": "string",
                    "description": "Absolute path to the target project/working directory.",
                },
                "spec": {
                    "type": "string",
                    "description": "Complete, self-contained Markdown task specification. Provide either spec or spec_file.",
                },
                "spec_file": {
                    "type": "string",
                    "description": "Absolute path to an existing Markdown specification file. Provide either spec or spec_file.",
                },
                "title": {"type": "string", "description": "Optional concise human-readable title for this task."},
                "conversation_id": {"type": "string", "description": "Optional coordinator conversation ID."},
                "task_id": {
                    "type": "string",
                    "description": "Optional short unique slug (e.g. 'feat-auth-jwt'). Auto-generated if omitted.",
                },
                "use_worktree": {
                    "type": "boolean",
                    "default": False,
                    "description": "Run in an isolated managed Git worktree (branch cygnus/<task_id>). Required for parallel tasks on the same repository.",
                },
                "base_ref": {
                    "type": "string",
                    "default": "HEAD",
                    "description": "Git ref to branch from when use_worktree=true (default: HEAD).",
                },
                "model": {
                    "type": "string",
                    "description": "Optional model override for the local CLI. An explicit model can route an automatic dispatch.",
                },
                "reasoning_effort": {
                    "type": "string",
                    "description": "Optional reasoning effort override (e.g. 'medium', 'high', 'xhigh').",
                },
                "provider": PROVIDER_INPUT,
                "account": ACCOUNT_INPUT,
                "fast_mode": FAST_MODE_INPUT,
                "permission_mode": PERMISSION_MODE_INPUT,
                "extra_writable_dirs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional extra directories passed via --add-dir.",
                },
            },
            "required": ["workdir"],
        },
    },
    {
        "name": "cygnus_resume",
        "description": (
            "Resume a task with concrete review feedback on the CLI account that ran it. "
            "A saved task inherits its runner, account, session, model, and reasoning effort. If that account has no "
            "quota left, the round moves to another account for the same runner. A provider or account switch "
            "uses a session ID for that CLI if supplied or starts a new session in the task's worktree with context from the prior round. Runs asynchronously as a "
            "background tool; do NOT poll after calling."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "Task ID returned by an earlier cygnus_dispatch call (automatically resolves session_id and workdir).",
                },
                "conversation_id": {"type": "string", "description": "Optional coordinator conversation ID."},
                "session_id": {
                    "type": "string",
                    "description": "Explicit session ID for the selected local CLI. Required when task_id is omitted.",
                },
                "workdir": {
                    "type": "string",
                    "description": "Working directory (only needed if task_id is omitted).",
                },
                "feedback": {
                    "type": "string",
                    "description": "Concrete review feedback, failing test output, and exact fixes required. Provide either feedback or feedback_file.",
                },
                "feedback_file": {
                    "type": "string",
                    "description": "Path to a Markdown feedback file. Provide either feedback or feedback_file.",
                },
                "model": {
                    "type": "string",
                    "description": "Override the model for this round. Omit to inherit the previous round's "
                                   "recorded model when available, or use the CLI default otherwise.",
                },
                "reasoning_effort": {
                    "type": "string",
                    "description": "Override the reasoning effort for this round. Omit to inherit the "
                                   "previous round's recorded effort when available, or use the CLI default otherwise.",
                },
                "provider": PROVIDER_INPUT,
                "account": ACCOUNT_INPUT,
                "fast_mode": FAST_MODE_INPUT,
                "permission_mode": PERMISSION_MODE_INPUT,
            },
        },
    },
    {
        "name": "cygnus_feedback",
        "description": (
            "Record effectiveness feedback (rating 1–5, verdict, tags, notes) for Codex, Claude Code, "
            "or Antigravity sessions. Managed local CLI rounds also support recording the user's first follow-up prompt."
        ),
        "_meta": {"ui": {"visibility": ["model", "app"]}},
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "rating": {"type": "integer", "minimum": 1, "maximum": 5},
                "verdict": {"type": "string", "enum": list(telemetry.VERDICTS)},
                "tags": {"type": "array", "items": {"type": "string"}},
                "notes": {"type": "string"},
                "user_first_prompt": {"type": "string"},
                "round": {"type": "integer", "minimum": 1},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "cygnus_status",
        "description": (
            "Non-blocking inspection of a local Claude Code or Codex CLI subscription task, or list of recent tasks. "
            "Use ONLY when the user explicitly asks for progress or for post-mortem debugging—never poll in a loop."
        ),
        "_meta": {"ui": {"visibility": ["model", "app"]}},
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "Specific task_id to inspect. Omit to list recent tasks.",
                },
                "limit": {
                    "type": "integer",
                    "default": 20,
                    "description": "Maximum number of recent tasks to return when task_id is omitted.",
                },
            },
        },
    },
    {
        "name": "cygnus_cancel",
        "description": "Terminate a currently running local Claude Code or Codex CLI subscription task immediately.",
        "_meta": {"ui": {"visibility": ["model", "app"]}},
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "The running task_id to terminate.",
                }
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "cygnus_cleanup_worktree",
        "description": (
            "Remove a managed Git worktree created with use_worktree=true after Gemini has verified "
            "and merged (or discarded) its branch."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "The task_id whose managed worktree should be removed.",
                },
                "delete_branch": {
                    "type": "boolean",
                    "default": False,
                    "description": "Also delete the branch recorded for the managed worktree.",
                },
                "force": {
                    "type": "boolean",
                    "default": False,
                    "description": "Force removal even with uncommitted changes or unmerged branch.",
                },
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "cygnus_accounts",
        "description": (
            "Check CLI account sign-in status, refresh account and quota data, launch browser or device sign-in, "
            "sign Codex in with an API key, sign out, and add, remove, or choose the default among isolated account profiles."
        ),
        "_meta": {"ui": {"visibility": ["model", "app"]}},
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": list(ACCOUNT_ACTIONS), "default": "status"},
                "provider": {"type": "string", "enum": list(account_onboarding.ACCOUNT_IDS)},
                "account": {"type": "string",
                            "description": "Profile name such as 'team2', 'default', or an account ID such as 'codex:team2'."},
                "label": {"type": "string", "description": "Optional display name for a new profile."},
                "auth_mode": {"type": "string", "enum": list(account_onboarding.AUTH_MODES), "default": "browser",
                              "description": "Use device_auth to sign in on an SSH or headless host."},
                "api_key": {"type": "string",
                            "description": "API key for Codex CLI when action='login' and auth_mode='api_key'."},
            },
        },
    },
    {
        "name": "cygnus_monitor",
        "title": "Cygnus",
        "icons": SERVER_ICONS,
        "description": (
            "Open the live Cygnus monitor panel (side pane or full page in Antigravity App) "
            "or return tasks, session detail, and analytics across Codex, Claude Code, and Antigravity "
            "Claude and Gemini, together with native Antigravity swarms."
        ),
        "_meta": {
            "ui": {"resourceUri": MONITOR_URI, "visibility": ["model", "app"]},
            "com.google.antigravity/ui": {
                "icon": LOGO_DATA_URI,
                "entrypoints": [
                    {"type": "aux_pane", "title": "Cygnus", "icon": LOGO_DATA_URI},
                    {"type": "global", "title": "Cygnus", "icon": LOGO_DATA_URI},
                ],
            },
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "limit": {"type": "integer", "minimum": 0, "default": 20},
                "include_detail": {"type": "boolean", "default": False},
                "refresh_quota": {"type": "boolean", "default": False},
                "view": {"type": "string", "enum": ["swarm", "tasks", "analytics"]},
                "swarm_id": {"type": "string"},
                "swarm_member": {"type": "string"},
                "surface": {"type": "string", "enum": ["conversation", "global"],
                            "description": "conversation limits the Swarm view to the current session's swarm."},
                "conversation_id": {"type": "string"},
                "replay_seq": {"type": "integer", "minimum": 1, "description": "Read a replay window around this board sequence in swarm_id."},
                "replay_before": {"type": "boolean", "description": "Seek backward when replay_seq falls between posts."},
            },
        },
    },
]


def dispatch_tool_call(req_id: Any, params: Dict[str, Any], progress_token: Any = None) -> None:
    tool_name = params.get("name")
    arguments = params.get("arguments") or {}
    if not isinstance(arguments, dict):
        send_error(req_id, -32602, "Tool arguments must be a JSON object")
        return

    try:
        structured = None
        content_text = None
        if tool_name == "cygnus_dispatch":
            payload, is_err = handle_cygnus_dispatch(req_id, arguments, progress_token, meta=params.get("_meta"))
        elif tool_name == "cygnus_resume":
            payload, is_err = handle_cygnus_resume(req_id, arguments, progress_token, meta=params.get("_meta"))
        elif tool_name == "cygnus_feedback":
            payload, is_err = handle_cygnus_feedback(arguments)
            if not is_err:
                structured = payload
        elif tool_name == "cygnus_status":
            payload, is_err = handle_cygnus_status(arguments)
            if not is_err:
                structured = payload
        elif tool_name == "cygnus_cancel":
            payload, is_err = handle_cygnus_cancel(arguments)
        elif tool_name == "cygnus_cleanup_worktree":
            payload, is_err = handle_cygnus_cleanup_worktree(arguments)
        elif tool_name == "cygnus_accounts":
            payload = handle_cygnus_accounts(arguments)
            structured, is_err = payload, False
        elif tool_name == "cygnus_monitor":
            payload, content_text = handle_cygnus_monitor(arguments, meta=params.get("_meta"))
            structured, is_err = payload, False
        else:
            send_error(req_id, -32602, f"Unknown tool: {tool_name}")
            return

        if content_text is None:
            content_text = json.dumps(payload, ensure_ascii=False, indent=2)
        result = {"content": [{"type": "text", "text": content_text}], "isError": is_err}
        if structured is not None:
            result["structuredContent"] = structured
        send_result(req_id, result)
    except Exception as exc:
        log_err(f"Tool '{tool_name}' failed: {exc}")
        send_result(
            req_id,
            {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps({"error": str(exc)}, ensure_ascii=False, indent=2),
                    }
                ],
                "isError": True,
            },
        )


def read_monitor_html() -> str:
    try:
        html = MONITOR_HTML_PATH.read_text(encoding="utf-8")
        if html.strip():
            return html
    except (OSError, UnicodeError):
        pass
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Cygnus</title>'
        '</head><body><p>Install the Cygnus monitor HTML to open the live panel.</p></body></html>'
    )


def handle_message(msg: Dict[str, Any]) -> None:
    global CLIENT_LOG_LEVEL
    method = msg.get("method")
    req_id = msg.get("id")
    is_notification = "id" not in msg or req_id is None
    params = msg.get("params", {})
    if not isinstance(params, dict):
        if not is_notification:
            send_error(req_id, -32602, "Request params must be a JSON object")
        return

    if method == "initialize":
        if is_notification:
            return
        requested_protocol = params.get("protocolVersion")
        proto = requested_protocol if requested_protocol in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
        capabilities = {"tools": {"listChanged": False}, "resources": {"listChanged": False}, "logging": {}}
        client_capabilities = params.get("capabilities")
        extensions = client_capabilities.get("extensions") if isinstance(client_capabilities, dict) else None
        app_capability = extensions.get(MCP_APPS_EXTENSION) if isinstance(extensions, dict) else None
        mime_types = app_capability.get("mimeTypes") if isinstance(app_capability, dict) else None
        if isinstance(mime_types, list) and MONITOR_MIME in mime_types:
            capabilities["extensions"] = {MCP_APPS_EXTENSION: {}}
        send_result(
            req_id,
            {
                "protocolVersion": proto,
                "capabilities": capabilities,
                "serverInfo": {"name": SERVER_NAME, "title": "Cygnus", "version": SERVER_VERSION, "icons": SERVER_ICONS},
                "instructions": (
                    "Async MCP server for local Codex CLI (full permissions). "
                    "cygnus_dispatch and cygnus_resume run as Antigravity background tasks: "
                    "yield or handle other work until reactive wakeup. Call cygnus_status or "
                    "cygnus_monitor on user request."
                ),
            },
        )
        return

    if method == "notifications/initialized":
        return

    if method == "notifications/cancelled":
        cancel_id = params.get("requestId")
        with ACTIVE_LOCK:
            entry = ACTIVE_BY_REQ_ID.get(cancel_id)
        if entry is not None:
            log_err(f"Cancellation received for requestId={cancel_id} (task={entry['task_id']})")
            entry["cancel_flag"].set()
            terminate_process_group(entry["proc"])
        return

    if method == "ping":
        if not is_notification:
            send_result(req_id, {})
        return

    if method == "tools/list":
        if not is_notification:
            send_result(req_id, {"tools": TOOL_DEFINITIONS})
        return

    if method == "logging/setLevel":
        if not is_notification:
            level = params.get("level")
            if level not in LOG_LEVELS:
                send_error(req_id, -32602, "Invalid logging level")
            else:
                with LOG_LEVEL_LOCK:
                    CLIENT_LOG_LEVEL = level
                send_result(req_id, {})
        return

    if method == "resources/list":
        if not is_notification:
            send_result(req_id, {"resources": [{
                "uri": MONITOR_URI,
                "name": "cygnus_studio",
                "title": "Cygnus Studio",
                "description": "Live swarm and task monitor with local plan usage, activity, and analytics.",
                "mimeType": MONITOR_MIME,
                "icons": SERVER_ICONS,
            }]})
        return

    if method == "resources/read":
        if not is_notification:
            if params.get("uri") != MONITOR_URI:
                send_error(req_id, -32002, "Resource not found")
            else:
                send_result(req_id, {"contents": [{
                    "uri": MONITOR_URI,
                    "mimeType": MONITOR_MIME,
                    "text": read_monitor_html(),
                    "_meta": {"ui": {"prefersBorder": False}},
                }]})
        return

    if method == "tools/call":
        if is_notification:
            return
        metadata = params.get("_meta")
        progress_token = metadata.get("progressToken") if isinstance(metadata, dict) else None
        if progress_token is not None and type(progress_token) not in (str, int):
            send_error(req_id, -32602, "progressToken must be a string or integer")
            return
        t = threading.Thread(
            target=dispatch_tool_call,
            args=(req_id, params, progress_token),
            daemon=True,
        )
        t.start()
        return

    if not is_notification:
        send_error(req_id, -32601, f"Method not found: {method}")


def cleanup_all_active() -> None:
    with ACTIVE_LOCK:
        entries = list(ACTIVE_BY_REQ_ID.values())
    for entry in entries:
        entry["cancel_flag"].set()
        terminate_process_group(entry["proc"])


def main() -> int:
    global COMPOSER_BRIDGE
    configure_stdio()
    TASKS_ROOT.mkdir(parents=True, exist_ok=True)
    WORKTREES_ROOT.mkdir(parents=True, exist_ok=True)

    def _on_signal(signum: int, _frame: Any) -> None:
        log_err(f"Received signal {signum}, shutting down active Codex workers.")
        sys.exit(0)

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    try:
        if "1" not in (os.environ.get("CYGNUS_DISABLE_COMPOSER_UI"),
                       os.environ.get("CODEX_CASTOR_DISABLE_COMPOSER_UI")):
            COMPOSER_BRIDGE = ComposerBridge(
                get_state=composer_state,
                refresh_quota=refresh_composer_quota,
                set_fast_mode=lambda enabled: save_settings({"fast_mode": enabled}),
                set_permission_mode=set_composer_permission_mode,
                log=log_err,
            )
            COMPOSER_BRIDGE.start()
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                send_error(None, -32700, f"Parse error: {exc}")
                continue
            if isinstance(msg, dict):
                handle_message(msg)
    finally:
        if COMPOSER_BRIDGE is not None:
            bridge, COMPOSER_BRIDGE = COMPOSER_BRIDGE, None
            bridge.stop()
        cleanup_all_active()
        stop_quota_refresh()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
