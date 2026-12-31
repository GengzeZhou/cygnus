"""Collect and normalize local plan limits through the providers' CLI commands."""

from __future__ import annotations

import datetime
import json
import math
import re
import shutil
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Optional

from cygnus_platform import WINDOWS, build_env, executable_path

PROVIDERS = {
    "claude_code": ("claude", "Claude", "Claude Code"),
    "codex": ("codex", "Codex", "Codex CLI"),
    "gemini": ("gemini", "Gemini", "Antigravity"),
    "agy_claude": ("claude", "AGY 3P", "Antigravity · Claude & GPT"),
}
PROFILE_SOURCES = {
    "claude_code": "Claude Code", "codex": "Codex CLI",
    "gemini": "Antigravity · Gemini", "agy_claude": "Antigravity · Claude & GPT",
}
PROFILE_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
STALE_AFTER = 3600
QUOTA_TIMEOUT = 10.0
DURATIONS = {"5h": 300, "7d": 10080}


def utc_now_iso():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def nonempty_string(value):
    return (value.strip() or None) if isinstance(value, str) else None


def is_number(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))


def parse_reset_epoch(value):
    if is_number(value):
        return int(value)
    if isinstance(value, str):
        try:
            date = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
            if date.tzinfo is None:
                date = date.replace(tzinfo=datetime.timezone.utc)
            return int(date.timestamp())
        except (ValueError, OverflowError, OSError):
            pass
    return None


def window_order(window):
    return window["window_duration_mins"] or math.inf


def make_window(slot, label, used, resets_at=None, *, scope_label=None):
    used = max(0, min(100, used))
    return {
        "slot": slot,
        "label": scope_label or label,
        "used_percent": used,
        "remaining_percent": round(100 - used, 1),
        "window_duration_mins": DURATIONS[label],
        "resets_at": parse_reset_epoch(resets_at),
    }


def make_provider(provider_id, windows, updated_at, *, plan_type=None):
    provider, label, source = PROVIDERS[provider_id]
    return {
        "id": provider_id, "provider": provider, "label": label, "source": source,
        "plan_type": plan_type, "updated_at": updated_at, "windows": windows,
    }


def profile_provider(entry, account):
    """Attribute a reading to a secondary profile."""
    name = account.get("display_name") or account["profile"]
    provider_id = entry["id"]
    return {
        **entry, "id": f"{provider_id}:{account['profile']}", "base_provider": account["base_provider"],
        "account_id": account["id"], "label": f"{PROVIDERS[provider_id][1]} · {name}",
        "source": f"{PROFILE_SOURCES[provider_id]} · {account.get('account_label') or name}",
    }


def quota_ids(account_id):
    """List the quota entries that belong to an account."""
    base, separator, profile = account_id.partition(":")
    return [name + separator + profile for name in (("gemini", "agy_claude") if base == "antigravity" else (base,))]


def provider_order(provider_id):
    """Return a sort key for a primary or profile entry, or None for an unknown ID."""
    base, separator, profile = provider_id.partition(":") if isinstance(provider_id, str) else ("", "", "")
    if base not in PROVIDERS or (separator and not PROFILE_ID.fullmatch(profile)):
        return None
    return list(PROVIDERS).index(base), profile


def format_quota_window_label(duration_mins: Optional[int], slot: str) -> str:
    if type(duration_mins) is not int or duration_mins <= 0:
        return slot
    if duration_mins % 1440 == 0:
        return f"{duration_mins // 1440}d"
    if duration_mins % 60 == 0:
        return f"{duration_mins // 60}h"
    return f"{duration_mins}m"


def normalize_quota_payload(payload: Any, *, updated_at: Optional[str] = None) -> Optional[Dict[str, Any]]:
    if not isinstance(payload, dict):
        return None

    def extract_windows(bucket: Any) -> List[Dict[str, Any]]:
        windows = []
        if not isinstance(bucket, dict):
            return windows
        for slot in ("primary", "secondary"):
            window = bucket.get(slot)
            if not isinstance(window, dict) or not is_number(window.get("usedPercent")):
                continue
            used = max(0, min(100, window["usedPercent"]))
            remaining = round(100.0 - used, 1)
            duration_mins = window.get("windowDurationMins")
            if type(duration_mins) is not int or duration_mins <= 0:
                duration_mins = None
            resets_at = window.get("resetsAt")
            windows.append({
                "slot": slot,
                "label": format_quota_window_label(duration_mins, slot),
                "used_percent": int(used) if used == int(used) else used,
                "remaining_percent": int(remaining) if remaining == int(remaining) else remaining,
                "window_duration_mins": duration_mins,
                "resets_at": parse_reset_epoch(resets_at),
            })
        return windows

    candidates = []
    by_limit_id = payload.get("rateLimitsByLimitId")
    if isinstance(by_limit_id, dict) and by_limit_id:
        candidates.append(("codex", by_limit_id.get("codex")))
        candidates.extend((limit_id, bucket) for limit_id, bucket in by_limit_id.items() if limit_id != "codex")
    candidates.append(("codex", payload.get("rateLimits")))
    for limit_id, bucket in candidates:
        windows = extract_windows(bucket)
        if windows:
            windows.sort(key=window_order)
            return {
                "updated_at": updated_at or utc_now_iso(),
                "limit_id": nonempty_string(bucket.get("limitId")) or limit_id,
                "plan_type": nonempty_string(bucket.get("planType")),
                "windows": windows,
            }
    return None


def codex_provider(quota):
    provider = make_provider("codex", quota["windows"], quota.get("updated_at"),
                             plan_type=quota.get("plan_type"))
    if quota.get("limit_id") not in (None, "codex"):
        provider["limit_id"] = quota["limit_id"]
    return provider


def decode_output(output):
    try:
        return json.loads(output)
    except ValueError:
        return None


def parse_claude_usage(output, *, updated_at=None):
    data = decode_output(output)
    items = data if isinstance(data, list) else [data]
    windows, scoped = {}, []
    text_fallback = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if isinstance(item.get("result"), str):
            text_fallback.append(item["result"])
        report = item.get("usage_report")
        rate_limits = report.get("rate_limits") if isinstance(report, dict) else None
        if not isinstance(rate_limits, dict):
            continue
        limits = rate_limits.get("limits")
        for limit in limits if isinstance(limits, list) else ():
            if not isinstance(limit, dict) or not is_number(limit.get("percent")):
                continue
            kind, percent, reset = limit.get("kind"), limit["percent"], limit.get("resets_at")
            if kind == "session":
                windows["5h"] = make_window("session", "5h", percent, reset)
            elif kind == "weekly_all":
                windows["7d"] = make_window("weekly", "7d", percent, reset)
            elif kind == "weekly_scoped":
                scope = limit.get("scope")
                model = scope.get("model") if isinstance(scope, dict) else None
                name = nonempty_string(model.get("display_name")) if isinstance(model, dict) else None
                scoped.append(make_window(kind, "7d", percent, reset, scope_label=f"7d {name or 'model'}"))
        break
    else:
        text = "\n".join(text_fallback) or output
        for slot, label, caption in (
            ("session", "5h", r"Current session"),
            ("weekly", "7d", r"Current week(?:\s*\(all models\))?"),
        ):
            match = re.search(caption + r":\s*(\d+(?:\.\d+)?)%\s*used", text, re.IGNORECASE)
            if match:
                windows[label] = make_window(slot, label, float(match[1]))

    if not windows and not scoped:
        return None
    provider = make_provider("claude_code", sorted(windows.values(), key=window_order),
                             updated_at or utc_now_iso(), plan_type="subscription")
    if scoped:
        provider["scoped_windows"] = scoped
    return provider


def agy_window_label(value):
    if not isinstance(value, str):
        return None
    value = value.strip().lower()
    if value in ("5h", "5 hours", "5-hour", "five-hour"):
        return "5h"
    if value in ("weekly", "7d", "7 days", "7-day"):
        return "7d"
    return None


def parse_agy_usage(output, *, updated_at=None):
    data = decode_output(output)
    command = data.get("command") if isinstance(data, dict) else None
    details = command.get("data") if isinstance(command, dict) else None
    groups = details.get("groups") if isinstance(details, dict) else None
    by_provider = {"gemini": {}, "agy_claude": {}}

    def add(name, bucket_id, label, remaining, reset):
        if not label:
            return
        provider_id = "gemini" if "gemini" in name.lower() or bucket_id.startswith("gemini-") else "agy_claude"
        by_provider[provider_id][label] = make_window(label, label, 100 - remaining, reset)

    if isinstance(groups, list):
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("buckets"), list):
                continue
            name = nonempty_string(group.get("name")) or ""
            for bucket in group["buckets"]:
                if not isinstance(bucket, dict):
                    continue
                remaining = bucket.get("remaining_fraction")
                if not is_number(remaining):
                    if bucket.get("exhausted") is not True and bucket.get("status") != "exhausted":
                        continue
                    remaining = 0
                bucket_id = nonempty_string(bucket.get("id")) or ""
                add(name, bucket_id, agy_window_label(bucket.get("window")),
                    round(max(0, min(1, remaining)) * 100), bucket.get("reset_time"))
    else:
        text = data.get("response") if isinstance(data, dict) else output
        for line in text.splitlines() if isinstance(text, str) else ():
            match = re.fullmatch(r"([^\t]+)\t([^\t]+)\t(\d+(?:\.\d+)?)%\t(\S+)", line.strip())
            if match:
                group, label, percent, reset = match.groups()
                add(group, "", agy_window_label(label), round(max(0, min(100, float(percent)))), reset)

    now = updated_at or utc_now_iso()
    return [make_provider(provider_id, sorted(windows.values(), key=window_order), now)
            for provider_id, windows in by_provider.items() if windows]


def find_usage_cli(override, names, paths, env):
    if resolved := executable_path(env.get(override)):
        return resolved
    for name in names:
        if WINDOWS:
            name += ".exe"
        if resolved := executable_path(shutil.which(name, path=env.get("PATH"))):
            return resolved
    for path in paths:
        if resolved := executable_path(str(path)):
            return resolved
    return None


def usage_output(binary, args, env, timeout):
    completed = subprocess.run(
        [binary, *args], stdin=subprocess.DEVNULL, cwd=tempfile.gettempdir(), timeout=timeout,
        env=env, capture_output=True, encoding="utf-8", errors="replace", check=True,
    )
    return completed.stdout


def query_claude_quota(timeout=QUOTA_TIMEOUT, env=None):
    env = dict(env) if env is not None else build_env()
    binary = find_usage_cli("CLAUDE_BIN", ("claude",), (
        Path.home() / ".local/bin/claude", "/opt/homebrew/bin/claude", "/usr/local/bin/claude",
    ), env)
    if not binary:
        return []
    env.pop("CLAUDECODE", None)
    env.pop("CLAUDE_CODE_ENTRYPOINT", None)
    output = usage_output(binary, [
        "-p", "/usage", "--no-session-persistence", "--strict-mcp-config", "--mcp-config",
        '{"mcpServers":{}}', "--output-format", "json",
    ], env, timeout)
    provider = parse_claude_usage(output)
    return [provider] if provider else []


def query_agy_quota(timeout=QUOTA_TIMEOUT, env=None):
    env = env if env is not None else build_env()
    home = Path.home()
    binary = find_usage_cli("AGY_BIN", ("agy", "antigravity") if WINDOWS else ("agy",), (
        "/opt/homebrew/bin/agy", "/usr/local/bin/agy", home / ".local/bin/agy",
        home / ".gemini/antigravity/bin/agy", home / ".gemini/antigravity-cli/bin/agy",
        *((home / ".gemini" / directory / "bin" / "antigravity"
           for directory in ("antigravity", "antigravity-cli")) if WINDOWS else ()),
    ), env)
    if not binary:
        return []
    output = usage_output(binary, ["-p", "/usage", "--output-format", "json", "--print-timeout", "8s"], env, timeout)
    return parse_agy_usage(output)


def collect_quotas(query_codex, timeout, log_error, *, local_only=False, profiles=(), env_for=None):
    """Query the primary accounts and any secondary profiles in parallel."""
    def codex(**options):
        quota = query_codex(timeout=timeout, **options)
        return [codex_provider(quota)] if quota else []

    def profile(account):
        env = env_for(account["id"])
        if account["base_provider"] == "codex":
            entries = codex(env=env)
        elif account["base_provider"] == "claude_code":
            entries = query_claude_quota(timeout, env=env)
        else:
            entries = query_agy_quota(timeout, env=env)
        return [profile_provider(entry, account) for entry in entries]

    profiles = [account for account in profiles if not local_only or account["base_provider"] != "antigravity"]
    names = {"claude_code": "Claude Code", "codex": "Codex", "antigravity": "Antigravity"}
    with ThreadPoolExecutor(max_workers=3 + len(profiles), thread_name_prefix="cygnus-quota") as executor:
        pending = {
            executor.submit(codex): "Codex",
            executor.submit(query_claude_quota, timeout): "Claude Code",
        }
        if not local_only:
            pending[executor.submit(query_agy_quota, timeout)] = "Antigravity"
        for account in profiles:
            pending[executor.submit(profile, account)] = f"{names[account['base_provider']]} ({account['id']})"
        fresh = []
        for future in as_completed(pending):
            try:
                fresh.extend(future.result())
            except Exception as exc:
                # CLI errors can contain account details. Keep provider failures independent.
                log_error(f"Could not refresh {pending[future]} quota: {type(exc).__name__}")
    return fresh


def merge_quotas(cached, fresh=(), *, now=None, remove_ids=(), default_codex="codex"):
    """Upgrade Codex-only caches while retaining per-account readings and timestamps.

    The top-level fields describe the default Codex account.
    """
    cached = cached or {}
    previous = cached.get("providers")
    if not isinstance(previous, list):
        previous = [codex_provider(cached)] if isinstance(cached.get("windows"), list) else []
    providers = {
        entry["id"]: dict(entry) for entry in [*previous, *fresh]
        if isinstance(entry, dict) and provider_order(entry.get("id")) is not None and entry["id"] not in remove_ids
        and any(isinstance(entry.get(key), list) and entry[key] for key in ("windows", "scoped_windows"))
    }
    if not providers:
        return None
    now = time.time() if now is None else now
    for provider in providers.values():
        updated = parse_reset_epoch(provider.get("updated_at"))
        if updated is not None and now - updated > STALE_AFTER:
            provider["stale"] = True
        else:
            provider.pop("stale", None)

    codex = providers.get(default_codex) or providers.get("codex", {})
    timestamps = [provider["updated_at"] for provider in providers.values() if provider.get("updated_at")]
    if cached.get("updated_at"):
        timestamps.append(cached["updated_at"])
    return {
        "updated_at": max(timestamps, key=lambda value: parse_reset_epoch(value) or 0, default=None),
        "providers": [providers[key] for key in sorted(providers, key=provider_order)],
        "limit_id": codex.get("limit_id", "codex"),
        "plan_type": codex.get("plan_type"),
        "windows": codex.get("windows", []),
    }
