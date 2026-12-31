"""Discover local subscription accounts and launch the providers' sign-in flows."""

from __future__ import annotations

import base64
import json
import os
import queue
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import quota_sources
import telemetry
from quota_sources import nonempty_string, parse_reset_epoch, utc_now_iso
from cygnus_platform import WINDOWS, build_env, executable_path, find_codex, powershell_literal

ACCOUNT_IDS = ("claude_code", "codex", "antigravity")
CACHE_TTL = 60
LOGIN_CAPTURE_TIMEOUT = 1.2
DEVICE_CAPTURE_TIMEOUT = 3.0
LOGIN_PIPE_TIMEOUT = 180
REFRESH_LOCK = threading.Lock()
LOGIN_ARGS = {
    "claude_code": ("auth", "login"),
    "codex": ("login",),
    "antigravity": ("acp", "--login"),
}
DEVICE_LOGIN_ARGS = {
    "claude_code": ("auth", "login"),
    "codex": ("login", "--device-auth"),
    "antigravity": ("login", "--no-browser"),
}
AUTH_MODES = ("browser", "device_auth", "api_key")
LOGOUT_ARGS = {"claude_code": ("auth", "logout"), "codex": ("logout",), "antigravity": ("logout",)}
PROFILES_FILE = "account_profiles.json"
PROFILE_SLUG = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
PROFILE_LABELS = {"claude_code": "Claude Code", "codex": "Codex CLI", "antigravity": "Antigravity"}
PROFILE_ENV = {"claude_code": "CLAUDE_CONFIG_DIR", "codex": "CODEX_HOME", "antigravity": "HOME"}
CREDENTIAL_FILES = {
    "claude_code": ".credentials.json", "codex": "auth.json",
    "antigravity": ".gemini/antigravity-cli/antigravity-oauth-token",
}
# Each profile signs in separately. Only these entries are shared with the primary account.
SHARED_ENTRIES = {
    "claude_code": ("settings.json", "CLAUDE.md", "skills", "plugins"),
    "codex": ("config.toml", "AGENTS.md", "skills", "rules", "models_cache.json", "plugins", "packages"),
    "antigravity": (".gitconfig", ".ssh", ".local", ".cargo", ".npm-global", ".codex", ".claude"),
}
PROFILE_SUBDIRS = {"claude_code": "projects", "codex": "sessions", "antigravity": ".gemini/antigravity-cli"}
SECRET_FILES = shutil.ignore_patterns("auth.json", "auth.json.lock", "auth.lock", "*.sqlite*", ".credentials.json")
# These variables take precedence over a profile's stored sign-in.
CREDENTIAL_ENV = {
    "claude_code": ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"),
    "codex": ("CODEX_API_KEY", "CODEX_ACCESS_TOKEN"),
    "antigravity": (),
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
        (("Check model quotas", 'agy -p "/usage"'),
         ("Device code / headless sign-in", "agy login --no-browser")),
    ),
}
AUTH_ERROR = re.compile(
    r"\b(?:sign[\s-]*in(?:to)?|log[\s-]*in(?:to)?|unauthenticated|not authenticated|authentication required"
    r"|unauthori[sz]ed|invalid credentials)\b", re.I,
)
SIGNED_IN_AS = re.compile(r"Signed in as\s+(\S+)")
ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
LOGIN_URL = re.compile(r"""https://[^\s<>"'\x00-\x1f]+""")
DEVICE_CODE = re.compile(
    r"(?i:\b(?:device (?:auth )?code|one[ -]time code|verification code|user code)\b)"
    r"\s*(?:(?i:is)\s+)?(?:\([^\n)]*\)\s*)?[:=]?\s*"
    r"([A-Z0-9]{4,12}(?:-[A-Z0-9]{3,12})?)\b",
)


def split_account_id(account_id):
    base, separator, profile = account_id.partition(":") if isinstance(account_id, str) else ("", "", "")
    if base not in ACCOUNT_IDS or (separator and (profile == "default" or not PROFILE_SLUG.fullmatch(profile))):
        raise ValueError(f"Unknown account: {account_id}")
    return base, profile or "default"


def is_primary(account_id):
    return account_id in ACCOUNT_IDS


def load_profiles(state_root):
    """Read the profile registry, dropping entries that cannot name an isolated directory."""
    try:
        data = telemetry.read_meta(state_root / PROFILES_FILE) or {}
    except OSError:
        data = {}
    profiles = {}
    entries = data.get("profiles")
    for entry in entries if isinstance(entries, list) else ():
        if not isinstance(entry, dict) or not isinstance(entry.get("profile"), str):
            continue
        account_id = f"{entry.get('base_provider')}:{entry['profile']}"
        try:
            base, profile = split_account_id(account_id)
        except ValueError:
            continue
        profiles.setdefault(account_id, {
            "id": account_id, "base_provider": base, "profile": profile,
            "display_name": nonempty_string(entry.get("display_name")), "created_at": entry.get("created_at"),
        })
    saved = data.get("defaults")
    saved = saved if isinstance(saved, dict) else {}
    defaults = {base: base for base in ACCOUNT_IDS}
    for base in ACCOUNT_IDS:
        if isinstance(saved.get(base), str) and profiles.get(saved[base], {}).get("base_provider") == base:
            defaults[base] = saved[base]
    return {"defaults": defaults, "profiles": list(profiles.values())}


def account_ids(registry, bases=ACCOUNT_IDS):
    return [account_id for base in bases for account_id in (
        base, *(entry["id"] for entry in registry["profiles"] if entry["base_provider"] == base))]


def profile_dir(account_id, state_root=None):
    base, profile = split_account_id(account_id)
    if is_primary(account_id):
        raise ValueError(f"{account_id} uses the CLI's own home directory")
    root = state_root if state_root is not None else telemetry.default_state_root()
    return Path(root).absolute() / "profiles" / base / profile


def env_home(env):
    return Path(env.get("USERPROFILE" if WINDOWS else "HOME") or Path.home())


def config_home(account_id, env, state_root=None):
    """Return the directory that holds an account's CLI configuration and credentials."""
    if not is_primary(account_id):
        return profile_dir(account_id, state_root)
    if account_id == "antigravity":
        return env_home(env)
    variable, directory = {"claude_code": ("CLAUDE_CONFIG_DIR", ".claude"), "codex": ("CODEX_HOME", ".codex")}[account_id]
    return Path(env.get(variable) or env_home(env) / directory).expanduser()


def share_entry(source, target, *, copy):
    if os.path.lexists(target) or not source.exists():
        return
    try:
        target.symlink_to(source.absolute(), target_is_directory=source.is_dir())
    except FileExistsError:
        pass
    except OSError:
        # Windows can refuse symlinks without the developer privilege.
        if not copy:
            return
        try:
            if source.is_dir():
                shutil.copytree(source, target, ignore=SECRET_FILES, dirs_exist_ok=True)
            else:
                shutil.copy2(source, target)
        except OSError:
            pass


def materialize_profile(account_id, env, state_root=None):
    base, _ = split_account_id(account_id)
    directory = profile_dir(account_id, state_root)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not WINDOWS:
        directory.chmod(0o700)
    (directory / PROFILE_SUBDIRS[base]).mkdir(parents=True, exist_ok=True)
    source = config_home(base, env)
    for name in SHARED_ENTRIES[base]:
        # Host entries for Antigravity include private keys and large tool trees, so never copy those.
        share_entry(source / name, directory / name, copy=base != "antigravity")
    return directory


def account_env(account_id, *, state_root=None, base_env=None):
    """Build the environment that points a CLI at one account's own credentials."""
    base, _ = split_account_id(account_id)
    env = dict(base_env) if base_env is not None else build_env()
    if base == "claude_code":
        env.pop("CLAUDECODE", None)
        env.pop("CLAUDE_CODE_ENTRYPOINT", None)
    if is_primary(account_id):
        return env
    directory = str(materialize_profile(account_id, env, state_root))
    for name in CREDENTIAL_ENV[base]:
        env.pop(name, None)
    env[PROFILE_ENV[base]] = directory
    if WINDOWS and base == "antigravity":
        env["USERPROFILE"] = directory
    return env


def profile_command(account_id, command, state_root=None):
    """Point a terminal command at a profile, including the CLI at the end of a pipeline."""
    if is_primary(account_id):
        return command
    base, _ = split_account_id(account_id)
    directory = str(profile_dir(account_id, state_root))
    if WINDOWS:
        names = ("USERPROFILE", "HOME") if base == "antigravity" else (PROFILE_ENV[base],)
        return "".join(f"$env:{name}={powershell_literal(directory)}; " for name in names) + command
    head, separator, cli = command.rpartition("| ")
    return f"{head}{separator}{PROFILE_ENV[base]}={shlex.quote(directory)} {cli}"


def has_credentials(account_id, state_root=None):
    base, _ = split_account_id(account_id)
    return (profile_dir(account_id, state_root) / CREDENTIAL_FILES[base]).is_file()


def slugify(value):
    text = re.sub(r"[^a-z0-9_-]+", "-", value.lower()) if isinstance(value, str) else ""
    return text.strip("-_")[:32].rstrip("-_")


def resolve_account_id(provider, account, state_root):
    """Resolve a provider and an optional profile slug or account ID to a configured account."""
    registry = load_profiles(state_root)
    account = nonempty_string(account)
    if account is None and isinstance(provider, str) and ":" in provider:
        provider, account = None, provider
    if provider is not None and provider not in ACCOUNT_IDS:
        raise ValueError("provider must be claude_code, codex, or antigravity")
    configured = account_ids(registry)
    if account is None:
        if provider is None:
            raise ValueError("provider must be claude_code, codex, or antigravity")
        return provider
    account = account.lower()
    if ":" in account or account in ACCOUNT_IDS:
        target = account.removesuffix(":default")
        if provider and target.partition(":")[0] != provider:
            raise ValueError(f"Account {account} does not belong to provider {provider}")
    elif provider:
        target = provider if account == "default" else f"{provider}:{account}"
    else:
        matches = [entry["id"] for entry in registry["profiles"] if entry["profile"] == account]
        if len(matches) != 1:
            raise ValueError(f"Account {account} matches {len(matches)} profiles. Pass provider or the full account ID.")
        target = matches[0]
    if target not in configured:
        raise ValueError(f"Unknown account: {target}. Check cygnus_accounts for the configured profiles.")
    return target


def add_profile(provider, account, label, state_root):
    if account is None and isinstance(provider, str) and ":" in provider:
        provider, account = provider.split(":", 1)
    if provider not in ACCOUNT_IDS:
        raise ValueError("provider must be claude_code, codex, or antigravity")
    account = nonempty_string(account)
    if account and ":" in account:
        base, account = account.split(":", 1)
        if base != provider:
            raise ValueError(f"Account {base}:{account} does not belong to provider {provider}")
    label = nonempty_string(label)
    display_name = " ".join(label.split())[:80] if label else None
    slug = slugify(account) or slugify(label)
    with telemetry.transaction(state_root):
        registry = load_profiles(state_root)
        configured = account_ids(registry)
        if not slug or slug == "default":
            number = 2
            while f"{provider}:account-{number}" in configured:
                number += 1
            slug = f"account-{number}"
        account_id = f"{provider}:{slug}"
        split_account_id(account_id)
        if account_id in configured:
            raise ValueError(f"Account {account_id} already exists")
        materialize_profile(account_id, build_env(), state_root)
        registry["profiles"].append({"id": account_id, "base_provider": provider, "profile": slug,
                                     "display_name": display_name, "created_at": utc_now_iso()})
        telemetry.write_meta(state_root / PROFILES_FILE, registry)
    return account_id


def remove_profile(account_id, state_root):
    if is_primary(account_id):
        raise ValueError(f"The primary account {account_id} cannot be removed. Use logout to sign it out.")
    base, _ = split_account_id(account_id)
    directory = profile_dir(account_id, state_root)
    profiles_root = (Path(state_root) / "profiles").resolve()
    if directory.is_symlink() or not directory.resolve().is_relative_to(profiles_root):
        raise ValueError(f"Refusing to delete {directory}, which is outside {profiles_root}")
    # Wait for account probes, which can write to the profile while its directory is being removed.
    with REFRESH_LOCK, telemetry.transaction(state_root):
        registry = load_profiles(state_root)
        registry["profiles"] = [entry for entry in registry["profiles"] if entry["id"] != account_id]
        if registry["defaults"][base] == account_id:
            registry["defaults"][base] = base
        telemetry.write_meta(state_root / PROFILES_FILE, registry)
        # Symlinks to shared configuration are unlinked without following them.
        for attempt in range(3):
            try:
                shutil.rmtree(directory)
            except FileNotFoundError:
                pass
            except OSError:
                if attempt == 2:
                    raise
                time.sleep(0.1)
                continue
            break


def set_default_profile(account_id, state_root):
    base, _ = split_account_id(account_id)
    with telemetry.transaction(state_root):
        registry = load_profiles(state_root)
        registry["defaults"][base] = account_id
        telemetry.write_meta(state_root / PROFILES_FILE, registry)
        path = state_root / "accounts.json"
        if (snapshot := load_accounts(path)) is not None:
            telemetry.write_meta(path, snapshot)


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


def account_item(account_id, binary, *, registry=None, state_root=None):
    base, profile = split_account_id(account_id)
    registry = registry or {"defaults": {}, "profiles": []}
    record = next((entry for entry in registry["profiles"] if entry["id"] == account_id), {})
    display_name = record.get("display_name")
    provider, label, subtitle, cli, install, docs, alternatives = ACCOUNT_DETAILS[base]
    if not is_primary(account_id):
        label = f"{PROFILE_LABELS[base]} · {display_name or profile}"
    if WINDOWS:
        if base == "claude_code":
            install = "irm https://claude.ai/install.ps1 | iex"
        elif base == "codex":
            alternatives = (alternatives[0], ("API key sign-in", "$env:OPENAI_API_KEY | codex login --with-api-key"))
    return {
        "id": account_id,
        "base_provider": base,
        "profile": profile,
        "display_name": display_name,
        "is_primary": is_primary(account_id),
        "is_default": registry["defaults"].get(base, base) == account_id,
        "removable": not is_primary(account_id),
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
        "login_command": profile_command(account_id, " ".join((cli, *LOGIN_ARGS[base])), state_root),
        "alt_commands": [{"label": name, "command": profile_command(account_id, command, state_root)}
                         for name, command in alternatives],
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


def jwt_claims(token):
    """Read the claims of a locally stored token. The token itself never leaves this function."""
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (AttributeError, IndexError, ValueError):
        return {}
    return claims if isinstance(claims, dict) else {}


def codex_identity(env):
    """Return the email, plan, and organization recorded with a ChatGPT sign-in."""
    try:
        data = telemetry.read_meta(config_home("codex", env) / "auth.json") or {}
    except OSError:
        data = {}
    tokens = data.get("tokens")
    email = plan = org = None
    for name in ("id_token", "access_token") if isinstance(tokens, dict) else ():
        claims = jwt_claims(tokens.get(name))
        profile, auth = (value if isinstance(value, dict) else {} for value in (
            claims.get("https://api.openai.com/profile"), claims.get("https://api.openai.com/auth")))
        email = email or nonempty_string(claims.get("email")) or nonempty_string(profile.get("email"))
        plan = plan or nonempty_string(auth.get("chatgpt_plan_type"))
        organizations = auth.get("organizations")
        first = organizations[0] if isinstance(organizations, list) and organizations else None
        if isinstance(first, dict):
            org = org or nonempty_string(first.get("title")) or nonempty_string(first.get("name"))
    return email, plan, org


def probe_codex(item, plan_type, env):
    result = run_probe(item["binary_path"], ("login", "status"), env, 5.0)
    output = (result.stdout + "\n" + result.stderr).lower() if result else ""
    logged_in = bool(result and result.returncode == 0 and "not logged in" not in output and "logged in" in output)
    method = "api_key" if "api key" in output else "chatgpt" if logged_in else None
    label = email = org = None
    if logged_in and method != "api_key":
        email, jwt_plan, org = codex_identity(env)
        plan_type = plan_type or jwt_plan
    if logged_in:
        fallback = f"ChatGPT ({plan_type})" if plan_type else "ChatGPT subscription"
        label = "API Key" if method == "api_key" else email or fallback
    item.update(logged_in=logged_in, auth_method=method, account_label=label, org_name=org, plan_type=plan_type)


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
    suffix = item["id"].removeprefix("antigravity")
    logged_in = any(has_fresh_windows(entries.get(key + suffix, {})) for key in ("gemini", "agy_claude"))
    label = None
    result = run_probe(item["binary_path"], ("login", "--status"), env, 4.0)
    output = ANSI_ESCAPE.sub("", result.stdout + "\n" + result.stderr) if result else ""
    if match := SIGNED_IN_AS.search(output):
        logged_in, label = True, match[1]
    elif "not signed in" in output.lower():
        logged_in = False
    elif refresh or not logged_in:
        # Older Antigravity CLI versions have no sign-in status command.
        logged_in = agy_models_available(run_probe(item["binary_path"], ("models",), env, 6.0))
    item.update(logged_in=logged_in, auth_method="google" if logged_in else None,
                account_label=(label or "Google Account") if logged_in else None)


def probe_account(item, quota, env, refresh, state_root=None):
    if not item["installed"]:
        return item
    account_id = item["id"]
    env = account_env(account_id, state_root=state_root, base_env=env)
    entries = quota_entries(quota)
    if item["base_provider"] == "claude_code":
        probe_claude(item, entries.get(account_id, {}), env)
    elif item["base_provider"] == "codex":
        plan = entries.get(account_id, {}).get("plan_type")
        if account_id == "codex" and "providers" not in (quota or {}):
            plan = (quota or {}).get("plan_type")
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


def make_snapshot(items, defaults=None):
    connected = sum(item["status"] == "connected" for item in items)
    return {"updated_at": utc_now_iso(), "connected_count": connected, "total_count": len(items),
            "needs_onboarding": connected == 0,
            "defaults": dict(defaults) if defaults else {base: base for base in ACCOUNT_IDS}, "items": items}


def load_accounts(path):
    try:
        cached = telemetry.read_meta(path) or {}
    except OSError:
        return None
    items = cached.get("items")
    registry = load_profiles(path.parent)
    if (isinstance(items, list) and all(isinstance(item, dict) and "base_provider" in item for item in items)
            and [item.get("id") for item in items] == account_ids(registry)
            and parse_reset_epoch(cached.get("updated_at")) is not None
            and all(key in cached for key in ("connected_count", "total_count", "needs_onboarding"))):
        # Another process can change a default without probing the accounts again.
        cached["defaults"] = registry["defaults"]
        for item in items:
            item["is_default"] = registry["defaults"][item["base_provider"]] == item["id"]
        return cached
    return None


def discover_accounts(state_root=None, bases=ACCOUNT_IDS):
    state_root = state_root if state_root is not None else telemetry.default_state_root()
    env = build_env()
    registry = load_profiles(state_root)
    binaries = {base: find_account_binary(base, env) for base in bases}
    items = [account_item(account_id, binaries[account_id.partition(":")[0]], registry=registry, state_root=state_root)
             for account_id in account_ids(registry, bases)]
    return env, items, registry["defaults"]


def probe_accounts(discovery, quota, state_root, refresh=False):
    env, items, defaults = discovery
    with ThreadPoolExecutor(max_workers=len(items), thread_name_prefix="cygnus-account") as executor:
        pending = [executor.submit(probe_account, item, quota, env, refresh, state_root) for item in items]
        return make_snapshot([future.result() for future in pending], defaults)


def refresh_accounts(path, quota, *, discovery=None, refresh=False):
    if discovery is None:
        discovery = discover_accounts(path.parent)
    snapshot = probe_accounts(discovery, quota, path.parent, refresh)
    try:
        telemetry.write_meta(path, snapshot)
    except OSError:
        pass
    return snapshot


def cache_is_fresh(cached):
    return cached is not None and time.time() - parse_reset_epoch(cached["updated_at"]) <= CACHE_TTL


def get_local_accounts_snapshot(quota, state_root, *, include_antigravity=False):
    """Resolve the CLI accounts needed for routing, including on a cold start."""
    bases = ACCOUNT_IDS if include_antigravity else ("claude_code", "codex")
    discovery = discover_accounts(state_root, bases)
    binaries = {item["id"]: item["binary_path"] for item in discovery[1]}
    cached = load_accounts(state_root / "accounts.json")
    if cache_is_fresh(cached) and all(
        item["id"] not in binaries or item.get("binary_path") == binaries[item["id"]] for item in cached["items"]
    ):
        return cached
    return probe_accounts(discovery, quota, state_root)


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
        discovery = discover_accounts(path.parent)
        _, items, defaults = discovery
        snapshot = make_snapshot([item.copy() for item in items], defaults)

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


def login_message(base, auth_mode, command):
    if auth_mode == "browser":
        return "Browser sign-in opened. Complete login in your browser, then click Verify."
    if base == "codex":
        return "Device sign-in started. Open the URL, enter the code, then click Verify."
    # These flows read an authorization code from the terminal when the browser is on another machine.
    return f"To sign in from another machine, run this in a terminal and paste the code it asks for: {command}"


def launch_login(account_id, *, state_root=None, auth_mode="browser"):
    base, _ = split_account_id(account_id)
    if auth_mode not in ("browser", "device_auth"):
        raise ValueError("auth_mode must be browser, device_auth, or api_key")
    env = build_env()
    binary = find_account_binary(base, env)
    item = account_item(account_id, binary, state_root=state_root)
    details = {"provider": base, "account_id": account_id, "auth_mode": auth_mode}
    if not binary:
        return {**details, "launched": False, "command": item["install_command"],
                "message": "CLI is not installed yet. Run the install command first."}
    args, command, capture_timeout = LOGIN_ARGS[base], item["login_command"], LOGIN_CAPTURE_TIMEOUT
    if auth_mode == "device_auth":
        args, capture_timeout = DEVICE_LOGIN_ARGS[base], DEVICE_CAPTURE_TIMEOUT
        command = profile_command(account_id, " ".join((ACCOUNT_DETAILS[base][3], *args)), state_root)
        if base != "codex":
            # Non-Codex headless sign-in reads an authorization code from stdin in an interactive terminal.
            return {**details, "launched": False, "command": command, "url": None, "device_code": None,
                    "message": login_message(base, auth_mode, command)}
    env = account_env(account_id, state_root=state_root, base_env=env)
    detached = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if WINDOWS else {"start_new_session": True}
    try:
        proc = subprocess.Popen(
            [binary, *args], env=env, cwd=tempfile.gettempdir(),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0, **detached,
        )
    except OSError:
        return {**details, "launched": False, "command": command,
                "message": "Could not start browser sign-in. Run the login command in a terminal."}

    chunks = queue.Queue(maxsize=16)
    capture = threading.Event()
    capture.set()
    stop_reading = threading.Event()
    threading.Thread(target=read_login_output, args=(proc.stdout, chunks, capture, stop_reading), daemon=True).start()
    threading.Thread(target=reap_login, args=(proc, stop_reading), daemon=True).start()
    deadline = time.monotonic() + capture_timeout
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
            if auth_mode == "device_auth":
                # Stop once complete lines contain both values. The code can still be partial before a newline.
                complete = ANSI_ESCAPE.sub("", output[:output.rfind(b"\n") + 1].decode("utf-8", errors="replace"))
                if LOGIN_URL.search(complete) and DEVICE_CODE.search(complete):
                    break
    except queue.Empty:
        pass
    finally:
        capture.clear()

    text = ANSI_ESCAPE.sub("", output.decode("utf-8", errors="replace"))
    url = LOGIN_URL.search(text)
    code = DEVICE_CODE.search(text)
    return {
        **details, "launched": True, "command": command,
        "url": url[0].rstrip(").,;]") if url else None, "device_code": code[1] if code else None,
        "message": login_message(base, auth_mode, command),
    }


def login_with_api_key(account_id, api_key, *, state_root=None):
    """Sign a Codex account in with an API key. The key goes to the CLI's stdin and nowhere else."""
    base, _ = split_account_id(account_id)
    if base != "codex":
        raise ValueError("API key sign-in in Studio is only supported for Codex CLI")
    key = nonempty_string(api_key)
    if key is None:
        raise ValueError("api_key must be a non-empty string")
    env = build_env()
    binary = find_account_binary("codex", env)
    details = {"provider": "codex", "account_id": account_id, "auth_mode": "api_key"}
    if not binary:
        return {**details, "launched": False, "command": account_item(account_id, binary)["install_command"],
                "message": "CLI is not installed yet. Run the install command first."}
    try:
        result = subprocess.run(
            [binary, "login", "--with-api-key"], input=key + "\n",
            env=account_env(account_id, state_root=state_root, base_env=env), cwd=tempfile.gettempdir(),
            capture_output=True, encoding="utf-8", errors="replace", timeout=15.0,
        )
        failed = result.returncode != 0
    except (OSError, subprocess.TimeoutExpired):
        failed = True
    if failed:
        # The CLI can echo its input, so its output and any exception detail stay out of the message.
        raise ValueError("Codex rejected the API key or could not complete sign-in.")
    return {**details, "launched": True, "signed_in": True, "url": None, "device_code": None, "command": None,
            "message": "API key saved and verified."}


def logout(account_id, *, state_root=None):
    base, _ = split_account_id(account_id)
    env = account_env(account_id, state_root=state_root)
    binary = find_account_binary(base, env)
    if not binary:
        raise ValueError(f"{PROFILE_LABELS[base]} is not installed")
    result = run_probe(binary, LOGOUT_ARGS[base], env, 15.0)
    return bool(result and result.returncode == 0)
