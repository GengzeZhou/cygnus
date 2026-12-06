"""Discover local subscription accounts and launch the providers' sign-in flows."""

from __future__ import annotations

import os
import queue
import re
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import quota_sources
import telemetry
from quota_sources import nonempty_string, parse_reset_epoch, utc_now_iso
from cygnus_platform import WINDOWS, build_env, executable_path, find_codex

ACCOUNT_IDS = ("claude_code", "codex", "antigravity")
CACHE_TTL = 60
LOGIN_CAPTURE_TIMEOUT = 1.2
LOGIN_PIPE_TIMEOUT = 180
REFRESH_LOCK = threading.Lock()
LOGIN_ARGS = {
    "claude_code": ("auth", "login"),
    "codex": ("login",),
    "antigravity": ("acp", "--login"),
}
ACCOUNT_DETAILS = {
    "claude_code": (
        "claude", "Claude Code", "Anthropic Claude Pro / Max / Team CLI",
        "claude", "curl -fsSL https://claude.ai/install.sh | bash",
        "https://docs.anthropic.com/en/docs/claude-code",
        (("Check status", "claude auth status"), ("Long-lived token", "claude setup-token")),
    ),
    "codex": (
        "codex", "Codex CLI", "OpenAI ChatGPT Plus / Pro / API CLI",
        "codex", "npm install -g @openai/codex", "https://github.com/openai/codex",
        (("Device code sign-in", "codex login --device-auth"),
         ("API key sign-in", "printenv OPENAI_API_KEY | codex login --with-api-key")),
    ),
    "antigravity": (
        "gemini", "Antigravity (Gemini & Claude)", "Google AI Pro / Ultra / Workspace",
        "agy", "agy install", "https://antigravity.google/docs/getting-started",
        (("Check model quotas", 'agy -p "/usage"'),),
    ),
}
AUTH_ERROR = re.compile(
    r"\b(?:sign[\s-]*in(?:to)?|log[\s-]*in(?:to)?|unauthenticated|not authenticated|authentication required"
    r"|unauthori[sz]ed|invalid credentials)\b", re.I,
)
ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
LOGIN_URL = re.compile(r"""https://[^\s<>"'\x00-\x1f]+""")
DEVICE_CODE = re.compile(
    r"(?i:\b(?:device (?:auth )?code|one[ -]time code|verification code|user code)\b)"
    r"\s*(?:(?i:is)\s+)?(?:\([^\n)]*\)\s*)?[:=]?\s*"
    r"([A-Z0-9]{4,12}(?:-[A-Z0-9]{3,12})?)\b",
)


def find_account_binary(account_id, env):
    if account_id == "codex":
        return executable_path(env.get("CODEX_BIN")) or find_codex(env.get("PATH"))
    home = Path.home()
    if account_id == "claude_code":
        return quota_sources.find_usage_cli("CLAUDE_BIN", ("claude",), (
            home / ".local/bin/claude", "/opt/homebrew/bin/claude", "/usr/local/bin/claude",
        ), env)
    agy_dirs = (home / ".gemini/antigravity/bin", home / ".gemini/antigravity-cli/bin")
    return quota_sources.find_usage_cli("AGY_BIN", ("agy", "antigravity") if WINDOWS else ("agy",), (
        "/opt/homebrew/bin/agy", "/usr/local/bin/agy", home / ".local/bin/agy",
        *(path / "agy" for path in agy_dirs),
        *((path / "antigravity" for path in agy_dirs) if WINDOWS else ()),
    ), env)


def account_item(account_id, binary):
    provider, label, subtitle, cli, install, docs, alternatives = ACCOUNT_DETAILS[account_id]
    if WINDOWS:
        if account_id == "claude_code":
            install = "irm https://claude.ai/install.ps1 | iex"
        elif account_id == "codex":
            alternatives = (alternatives[0], ("API key sign-in", "$env:OPENAI_API_KEY | codex login --with-api-key"))
    return {
        "id": account_id,
        "provider": provider,
        "label": label,
        "subtitle": subtitle,
        "installed": bool(binary),
        "binary_path": binary,
        "version": None,
        "logged_in": False,
        "status": "signed_out" if binary else "missing_cli",
        "auth_method": None,
        "account_label": None,
        "org_name": None,
        "plan_type": None,
        "expires_at": None,
        "supports_browser_login": True,
        "install_command": install,
        "login_command": " ".join((cli, *LOGIN_ARGS[account_id])),
        "alt_commands": [{"label": name, "command": command} for name, command in alternatives],
        "docs_url": docs,
    }


def quota_entries(quota):
    providers = (quota or {}).get("providers", [])
    return {entry["id"]: entry for entry in providers if isinstance(entry, dict) and "id" in entry}


def has_fresh_windows(entry):
    updated = parse_reset_epoch(entry.get("updated_at"))
    return (
        not entry.get("stale") and updated is not None
        and time.time() - updated <= quota_sources.STALE_AFTER
        and bool(entry.get("windows") or entry.get("scoped_windows"))
    )


def run_probe(binary, args, env, timeout):
    try:
        return subprocess.run(
            [binary, *args], env=env, timeout=timeout, cwd=tempfile.gettempdir(),
            stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", errors="replace",
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def probe_claude(item, quota, env):
    result = run_probe(item["binary_path"], ("auth", "status", "--json"), env, 5.0)
    data = quota_sources.decode_output(result.stdout) if result else None
    data = data if isinstance(data, dict) else {}
    if isinstance(data.get("loggedIn"), bool):
        logged_in = bool(data["loggedIn"])
    else:
        logged_in = has_fresh_windows(quota)
    org = nonempty_string(data.get("orgName"))
    item.update(
        logged_in=logged_in, auth_method=nonempty_string(data.get("authMethod")),
        account_label=nonempty_string(data.get("email")) or org or ("Anthropic API" if logged_in else None),
        org_name=org, plan_type=nonempty_string(data.get("subscriptionType")) or nonempty_string(data.get("planTier")),
        expires_at=nonempty_string(data.get("loginExpiresAt")),
    )


def probe_codex(item, plan_type, env):
    result = run_probe(item["binary_path"], ("login", "status"), env, 5.0)
    output = (result.stdout + "\n" + result.stderr).lower() if result else ""
    logged_in = bool(result and result.returncode == 0 and "not logged in" not in output and "logged in" in output)
    method = "api_key" if "api key" in output else "chatgpt" if logged_in else None
    label = None
    if logged_in:
        label = "API Key" if method == "api_key" else f"ChatGPT ({plan_type})" if plan_type else "ChatGPT subscription"
    item.update(logged_in=logged_in, auth_method=method, account_label=label, plan_type=plan_type)


def agy_models_available(result):
    if not result or result.returncode:
        return False
    stdout = ANSI_ESCAPE.sub("", result.stdout).strip()
    stderr = ANSI_ESCAPE.sub("", result.stderr)
    if not stdout or AUTH_ERROR.search(stdout + "\n" + stderr) or stdout.lower().startswith("usage:"):
        return False
    data = quota_sources.decode_output(stdout)
    if isinstance(data, dict):
        return data.get("status") == "SUCCESS" or bool(data.get("models"))
    return bool(data) if isinstance(data, list) else True


def probe_antigravity(item, entries, env, refresh):
    logged_in = any(has_fresh_windows(entries.get(key, {})) for key in ("gemini", "agy_claude"))
    if refresh or not logged_in:
        logged_in = agy_models_available(run_probe(item["binary_path"], ("models",), env, 6.0))
    item.update(logged_in=logged_in, auth_method="google" if logged_in else None,
                account_label="Google Account" if logged_in else None)


def probe_account(item, quota, env, refresh):
    if not item["installed"]:
        return item
    account_id = item["id"]
    entries = quota_entries(quota)
    if account_id == "claude_code":
        env = {key: value for key, value in env.items() if key not in ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT")}
        probe_claude(item, entries.get(account_id, {}), env)
    elif account_id == "codex":
        plan = entries.get(account_id, {}).get("plan_type") or (quota or {}).get("plan_type")
        probe_codex(item, nonempty_string(plan), env)
    else:
        probe_antigravity(item, entries, env, refresh)
    version = run_probe(item["binary_path"], ("--version",), env, 4.0)
    if version and version.returncode == 0:
        output = (version.stdout.strip() or version.stderr.strip()).splitlines()
        item["version"] = output[0] if output else None
    if item["logged_in"]:
        item["status"] = "connected"
    return item


def make_snapshot(items):
    connected = sum(item["status"] == "connected" for item in items)
    return {"updated_at": utc_now_iso(), "connected_count": connected, "total_count": len(items),
            "needs_onboarding": connected == 0, "items": items}


def load_accounts(path):
    try:
        cached = telemetry.read_meta(path) or {}
    except OSError:
        return None
    items = cached.get("items")
    if (isinstance(items, list)
            and tuple(item.get("id") for item in items if isinstance(item, dict)) == ACCOUNT_IDS
            and len(items) == len(ACCOUNT_IDS)
            and parse_reset_epoch(cached.get("updated_at")) is not None
            and all(key in cached for key in ("connected_count", "total_count", "needs_onboarding"))):
        return cached
    return None


def discover_accounts():
    env = build_env()
    items = [account_item(account_id, find_account_binary(account_id, env)) for account_id in ACCOUNT_IDS]
    return env, items


def refresh_accounts(path, quota, *, discovery=None, refresh=False):
    env, items = discovery if discovery is not None else discover_accounts()
    with ThreadPoolExecutor(max_workers=3, thread_name_prefix="cygnus-account") as executor:
        pending = [executor.submit(probe_account, item, quota, env, refresh) for item in items]
        snapshot = make_snapshot([future.result() for future in pending])
    try:
        telemetry.write_meta(path, snapshot)
    except OSError:
        pass
    return snapshot


def cache_is_fresh(cached):
    return cached is not None and time.time() - parse_reset_epoch(cached["updated_at"]) <= CACHE_TTL


def get_local_accounts_snapshot(quota, state_root):
    """Resolve the local CLI accounts before routing, including on a cold start."""
    env = build_env()
    ids = ("claude_code", "codex")
    binaries = {account_id: find_account_binary(account_id, env) for account_id in ids}
    cached = load_accounts(state_root / "accounts.json")
    if cache_is_fresh(cached) and all(
        item["id"] not in binaries or item.get("binary_path") == binaries[item["id"]] for item in cached["items"]
    ):
        return cached

    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="cygnus-local-account") as executor:
        items = executor.map(lambda account_id: probe_account(account_item(account_id, binaries[account_id]),
                                                              quota, env, False), ids)
        return make_snapshot(list(items))


def get_accounts_snapshot(quota, *, state_root=None, refresh=False):
    path = (state_root if state_root is not None else telemetry.default_state_root()) / "accounts.json"
    if refresh:
        with REFRESH_LOCK:
            return refresh_accounts(path, quota, refresh=True)

    cached = load_accounts(path)
    if cache_is_fresh(cached):
        return cached

    # A cold snapshot can show CLI availability while authentication checks run.
    snapshot = cached
    discovery = None
    if snapshot is None:
        discovery = discover_accounts()
        _, items = discovery
        snapshot = make_snapshot([item.copy() for item in items])

    def background_refresh():
        try:
            if not cache_is_fresh(load_accounts(path)):
                refresh_accounts(path, quota, discovery=discovery)
        finally:
            REFRESH_LOCK.release()

    if REFRESH_LOCK.acquire(blocking=False):
        try:
            threading.Thread(target=background_refresh, name="cygnus-accounts", daemon=True).start()
        except RuntimeError:
            REFRESH_LOCK.release()
    return snapshot


def read_login_output(stream, chunks, capture, stop_reading):
    fd = stream.fileno()
    if WINDOWS:
        import msvcrt
        from windows_process import pipe_bytes_available

        handle = msvcrt.get_osfhandle(fd)

        def available():
            return min(4096, pipe_bytes_available(handle))
    else:
        import select

        poller = select.poll()
        poller.register(fd, select.POLLIN)

        def available():
            return 4096 if poller.poll(0) else 0

    def publish(chunk):
        if capture.is_set():
            try:
                chunks.put_nowait(chunk)
            except queue.Full:
                pass

    try:
        with stream:
            while True:
                size = available()
                if size:
                    chunk = os.read(fd, size)
                    if not chunk:
                        break
                    publish(chunk)
                if stop_reading.is_set():
                    # One final read above can pick up output written as the CLI exited.
                    break
                if not size:
                    stop_reading.wait(0.05)
    except OSError:
        pass
    finally:
        publish(b"")


def reap_login(proc, stop_reading):
    try:
        proc.wait(timeout=LOGIN_PIPE_TIMEOUT)
    except subprocess.TimeoutExpired:
        # Close the capture pipe but allow the detached CLI to finish OAuth.
        stop_reading.set()
        proc.wait()
    finally:
        stop_reading.set()


def launch_login(account_id):
    env = build_env()
    binary = find_account_binary(account_id, env)
    item = account_item(account_id, binary)
    if not binary:
        return {"launched": False, "message": "CLI is not installed yet. Run the install command first.",
                "command": item["install_command"]}
    if account_id == "claude_code":
        env.pop("CLAUDECODE", None)
        env.pop("CLAUDE_CODE_ENTRYPOINT", None)
    detached = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if WINDOWS else {"start_new_session": True}
    try:
        proc = subprocess.Popen(
            [binary, *LOGIN_ARGS[account_id]], env=env, cwd=tempfile.gettempdir(),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0, **detached,
        )
    except OSError:
        return {"launched": False, "message": "Could not start browser sign-in. Run the login command in a terminal.",
                "command": item["login_command"]}

    chunks = queue.Queue(maxsize=16)
    capture = threading.Event()
    capture.set()
    stop_reading = threading.Event()
    threading.Thread(target=read_login_output, args=(proc.stdout, chunks, capture, stop_reading), daemon=True).start()
    threading.Thread(target=reap_login, args=(proc, stop_reading), daemon=True).start()
    deadline = time.monotonic() + LOGIN_CAPTURE_TIMEOUT
    output = bytearray()
    try:
        while len(output) < 65536:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            chunk = chunks.get(timeout=remaining)
            if not chunk:
                break
            output.extend(chunk)
    except queue.Empty:
        pass
    finally:
        capture.clear()

    text = ANSI_ESCAPE.sub("", output.decode("utf-8", errors="replace"))
    url = LOGIN_URL.search(text)
    code = DEVICE_CODE.search(text)
    return {
        "launched": True, "provider": account_id, "command": item["login_command"],
        "url": url[0].rstrip(").,;]") if url else None, "device_code": code[1] if code else None,
        "message": "Browser sign-in opened. Complete login in your browser, then click Verify Status.",
    }
