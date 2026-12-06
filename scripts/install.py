#!/usr/bin/env python3
"""Install, update, or remove the native Cygnus Antigravity plugin."""

import argparse
import hashlib
import json
import os
import shlex
import shutil
import stat
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "mcp"))

from cygnus_platform import (
    WINDOWS, command_targets, configure_stdio, executable_path, find_codex as discover_codex,
    python_shell_command, replace_file,
)
from telemetry import migrate_history, transaction

SERVER_NAME = "cygnus"
LEGACY_SERVERS = ("codex-castor",)
LEGACY_SKILLS = ("codex-orchestrator", "claude-codex-swarm")
SKILLS = ("cygnus-orchestrator", "cygnus-swarm")
SERVER_SCRIPT = "${PLUGIN_ROOT}/mcp/server.py"
HOOK_SCRIPT = os.path.join(".", "scripts", "hook.py")
PLUGIN_FILES = (
    "README.md", "LICENSE", "assets/logo.svg", "assets/logo.png", "rules/AGENTS.md",
    "docs/assets/studio-swarm-dark.png", "docs/assets/pond-cozy-light.png",
    "mcp/server.py", "mcp/claude_runner.py", "mcp/account_onboarding.py", "mcp/quota_sources.py", "mcp/swarm_bridge.py",
    "mcp/external_sessions.py", "mcp/composer_bridge.py", "mcp/composer_widget.js", "mcp/telemetry.py",
    "mcp/cygnus_platform.py", "mcp/windows_process.py", "mcp/report.schema.json", "mcp/monitor.html",
    "scripts/hook.py", "scripts/analytics.py", "scripts/statusline.py",
    *(f"skills/{name}/SKILL.md" for name in SKILLS),
)
START_MARKER = "<!-- cygnus:start -->"
END_MARKER = "<!-- cygnus:end -->"
# SHA-256 of the old unmarked Codex-only template, with LF endings and outer whitespace stripped.
LEGACY_RULES_SHA256 = "5331b2c4551291b6348c9e66076c4ad182d8565157879bd5f756591868468678"
LEGACY_REPLY_RULE = (
    "- After you present the result of a `cygnus_dispatch` or `cygnus_resume` round, record the user's first reply "
    "verbatim with `cygnus_feedback` using the completed `task_id` and `round`. Include any rating, verdict, tags, "
    "or notes the user expresses. Record the reply even when the user asks a follow-up question or starts a new task."
)
TOOL_BACKGROUNDS = {
    "cygnus_dispatch": "always",
    "cygnus_resume": "always",
    "cygnus_feedback": "off",
    "cygnus_status": "off",
    "cygnus_cancel": "off",
    "cygnus_cleanup_worktree": "off",
    "cygnus_accounts": "off",
    "cygnus_monitor": "off",
}


def find_codex():
    return executable_path(os.environ.get("CODEX_BIN")) or discover_codex()


def server_entry(python, server, codex):
    env = {"PYTHONUNBUFFERED": "1"}
    if codex:
        env["CODEX_BIN"] = codex
    return {
        "command": python,
        "args": [str(server)],
        "env": env,
        "timeoutSeconds": -1,
        "tools": {
            name: {"eager": True, "background": background}
            for name, background in TOOL_BACKGROUNDS.items()
        },
    }


def hooks_entry(python, hook_path):
    return {
        "PreInvocation": [
            {"type": "command", "command": python_shell_command(python, hook_path), "timeout": 5},
        ],
    }


def reject_json_constant(value):
    raise ValueError(f"invalid JSON value {value}")


def read_json_object(path):
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None, {}
    try:
        data = json.loads(raw.decode("utf-8-sig"), parse_constant=reject_json_constant)
    except ValueError as exc:
        raise ValueError(f"Invalid JSON in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return raw, data


def read_config(path):
    raw, data = read_json_object(path)
    if not isinstance(data.get("mcpServers", {}), dict):
        raise ValueError(f"{path} must have an object-valued mcpServers")
    return raw, data


def json_bytes(data):
    return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def remove_entries(entries, names):
    removed = entries.keys() & set(names)
    for name in removed:
        del entries[name]
    return bool(removed)


def statusline_update(path, target, *, uninstall, force, python=None, legacy_targets=()):
    raw, settings = read_json_object(path)
    statusline = settings.get("statusLine", {})
    if not isinstance(statusline, dict):
        if uninstall:
            return raw, None
        raise ValueError(f"{path} must have an object-valued statusLine")
    command = statusline.get("command")
    owned = command_targets(command, target, allow_bare=True)
    legacy_owned = any(command_targets(command, path) for path in legacy_targets)
    if uninstall:
        if not owned and not legacy_owned:
            return raw, None
        statusline.update(type="", command="")
        statusline.pop("stack_with_default", None)
    else:
        if command and not owned and not legacy_owned and not force:
            raise ValueError(
                f"{path} already has a custom statusLine.command. "
                "Use --force-statusline to replace it."
            )
        command = python_shell_command(python, target) if WINDOWS else shlex.quote(str(target))
        updated = {"type": "command", "command": command, "enabled": True, "stack_with_default": True}
        if statusline == updated:
            return raw, None
        settings["statusLine"] = updated
    return raw, json_bytes(settings)


def rule_span(text, path, start_marker=START_MARKER, end_marker=END_MARKER):
    start = text.find(start_marker)
    end = text.find(end_marker)
    if start == end == -1:
        return None
    if start == -1 or end < start or text.count(start_marker) != 1 or text.count(end_marker) != 1:
        raise ValueError(f"Expected one complete block beginning with {start_marker} in {path}")
    return start, end + len(end_marker)


def remove_rule_block(before, after):
    before_lines = before.splitlines(keepends=True)
    after_lines = after.splitlines(keepends=True)
    # The first line in after is the remainder of the end marker's line.
    if after_lines and not after_lines[0].strip():
        after_lines.pop(0)
    separated = (before_lines and not before_lines[-1].strip()) or (
        after_lines and not after_lines[0].strip()
    )
    while before_lines and not before_lines[-1].strip():
        before_lines.pop()
    while after_lines and not after_lines[0].strip():
        after_lines.pop(0)
    if separated and before_lines and after_lines and before_lines[-1].endswith(("\n", "\r")):
        separator = "\r\n" if before_lines[-1].endswith("\r\n") else "\n"
        before_lines.append(separator)
    return "".join(before_lines + after_lines)


def rules_update(path, cleanup_legacy=False):
    try:
        original = path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return None, None
    text = original
    if cleanup_legacy:
        for slug in LEGACY_SERVERS:
            legacy = rule_span(text, path, f"<!-- {slug}:start -->", f"<!-- {slug}:end -->")
            if legacy:
                start, end = legacy
                text = remove_rule_block(text[:start], text[end:])
    span = rule_span(text, path)
    if span:
        start, end = span
        text = remove_rule_block(text[:start], text[end:])
    elif text.strip():
        # Older installs could leave an unmarked file made up entirely of the Cygnus rules.
        source_path = REPO_ROOT / "config" / "GEMINI.md"
        source = source_path.read_text(encoding="utf-8")
        source_span = rule_span(source, source_path)
        if source_span is None:
            raise ValueError("The repository GEMINI.md is missing the Cygnus marker block")
        first, last = source_span
        body = source[first + len(START_MARKER):last - len(END_MARKER)].strip()
        installed_body = text.replace("\r\n", "\n").strip().removesuffix(f"\n{LEGACY_REPLY_RULE}")
        if installed_body == body or hashlib.sha256(installed_body.encode("utf-8")).hexdigest() == LEGACY_RULES_SHA256:
            text = ""
    return original, None if text != original and not text.strip() else text


def atomic_write(path, data, mode=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(data)
            handle.close()
            if mode is not None:
                temporary.chmod(mode)
            replace_file(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def write_config_update(path, original, updated, dry_run):
    if updated is None:
        return
    if original is not None:
        backup = path.with_name(path.name + ".bak")
        print(f"Back up {path} -> {backup}")
        if not dry_run:
            atomic_write(backup, original)
    print(f"Update {path}")
    if not dry_run:
        mode = stat.S_IMODE(path.stat().st_mode) if original is not None else None
        atomic_write(path, updated, mode)


def install_artifact(source, target, data, mode, dry_run):
    if data is None:
        if target.is_symlink() and target.resolve() == source.resolve():
            return
        print(f"Link {target} -> {source}")
        if not dry_run:
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=target.parent) as directory:
                temporary = Path(directory) / target.name
                try:
                    temporary.symlink_to(source)
                except OSError as exc:
                    if WINDOWS and getattr(exc, "winerror", None) == 1314:
                        raise ValueError("--symlink requires Windows Developer Mode or permission to create symlinks. "
                                         "Run without --symlink to install copies.") from exc
                    raise
                replace_file(temporary, target)
    elif (
        target.is_symlink()
        or not target.is_file()
        or target.read_bytes() != data
        or (not WINDOWS and stat.S_IMODE(target.stat().st_mode) != mode)
    ):
        print(f"Copy {source} -> {target}")
        if not dry_run:
            atomic_write(target, data, mode)


def remove_directory(path, dry_run):
    if path.is_symlink():
        print(f"Remove link {path}")
        if not dry_run:
            path.unlink()
    elif path.is_dir():
        print(f"Remove directory {path}")
        if not dry_run:
            shutil.rmtree(path)


def run(args):
    gemini = args.gemini_dir.expanduser().absolute()
    config_dir = gemini / "config"
    config_path = config_dir / "mcp_config.json"
    hooks_path = config_dir / "hooks.json"
    plugins_dir = config_dir / "plugins"
    plugin_dir = plugins_dir / SERVER_NAME
    standalone_dir = config_dir / SERVER_NAME
    skills_dir = config_dir / "skills"
    rules_path = gemini / "GEMINI.md"
    state_dir = gemini / SERVER_NAME
    cli_settings = gemini / "antigravity-cli" / "settings.json"
    statusline_target = plugin_dir / "scripts" / "statusline.py"
    old_statuslines = (standalone_dir / "statusline.py",)
    if args.cleanup_legacy:
        old_statuslines += tuple(config_dir / slug / "statusline.py" for slug in LEGACY_SERVERS)
        old_statuslines += tuple(plugins_dir / slug / "scripts" / "statusline.py" for slug in LEGACY_SERVERS)

    # Read and validate configuration, rules, and sources before making changes.
    names = (SERVER_NAME, *LEGACY_SERVERS) if args.cleanup_legacy else (SERVER_NAME,)
    raw_config, config = read_config(config_path)
    raw_hooks, hooks = read_json_object(hooks_path)
    updated_config = json_bytes(config) if remove_entries(config.get("mcpServers", {}), names) else None
    updated_hooks = json_bytes(hooks) if remove_entries(hooks, names) else None
    original_rules, updated_rules = (
        (None, None) if args.skip_gemini_md else rules_update(rules_path, args.cleanup_legacy)
    )
    artifacts = []
    raw_settings, updated_settings = None, None
    if args.uninstall:
        raw_settings, updated_settings = statusline_update(
            cli_settings, statusline_target, uninstall=True, force=False, legacy_targets=old_statuslines,
        )
    else:
        default_python = sys.executable or ("python.exe" if WINDOWS else "python3")
        python = executable_path(args.python or default_python)
        if not python:
            raise ValueError(f"Python executable not found: {args.python or default_python}")
        codex = executable_path(args.codex_bin) if args.codex_bin else find_codex()
        if args.codex_bin and not codex:
            native = " (provide the native codex.exe)" if WINDOWS else ""
            raise ValueError(f"Codex executable not found: {args.codex_bin}{native}")
        if not codex:
            print("Warning: Codex executable not found. The server will search at runtime.", file=sys.stderr)
        entry = server_entry(python, SERVER_SCRIPT, os.path.abspath(codex) if codex else None)
        hook = hooks_entry(python, HOOK_SCRIPT)
        for name, target in (
            *((name, name) for name in PLUGIN_FILES),
            ("assets/logo.svg", "mcp/logo.svg"),
            ("plugin.json", "plugin.json"),
        ):
            source = REPO_ROOT / name
            if not source.is_file():
                raise ValueError(f"Missing installation source: {source}")
            mode = 0o755 if name.startswith("scripts/") or name == "mcp/server.py" else 0o644
            artifacts.append((source, plugin_dir / target, None if args.symlink else source.read_bytes(), mode))

        migrate_statusline = False
        if args.cleanup_legacy or standalone_dir.is_dir():
            _, settings = read_json_object(cli_settings)
            current = settings.get("statusLine")
            migrate_statusline = isinstance(current, dict) and any(
                command_targets(current.get("command"), path) for path in old_statuslines
            )
        if args.install_statusline or migrate_statusline:
            raw_settings, updated_settings = statusline_update(
                cli_settings, statusline_target, uninstall=False, force=args.force_statusline, python=python,
                legacy_targets=old_statuslines,
            )

    if args.dry_run:
        print("Dry run. No files will be changed.")
    if args.cleanup_legacy:
        for slug in LEGACY_SERVERS:
            legacy_state = gemini / slug
            if not legacy_state.is_dir() or legacy_state.resolve() == state_dir.resolve():
                continue
            print(f"Import non-conflicting history and settings from {legacy_state} to {state_dir}")
            if not args.dry_run:
                migrate_history(legacy_state, state_dir)
                with transaction(state_dir):
                    for name in ("quota.json", "settings.json"):
                        source, target = legacy_state / name, state_dir / name
                        if source.is_file() and not target.exists() and not target.is_symlink():
                            atomic_write(target, source.read_bytes(), stat.S_IMODE(source.stat().st_mode))
    if not args.uninstall:
        for artifact in artifacts[:-1]:
            install_artifact(*artifact, args.dry_run)
        for path, data in (
            (plugin_dir / "mcp_config.json", {"mcpServers": {SERVER_NAME: entry}}),
            (plugin_dir / "hooks.json", {SERVER_NAME: hook}),
        ):
            payload = json_bytes(data)
            if path.is_symlink() or not path.is_file() or path.read_bytes() != payload:
                print(f"Write {path}")
                if not args.dry_run:
                    atomic_write(path, payload, 0o644)
        # A fresh installation becomes discoverable once all runtime files are in place.
        install_artifact(*artifacts[-1], args.dry_run)

    write_config_update(config_path, raw_config, updated_config, args.dry_run)
    write_config_update(hooks_path, raw_hooks, updated_hooks, args.dry_run)
    write_config_update(cli_settings, raw_settings, updated_settings, args.dry_run)
    if updated_rules != original_rules:
        if updated_rules is None:
            print(f"Remove {rules_path}")
            if not args.dry_run:
                rules_path.unlink()
        else:
            print(f"Update {rules_path}")
            if not args.dry_run:
                mode = stat.S_IMODE(rules_path.stat().st_mode) if original_rules is not None else 0o644
                atomic_write(rules_path, updated_rules.encode("utf-8"), mode)
    remove_directory(standalone_dir, args.dry_run)
    for name in SKILLS:
        remove_directory(skills_dir / name, args.dry_run)
    if args.uninstall:
        remove_directory(plugin_dir, args.dry_run)
        if args.purge_state:
            remove_directory(state_dir, args.dry_run)
        else:
            print(f"Preserve runtime state at {state_dir}" if args.dry_run else f"Runtime state preserved at {state_dir}")
        if not args.dry_run:
            print(f"Cygnus uninstalled from {gemini}")
    elif not args.dry_run:
        print(f"Cygnus plugin installed at {plugin_dir}")
        if WINDOWS:
            escaped = str(gemini).replace("'", "''")
            print(f"Run py -3 scripts/doctor.py --gemini-dir '{escaped}'")
        else:
            print(f"Run python3 scripts/doctor.py --gemini-dir {shlex.quote(str(gemini))}")
    if args.cleanup_legacy:
        for slug in LEGACY_SERVERS:
            remove_directory(config_dir / slug, args.dry_run)
            remove_directory(plugins_dir / slug, args.dry_run)
        for name in LEGACY_SKILLS:
            remove_directory(config_dir / "skills" / name, args.dry_run)


def main():
    configure_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gemini-dir", type=Path, default=Path.home() / ".gemini")
    parser.add_argument("--python", metavar="PATH", help="Python executable for the MCP server and hook")
    parser.add_argument("--codex-bin", metavar="PATH", help="Codex CLI executable for the MCP server")
    parser.add_argument("--symlink", action="store_true", help="Link the integration files to the repo")
    parser.add_argument("--skip-gemini-md", action="store_true", help="Leave GEMINI.md untouched")
    parser.add_argument("--dry-run", action="store_true", help="Print planned changes without applying them")
    parser.add_argument("--uninstall", action="store_true", help="Remove the installed integration")
    parser.add_argument("--purge-state", action="store_true", help="Also remove runtime state when uninstalling")
    parser.add_argument("--install-statusline", action="store_true", help="Install and configure the Antigravity CLI status line")
    parser.add_argument("--force-statusline", action="store_true", help="Allow replacing a custom status line during installation")
    parser.add_argument("--cleanup-legacy", "--cleanup-legacy-castor", action="store_true",
                        help="Import codex-castor history and remove its integrations")
    args = parser.parse_args()
    if args.purge_state and not args.uninstall:
        parser.error("--purge-state requires --uninstall")
    if args.install_statusline and args.uninstall:
        parser.error("--install-statusline cannot be used with --uninstall")
    if args.force_statusline and not args.install_statusline:
        parser.error("--force-statusline requires --install-statusline")
    if args.cleanup_legacy and args.uninstall:
        parser.error("--cleanup-legacy requires installation")
    try:
        run(args)
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
