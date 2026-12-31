#!/usr/bin/env python3
"""Check the Cygnus Antigravity plugin and exercise its MCP stdio connection."""

import argparse
import base64
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import xml.etree.ElementTree as ET
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "mcp"))

from cygnus_platform import WINDOWS, command_targets, configure_stdio, executable_path, find_codex

SERVER_NAME = "cygnus"
SKILLS = ("cygnus-orchestrator", "cygnus-swarm")
TIMEOUT = 5
MONITOR_URI = "ui://cygnus/monitor.html"
MONITOR_MIME = "text/html;profile=mcp-app"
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
REPORT_FIELDS = {"status", "summary", "files_changed", "commands_run", "tests_summary", "open_issues"}


def check(name, status, message):
    return {"name": name, "status": status, "message": message}


def reject_json_constant(value):
    raise ValueError(f"invalid JSON value {value}")


def probe_version(name, executable):
    try:
        result = subprocess.run(
            [executable, "--version"], capture_output=True, text=True, errors="replace", timeout=TIMEOUT,
            encoding="utf-8" if WINDOWS else None,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return check(name, "FAIL", str(exc))
    output = result.stdout.strip() or result.stderr.strip()
    if result.returncode:
        detail = f" ({output})" if output else ""
        return check(name, "FAIL", f"{executable} --version exited {result.returncode}{detail}")
    return check(name, "PASS", output or executable)


def read_config(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"), parse_constant=reject_json_constant)
        if not isinstance(data, dict) or not isinstance(data.get("mcpServers"), dict):
            raise ValueError("expected an object-valued mcpServers")
        entry = data["mcpServers"].get(SERVER_NAME)
        if not isinstance(entry, dict):
            raise ValueError(f"missing or invalid mcpServers.{SERVER_NAME}")
    except (OSError, ValueError) as exc:
        return {}, check("mcp_config", "FAIL", f"{path}: {exc}")
    if type(entry.get("timeoutSeconds")) is not int or entry["timeoutSeconds"] != -1:
        return entry, check("mcp_config", "FAIL", "timeoutSeconds must be -1")
    if entry.get("args") != ["${PLUGIN_ROOT}/mcp/server.py"]:
        return entry, check("mcp_config", "FAIL", "args must launch ${PLUGIN_ROOT}/mcp/server.py")
    tools = entry.get("tools")
    if not isinstance(tools, dict):
        return entry, check("mcp_config", "FAIL", "tools must be an object")
    for name, background in TOOL_BACKGROUNDS.items():
        tool = tools.get(name)
        if not isinstance(tool, dict) or tool.get("background") != background:
            return entry, check("mcp_config", "FAIL", f"{name}.background must be {background!r}")
        if tool.get("eager") is not True:
            return entry, check("mcp_config", "FAIL", f"{name}.eager must be true")
    return entry, check("mcp_config", "PASS", str(path))


def check_codex(args, entry):
    env = entry.get("env")
    configured = env.get("CODEX_BIN") if isinstance(env, dict) else None
    candidates = (args.codex_bin,) if args.codex_bin else (os.environ.get("CODEX_BIN"), configured)
    for candidate in candidates:
        if isinstance(candidate, str) and candidate:
            executable = executable_path(candidate)
            if executable:
                return probe_version("codex_cli", executable)
    if args.codex_bin:
        return check("codex_cli", "FAIL", f"Codex executable not found: {args.codex_bin}")
    executable = find_codex()
    if executable:
        return probe_version("codex_cli", executable)
    return check(
        "codex_cli", "WARN" if args.repo_only else "FAIL",
        f"Codex executable not found. Set CODEX_BIN or add {'codex.exe' if WINDOWS else 'codex'} to PATH.",
    )


def check_files(root, *, repo_only):
    name = "repo_files" if repo_only else "installed_files"
    schema = root / "mcp" / "report.schema.json"
    try:
        for relative in (
            "plugin.json", "assets/logo.svg", "assets/logo.png", "README.md",
            "mcp/server.py", "mcp/claude_runner.py", "mcp/report.schema.json", "mcp/swarm_bridge.py", "mcp/external_sessions.py",
            "mcp/quota_sources.py", "mcp/account_onboarding.py", "mcp/telemetry.py", "mcp/cygnus_platform.py",
            "mcp/windows_process.py",
            "mcp/composer_bridge.py", "mcp/composer_widget.js", "mcp/monitor.html", "mcp/logo.svg",
            "scripts/analytics.py", "scripts/hook.py", "scripts/statusline.py",
            *(f"skills/{skill}/SKILL.md" for skill in SKILLS),
        ):
            path = root / relative
            if not path.is_file():
                raise ValueError(f"Missing file: {path}")
        logo = root / "assets" / "logo.svg"
        if ET.parse(logo).getroot().tag != "{http://www.w3.org/2000/svg}svg":
            raise ValueError(f"Expected an SVG logo at {logo}")
        if (root / "mcp" / "logo.svg").read_bytes() != logo.read_bytes():
            raise ValueError("mcp/logo.svg must match assets/logo.svg")
        data = json.loads(schema.read_text(encoding="utf-8"), parse_constant=reject_json_constant)
        required = data.get("required") if isinstance(data, dict) else None
        if (
            not isinstance(required, list)
            or not all(isinstance(field, str) for field in required)
            or not REPORT_FIELDS.issubset(required)
        ):
            raise ValueError(f"{schema} must be a JSON object listing the required report fields")
        manifest_path = root / "plugin.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"), parse_constant=reject_json_constant)
        if (not isinstance(manifest, dict) or manifest.get("name") != SERVER_NAME
                or manifest.get("displayName") != "Cygnus" or manifest.get("logo") != "assets/logo.svg"):
            raise ValueError(f"Invalid Cygnus plugin manifest at {manifest_path}")
    except (OSError, ValueError, ET.ParseError) as exc:
        return check(name, "FAIL", str(exc))
    return check(name, "PASS", f"Plugin manifest, logo, MCP runtime, account discovery, hook, scripts, and both skills found ({root})")


def check_hooks(hooks_path):
    name = "hooks_config"
    try:
        data = json.loads(hooks_path.read_text(encoding="utf-8-sig"), parse_constant=reject_json_constant)
    except (OSError, ValueError) as exc:
        return check(name, "FAIL", f"{hooks_path}: {exc}")
    entry = data.get(SERVER_NAME) if isinstance(data, dict) else None
    handlers = entry.get("PreInvocation") if isinstance(entry, dict) else None
    if isinstance(handlers, list):
        for handler in handlers:
            if not isinstance(handler, dict) or handler.get("type") != "command" or handler.get("timeout") != 5:
                continue
            command = handler.get("command")
            if command == "python3 ./scripts/hook.py" or command_targets(command, os.path.join(".", "scripts", "hook.py")):
                return check(name, "PASS", str(hooks_path))
    return check(name, "FAIL", f"{hooks_path}: {SERVER_NAME}.PreInvocation must reference ./scripts/hook.py")


def check_rules(path):
    name = "plugin_rules"
    try:
        text = path.read_text(encoding="utf-8")
        if not text.lstrip().startswith("---") and "cygnus_cygnus" in text and all(tool in text for tool in TOOL_BACKGROUNDS):
            return check(name, "PASS", str(path))
    except (OSError, ValueError) as exc:
        return check(name, "FAIL", f"{path}: {exc}")
    return check(name, "FAIL", f"{path} must contain the Cygnus protocol as plain Markdown")


def check_cli_statusline(path, target):
    try:
        settings = json.loads(path.read_text(encoding="utf-8-sig"), parse_constant=reject_json_constant)
        statusline = settings.get("statusLine") if isinstance(settings, dict) else None
        command = statusline.get("command") if isinstance(statusline, dict) else None
    except FileNotFoundError:
        command = None
    except (OSError, ValueError) as exc:
        return check("cli_statusline", "INFO", f"Optional status line could not be checked in {path}: {exc}")
    if command_targets(command, target, allow_bare=True):
        return check("cli_statusline", "PASS", f"Cygnus status line configured in {path}")
    return check("cli_statusline", "INFO", "Optional Cygnus status line can be installed with --install-statusline")


def read_stdout(stream, output):
    try:
        with stream:
            for line in stream:
                output.put(line)
    finally:
        output.put(None)


def exchange(process, output, logo=None):
    def send(method, params, request_id=None):
        message = {"jsonrpc": "2.0", "method": method, "params": params}
        if request_id is not None:
            message["id"] = request_id
        process.stdin.write(json.dumps(message).encode("utf-8") + b"\n")
        process.stdin.flush()

    def request(request_id, method, params):
        send(method, params, request_id)
        try:
            line = output.get(timeout=TIMEOUT)
        except queue.Empty as exc:
            raise ValueError(f"{method} timed out") from exc
        if line is None:
            raise ValueError(f"Server closed stdout before replying to {method}")
        try:
            reply = json.loads(line, parse_constant=reject_json_constant)
        except ValueError as exc:
            raise ValueError(f"{method} received invalid JSON: {exc}") from exc
        if (
            not isinstance(reply, dict)
            or reply.get("jsonrpc") != "2.0"
            or type(reply.get("id")) is not int
            or reply["id"] != request_id
            or "error" in reply
            or not isinstance(reply.get("result"), dict)
        ):
            raise ValueError(f"Unexpected {method} response: {reply!r}")
        return reply["result"]

    initialized = request(1, "initialize", {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "cygnus-doctor", "version": "1.1"},
    })
    server_info = initialized.get("serverInfo")
    if (not isinstance(server_info, dict) or server_info.get("name") != SERVER_NAME
            or server_info.get("title") != "Cygnus"):
        raise ValueError(f"initialize did not identify {SERVER_NAME}")
    icons = server_info.get("icons")
    icon, = icons if isinstance(icons, list) and len(icons) == 1 else (None,)
    src = icon.get("src") if isinstance(icon, dict) else None
    prefix = "data:image/svg+xml;base64,"
    if (not isinstance(src, str) or not src.startswith(prefix)
            or icon.get("mimeType") != "image/svg+xml" or icon.get("sizes") != ["any"]):
        raise ValueError("serverInfo.icons must contain the Cygnus SVG data URI")
    try:
        svg = base64.b64decode(src[len(prefix):], validate=True)
        if ET.fromstring(svg).tag != "{http://www.w3.org/2000/svg}svg" or (logo is not None and svg != logo):
            raise ValueError("SVG does not match the plugin logo")
    except (ValueError, ET.ParseError) as exc:
        raise ValueError(f"Invalid serverInfo.icons SVG: {exc}") from exc
    send("notifications/initialized", {})
    if request(2, "ping", {}) != {}:
        raise ValueError("ping did not return an empty result")
    tools = request(3, "tools/list", {}).get("tools")
    if (
        not isinstance(tools, list)
        or len(tools) != len(TOOL_BACKGROUNDS)
        or not all(isinstance(tool, dict) and isinstance(tool.get("name"), str) for tool in tools)
        or {tool["name"] for tool in tools} != set(TOOL_BACKGROUNDS)
    ):
        raise ValueError("tools/list did not return the expected Cygnus tools")
    for tool in tools:
        if tool["name"] in ("cygnus_feedback", "cygnus_accounts"):
            if tool.get("_meta", {}).get("ui", {}).get("visibility") != ["model", "app"]:
                raise ValueError(f"{tool['name']} must be visible to the model and app")
    monitor_tool = next(tool for tool in tools if tool["name"] == "cygnus_monitor")
    if monitor_tool.get("icons") != icons:
        raise ValueError("cygnus_monitor.icons must match serverInfo.icons")
    result = request(4, "tools/call", {"name": "cygnus_status", "arguments": {}})
    if result.get("isError") is not False:
        raise ValueError("cygnus_status returned an error")
    try:
        item = result["content"][0]
        status = json.loads(item["text"], parse_constant=reject_json_constant)
        if item.get("type") != "text" or status["tasks"] != []:
            raise ValueError("expected an empty task list")
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise ValueError(f"Invalid cygnus_status result: {exc}") from exc

    def monitor_resource(items):
        if isinstance(items, list):
            return next((
                item for item in items if isinstance(item, dict)
                and item.get("uri") == MONITOR_URI and item.get("mimeType") == MONITOR_MIME
            ), None)
        return None

    resources = request(5, "resources/list", {}).get("resources")
    listed = monitor_resource(resources)
    if not listed or (listed.get("name"), listed.get("title")) != ("cygnus_studio", "Cygnus Studio"):
        raise ValueError("resources/list did not list the MCP Apps monitor")
    if listed.get("icons") != icons:
        raise ValueError("The monitor resource icons must match serverInfo.icons")
    contents = request(6, "resources/read", {"uri": MONITOR_URI}).get("contents")
    resource = monitor_resource(contents)
    html = resource.get("text") if resource else None
    if not isinstance(html, str) or not html.strip():
        raise ValueError("resources/read did not return monitor HTML")
    monitor = request(7, "tools/call", {"name": "cygnus_monitor", "arguments": {}})
    if monitor.get("isError") is not False or not isinstance(monitor.get("structuredContent"), dict):
        raise ValueError("cygnus_monitor did not return a structured snapshot")
    snapshot = monitor["structuredContent"]
    if snapshot.get("total") != 0 or snapshot.get("tasks") != []:
        raise ValueError("cygnus_monitor did not return an empty task list for the temporary state")
    analytics = snapshot.get("analytics")
    if not isinstance(analytics, dict) or analytics.get("overall", {}).get("task_count") != 0:
        raise ValueError("cygnus_monitor did not return empty analytics for the temporary state")

    accounts = request(8, "tools/call", {"name": "cygnus_accounts", "arguments": {}})
    if accounts.get("isError") is not False or not isinstance(accounts.get("structuredContent"), dict):
        raise ValueError("cygnus_accounts did not return a structured snapshot")
    for response in (snapshot, accounts["structuredContent"]):
        summary = response.get("accounts")
        items = summary.get("items") if isinstance(summary, dict) else None
        if (not isinstance(items, list) or not all(isinstance(item, dict) for item in items)
                or [item.get("id") for item in items if item.get("is_primary", True)] != [
                    "claude_code", "codex", "antigravity"]
                or {item.get("base_provider") or item.get("id") for item in items} != {
                    "claude_code", "codex", "antigravity"}):
            raise ValueError("Expected all three account providers in the snapshot")


def check_handshake(server, entry=None):
    name = "mcp_stdio_handshake"
    root = server.parent.parent
    logo_path = root / "assets" / "logo.svg"
    try:
        logo = logo_path.read_bytes() if logo_path.is_file() else None
        with tempfile.TemporaryDirectory(prefix="cygnus-doctor-") as state, tempfile.TemporaryFile() as stderr:
            command = [sys.executable, str(server)]
            env = os.environ.copy()
            if entry:
                executable, args, overrides = entry.get("command"), entry.get("args"), entry.get("env", {})
                if not isinstance(executable, str) or not executable_path(executable):
                    raise ValueError(f"MCP command executable not found: {executable}")
                if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
                    raise ValueError("MCP command args must be a list of strings")
                if not isinstance(overrides, dict) or not all(isinstance(value, str) for value in overrides.values()):
                    raise ValueError("MCP command env must map names to strings")
                command = [executable_path(executable), *(arg.replace("${PLUGIN_ROOT}", str(root)) for arg in args)]
                env.update({key: value.replace("${PLUGIN_ROOT}", str(root)) for key, value in overrides.items()})
                env["PLUGIN_ROOT"] = str(root)
            # The monitor bootstraps its caches. Keep the stdio probe off live accounts.
            env.update(CYGNUS_STATE_DIR=state, CYGNUS_DISABLE_COMPOSER_UI="1", PYTHONUNBUFFERED="1",
                       CYGNUS_CLAUDE_DIR=str(Path(state) / "claude"),
                       ANTIGRAVITY_BRAIN_DIR=str(Path(state) / "brain"),
                       CODEX_BIN=sys.executable, CLAUDE_BIN=sys.executable, AGY_BIN=sys.executable)
            process = subprocess.Popen(
                command,
                env=env,
                cwd=state,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=stderr,
            )
            with process.stdin, process.stdout:
                output = queue.Queue()
                reader = threading.Thread(target=read_stdout, args=(process.stdout, output), daemon=True)
                reader.start()
                error = None
                try:
                    exchange(process, output, logo)
                    process.stdin.close()
                    try:
                        code = process.wait(timeout=TIMEOUT)
                    except subprocess.TimeoutExpired as exc:
                        raise ValueError("Server did not exit after stdin closed") from exc
                    if code:
                        raise ValueError(f"Server exited with code {code}")
                    try:
                        if output.get(timeout=TIMEOUT) is not None:
                            raise ValueError("Server sent unexpected stdout after the last reply")
                    except queue.Empty as exc:
                        raise ValueError("Server stdout did not close") from exc
                except (OSError, ValueError) as exc:
                    error = str(exc)
                finally:
                    if process.poll() is None:
                        process.terminate()
                        try:
                            process.wait(timeout=TIMEOUT)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait()
                if error:
                    stderr.seek(max(0, stderr.tell() - 1500))
                    detail = stderr.read().decode("utf-8", errors="replace").strip()
                    return check(name, "FAIL", f"{error}\n{detail}" if detail else error)
    except (OSError, ValueError) as exc:
        return check(name, "FAIL", str(exc))
    return check(
        name, "PASS",
        "initialize, ping, tools/list, cygnus_status, resources/list, resources/read, cygnus_monitor, cygnus_accounts, SVG icons, and clean exit",
    )


def main():
    configure_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gemini-dir", type=Path, default=Path.home() / ".gemini")
    parser.add_argument("--repo-only", action="store_true", help="Check the repository without using an installation")
    parser.add_argument("--codex-bin", metavar="PATH", help="Codex executable to probe")
    parser.add_argument("--json", action="store_true", help="Print the report as JSON")
    args = parser.parse_args()

    gemini = args.gemini_dir.expanduser().absolute()
    root = REPO_ROOT if args.repo_only else gemini / "config" / "plugins" / SERVER_NAME
    server = root / "mcp" / "server.py"
    entry, config_check = read_config(root / "mcp_config.json")

    checks = [
        check("python_version", "PASS" if sys.version_info >= (3, 9) else "FAIL", sys.version.split()[0]),
        probe_version("git_cli", executable_path("git") or "git"),
        check_codex(args, entry),
        check_files(root, repo_only=args.repo_only),
        config_check,
        check_hooks(root / "hooks.json"),
        check_rules(root / "rules" / "AGENTS.md"),
    ]
    if not args.repo_only:
        checks.append(check_cli_statusline(gemini / "antigravity-cli" / "settings.json",
                                           root / "scripts" / "statusline.py"))
    checks.append(check_handshake(server, entry))
    ok = all(item["status"] != "FAIL" for item in checks)
    if args.json:
        print(json.dumps({"ok": ok, "checks": checks}, indent=2))
    else:
        print(f"{'Check':<21} {'Status':<6} Details")
        for item in checks:
            print(f"{item['name']:<21} {item['status']:<6} {item['message']}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
