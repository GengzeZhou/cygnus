"""End-to-end MCP tests using a local, deterministic Codex fixture."""

import base64
import importlib.util
import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from platform_fixture import WINDOWS, environment, script_executable

ROOT = Path(__file__).resolve().parent.parent
SERVER = ROOT / "mcp" / "server.py"
sys.path.insert(0, str(SERVER.parent))

import quota_sources
from cygnus_platform import read_json_file

TOOL_NAMES = {
    "cygnus_dispatch", "cygnus_resume", "cygnus_status", "cygnus_cancel", "cygnus_cleanup_worktree",
    "cygnus_monitor", "cygnus_feedback", "cygnus_accounts",
}
MONITOR_URI = "ui://cygnus/monitor.html"
MONITOR_MIME = "text/html;profile=mcp-app"
SESSION = "01234567-89ab-cdef-0123-456789abcdef"
USAGE = {"input_tokens": 12, "output_tokens": 4}
TIMEOUT = 10
WEEKLY_QUOTA = {"rateLimits": {
    "limitId": "codex", "planType": "prolite",
    "primary": {"usedPercent": 78, "windowDurationMins": 10080, "resetsAt": 1796148683},
    "secondary": None,
}}
DUAL_QUOTA = {"rateLimits": {
    **WEEKLY_QUOTA["rateLimits"], "planType": "pro",
    "secondary": {"usedPercent": 16, "windowDurationMins": 300},
}}
MOCK_CODEX = """#!/usr/bin/env python3
import json
import os
import subprocess
import sys
import time
from pathlib import Path

args = sys.argv[1:]
sync = Path(os.environ["MOCK_CODEX_SYNC"])
if args[0] == "app-server":
    assert args == ["app-server", "--listen", "stdio://"], args
    with (sync / "quota-calls.log").open("a", encoding="utf-8") as stream:
        stream.write(str(os.getpid()) + "\\n")
    initialize = json.loads(sys.stdin.readline())
    assert initialize["id"] == 1 and initialize["method"] == "initialize"
    assert initialize["params"]["clientInfo"]["name"] == "cygnus"
    assert initialize["params"]["clientInfo"]["version"]
    print(json.dumps({"method": "fixture/unrelated"}))
    print(json.dumps({"id": 1, "result": {}}), flush=True)
    assert json.loads(sys.stdin.readline()) == {"method": "initialized"}
    assert json.loads(sys.stdin.readline()) == {"id": 2, "method": "account/rateLimits/read"}
    if os.environ.get("MOCK_CODEX_QUOTA_STALL") or (sync / "quota-stall").exists():
        sys.stdout.write('{"id":2,')
        sys.stdout.flush()
        (sync / "quota-partial-response").touch()
        time.sleep(60)
    if os.environ.get("MOCK_CODEX_QUOTA_FAIL") or (sync / "quota-fail").exists():
        print(json.dumps({"id": 2, "error": {"code": -32000, "message": "No subscription"}}), flush=True)
    else:
        quota_file = os.environ.get("MOCK_CODEX_QUOTA_FILE")
        payload = (Path(quota_file).read_text(encoding="utf-8") if quota_file and Path(quota_file).is_file()
                   else os.environ.get("MOCK_CODEX_QUOTA_JSON", "{}"))
        print(json.dumps({"id": 2, "result": json.loads(payload)}), flush=True)
    sys.exit(0)

if args == ["--version"]:
    print("codex-cli 0.167.1")
    sys.exit(0)
if args == ["login", "status"]:
    print("Logged in using ChatGPT", file=sys.stderr)
    sys.exit(0)
if args == ["login"]:
    print("Browser: https://example.invalid/authorize")
    print("Enter this one-time code: TEST-1234")
    sys.exit(0)

assert args[0] == "exec" and args[-1] == "-" and "--json" in args, args
report_path = Path(args[args.index("-o") + 1])
prompt = sys.stdin.read()
session = "01234567-89ab-cdef-0123-456789abcdef"
workdir = Path.cwd()
record = {"args": args, "cwd": str(workdir), "prompt": prompt, "pid": os.getpid()}
report_path.with_name("mock-" + report_path.name).write_text(json.dumps(record), encoding="utf-8")

def event(event_type, **data):
    print(json.dumps({"type": event_type, **data}), flush=True)

def wait_for(path):
    deadline = time.monotonic() + 15
    while not path.exists():
        if time.monotonic() >= deadline:
            raise RuntimeError("Timed out waiting for " + str(path))
        time.sleep(0.01)

event("thread.started", thread_id=session)
if prompt.startswith("parallel-"):
    (sync / prompt).touch()
    wait_for(sync / "release")
elif prompt in ("slow", "slow tree"):
    if prompt == "slow tree":
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(90)"],
                                 stdin=subprocess.DEVNULL, stdout=sys.stdout, stderr=sys.stderr)
        (sync / "descendant").write_text(str(child.pid), encoding="utf-8")
    time.sleep(60)
elif prompt == "observe":
    event("turn.started")
    event("item.started", item={"type": "command_execution", "command": "/bin/zsh -lc 'printf  hello'"})
    wait_for(sync / "show-file")
    event("item.started", item={"type": "file_change", "changes": [{"path": "main.py"}]})
    wait_for(sync / "show-message")
    event("item.completed", item={"type": "agent_message", "text": "Finished the live edit."})
    wait_for(sync / "finish")
elif prompt == "observe-rollout-only":
    event("turn.started")
    wait_for(sync / "finish")
elif prompt == "activity-burst":
    for index in range(12):
        event("item.started", item={"type": "reasoning", "id": str(index)})
    event("item.completed", item={"type": "command_execution", "command": "/bin/bash -lc 'git status'",
                                  "exit_code": 1})
    event("item.completed", item={"type": "error", "message": "notice about --dangerously-bypass-hook-trust"})
elif prompt == "fail-turn":
    event("turn.failed", error={"message": "Error: request rejected for thread " + session})
    event("turn.failed")
    event("error", message="Codex is ignoring a hook")
    event("error", message="notice about --dangerously-bypass-hook-trust")
    print("Error: stderr fallback", file=sys.stderr)
    sys.exit(0)
elif prompt == "fail-stderr":
    raise ValueError("invalid session configuration")
elif prompt == "recover from failure":
    event("error", message="notice about --dangerously-bypass-hook-trust")

if args[1] == "resume":
    assert args[-2] == session, args
else:
    assert Path(args[args.index("-C") + 1]) == workdir, args
tracked = workdir / "tracked.txt"
if tracked.exists():
    with tracked.open("a", encoding="utf-8") as stream:
        stream.write(prompt + "\\n")
report = {
    "status": "completed",
    "summary": "Handled " + prompt,
    "files_changed": ["tracked.txt"] if tracked.exists() else [],
    "commands_run": [],
    "tests_summary": "mock",
    "open_issues": [],
}
report_path.write_text(json.dumps(report), encoding="utf-8")
event("item.completed", item={"type": "agent_message", "text": json.dumps(report)})
if prompt == "observe-rollout-only":
    event("turn.completed")
else:
    event("turn.completed", usage={"input_tokens": 12, "output_tokens": 4})
"""


def read_json(path):
    return read_json_file(path)


def load_server():
    spec = importlib.util.spec_from_file_location("cygnus_server", SERVER)
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    return server


class ServerHarness(unittest.TestCase):
    claude_task_script = ""

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="cygnus-tests-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.state = self.root / "state"
        self.sync = self.root / "sync"
        self.sync.mkdir()
        self.mock_quota = self.sync / "quota-payload.json"
        self.quota_calls = self.sync / "quota-calls.log"
        self.quota_cache = self.state / "quota.json"
        self.codex_home = self.root / "codex-home"
        self.codex_home.mkdir()
        self.monitor_html = self.root / "fixture-monitor.html"
        home = self.root / "home"
        home.mkdir()
        fake = script_executable(self.root / "mock-codex", MOCK_CODEX)
        self.claude_quota = self.sync / "claude-usage.json"
        fake_claude = script_executable(self.root / "mock-claude", f"""#!/usr/bin/env python3
import sys
from pathlib import Path
if sys.argv[1:] == ["auth", "status", "--json"]:
    print('{{"loggedIn": true, "email": "fixture@example.invalid", "subscriptionType": "team"}}')
    sys.exit(0)
if sys.argv[1:] == ["--version"]:
    print("2.0.0")
    sys.exit(0)
if sys.argv[1:] == ["-p", "/usage", "--no-session-persistence", "--strict-mcp-config",
                    "--mcp-config", '{{"mcpServers":{{}}}}', "--output-format", "json"]:
    path = Path({str(self.claude_quota)!r})
    print(path.read_text(encoding="utf-8") if path.is_file() else "[]")
    sys.exit(0)
""" + (self.claude_task_script or 'raise AssertionError(sys.argv[1:])\n'))
        self.env = {name: value for name, value in environment().items()
                    if not name.startswith(("GIT_", "MOCK_CODEX_"))}
        self.env.update(
            HOME=str(home),
            USERPROFILE=str(home),
            GIT_CEILING_DIRECTORIES=str(self.root.parent),
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            CODEX_BIN=str(fake),
            CLAUDE_BIN=str(fake_claude),
            AGY_BIN=sys.executable,
            CODEX_HOME=str(self.codex_home),
            CLAUDE_CONFIG_DIR=str(home / ".claude"),
            CYGNUS_CLAUDE_DIR=str(home / ".claude" / "projects"),
            CYGNUS_STATE_DIR=str(self.state),
            CYGNUS_MONITOR_HTML=str(self.monitor_html),
            CYGNUS_DISABLE_COMPOSER_UI="1",
            MOCK_CODEX_SYNC=str(self.sync),
            MOCK_CODEX_QUOTA_FILE=str(self.mock_quota),
        )
        self.stderr = tempfile.TemporaryFile()
        self.addCleanup(self.stderr.close)
        self.process = subprocess.Popen(
            [sys.executable, str(SERVER)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self.stderr,
            env=self.env,
        )
        self.responses = queue.Queue()
        self.deferred = {}
        self.notifications = []
        self.server_killed = False
        self.request_id = 0
        self.reader = threading.Thread(target=self.read_stdout, daemon=True)
        self.addCleanup(self.close_server)
        self.reader.start()

    def read_stdout(self):
        for line in self.process.stdout:
            self.responses.put(line)
        self.responses.put(None)

    def server_log(self):
        self.stderr.seek(0)
        return self.stderr.read().decode("utf-8", errors="replace")

    def close_server(self):
        try:
            self.process.stdin.close()
            try:
                code = self.process.wait(timeout=TIMEOUT)
            except subprocess.TimeoutExpired:
                self.process.terminate()
                try:
                    self.process.wait(timeout=TIMEOUT)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait()
                self.fail("MCP server did not exit after stdin closed")
            if self.server_killed:
                self.assertNotEqual(code, 0)
            else:
                self.assertEqual(code, 0, self.server_log())
        finally:
            self.reader.join(timeout=TIMEOUT)
            self.process.stdout.close()
        self.assertFalse(self.deferred, f"Unexpected buffered responses: {self.deferred}")
        self.assertIsNone(self.responses.get_nowait(), "Unexpected stdout after the final response")

    def send(self, method, params=None, *, notification=False):
        message = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if not notification:
            self.request_id += 1
            message["id"] = self.request_id
        self.process.stdin.write(json.dumps(message).encode("utf-8") + b"\n")
        self.process.stdin.flush()
        return message.get("id")

    def receive(self, request_id):
        deadline = time.monotonic() + TIMEOUT
        while request_id not in self.deferred:
            try:
                line = self.responses.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty:
                self.fail(f"No response for request {request_id}\n{self.server_log()}")
            self.assertIsNotNone(line, self.server_log())
            reply = json.loads(line)
            self.assertEqual(reply["jsonrpc"], "2.0")
            if "id" not in reply:
                self.notifications.append(reply)
                continue
            self.assertNotIn(reply["id"], self.deferred)
            self.deferred[reply["id"]] = reply
        return self.deferred.pop(request_id)

    def send_tool(self, name, **arguments):
        return self.send("tools/call", {"name": name, "arguments": arguments})

    def tool_result(self, request_id, *, error=False):
        result = self.receive(request_id)["result"]
        self.assertIs(result["isError"], error, result)
        content, = result["content"]
        self.assertEqual(content["type"], "text")
        return json.loads(content["text"])

    def call(self, name, *, error=False, **arguments):
        return self.tool_result(self.send_tool(name, **arguments), error=error)

    def git(self, workdir, *args):
        result = subprocess.run(
            ["git", *args], cwd=workdir, env=self.env, capture_output=True, text=True, timeout=TIMEOUT
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def make_repo(self):
        workdir = self.root / ("工作目录 with spaces" if WINDOWS else "repo with spaces")
        workdir.mkdir()
        self.git(workdir, "init", "-q")
        (workdir / "tracked.txt").write_text("original\n", encoding="utf-8")
        self.git(workdir, "add", "tracked.txt")
        self.git(workdir, "-c", "user.name=Test User", "-c", "user.email=test@example.invalid",
                 "-c", "commit.gpgSign=false", "commit", "-qm", "Initial commit")
        return workdir

    def await_files(self, *paths):
        deadline = time.monotonic() + TIMEOUT
        while not all(path.is_file() for path in paths):
            if time.monotonic() >= deadline:
                self.fail(f"Mock did not create {paths}\n{self.server_log()}")
            time.sleep(0.01)

    def await_meta(self, task_id, predicate):
        path = self.state / "tasks" / task_id / "meta.json"
        self.await_files(path)
        deadline = time.monotonic() + TIMEOUT
        while True:
            meta = read_json(path)
            if predicate(meta):
                return meta
            self.assertLess(time.monotonic(), deadline, f"Expected activity missing from {meta}")
            time.sleep(0.01)

    def append_rollout(self, *entries):
        rollout_dir = self.codex_home / "sessions" / "2024" / "01" / "09"
        rollout_dir.mkdir(parents=True, exist_ok=True)
        with (rollout_dir / f"rollout-2024-01-09T11-00-{SESSION}.jsonl").open("a", encoding="utf-8") as stream:
            for entry in entries:
                stream.write((entry if isinstance(entry, str) else json.dumps(entry)) + "\n")

    def monitor(self, **arguments):
        result = self.receive(self.send_tool("cygnus_monitor", **arguments))["result"]
        self.assertIs(result["isError"], False)
        self.assertEqual(result["content"][0]["type"], "text")
        return result["structuredContent"], result["content"][0]["text"]


class ServerTests(ServerHarness):
    def record_failed_task(self, task_id, round_num=1, **metadata):
        task = self.state / "tasks" / task_id
        task.mkdir(parents=True)
        (task / "meta.json").write_text(json.dumps({
            "task_id": task_id, "round": round_num, "status": "failed", "duration_seconds": 8.75,
            "current_activity": "failed (8.75s)", "recent_activities": [], **metadata,
        }))
        (task / f"events-r{round_num}.jsonl").touch()
        return task

    def test_historical_failure_prefers_user_facing_stderr_error(self):
        task = self.record_failed_task("historical-failure", round_num=3)
        (task / "stderr-r3.log").write_text(
            "2026-11-24T14:14:54.709056Z ERROR codex_core::session::session: failed to initialize thread "
            "persistence: thread-store conflict: thread 01a20dd4-131d-7ae2-9d6d-3ed7bb1e5268 already has an active writer\n"
            "2026-11-24T14:14:54.711884Z ERROR codex_core::session: Failed to create session: thread-store conflict: "
            "thread 01a20dd4-131d-7ae2-9d6d-3ed7bb1e5268 already has an active writer\n"
            "2026-11-24T14:14:54.857020Z ERROR codex_models_manager::manager: failed to refresh available models: "
            "request timed out\n"
            "Error: thread/resume: thread/resume failed: thread 01a20dd4-131d-7ae2-9d6d-3ed7bb1e5268 "
            "already has an active writer (code -32600)\n"
        )
        expected = {"kind": "error", "text": "thread/resume failed: thread 01a20dd4 already has an active writer (code -32600)"}
        self.assertEqual(self.monitor()[0]["tasks"][0]["latest_activity"], expected)
        self.assertEqual(self.call("cygnus_status", task_id=task.name)["latest_activity"], expected)
        self.assertNotIn("error_summary", read_json(task / "meta.json"))

    def test_failed_task_prefers_stderr_exception_over_command(self):
        task = self.record_failed_task(
            "traceback-failure", recent_activities=[{"kind": "cmd_done", "text": "✓ git status"}],
        )
        (task / "stderr-r1.log").write_text(
            'Traceback (most recent call last):\n  File "runner.py", line 3, in <module>\n'
            '    raise ValueError("invalid settings")\n    ^~~~~\nValueError: invalid settings\n'
            '    at launcher (index.js:5:1)\nError: Codex is ignoring a hook\n'
        )
        activity = self.monitor()[0]["tasks"][0]["latest_activity"]
        self.assertEqual(activity, {"kind": "error", "text": "ValueError: invalid settings"})

    def test_failed_task_uses_only_valid_recorded_stderr_path(self):
        task_id = "recorded-stderr"
        recorded_path = self.state / "tasks" / task_id / "legacy-stderr.log"
        self.record_failed_task(task_id, current_stderr_file=str(recorded_path))
        recorded_path.write_text(
            "\x1b[31m2026-11-24T14:14:54.709056Z ERROR codex_core::session:\x1b[0m unable to open session\n"
            "2026-11-24T14:14:55Z WARN codex_core::session: shutdown in progress\n"
        )
        self.assertEqual(self.monitor()[0]["tasks"][0]["latest_activity"],
                         {"kind": "error", "text": "unable to open session"})

        recorded_path.unlink()
        outside = self.root / "unrelated.log"
        outside.write_text("Error: unrelated failure\n")
        try:
            recorded_path.symlink_to(outside)
        except OSError as exc:
            if not WINDOWS or getattr(exc, "winerror", None) != 1314:
                raise
            self.record_failed_task(task_id, current_stderr_file=str(outside))
        self.assertEqual(self.monitor()[0]["tasks"][0]["latest_activity"],
                         {"kind": "error", "text": "failed (8.75s)"})

    def test_failed_task_without_error_reason_keeps_status_fallback(self):
        task = self.record_failed_task(
            "missing-reason",
            recent_activities=[{"kind": "error", "text": "turn.failed"},
                               {"text": "⚠ thread.started"},
                               {"kind": "error", "text": "⚠ notice about --dangerously-bypass-hook-trust"}],
        )
        for stderr_exists in (False, True):
            with self.subTest(stderr_exists=stderr_exists):
                if stderr_exists:
                    (task / "stderr-r1.log").touch()
                activity = self.call("cygnus_status")["tasks"][0]["latest_activity"]
                self.assertEqual(activity, {"kind": "error", "text": "failed (8.75s)"})

    def test_failed_dispatch_persists_turn_reason_and_successful_resume_clears_it(self):
        task_id = "turn-failure"
        task = self.state / "tasks" / task_id
        result = self.call("cygnus_dispatch", error=True, task_id=task_id, workdir=str(self.root), spec="fail-turn")
        expected = "request rejected for thread 01234567"
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(read_json(task / "meta.json")["error_summary"], expected)
        status = self.call("cygnus_status", task_id=task_id)
        self.assertEqual(status["error_summary"], expected)
        self.assertEqual(status["latest_activity"], {"kind": "error", "text": expected})
        self.assertIn(f"⚠ {expected}", status["recent_events"])

        result = self.call("cygnus_resume", task_id=task_id, feedback="recover from failure")
        self.assertEqual(result["status"], "completed")
        self.assertIsNone(read_json(task / "meta.json")["error_summary"])
        status = self.call("cygnus_status", task_id=task_id)
        self.assertIsNone(status["error_summary"])
        self.assertEqual(status["latest_activity"]["kind"], "report")

    def test_failed_dispatch_persists_stderr_reason(self):
        task_id = "stderr-failure"
        result = self.call("cygnus_dispatch", error=True, task_id=task_id, workdir=str(self.root), spec="fail-stderr")
        self.assertEqual(result["status"], "failed")
        meta = read_json(self.state / "tasks" / task_id / "meta.json")
        self.assertEqual(meta["error_summary"], "ValueError: invalid session configuration")

    def test_launch_oserror_is_persisted_and_surfaced(self):
        Path(self.env["CODEX_BIN"]).write_text("invalid executable format\n")
        task_id = "launch-failure"
        result = self.call("cygnus_dispatch", error=True, task_id=task_id, workdir=str(self.root), spec="launch",
                           provider="codex")
        self.assertEqual(result["status"], "failed")
        if WINDOWS:
            self.assertNotEqual(result["exit_code"], 0)
        else:
            self.assertIsNone(result["exit_code"])
        meta = read_json(self.state / "tasks" / task_id / "meta.json")
        if WINDOWS:
            self.assertRegex(meta["error_summary"], r"\[WinError (193|216)\]")
        else:
            self.assertIn("[Errno 8]", meta["error_summary"])
        self.assertEqual(self.monitor()[0]["tasks"][0]["latest_activity"],
                         {"kind": "error", "text": meta["error_summary"]})

    def test_json_rpc_protocol(self):
        initialized = self.receive(self.send("initialize", {"protocolVersion": "2025-03-26"}))
        server_info = initialized["result"]["serverInfo"]
        self.assertEqual((server_info["name"], server_info["title"], server_info["version"]), ("cygnus", "Cygnus", "1.1.0"))
        icon, = server_info["icons"]
        self.assertEqual(icon["mimeType"], "image/svg+xml")
        self.assertEqual(icon["sizes"], ["any"])
        header, encoded = icon["src"].split(",", 1)
        self.assertEqual(header, "data:image/svg+xml;base64")
        self.assertEqual(base64.b64decode(encoded, validate=True), (SERVER.parent.parent / "assets" / "logo.svg").read_bytes())
        self.assertEqual(initialized["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(initialized["result"]["capabilities"], {
            "tools": {"listChanged": False}, "resources": {"listChanged": False}, "logging": {},
        })
        self.send("notifications/initialized", notification=True)
        self.assertEqual(self.receive(self.send("ping"))["result"], {})
        tools = self.receive(self.send("tools/list"))["result"]["tools"]
        self.assertEqual(len(tools), len(TOOL_NAMES))
        self.assertEqual({tool["name"] for tool in tools}, TOOL_NAMES)
        for tool in tools:
            self.assertEqual(tool["inputSchema"]["type"], "object")
        self.assertEqual(self.receive(self.send("no/such/method"))["error"]["code"], -32601)
        self.process.stdin.write(b"{bad json\n")
        self.process.stdin.flush()
        self.assertEqual(self.receive(None)["error"]["code"], -32700)
        unknown = self.receive(self.send_tool("unknown_tool"))
        self.assertEqual(unknown["error"]["code"], -32602)
        invalid = self.receive(self.send("tools/call", {
            "name": "cygnus_monitor", "_meta": {"progressToken": True},
        }))
        self.assertEqual(invalid["error"]["code"], -32602)

    def test_mcp_apps_resource_and_tool_discovery(self):
        extension = "io.modelcontextprotocol/ui"
        initialized = self.receive(self.send("initialize", {
            "protocolVersion": "2025-11-25",
            "capabilities": {"extensions": {extension: {"mimeTypes": [MONITOR_MIME]}}},
        }))
        self.assertEqual(initialized["result"]["capabilities"]["extensions"], {extension: {}})
        tools = {tool["name"]: tool for tool in self.receive(self.send("tools/list"))["result"]["tools"]}
        icons = initialized["result"]["serverInfo"]["icons"]
        self.assertEqual(tools["cygnus_monitor"]["icons"], icons)
        src = icons[0]["src"]
        monitor_meta = tools["cygnus_monitor"]["_meta"]
        self.assertEqual(tools["cygnus_monitor"]["inputSchema"]["properties"]["refresh_quota"],
                         {"type": "boolean", "default": False})
        self.assertEqual(monitor_meta["ui"], {"resourceUri": MONITOR_URI, "visibility": ["model", "app"]})
        self.assertEqual(monitor_meta["com.google.antigravity/ui"], {
            "icon": src,
            "entrypoints": [
                {"type": "aux_pane", "title": "Cygnus", "icon": src},
                {"type": "global", "title": "Cygnus", "icon": src},
            ],
        })
        for name in ("cygnus_status", "cygnus_cancel", "cygnus_accounts"):
            self.assertEqual(tools[name]["_meta"]["ui"]["visibility"], ["model", "app"])
        for name in ("cygnus_dispatch", "cygnus_resume"):
            provider = tools[name]["inputSchema"]["properties"]["provider"]
            self.assertEqual(provider["enum"], ["auto", "claude_code", "codex", "agy_claude"])
            self.assertEqual(provider["default"], "auto")
        accounts = tools["cygnus_accounts"]["inputSchema"]["properties"]
        self.assertEqual(accounts["action"], {
            "type": "string", "default": "status",
            "enum": ["status", "refresh", "login", "add", "remove", "set_default", "logout"],
        })
        self.assertEqual(accounts["provider"], {"type": "string", "enum": ["claude_code", "codex", "antigravity"]})
        resource, = self.receive(self.send("resources/list"))["result"]["resources"]
        self.assertEqual(resource["uri"], MONITOR_URI)
        self.assertEqual((resource["name"], resource["title"]), ("cygnus_studio", "Cygnus Studio"))
        self.assertEqual(resource["mimeType"], MONITOR_MIME)
        self.assertEqual(resource["icons"], icons)
        failure = self.receive(self.send("resources/read", {"uri": "ui://cygnus/missing"}))
        self.assertEqual(failure["error"]["code"], -32002)

        def read_monitor():
            response = self.receive(self.send("resources/read", {"uri": MONITOR_URI}))
            return response["result"]["contents"][0]

        self.assertTrue(read_monitor()["text"].lower().startswith("<!doctype html>"))
        for message in ("Monitor fixture one", "Monitor fixture two"):
            html = f"<!doctype html><title>Monitor</title><p>{message}</p>"
            self.monitor_html.write_text(html, encoding="utf-8")
            self.assertEqual(read_monitor(), {
                "uri": MONITOR_URI, "mimeType": MONITOR_MIME, "text": html,
                "_meta": {"ui": {"prefersBorder": False}},
            })
        payload, contents = self.monitor()
        self.assertEqual(payload["active_count"], 0)
        self.assertEqual(payload["total"], 0)
        self.assertEqual(payload["tasks"], [])
        self.assertIsNone(payload["selected_task"])
        self.assertIn("0 active", contents)

    def test_accounts_refresh_status_and_login_share_the_monitor_snapshot(self):
        def accounts(**args):
            result = self.receive(self.send_tool("cygnus_accounts", **args))["result"]
            self.assertFalse(result["isError"])
            self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])
            return result["structuredContent"]

        self.mock_quota.write_text(json.dumps(DUAL_QUOTA), encoding="utf-8")
        self.claude_quota.write_text('{"result": "Current session: 1% used"}', encoding="utf-8")
        refresh = accounts(action="refresh")
        self.assertEqual(refresh["quota"], read_json(self.quota_cache))
        self.assertEqual(refresh["accounts"], read_json(self.state / "accounts.json"))
        self.assertEqual(refresh["accounts"]["connected_count"], 2)
        items = refresh["accounts"]["items"]
        self.assertEqual([item["id"] for item in items], ["claude_code", "codex", "antigravity"])
        self.assertEqual(items[0]["account_label"], "fixture@example.invalid")
        self.assertEqual(items[1]["account_label"], "ChatGPT (pro)")
        self.assertEqual(items[2]["status"], "signed_out")
        self.assertEqual(accounts(), refresh)
        self.assertEqual(self.monitor()[0]["accounts"], refresh["accounts"])

        login = accounts(action="login", provider="codex")
        self.assertEqual(login, {
            **refresh, "launched": True, "provider": "codex", "account_id": "codex",
            "auth_mode": "browser", "command": "codex login",
            "url": "https://example.invalid/authorize", "device_code": "TEST-1234",
            "message": "Browser sign-in opened. Complete login in your browser, then click Verify Status.",
        })
        self.assertIn("provider must be", self.call("cygnus_accounts", action="login", error=True)["error"])
        self.assertIn("action must be", self.call("cygnus_accounts", action="install", error=True)["error"])

    def test_dispatch_refreshes_quota_and_monitor_reads_the_cache(self):
        self.claude_quota.write_text('{"result": "Current session: 1% used"}', encoding="utf-8")
        self.mock_quota.write_text(json.dumps(WEEKLY_QUOTA), encoding="utf-8")
        task = self.call("cygnus_dispatch", workdir=str(self.root), spec="check quota")
        self.assertEqual(task["status"], "completed")
        self.await_files(self.quota_cache)
        cached = read_json(self.quota_cache)
        self.assertEqual(cached["windows"][0]["remaining_percent"], 22)
        self.assertEqual([p["id"] for p in cached["providers"]], ["claude_code", "codex"])
        invocations = self.quota_calls.read_text().splitlines()
        self.assertEqual(len(invocations), 1)

        for _ in range(3):
            snapshot, summary = self.monitor()
            self.assertEqual(snapshot["quota"], cached)
            self.assertEqual(summary.splitlines()[0], "Cygnus: 0 active, 1 total")
        self.assertEqual(self.quota_calls.read_text().splitlines(), invocations)

    def test_monitor_refreshes_quota_synchronously_and_preserves_cache_on_error(self):
        self.mock_quota.write_text(json.dumps(WEEKLY_QUOTA), encoding="utf-8")
        first, _ = self.monitor(limit=0, refresh_quota=True)
        self.assertEqual(first["quota"], read_json(self.quota_cache))
        self.assertEqual([window["label"] for window in first["quota"]["windows"]], ["7d"])

        self.mock_quota.write_text(json.dumps(DUAL_QUOTA), encoding="utf-8")
        second, _ = self.monitor(limit=0, refresh_quota=True)
        self.assertEqual(second["quota"], read_json(self.quota_cache))
        self.assertEqual([window["label"] for window in second["quota"]["windows"]], ["5h", "7d"])

        (self.sync / "quota-fail").touch()
        fallback, _ = self.monitor(limit=0, refresh_quota=True)
        self.assertEqual(fallback["quota"], second["quota"])
        self.assertEqual(read_json(self.quota_cache), second["quota"])
        self.assertEqual(len(self.quota_calls.read_text().splitlines()), 3)

    def test_missing_quota_is_bootstrapped_once(self):
        (self.sync / "quota-fail").touch()
        self.assertIsNone(self.monitor()[0]["quota"])
        self.await_files(self.quota_calls)
        deadline = time.monotonic() + TIMEOUT
        while "Could not refresh Codex quota:" not in self.server_log():
            self.assertLess(time.monotonic(), deadline, "Background quota query did not finish")
            time.sleep(0.01)
        for _ in range(3):
            self.assertIsNone(self.monitor()[0]["quota"])
        self.assertFalse(self.quota_cache.exists())
        self.assertEqual(len(self.quota_calls.read_text().splitlines()), 1)

    def test_legacy_quota_is_wrapped_and_refreshed_once_on_first_monitor(self):
        normalized = quota_sources.normalize_quota_payload(WEEKLY_QUOTA)
        self.state.mkdir(exist_ok=True)
        self.quota_cache.write_text(json.dumps(normalized), encoding="utf-8")
        self.mock_quota.write_text(json.dumps(DUAL_QUOTA), encoding="utf-8")
        self.claude_quota.write_text('{"result": "Current session: 3% used"}', encoding="utf-8")

        first, _ = self.monitor(limit=0)
        self.assertEqual([p["id"] for p in first["quota"]["providers"]], ["codex"])
        self.assertEqual(first["quota"]["windows"], normalized["windows"])
        deadline = time.monotonic() + TIMEOUT
        while len(read_json(self.quota_cache).get("providers", [])) < 2:
            self.assertLess(time.monotonic(), deadline, self.server_log())
            time.sleep(0.01)
        refreshed, _ = self.monitor(limit=0)
        self.assertEqual([p["id"] for p in refreshed["quota"]["providers"]], ["claude_code", "codex"])
        self.assertEqual([w["label"] for w in refreshed["quota"]["windows"]], ["5h", "7d"])
        self.assertEqual(len(self.quota_calls.read_text().splitlines()), 1)

    def test_quota_query_times_out_on_partial_reply_and_reaps_process(self):
        server = load_server()
        start = time.monotonic()
        with mock.patch.dict(os.environ, {**self.env, "MOCK_CODEX_QUOTA_STALL": "1"}):
            with self.assertRaisesRegex(TimeoutError, "quota query timed out"):
                server.query_codex_quota(timeout=1)
        self.assertLess(time.monotonic() - start, 4)
        self.assertTrue((self.sync / "quota-partial-response").is_file())
        self.wait_for_pid_exit(server, int(self.quota_calls.read_text()))

    def test_closing_stdio_reaps_background_quota_before_exit(self):
        (self.sync / "quota-stall").touch()
        snapshot, _ = self.monitor()
        self.assertIsNone(snapshot["quota"])
        self.await_files(self.sync / "quota-partial-response")
        pid = int(self.quota_calls.read_text())
        server = load_server()
        self.assertTrue(server.pid_alive(pid))

        self.process.stdin.close()
        self.assertEqual(self.process.wait(timeout=5), 0, self.server_log())
        self.assertFalse(server.pid_alive(pid), f"Quota worker {pid} survived MCP shutdown")

    def test_monitor_on_demand_multi_round_detail(self):
        task = self.state / "tasks" / "review"
        task.mkdir(parents=True)
        prompt = "# Review the ledger\n## Objective\nKeep every round visible."
        (task / "spec.md").write_text(prompt)
        (task / "feedback-r2.md").write_text("Include rollback.")
        (task / "meta.json").write_text(json.dumps({
            "task_id": "review", "session_id": SESSION, "status": "completed", "round": 2,
            "exit_code": 0, "duration_seconds": 2, "effective_workdir": str(self.root), "model": "model-a",
        }))
        report = {"status": "completed", "summary": "Both rounds verified.", "files_changed": ["schema.py"],
                  "commands_run": ["pwd"], "tests_summary": "Passed", "open_issues": []}
        (task / "report-r2.json").write_text(json.dumps(report))
        cmd = {"type": "command_execution", "id": "item1", "command": "/bin/zsh -lc 'pwd'"}
        first = [{"type": "thread.started"}, {"type": "turn.started"},
                 {"type": "item.started", "timestamp": "2025-01-01T00:00:00Z", "item": cmd},
                 {"type": "item.completed", "item": {**cmd, "exit_code": 0, "aggregated_output": "project"}},
                 {"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 5}}]
        second = [{"type": "error", "message": "Noisy --dangerously-bypass-hook-trust warning"},
                  {"type": "item.completed", "item": {"type": "file_change", "id": "item1",
                   "changes": [{"path": str(self.root / "schema.py"), "kind": "add"}]}},
                  {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(report)}},
                  {"type": "turn.completed", "usage": {"input_tokens": 60, "output_tokens": 3}}]
        for n, events in enumerate([first, second], 1):
            (task / f"events-r{n}.jsonl").write_text("\n".join(map(json.dumps, events)))
        default, _ = self.monitor()
        self.assertNotIn("task_detail", default)
        snapshot, _ = self.monitor(task_id="review", include_detail=False)
        summary = snapshot["selected_task"]
        self.assertEqual(summary, default["tasks"][0])
        self.assertEqual(summary["task_title"], "Review the ledger")
        self.assertEqual(summary["prompt_preview"], "Keep every round visible.")
        self.assertEqual(summary["latest_activity"], {"kind": "report", "text": report["summary"]})
        self.assertNotIn("task_detail", snapshot)
        snapshot, _ = self.monitor(task_id="review", include_detail=True, limit=0)
        self.assertEqual(snapshot["selected_task"], summary)
        detail = snapshot["task_detail"]
        self.assertEqual(detail["config"]["session_id"], SESSION)
        self.assertEqual(detail["config"]["effective_model"], "model-a")
        self.assertEqual(detail["config"]["rework_count"], 1)
        self.assertEqual(detail["runtime"]["usage"]["total_tokens"], 168)
        self.assertEqual(detail["runtime"]["event_count"], len(first) + len(second))
        self.assertEqual([p["text"] for p in detail["prompts"]], [prompt, "Include rollback."])
        self.assertEqual([r["prompt_file"] for r in detail["runtime"]["rounds"]], ["spec.md", "feedback-r2.md"])
        messages = detail["messages"]
        self.assertEqual([m["kind"] for m in messages],
                         ["round_start", "command", "turn_status", "round_start", "file_change", "report", "turn_status"])
        self.assertEqual(messages[1]["meta"]["command"], "pwd")
        self.assertEqual(messages[1]["body"], "project")
        self.assertEqual(messages[1]["ts"], first[2]["timestamp"])
        self.assertEqual(messages[4]["meta"]["files"], [{"path": "schema.py", "kind": "add"}])
        self.assertEqual(messages[5]["meta"], report)
        self.assertFalse(detail["messages_truncated"])

    def test_monitor_project_fallback_and_selected_list_limits(self):
        for index in range(22):
            task = self.state / "tasks" / f"session-{index:02}"
            task.mkdir(parents=True)
            meta = {"task_id": task.name, "status": "completed", "effective_workdir": "/work/Atlas",
                    "updated_at": f"2026-01-{index + 1:02}T12:00:00Z"}
            if index == 0:
                meta.update(effective_workdir="/worktrees/session-00", worktree={"repo_root": "/work/HikariDaily"})
            (task / "meta.json").write_text(json.dumps(meta))
        default, _ = self.monitor()
        self.assertEqual(len(default["tasks"]), 20)
        self.assertEqual(default["tasks"][0]["project"], "Atlas")
        home, _ = self.monitor(limit=200)
        self.assertEqual(len(home["tasks"]), 22)
        selected, _ = self.monitor(task_id="session-00", limit=1)
        self.assertEqual(selected["tasks"], [selected["selected_task"]])
        self.assertEqual(selected["selected_task"]["project"], "HikariDaily")
        self.assertIsNone(selected["selected_task"]["requested_workdir"])
        detail, _ = self.monitor(task_id="session-00", limit=0, include_detail=True)
        self.assertEqual(detail["tasks"], [])
        self.assertEqual(detail["task_detail"]["config"]["project"], "HikariDaily")

    def test_monitor_sorts_settled_tasks_by_finished_at_across_feedback(self):
        older = self.state / "tasks" / "older"
        newer = self.state / "tasks" / "newer"
        older.mkdir(parents=True)
        newer.mkdir(parents=True)
        older_meta = {
            "task_id": "older", "status": "completed", "effective_workdir": "/work/Atlas",
            "created_at": "2026-01-01T10:00:00Z", "updated_at": "2026-01-03T12:00:00Z",
            "finished_at": "2026-01-01T12:00:00Z",
        }
        newer_meta = {
            "task_id": "newer", "status": "completed", "effective_workdir": "/work/Atlas",
            "created_at": "2026-01-02T10:00:00Z", "updated_at": "2026-01-02T12:00:00Z",
            "finished_at": "2026-01-02T12:00:00Z",
        }
        (older / "meta.json").write_text(json.dumps(older_meta))
        (newer / "meta.json").write_text(json.dumps(newer_meta))
        feedback = self.receive(self.send_tool("cygnus_feedback", task_id="older", rating=5, verdict="accepted"))["result"]
        self.assertIs(feedback["isError"], False)
        updated_older = json.loads((older / "meta.json").read_text())
        self.assertEqual(updated_older["updated_at"], "2026-01-03T12:00:00Z")
        snapshot, _ = self.monitor(limit=10)
        self.assertEqual([task["task_id"] for task in snapshot["tasks"]], ["newer", "older"])

    def test_monitor_order_uses_round_start_and_recorded_finish_times(self):
        def write_task(task_id, **meta):
            task = self.state / "tasks" / task_id
            task.mkdir(parents=True, exist_ok=True)
            (task / "meta.json").write_text(json.dumps({"task_id": task_id, **meta}))

        write_task("older-finish", status="completed", finished_at="2026-01-01T12:00:00Z",
                   updated_at="2026-01-09T12:00:00Z")
        write_task("newer-finish", status="completed", finished_at="2026-01-02T12:00:00Z")
        feedback = self.receive(self.send_tool("cygnus_feedback", task_id="newer-finish", rating=5))["result"]
        self.assertFalse(feedback["isError"])
        write_task("newer-finish", status="completed", updated_at="2026-01-02T12:00:00Z")

        for alpha_update, beta_update in [(6, 5), (6, 7), (8, 7)]:
            with self.subTest(alpha_update=alpha_update, beta_update=beta_update):
                write_task("alpha-live", status="running", pid=os.getpid(), round=2,
                           round_started_at="2026-01-04T12:00:00Z", created_at="2026-01-01T10:00:00Z",
                           updated_at=f"2026-01-{alpha_update:02}T12:00:00Z")
                write_task("beta-live", status="running", pid=os.getpid(),
                           created_at="2026-01-03T12:00:00Z", updated_at=f"2026-01-{beta_update:02}T12:00:00Z")
                snapshot, _ = self.monitor()
                self.assertEqual([task["task_id"] for task in snapshot["tasks"]],
                                 ["alpha-live", "beta-live", "newer-finish", "older-finish"])
                self.assertEqual(snapshot["tasks"][2]["last_round_finished_at"], "2026-01-02T12:00:00Z")
                limited, _ = self.monitor(limit=2)
                self.assertEqual([task["task_id"] for task in limited["tasks"]], ["alpha-live", "beta-live"])

    def test_monitor_detail_limits_stream_and_prompt_bytes(self):
        task = self.state / "tasks" / "large"
        task.mkdir(parents=True)
        (task / "meta.json").write_text(json.dumps({"task_id": "large", "status": "failed"}))
        (task / "spec.md").write_text("界" * 120001)
        (task / "stderr-r1.log").write_text("\n".join(str(i) for i in range(60)))
        with (task / "events-r1.jsonl").open("w") as f:
            for i in range(260):
                f.write(json.dumps({"type": "item.completed", "item": {"id": str(i), "type": "agent_message",
                                       "text": f"Message {i}: " + "界" * 4000}}) + "\n")
        snapshot, content = self.monitor(task_id="large", include_detail=True)
        detail = snapshot["task_detail"]
        self.assertTrue(detail["messages_truncated"])
        self.assertTrue(detail["prompts"][0]["truncated"])
        self.assertEqual(detail["total_stream_items"], 260)
        self.assertEqual(len(detail["messages"]), 250)
        self.assertTrue(detail["messages"][0]["body"].startswith("Message 10:"))
        self.assertTrue(detail["messages"][-1]["body"].startswith("Message 259:"))
        self.assertEqual(detail["stderr_tail"].splitlines()[0], "20")
        self.assertLess(len(json.dumps(snapshot, ensure_ascii=False).encode()) + len(content.encode()), 1024**2)

    def test_dispatch_in_direct_workdir_and_resume_by_task_id(self):
        workdir = self.make_repo()
        task = self.state / "tasks" / "direct"
        first = self.call("cygnus_dispatch", task_id="direct", workdir=str(workdir), spec="implement",
                          model="mock-model", reasoning_effort="medium", extra_writable_dirs=[str(self.root)],
                          title="  Verify direct dispatch  ")
        self.assertEqual(read_json(task / "meta.json")["title"], "Verify direct dispatch")
        self.assertEqual(self.monitor(task_id="direct")[0]["selected_task"]["task_title"], "Verify direct dispatch")
        self.assertEqual(first["workdir"], str(workdir))
        self.assertFalse(first["worktree"]["enabled"])
        self.assertEqual(first["status"], "completed")
        self.assertEqual(first["round"], 1)
        self.assertEqual(first["exit_code"], 0)
        self.assertEqual(first["session_id"], SESSION)
        self.assertEqual(first["usage"], USAGE)
        self.assertTrue(first["git"]["is_git_repo"])
        self.assertIn("tracked.txt", first["git"]["diff_stat"])
        self.assertEqual(first["git"]["status_short"], "M tracked.txt")
        self.assertEqual(Path(first["artifacts"]["prompt_file"]), task / "spec.md")
        self.assertEqual((task / "spec.md").read_text(encoding="utf-8"), "implement")
        self.assertEqual(Path(first["artifacts"]["report_file"]), task / "report-r1.json")
        self.assertEqual(first["report"], read_json(task / "report-r1.json"))
        events = [json.loads(line) for line in (task / "events-r1.jsonl").read_text().splitlines()]
        self.assertEqual([event["type"] for event in events], [
            "thread.started", "item.completed", "turn.completed",
        ])
        self.assertEqual(events[0]["thread_id"], SESSION)
        self.assertEqual(events[-1]["usage"], USAGE)
        invocation = read_json(task / "mock-report-r1.json")
        self.assertEqual(invocation["prompt"], "implement")
        self.assertEqual(invocation["args"], [
            "exec", "--skip-git-repo-check", "-C", str(workdir), "--output-schema",
            str(SERVER.with_name("report.schema.json")), "-o", str(task / "report-r1.json"),
            "--json", "-m", "mock-model", "-c", 'model_reasoning_effort="medium"',
            "--dangerously-bypass-approvals-and-sandbox", "--dangerously-bypass-hook-trust",
            "--add-dir", str(self.root), "-",
        ])

        second = self.call("cygnus_resume", task_id="direct", feedback="review feedback")
        self.assertEqual(second["round"], 2)
        self.assertEqual(second["status"], "completed")
        self.assertEqual(second["session_id"], SESSION)
        self.assertEqual(second["workdir"], str(workdir))
        self.assertEqual(second["report"], read_json(task / "report-r2.json"))
        self.assertEqual(second["report"]["summary"], "Handled review feedback")
        self.assertEqual((task / "feedback-r2.md").read_text(encoding="utf-8"), "review feedback")
        invocation = read_json(task / "mock-report-r2.json")
        self.assertEqual(invocation["cwd"], str(workdir))
        self.assertEqual(invocation["prompt"], "review feedback")
        self.assertEqual(invocation["args"][:2], ["exec", "resume"])
        self.assertEqual(invocation["args"][-2:], [SESSION, "-"])

        status = self.call("cygnus_status", task_id="direct")
        self.assertEqual(status["status"], "completed")
        self.assertEqual(status["round"], 2)
        self.assertFalse(status["alive"])
        self.assertEqual(status["recent_events"][-1], "turn.completed")
        listed = self.call("cygnus_status")
        self.assertEqual(listed["total"], 1)
        self.assertEqual(listed["tasks"][0]["task_id"], "direct")
        self.assertEqual(listed["tasks"][0]["status"], "completed")

    def test_fast_mode_setting_and_overrides_take_effect_each_round(self):
        user = self.codex_home / "config.toml"
        user_source = 'service_tier = "fast"\n'
        user.write_text(user_source, encoding="utf-8")
        workdir = self.make_repo()
        subdir = workdir / "nested"
        subdir.mkdir()
        settings = self.state / "settings.json"
        tools = {tool["name"]: tool for tool in self.receive(self.send("tools/list"))["result"]["tools"]}
        for name in ("cygnus_dispatch", "cygnus_resume"):
            self.assertEqual(tools[name]["inputSchema"]["properties"]["fast_mode"]["type"], "boolean")

        def check(result, tier, source, config_tier, cli_value):
            task = self.state / "tasks" / "tier"
            args = read_json(task / f"mock-report-r{result['round']}.json")["args"]
            overrides = [item for item in args if item.startswith("service_tier=")]
            self.assertEqual(overrides, [f'service_tier="{cli_value}"'] if cli_value else [])
            if overrides:
                self.assertEqual(args[args.index(overrides[0]) - 1], "-c")
            expected = {"fast_mode": tier == "fast", "service_tier": tier, "effective_service_tier": tier,
                        "service_tier_source": source, "config_service_tier": config_tier}
            for field, value in expected.items():
                self.assertEqual(result[field], value, field)
                self.assertEqual(read_json(task / "meta.json")[field], value, field)
            snapshot, _ = self.monitor(task_id="tier", include_detail=True)
            for payload in (snapshot["tasks"][0], snapshot["selected_task"], snapshot["task_detail"]["config"]):
                self.assertEqual({field: payload[field] for field in expected}, expected)

        dispatch = {"task_id": "tier", "workdir": str(subdir), "spec": "verify service tier"}
        self.assertIn("fast_mode must be a boolean", self.call("cygnus_dispatch", error=True, fast_mode=1, **dispatch)["error"])
        self.assertFalse((self.state / "tasks" / "tier").exists())
        check(self.call("cygnus_dispatch", **dispatch), "default", "cygnus_settings", "fast", "default")
        self.assertEqual(self.monitor()[0]["settings"], {"fast_mode": False, "permission_mode": "full_access",
                    "allow_agy_claude_fallback": True})

        project = workdir / ".codex" / "config.toml"
        project.parent.mkdir()
        project_source = 'service_tier = "priority"\n'
        project.write_text(project_source, encoding="utf-8")
        resume = {"task_id": "tier", "feedback": "check the next round"}
        server = load_server()
        with mock.patch.object(server, "STATE_ROOT", self.state):
            server.save_settings({"fast_mode": True})
            self.assertEqual(read_json(settings), {"fast_mode": True, "permission_mode": "full_access",
                                                   "allow_agy_claude_fallback": True})
            check(self.call("cygnus_resume", fast_mode=None, **resume), "fast", "cygnus_settings", "priority", "fast")
            check(self.call("cygnus_resume", fast_mode=False, **resume), "default", "override", "priority", "default")
            self.assertIn("fast_mode must be a boolean",
                          self.call("cygnus_resume", error=True, fast_mode="false", **resume)["error"])
            server.save_settings({"fast_mode": False})
            check(self.call("cygnus_resume", fast_mode=True, **resume), "fast", "override", "priority", "fast")
            project.write_text('service_tier = "default"\n', encoding="utf-8")
            check(self.call("cygnus_resume", **resume), "default", "cygnus_settings", "default", None)
        self.assertEqual(user.read_text(encoding="utf-8"), user_source)
        self.assertEqual(project.read_text(encoding="utf-8"), 'service_tier = "default"\n')

    def test_permission_modes_apply_to_each_dispatch_and_resume(self):
        full_access = ["--dangerously-bypass-approvals-and-sandbox", "--dangerously-bypass-hook-trust"]
        no_approval = ["-c", 'approval_policy="never"']
        flags = {
            "full_access": (full_access, full_access),
            "approve_for_me": (["--approve-for-me"], [
                "-c", 'sandbox_mode="workspace-write"', "-c", 'approval_policy="on-request"',
                "-c", 'approvals_reviewer="auto_review"',
            ]),
            "workspace_write": (["-s", "workspace-write", *no_approval],
                                ["-c", 'sandbox_mode="workspace-write"', *no_approval]),
            "read_only": (["-s", "read-only", *no_approval],
                          ["-c", 'sandbox_mode="read-only"', *no_approval]),
        }
        tools = {tool["name"]: tool for tool in self.receive(self.send("tools/list"))["result"]["tools"]}
        for name in ("cygnus_dispatch", "cygnus_resume"):
            schema = tools[name]["inputSchema"]
            self.assertEqual(schema["properties"]["permission_mode"]["type"], "string")
            self.assertEqual(schema["properties"]["permission_mode"]["enum"], list(flags))
            self.assertNotIn("permission_mode", schema.get("required", ()))

        dispatch = {"workdir": str(self.root), "spec": "check permissions"}
        message = "permission_mode must be one of: " + ", ".join(flags)
        for invalid in ("unknown", 1):
            with self.subTest(invalid=invalid):
                result = self.call("cygnus_dispatch", error=True, task_id="invalid", permission_mode=invalid, **dispatch)
                self.assertIn(message, result["error"])
                self.assertFalse((self.state / "tasks" / "invalid").exists())
                result = self.call("cygnus_resume", error=True, session_id="bad-session", workdir=str(self.root),
                                   feedback="check validation", permission_mode=invalid)
                self.assertIn(message, result["error"])
                self.assertFalse((self.state / "tasks" / "resume-bad-sess").exists())

        def check(result, mode, source, *, resumed=False):
            task = self.state / "tasks" / result["task_id"]
            number = result["round"]
            args = read_json(task / f"mock-report-r{number}.json")["args"]
            prefix = ["exec", "resume", "--all", "--skip-git-repo-check"] if resumed else [
                "exec", "--skip-git-repo-check", "-C", str(self.root),
            ]
            self.assertEqual(args, [
                *prefix, "--output-schema", str(SERVER.with_name("report.schema.json")),
                "-o", str(task / f"report-r{number}.json"), "--json", *flags[mode][resumed],
                *([SESSION] if resumed else []), "-",
            ])
            expected = {"permission_mode": mode, "effective_permission_mode": mode, "permission_mode_source": source}
            snapshot, _ = self.monitor(task_id=result["task_id"], include_detail=True)
            for payload in (result, read_json(task / "meta.json"), snapshot["selected_task"],
                            snapshot["task_detail"]["config"]):
                self.assertEqual({field: payload[field] for field in expected}, expected)

        server = load_server()
        with mock.patch.object(server, "STATE_ROOT", self.state):
            check(self.call("cygnus_dispatch", task_id="settings", **dispatch), "full_access", "cygnus_settings")
            resume = {"task_id": "settings", "feedback": "check the next round"}
            for mode in flags:
                with self.subTest(mode=mode):
                    check(self.call("cygnus_dispatch", task_id=mode, permission_mode=mode, **dispatch),
                          mode, "override")
                    server.save_settings({"permission_mode": mode})
                    check(self.call("cygnus_resume", **resume), mode, "cygnus_settings", resumed=True)
            check(self.call("cygnus_dispatch", task_id="restricted", **dispatch), "read_only", "cygnus_settings")
            check(self.call("cygnus_resume", permission_mode="workspace_write", **resume),
                  "workspace_write", "override", resumed=True)
            check(self.call("cygnus_resume", permission_mode=None, **resume), "read_only", "cygnus_settings", resumed=True)

    def test_resume_inherits_runtime_model_and_effort_after_permission_change(self):
        (self.codex_home / "config.toml").write_text(
            'model = "gpt-6.2-sol"\nmodel_reasoning_effort = "medium"\n', encoding="utf-8",
        )
        self.append_rollout({"type": "turn_context", "payload": {"model": "gpt-6.1-terra", "effort": "high"}})
        task_id = "permission-resume"
        server = load_server()
        with mock.patch.object(server, "STATE_ROOT", self.state):
            server.save_settings({"permission_mode": "read_only"})
            first = self.call("cygnus_dispatch", task_id=task_id, workdir=str(self.root), spec="implement",
                              model="requested-model", reasoning_effort="xhigh")
            self.assertEqual(first["effective_permission_mode"], "read_only")
            self.assertEqual((first["effective_model"], first["effective_reasoning_effort"]), ("gpt-6.1-terra", "high"))

            server.save_settings({"permission_mode": "full_access"})
            resumed = self.call("cygnus_resume", task_id=task_id, feedback="continue with write access")

        self.assertEqual(resumed["status"], "completed")
        self.assertEqual(resumed["session_id"], first["session_id"])
        self.assertEqual(resumed["effective_permission_mode"], "full_access")
        invocation = read_json(self.state / "tasks" / task_id / "mock-report-r2.json")
        args = invocation["args"]
        self.assertEqual(args[args.index("--json") + 1:], [
            "-m", "gpt-6.1-terra", "-c", 'model_reasoning_effort="high"',
            "--dangerously-bypass-approvals-and-sandbox", "--dangerously-bypass-hook-trust", SESSION, "-",
        ])

    def test_service_tier_uses_runtime_settings_and_respects_resume_boundary(self):
        self.append_rollout(
            {"type": "event_msg", "payload": {"type": "thread_settings_applied", "thread_settings": {"service_tier": "priority"}}},
            {"type": "turn_context", "payload": {"model": "runtime", "service_tier": "default"}},
            {"type": "event_msg", "payload": {"type": "token_count", "info": None}},
        )
        first = self.call("cygnus_dispatch", task_id="runtime-tier", workdir=str(self.root), spec="check runtime")
        self.assertEqual((first["service_tier"], first["effective_service_tier"], first["fast_mode"],
                          first["service_tier_source"]), ("default", "priority", True, "runtime_rollout"))
        second = self.call("cygnus_resume", task_id="runtime-tier", feedback="check the next round")
        self.assertEqual((second["effective_service_tier"], second["fast_mode"], second["service_tier_source"]),
                         ("default", False, "cygnus_settings"))

    def test_model_resolution_user_project_override_and_resume_inheritance(self):
        config = self.codex_home / "config.toml"
        config.write_text('model = "user-model"\nmodel_reasoning_effort = "medium"\n', encoding="utf-8")
        workdir = self.make_repo()
        subdir = workdir / "nested"
        subdir.mkdir()

        def dispatch(task_id, **overrides):
            return self.call("cygnus_dispatch", task_id=task_id, workdir=str(subdir), spec="implement", **overrides)

        first = dispatch("user-defaults")
        self.assertEqual((first["effective_model"], first["model_source"]), ("user-model", "user_config"))
        self.assertEqual((first["effective_reasoning_effort"], first["reasoning_effort_source"]), ("medium", "user_config"))

        project = workdir / ".codex" / "config.toml"
        project.parent.mkdir()
        project.write_text('model = "project-model"\n[profiles.other]\nmodel_reasoning_effort = "low"\n',
                           encoding="utf-8")
        result = dispatch("project-defaults")
        self.assertEqual((result["effective_model"], result["model_source"]), ("project-model", "project_config"))
        self.assertEqual((result["effective_reasoning_effort"], result["reasoning_effort_source"]), ("medium", "user_config"))

        project.write_text('model = "changed"\nmodel_reasoning_effort = "low"\n[invalid\n', encoding="utf-8")
        inherited = self.call("cygnus_resume", task_id="project-defaults", feedback="review")
        self.assertEqual((inherited["effective_model"], inherited["model_source"]), ("project-model", "previous_round"))
        self.assertEqual((inherited["effective_reasoning_effort"], inherited["reasoning_effort_source"]),
                         ("medium", "previous_round"))
        self.assertEqual((inherited["config_model"], inherited["config_reasoning_effort"]), ("changed", "low"))
        args = read_json(self.state / "tasks" / "project-defaults" / "mock-report-r2.json")["args"]
        model_index = args.index("-m")
        self.assertEqual(args[model_index:model_index + 4],
                         ["-m", "project-model", "-c", 'model_reasoning_effort="medium"'])

        result = dispatch("overridden", model="round-one", reasoning_effort="high")
        self.assertEqual((result["effective_model"], result["model_source"]), ("round-one", "override"))
        self.assertEqual((result["effective_reasoning_effort"], result["reasoning_effort_source"]), ("high", "override"))
        self.assertEqual((result["config_model"], result["config_reasoning_effort"]), ("changed", "low"))
        self.append_rollout({"type": "turn_context", "payload": {"model": "earlier-runtime", "effort": "medium"}})
        self.append_rollout({"type": "event_msg", "payload": {"type": "token_count", "info": {
            "total_token_usage": {"total_tokens": 999},
        }}})
        second = self.call("cygnus_resume", task_id="overridden", feedback="review", model="round-two",
                           reasoning_effort="xhigh")
        self.assertEqual((second["effective_model"], second["model_source"]), ("round-two", "override"))
        self.assertEqual((second["effective_reasoning_effort"], second["reasoning_effort_source"]), ("xhigh", "override"))
        task_dir = self.state / "tasks" / "overridden"
        meta = read_json(task_dir / "meta.json")
        self.assertEqual((meta["model"], meta["reasoning_effort"]), ("round-two", "xhigh"))
        args = read_json(task_dir / "mock-report-r2.json")["args"]
        model_index = args.index("-m")
        self.assertEqual(args[model_index:model_index + 4],
                         ["-m", "round-two", "-c", 'model_reasoning_effort="xhigh"'])
        third = self.call("cygnus_resume", task_id="overridden", feedback="follow up", model="round-three")
        self.assertEqual((third["effective_model"], third["model_source"]), ("round-three", "override"))
        self.assertEqual((third["effective_reasoning_effort"], third["reasoning_effort_source"]),
                         ("xhigh", "previous_round"))
        args = read_json(task_dir / "mock-report-r3.json")["args"]
        model_index = args.index("-m")
        self.assertEqual(args[model_index:model_index + 4],
                         ["-m", "round-three", "-c", 'model_reasoning_effort="xhigh"'])

    def test_live_rollout_and_activity_are_persisted_and_shared_with_monitor(self):
        (self.codex_home / "config.toml").write_text(
            'model = "configured"\nmodel_reasoning_effort = "low"\n', encoding="utf-8"
        )
        self.append_rollout(
            {"type": "turn_context", "payload": {"model": "old", "effort": "low"}},
            {"type": "turn_context", "payload": {"model": "runtime", "collaboration_mode": {
                "settings": {"model": "secondary", "reasoning_effort": "high"},
            }}},
            {"type": "event_msg", "payload": {"type": "token_count", "info": {
                "total_token_usage": {"input_tokens": 18, "total_tokens": 27, "not_standard": 4, "output_tokens": True},
            }}},
            {"type": "unrelated", "payload": " " * 70000},  # Exercise a rollout record spanning read chunks.
            '{"type": "turn_context"',  # A partial record does not replace the latest complete entry.
        )
        task_id = "live"
        pending = self.send_tool("cygnus_dispatch", task_id=task_id, workdir=str(self.root),
                                 spec="observe", model="requested", reasoning_effort="medium")
        meta = self.await_meta(task_id, lambda item: item["current_activity"] == "▶ printf hello")
        self.assertTrue(meta["round_started_at"])
        self.assertEqual((meta["effective_model"], meta["model_source"]), ("runtime", "runtime_rollout"))
        self.assertEqual((meta["effective_reasoning_effort"], meta["reasoning_effort_source"]), ("high", "runtime_rollout"))
        self.assertEqual((meta["config_model"], meta["config_reasoning_effort"]), ("configured", "low"))
        self.assertEqual(meta["usage"], {"input_tokens": 18, "total_tokens": 27})
        self.assertEqual(meta["recent_activities"][-1]["kind"], "cmd_start")

        self.append_rollout({"type": "event_msg", "payload": {"type": "token_count", "info": {
            "total_token_usage": {"cached_input_tokens": 7, "total_tokens": 41},
        }}})
        single = self.call("cygnus_status", task_id=task_id)
        listed, = self.call("cygnus_status")["tasks"]
        snapshot, text = self.monitor(task_id=task_id, limit=0)
        self.assertEqual(snapshot["active_count"], 1)
        self.assertEqual(snapshot["total"], 1)
        self.assertEqual(snapshot["tasks"], [])
        self.assertIn("[running] live (runtime·high)", text)
        for view in (single, listed, snapshot["selected_task"]):
            self.assertTrue(view["alive"])
            self.assertGreaterEqual(view["elapsed_seconds"], 0)
            self.assertEqual(view["current_activity"], "▶ printf hello")
            self.assertEqual(view["recent_activities"], meta["recent_activities"])
            self.assertEqual(view["usage"], {"cached_input_tokens": 7, "total_tokens": 41})
        # The worker also updates the on-disk snapshot when Codex stdout is idle.
        self.await_meta(task_id, lambda item: item["usage"].get("total_tokens") == 41)

        (self.sync / "show-file").touch()
        meta = self.await_meta(task_id, lambda item: item["current_activity"] == "✎ editing main.py")
        self.assertEqual(meta["recent_activities"][-1]["kind"], "file")
        (self.sync / "show-message").touch()
        meta = self.await_meta(task_id, lambda item: item["current_activity"] == "💬 Finished the live edit.")
        self.assertEqual(meta["recent_activities"][-1]["kind"], "message")
        (self.sync / "finish").touch()
        result = self.tool_result(pending)
        self.assertEqual(result["effective_model"], "runtime")
        self.assertEqual(result["effective_reasoning_effort"], "high")
        self.assertEqual(result["usage"], USAGE)
        finished, _ = self.monitor(task_id=task_id)
        self.assertEqual(finished["active_count"], 0)
        selected = finished["selected_task"]
        self.assertGreater(len(selected["recent_activities"]), 6)
        self.assertEqual(finished["tasks"][0], {**selected, "recent_activities": selected["recent_activities"][-6:]})
        self.assertTrue(finished["selected_task"]["current_activity"].startswith("completed ("))

    def test_resume_keeps_runtime_values_until_new_rollout_and_returns_rollout_usage(self):
        self.append_rollout({"type": "turn_context", "payload": {"model": "initial-runtime", "effort": "high"}})
        first = self.call("cygnus_dispatch", task_id="resumed", workdir=str(self.root), spec="implement")
        self.assertEqual(first["model_source"], "runtime_rollout")
        pending = self.send_tool("cygnus_resume", task_id="resumed", feedback="observe-rollout-only",
                                 reasoning_effort="xhigh")
        meta = self.await_meta("resumed", lambda item: item["round"] == 2 and item["last_event"] == "turn.started")
        self.assertIsNone(meta["finished_at"])
        self.assertIsNone(meta["usage"])
        self.assertEqual((meta["effective_model"], meta["model_source"]), ("initial-runtime", "previous_round"))
        self.assertEqual((meta["effective_reasoning_effort"], meta["reasoning_effort_source"]), ("xhigh", "override"))
        self.append_rollout(
            {"type": "turn_context", "payload": {"model": "new-runtime", "effort": "low"}},
            {"type": "event_msg", "payload": {"type": "token_count", "info": {
                "total_token_usage": {"input_tokens": 24, "reasoning_output_tokens": 8, "total_tokens": 44},
            }}},
        )
        (self.sync / "finish").touch()
        second = self.tool_result(pending)
        self.assertEqual((second["effective_model"], second["model_source"]), ("new-runtime", "runtime_rollout"))
        self.assertEqual((second["effective_reasoning_effort"], second["reasoning_effort_source"]), ("low", "runtime_rollout"))
        self.assertEqual(second["usage"], {"input_tokens": 24, "reasoning_output_tokens": 8, "total_tokens": 44})
        args = read_json(self.state / "tasks" / "resumed" / "mock-report-r2.json")["args"]
        model_index = args.index("-m")
        self.assertEqual(args[model_index:model_index + 4],
                         ["-m", "initial-runtime", "-c", 'model_reasoning_effort="xhigh"'])

    def test_progress_and_logging_are_opt_in_and_progress_is_increasing(self):
        initial = self.call("cygnus_dispatch", task_id="quiet", workdir=str(self.root), spec="implement")
        self.assertEqual(initial["model_source"], "unknown")
        self.assertEqual(self.notifications, [])
        arguments = {
            "name": "cygnus_dispatch", "arguments": {
                "task_id": "progress", "workdir": str(self.root), "spec": "implement",
                "model": "tag-model", "reasoning_effort": "high",
            },
            "_meta": {"progressToken": 0},
        }
        self.tool_result(self.send("tools/call", arguments))
        progress = self.notifications[:]
        self.assertTrue(progress)
        self.assertTrue(all(note["method"] == "notifications/progress" for note in progress))
        params = [note["params"] for note in progress]
        self.assertTrue(all(p["progressToken"] == 0 for p in params))
        self.assertTrue(all(p["message"].startswith("[progress · tag-model·high]") for p in params))
        self.assertEqual([p["progress"] for p in params], sorted({p["progress"] for p in params}))
        self.assertTrue(params[0]["message"].endswith("launching"))
        self.assertTrue(params[-1]["message"].startswith("[progress · tag-model·high] completed ("))
        self.notifications.clear()

        invalid = self.receive(self.send("logging/setLevel", {"level": "verbose"}))
        self.assertEqual(invalid["error"]["code"], -32602)
        self.assertEqual(self.receive(self.send("logging/setLevel", {"level": "warning"}))["result"], {})
        self.call("cygnus_resume", task_id="progress", feedback="review")
        self.assertEqual(self.notifications, [])

        self.assertEqual(self.receive(self.send("logging/setLevel", {"level": "debug"}))["result"], {})
        self.call("cygnus_resume", task_id="progress", feedback="review")
        self.assertTrue(self.notifications)
        for note in self.notifications:
            self.assertEqual(note["method"], "notifications/message")
            self.assertEqual(note["params"]["level"], "info")
            self.assertEqual(note["params"]["logger"], "cygnus")
            self.assertTrue(note["params"]["data"].startswith("[progress · tag-model·high]"))

        self.notifications.clear()
        arguments = {
            "name": "cygnus_resume",
            "arguments": {"task_id": "progress", "feedback": "activity-burst"},
            "_meta": {"progressToken": "resume-progress"},
        }
        self.tool_result(self.send("tools/call", arguments))
        resumed = [note["params"] for note in self.notifications if note["method"] == "notifications/progress"]
        self.assertTrue(all(note["progressToken"] == "resume-progress" for note in resumed))
        self.assertEqual(len(resumed), 18)  # Launch, 16 meaningful events, and finish.
        activity = self.call("cygnus_status", task_id="progress")["recent_activities"]
        self.assertEqual(len(activity), 12)
        self.assertEqual((activity[-3]["kind"], activity[-3]["text"]), ("cmd_done", "✗(rc=1) git status"))
        self.assertNotIn("hook-trust", str(activity))

    def test_managed_worktree_isolation_and_cleanup(self):
        workdir = self.make_repo()
        result = self.call("cygnus_dispatch", task_id="isolated", workdir=str(workdir),
                           spec="worktree edit", use_worktree=True)
        worktree = self.state / "worktrees" / "isolated"
        self.assertEqual(result["status"], "completed")
        self.assertTrue(result["worktree"]["enabled"])
        self.assertEqual(result["worktree"]["path"], str(worktree))
        summary = self.monitor(task_id="isolated")[0]["selected_task"]
        self.assertEqual(summary["project"], workdir.name)
        self.assertEqual(summary["requested_workdir"], str(workdir))
        self.assertEqual(summary["workdir"], str(worktree))
        self.assertEqual(result["worktree"]["branch"], "cygnus/isolated")
        self.assertEqual(self.git(worktree, "branch", "--show-current"), "cygnus/isolated")
        self.assertEqual(result["git"]["branch"], "cygnus/isolated")
        self.assertIn("tracked.txt", result["git"]["diff_stat"])
        self.assertEqual((worktree / "tracked.txt").read_text(), "original\nworktree edit\n")
        self.assertEqual((workdir / "tracked.txt").read_text(), "original\n")
        self.assertEqual(self.git(workdir, "status", "--porcelain"), "")

        cleanup = self.call("cygnus_cleanup_worktree", task_id="isolated", delete_branch=True, force=True)
        self.assertTrue(cleanup["cleaned"])
        self.assertTrue(cleanup["branch_deleted"])
        self.assertFalse(worktree.exists())
        self.assertEqual(self.git(workdir, "branch", "--list", "cygnus/isolated"), "")

    def test_cleanup_removes_a_recorded_legacy_worktree_branch(self):
        workdir = self.make_repo()
        worktree = self.root / "legacy-worktree"
        self.git(workdir, "worktree", "add", "-b", "codex/legacy", str(worktree))
        task = self.state / "tasks" / "legacy"
        task.mkdir(parents=True)
        (task / "meta.json").write_text(json.dumps({
            "task_id": "legacy", "status": "completed", "workdir": str(worktree),
            "worktree": {"enabled": True, "repo_root": str(workdir), "path": str(worktree), "branch": "codex/legacy"},
        }), encoding="utf-8")
        result = self.call("cygnus_cleanup_worktree", task_id="legacy", delete_branch=True)
        self.assertTrue(result["cleaned"])
        self.assertTrue(result["branch_deleted"])
        self.assertFalse(worktree.exists())
        self.assertEqual(self.call("cygnus_status", task_id="legacy")["task_id"], "legacy")

    def test_concurrent_conversation_swarms_and_resume_ownership(self):
        workdir = self.make_repo()
        owners = {f"parallel-{cid}-{i}": cid for cid in ("session-a", "session-b") for i in (1, 2)}
        pending = [self.send("tools/call", {
            "name": "cygnus_dispatch", "_meta": {"com.google.antigravity/context": {"conversationId": cid}},
            "arguments": {"task_id": slug, "workdir": str(workdir), "spec": slug, "use_worktree": True},
        }) for slug, cid in owners.items()]
        try:
            self.await_files(*(self.sync / slug for slug in owners))
            for cid in ("session-a", "session-b", "empty"):
                snapshot, _ = self.monitor(surface="conversation", conversation_id=cid, limit=0)
                archive = {item["swarm_id"]: item for item in snapshot["archived_swarms"]}
                self.assertEqual(set(archive), set(owners.values()))
                for item in archive.values():
                    self.assertTrue(item["active"])
                    self.assertEqual((item["swarm_kind"], item["worker_count"], item["active_worker_count"],
                                      item["project"]), ("cygnus", 2, 2, workdir.name))
                swarm = snapshot["selected_swarm"]
                if cid == "empty":
                    self.assertIsNone(swarm)
                    self.assertEqual(snapshot["swarms"], [])
                    continue
                self.assertEqual(snapshot["swarms"], [archive[cid]])
                self.assertEqual(swarm["swarm_id"], cid)
                self.assertEqual(swarm["agents"][0]["status_label"], "Coordinating")
                workers = swarm["agents"][1:]
                self.assertEqual({a["codex_task_id"] for a in workers}, {k for k, v in owners.items() if v == cid})
                self.assertTrue(all(a["worktree_enabled"] and a["alive"] for a in workers))
            pinned, _ = self.monitor(surface="conversation", conversation_id="session-a", swarm_id="session-b")
            self.assertEqual(pinned["selected_swarm"]["swarm_id"], "session-b")
            self.assertEqual(pinned["active_conversation_id"], "session-a")
        finally:
            (self.sync / "release").touch()
            for request in pending:
                self.tool_result(request)

        task_id = "parallel-session-a-1"
        path = self.state / "tasks" / task_id / "meta.json"
        self.assertEqual(read_json(path)["coordinator_conversation_id"], "session-a")
        (self.state / "active_conversation.json").write_text(json.dumps({
            "conversation_id": "session-b", "updated_at": "2026-12-06T10:00:00Z"}), encoding="utf-8")
        self.call("cygnus_resume", task_id=task_id, feedback="check again")
        self.assertEqual(read_json(path)["coordinator_conversation_id"], "session-a")
        self.tool_result(self.send("tools/call", {
            "name": "cygnus_resume", "_meta": {"conversationId": "session-b"},
            "arguments": {"task_id": task_id, "feedback": "take over"},
        }))
        for task in (read_json(path), self.call("cygnus_status", task_id=task_id)):
            self.assertEqual((task["coordinator_conversation_id"], task["coordinator_source"]),
                             ("session-b", "explicit"))

    def test_parallel_dispatches_share_stdio_and_keep_worktrees_separate(self):
        workdir = self.make_repo()
        pending = {
            slug: self.send_tool("cygnus_dispatch", task_id=slug, workdir=str(workdir),
                                 spec=slug, use_worktree=True)
            for slug in ("parallel-one", "parallel-two")
        }
        # Each process reaches the gate before either can finish.
        self.await_files(*(self.sync / slug for slug in pending))
        (self.sync / "release").touch()
        for slug, request_id in pending.items():
            result = self.tool_result(request_id)
            worktree = self.state / "worktrees" / slug
            self.assertEqual(result["task_id"], slug)
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["workdir"], str(worktree))
            self.assertEqual(result["git"]["branch"], f"cygnus/{slug}")
            self.assertEqual((worktree / "tracked.txt").read_text(), f"original\n{slug}\n")
        self.assertEqual(self.git(workdir, "status", "--porcelain"), "")

    def test_stale_pid_is_interrupted_in_single_and_list_status(self):
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        self.assertEqual(child.wait(timeout=TIMEOUT), 0)
        task_dir = self.state / "tasks" / "stale"
        task_dir.mkdir(parents=True, exist_ok=True)
        meta = {"task_id": "stale", "status": "running", "pid": child.pid}
        (task_dir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        single = self.call("cygnus_status", task_id="stale")
        tasks = self.call("cygnus_status", limit=1)["tasks"]
        listed, = tasks
        for status in (single, listed):
            self.assertEqual(status["status"], "interrupted")
            self.assertFalse(status["alive"])
        self.assertEqual(read_json(task_dir / "meta.json")["status"], "running")

    def test_cancel_by_tool_and_rpc_notification(self):
        server = load_server()
        for method in ("tool", "notification"):
            with self.subTest(method=method):
                request_id = self.send_tool("cygnus_dispatch", task_id=method, workdir=str(self.root), spec="slow")
                invocation_file = self.state / "tasks" / method / "mock-report-r1.json"
                # The session event is flushed in the fixture and persisted by the server after activation.
                events_file = invocation_file.with_name("events-r1.jsonl")
                self.await_files(invocation_file, events_file)
                deadline = time.monotonic() + TIMEOUT
                while not events_file.stat().st_size:
                    self.assertLess(time.monotonic(), deadline, "mock never emitted its first event")
                    time.sleep(0.01)
                status = self.call("cygnus_status", task_id=method)
                self.assertEqual(status["status"], "running")
                self.assertTrue(status["alive"])
                started = time.monotonic()
                if method == "tool":
                    self.assertTrue(self.call("cygnus_cancel", task_id=method)["cancelled"])
                else:
                    self.send("notifications/cancelled", {"requestId": request_id}, notification=True)
                result = self.tool_result(request_id)
                self.assertEqual(result["status"], "cancelled")
                if WINDOWS:
                    self.assertEqual(result["exit_code"], server.CANCEL_EXIT_CODE)
                else:
                    self.assertLess(result["exit_code"], 0)
                self.assertLess(time.monotonic() - started, TIMEOUT)
                self.wait_for_pid_exit(server, read_json(invocation_file)["pid"])
                status = self.call("cygnus_status", task_id=method)
                self.assertEqual(status["status"], "cancelled")
                self.assertFalse(status["alive"])

    def wait_for_pid_exit(self, server, pid):
        deadline = time.monotonic() + TIMEOUT
        while server.pid_alive(pid):
            self.assertLess(time.monotonic(), deadline, f"PID {pid} did not exit")
            time.sleep(0.025)

    @unittest.skipUnless(WINDOWS, "Windows Job Object behavior")
    def test_windows_cancel_from_another_server_reaps_descendants(self):
        request = self.send_tool("cygnus_dispatch", task_id="Tree", workdir=str(self.root), spec="slow tree")
        descendant = self.sync / "descendant"
        self.await_files(descendant)
        meta = self.await_meta("Tree", lambda item: bool(item.get("windows_job")))
        self.assertTrue(self.call("cygnus_status", task_id="Tree")["alive"])
        self.call("cygnus_dispatch", error=True, task_id="tree", workdir=str(self.root), spec="duplicate")

        with mock.patch.dict(os.environ, self.env):
            server = load_server()
        # A PID alone, even a live one, cannot be used for cross-instance cancellation.
        self.assertFalse(server.terminate_process_group(None, pid=os.getpid()))
        result, error = server.handle_cygnus_cancel({"task_id": "Tree"})
        self.assertFalse(error)
        self.assertTrue(result["cancelled"])
        self.assertEqual(self.tool_result(request)["status"], "cancelled")
        self.wait_for_pid_exit(server, meta["pid"])
        self.wait_for_pid_exit(server, int(descendant.read_text()))

    @unittest.skipUnless(WINDOWS, "Windows Job Object cleanup after a host stops")
    def test_windows_closing_stdio_reaps_active_descendants(self):
        self.send_tool("cygnus_dispatch", task_id="host-exit", workdir=str(self.root), spec="slow tree")
        descendant = self.sync / "descendant"
        self.await_files(descendant)
        meta = self.await_meta("host-exit", lambda item: bool(item.get("windows_job")))
        self.process.stdin.close()
        self.assertEqual(self.process.wait(timeout=TIMEOUT), 0)
        server = load_server()
        self.wait_for_pid_exit(server, meta["pid"])
        self.wait_for_pid_exit(server, int(descendant.read_text()))

    @unittest.skipUnless(WINDOWS, "Windows closes job handles after a host is killed")
    def test_windows_host_crash_reaps_active_descendants(self):
        self.send_tool("cygnus_dispatch", task_id="host-crash", workdir=str(self.root), spec="slow tree")
        descendant = self.sync / "descendant"
        self.await_files(descendant)
        meta = self.await_meta("host-crash", lambda item: bool(item.get("windows_job")))
        self.server_killed = True
        self.process.kill()
        self.assertNotEqual(self.process.wait(timeout=TIMEOUT), 0)
        server = load_server()
        self.wait_for_pid_exit(server, meta["pid"])
        self.wait_for_pid_exit(server, int(descendant.read_text()))

    def test_dispatch_validation_errors(self):
        cases = [
            ({"workdir": str(self.root / "missing"), "spec": "spec"}, "workdir does not exist"),
            ({"workdir": str(self.root)}, "'spec' (non-empty string) or 'spec_file'"),
            ({"workdir": str(self.root), "spec_file": str(self.root / "missing.md")}, "spec_file does not exist"),
            ({"workdir": str(self.root), "spec": "spec", "use_worktree": True}, "requires a Git repository"),
        ]
        for arguments, message in cases:
            with self.subTest(arguments=arguments):
                self.assertIn(message, self.call("cygnus_dispatch", error=True, **arguments)["error"])

        spec_file = self.root / "user-spec.md"
        spec_file.write_text("from an existing file", encoding="utf-8")
        arguments = {"workdir": str(self.root), "spec_file": str(spec_file), "task_id": "duplicate"}
        first = self.call("cygnus_dispatch", **arguments)
        self.assertEqual(first["report"]["summary"], "Handled from an existing file")
        self.assertIn("already exists", self.call("cygnus_dispatch", error=True, **arguments)["error"])


class SessionScopeTests(unittest.TestCase):
    OLD = "56b75e68-1f0c-4b7e-9a57-3f6f4f0f8a11"
    NEW = "e1d80c07-7c2b-4f52-8d39-0a4a4f1c9d22"
    WORKER = "9f3a1c55-worker"

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="cygnus-scope-tests-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.brain = self.root / "brain"
        self.state = self.root / "state"
        self.server = load_server()
        patches = (
            mock.patch.dict(os.environ, {"ANTIGRAVITY_BRAIN_DIR": str(self.brain),
                                         "CYGNUS_CLAUDE_DIR": str(self.root / "claude")}),
            mock.patch.multiple(self.server, STATE_ROOT=self.state, TASKS_ROOT=self.state / "tasks",
                                COMPOSER_BRIDGE=None, load_cached_quota=mock.Mock(return_value={}),
                                refresh_all_quotas=mock.Mock(), get_accounts_snapshot=mock.Mock(return_value={})),
        )
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.swarm(killed=False)
        self.transcript(self.OLD, 1000)
        self.transcript(self.WORKER, 3000)

    def swarm(self, *, killed):
        path = self.brain / self.OLD / ".system_generated" / "swarm" / "members.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"title": "Previous session", "members": {
            "coordinator": {"conversation_id": self.OLD, "role": "coordinator", "killed": False},
            "builder": {"conversation_id": self.WORKER, "role": "worker", "killed": killed},
            "monitor": {"conversation_id": "monitor-cid", "role": "monitor", "killed": False},
        }}), encoding="utf-8")

    def transcript(self, cid, mtime):
        path = self.brain / cid / ".system_generated" / "logs" / "transcript.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>\nHi\n</USER_REQUEST>"}) + "\n",
                        encoding="utf-8")
        os.utime(path, (mtime, mtime))

    def monitor(self, meta=None, **args):
        snapshot, _ = self.server.handle_cygnus_monitor({"limit": 0, **args}, meta=meta)
        return snapshot

    def populate_busy_session(self):
        swarm = self.brain / self.OLD / ".system_generated" / "swarm"
        members = {"coordinator": {"conversation_id": self.OLD, "role": "coordinator"}}
        members.update({f"worker-{i}": {"role": "worker"} for i in range(49)})
        (swarm / "members.json").write_text(json.dumps({"members": members}), encoding="utf-8")
        posts = [{"seq": i, "agent": "coordinator", "text": f"@worker-{i} Check <x> & y"} for i in range(1, 40)]
        (swarm / "board.jsonl").write_text("".join(json.dumps(p) + "\n" for p in posts), encoding="utf-8")
        for i in range(8):
            archive = self.brain / f"past-{i}" / ".system_generated" / "swarm"
            archive.mkdir(parents=True)
            (archive / "members.json").write_text('{"members":{"worker":{"killed":true}}}', encoding="utf-8")
        meta = {
            "status": "completed", "task_summary": "summary " * 60,
            "worktree": {"enabled": True, "branch": "topic", "path": "/work/topic", "repo_root": "/repo",
                         "base_commit": "b" * 40, "cleaned_at": None},
            "recent_activities": [{"text": f"{i} " + "x" * 240, "report_summary": "<&>" + "y" * 250}
                                  for i in range(15)],
            "feedback": {"rating": 5, "notes": "keep", "user_first_prompts": [{"round": 1, "prompt": "z" * 1000}]},
        }
        for i in range(200):
            task = self.state / "tasks" / f"busy-{i:03}"
            task.mkdir(parents=True)
            (task / "meta.json").write_text(json.dumps({**meta, "task_id": task.name}), encoding="utf-8")
        return meta

    def test_large_task_list_preserves_conversation_and_full_selection(self):
        meta = self.populate_busy_session()
        snapshot, content = self.server.handle_cygnus_monitor({
            "view": "swarm", "surface": "conversation", "conversation_id": self.OLD, "limit": 200,
            "task_id": "busy-199",
        })
        self.assertEqual(snapshot["total"], 200)
        self.assertTrue(snapshot["tasks_truncated"])
        self.assertEqual(len(snapshot["archived_swarms"]), 9)
        self.assertEqual(len(snapshot["selected_swarm"]["agents"]), 50)
        self.assertEqual(len(snapshot["selected_swarm"]["board"]), 39)
        result = {"content": [{"type": "text", "text": content}], "isError": False, "structuredContent": snapshot}
        self.assertLess(self.server.wire_size(result), 950_000)
        row = next(task for task in snapshot["tasks"] if task["task_id"] == "busy-199")
        selected = snapshot["selected_task"]
        self.assertEqual(row.keys(), selected.keys())
        self.assertEqual(row["worktree"], meta["worktree"])
        self.assertEqual(row["feedback"], {"rating": 5, "notes": "keep"})
        self.assertEqual(row["task_summary"], meta["task_summary"][:220])
        self.assertEqual(row["prompt_preview"], meta["task_summary"][:320])
        self.assertEqual(row["recent_activities"], [
            {"text": a["text"][:220], "report_summary": a["report_summary"][:240]}
            for a in meta["recent_activities"][-6:]
        ])
        for key in ("feedback", "recent_activities", "task_summary"):
            self.assertEqual(selected[key], meta[key])

    def test_go_wire_size_and_protected_rows_under_detail_pressure(self):
        self.assertEqual(self.server.wire_size("<>&\u2028\u2029界"), 2 + 5 * 6 + 3)
        tasks = [{"task_id": str(i), "alive": i == 98, "text": "&" * 2000} for i in range(100)]
        snapshot = {"tasks": tasks, "selected_task": tasks[-1], "selected_swarm": None}
        self.server.fit_swarm_budget(snapshot, "", include_detail=True)
        self.assertEqual([t["task_id"] for t in tasks[:20]], list(map(str, range(20))))
        self.assertEqual([t["task_id"] for t in tasks[-2:]], ["98", "99"])
        self.assertLess(self.server.wire_size(snapshot), 860_000)

    def test_oversized_swarm_keeps_coordinator_and_active_workers(self):
        agents = [{"agent_id": str(i), "lane": 1, "rank": i, "alive": i >= 6,
                   "recent_activities": [{"text": "x" * 70000}]} for i in range(10)]
        agents.append({"agent_id": "lead", "lane": 0, "recent_activities": []})
        nodes = [{"agent_id": a["agent_id"]} for a in agents]
        swarm = {"agents": agents, "board": [], "topology": {"edges": [], "nodes": nodes}}
        self.server.fit_swarm_budget({"selected_swarm": swarm}, "", include_detail=False)
        for items in (swarm["agents"], swarm["topology"]["nodes"]):
            self.assertEqual({a["agent_id"] for a in items}, {"lead", "6", "7", "8", "9"})
        self.assertLess(self.server.wire_size(swarm), 300_000)

    def scoped(self, meta=None, **args):
        snapshot = self.monitor(meta, surface="conversation", **args)
        self.assertEqual([swarm["swarm_id"] for swarm in snapshot["archived_swarms"]], [self.OLD])
        selected = snapshot["selected_swarm"]
        return ([swarm["swarm_id"] for swarm in snapshot["swarms"]], selected and selected["swarm_id"],
                snapshot["active_conversation_id"])

    def test_new_session_never_shows_another_conversations_swarm(self):
        for snapshot in (self.monitor(), self.monitor(surface="global")):
            self.assertEqual(snapshot["selected_swarm"]["swarm_id"], self.OLD)
            self.assertEqual([swarm["swarm_id"] for swarm in snapshot["swarms"]], [self.OLD])
            self.assertNotIn("active_conversation_id", snapshot)
            self.assertNotIn("archived_swarms", snapshot)
        self.assertEqual(self.scoped(), ([self.OLD], self.OLD, self.OLD))

        # The user sent the first message of a new session while the old swarm is still running.
        self.transcript(self.NEW, 2000)
        self.assertEqual(self.scoped(), ([], None, self.NEW))
        detail = self.monitor(surface="conversation", swarm_member="builder", include_detail=True)
        self.assertEqual((detail["swarms"], detail["selected_swarm"], detail["swarm_member_detail"]), ([], None, None))
        self.assertEqual(detail["active_conversation_id"], self.NEW)
        self.assertEqual(self.scoped(swarm_id="missing"), ([], None, self.NEW))

        # The hook reports the new session before its transcript exists.
        (self.brain / self.NEW / ".system_generated" / "logs" / "transcript.jsonl").unlink()
        self.assertEqual(self.scoped()[1:], (self.OLD, self.OLD))
        self.state.mkdir(exist_ok=True)
        (self.state / "active_conversation.json").write_text(
            json.dumps({"conversation_id": self.NEW, "updated_at": "2026-12-06T10:00:00Z"}), encoding="utf-8")
        self.assertEqual(self.scoped(), ([], None, self.NEW))

    def test_disk_fallback_shows_only_a_running_swarm_of_the_last_conversation(self):
        self.swarm(killed=True)
        self.assertFalse(self.monitor()["selected_swarm"]["active"])
        # The user may have opened a new conversation without sending a message yet.
        self.assertEqual(self.scoped(), ([], None, self.OLD))
        selected = self.monitor(surface="conversation", swarm_id=self.OLD)
        self.assertEqual(selected["selected_swarm"]["swarm_id"], self.OLD)
        self.assertEqual((selected["selected_swarm"]["active"], selected["selected_swarm"]["swarm_done"]), (False, True))
        self.assertEqual([swarm["swarm_id"] for swarm in selected["swarms"]], [self.OLD])
        detail = self.monitor(surface="conversation", swarm_id=self.OLD, swarm_member="builder", include_detail=True)
        self.assertEqual(detail["swarm_member_detail"]["task_id"], "builder")
        self.assertEqual(detail["active_conversation_id"], self.OLD)
        self.swarm(killed=False)
        self.assertEqual(self.scoped(), ([self.OLD], self.OLD, self.OLD))
        self.assertTrue(self.monitor(surface="conversation")["selected_swarm"]["active"])

    def test_explicit_and_composer_sessions_are_authoritative(self):
        self.swarm(killed=True)
        self.transcript(self.NEW, 2000)
        shown = ([self.OLD], self.OLD)
        self.assertEqual(self.scoped(conversation_id=self.OLD), (*shown, self.OLD))
        self.assertEqual(self.scoped(conversation_id=self.WORKER), (*shown, self.WORKER))
        self.assertEqual(self.scoped(conversation_id=self.NEW), ([], None, self.NEW))
        self.assertEqual(self.scoped(conversation_id=""), ([], None, ""))
        self.assertEqual(self.scoped(conversation_id="../" + self.OLD), ([], None, self.NEW))
        for meta in ({"conversationId": self.OLD}, {"com.google.antigravity/conversationId": self.OLD},
                     {"com.google.antigravity/context": {"conversationId": self.OLD}},
                     {"cascadeId": self.OLD}, {"com.google.antigravity/cascadeId": self.OLD},
                     {"com.google.antigravity/context": {"cascadeId": self.OLD}}):
            with self.subTest(meta=meta):
                self.assertEqual(self.scoped(meta), (*shown, self.OLD))
        for meta in ("conversationId", [], {"conversationId": 7}, {"com.google.antigravity/context": self.OLD}):
            with self.subTest(meta=meta):
                self.assertEqual(self.scoped(meta), ([], None, self.NEW))
        self.assertEqual(self.scoped({"conversationId": self.OLD}, conversation_id=self.NEW), ([], None, self.NEW))

        bridge = mock.Mock()
        with mock.patch.object(self.server, "COMPOSER_BRIDGE", bridge):
            bridge.active_session.return_value = {"mode": "conversation", "conversation_id": self.OLD,
                                                  "authoritative": True}
            self.assertEqual(self.scoped(), (*shown, self.OLD))
            bridge.active_session.return_value = {"mode": "new_session", "conversation_id": "", "authoritative": True}
            self.assertEqual(self.scoped(), ([], None, ""))
            self.assertEqual(self.scoped(conversation_id=self.OLD), (*shown, self.OLD))
            self.assertEqual(self.monitor()["selected_swarm"]["swarm_id"], self.OLD)
            # A hub page that is not showing a conversation leaves the decision to the disk fallback.
            bridge.active_session.return_value = None
            self.assertEqual(self.scoped(), ([], None, self.NEW))

    def test_dispatch_coordinator_sources(self):
        resolve = self.server.resolve_dispatch_coordinator
        self.assertEqual(resolve({}, None), (self.OLD, "disk"))
        bridge = mock.Mock()
        bridge.active_session.return_value = {"mode": "conversation", "conversation_id": self.NEW,
                                              "authoritative": True}
        with mock.patch.object(self.server, "COMPOSER_BRIDGE", bridge):
            self.assertEqual(resolve({}, None), (self.NEW, "route"))
            self.assertEqual(resolve({"conversation_id": self.OLD}, None), (self.OLD, "explicit"))
            self.assertEqual(resolve({}, {"com.google.antigravity/conversationId": self.OLD}), (self.OLD, "explicit"))
            self.assertEqual(resolve({"conversation_id": ""}, None), (None, None))

    def test_tool_call_forwards_request_metadata_and_schema_lists_the_scope(self):
        properties = next(tool for tool in self.server.TOOL_DEFINITIONS
                          if tool["name"] == "cygnus_monitor")["inputSchema"]["properties"]
        self.assertEqual(properties["surface"]["enum"], ["conversation", "global"])
        self.assertEqual(properties["conversation_id"], {"type": "string"})
        self.swarm(killed=True)
        self.transcript(self.NEW, 2000)
        for meta, expected in (({"conversationId": self.OLD, "progressToken": 3}, self.OLD), (None, None)):
            with mock.patch.object(self.server, "send_result") as send:
                self.server.dispatch_tool_call(1, {"name": "cygnus_monitor", "_meta": meta,
                                                   "arguments": {"limit": 0, "surface": "conversation"}})
            result = send.call_args.args[1]
            self.assertFalse(result["isError"])
            selected = result["structuredContent"]["selected_swarm"]
            self.assertEqual(selected and selected["swarm_id"], expected)


class ServerLogoTests(unittest.TestCase):
    def test_load_logo_prefers_bundle_then_standalone_then_embedded(self):
        server = load_server()
        logo = (SERVER.parent.parent / "assets" / "logo.svg").read_bytes()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base_dir = root / "mcp"
            base_dir.mkdir()
            with mock.patch.object(server, "BASE_DIR", base_dir):
                self.assertEqual(server.load_logo_svg().strip(), logo.strip())
                (base_dir / "logo.svg").write_bytes(logo)
                self.assertEqual(server.load_logo_svg(), logo)
                assets = root / "assets"
                assets.mkdir()
                (assets / "logo.svg").write_bytes(logo + b"\n")
                self.assertEqual(server.load_logo_svg(), logo + b"\n")


class FastModeTests(unittest.TestCase):
    def setUp(self):
        self.server = load_server()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_settings_are_atomic_and_notify_after_successful_save(self):
        bridge = mock.Mock()
        with mock.patch.multiple(self.server, STATE_ROOT=self.root, COMPOSER_BRIDGE=bridge):
            path = self.root / "settings.json"
            defaults = {"fast_mode": False, "permission_mode": "full_access",
                    "allow_agy_claude_fallback": True}
            self.assertEqual(self.server.settings_path(), path)
            self.assertEqual(self.server.load_settings(), defaults)
            path.write_text("{invalid", encoding="utf-8")
            self.assertEqual(self.server.load_settings(), defaults)
            path.write_text('{"fast_mode": true}', encoding="utf-8")
            legacy = {**defaults, "fast_mode": True}
            self.assertEqual(self.server.load_settings(), legacy)
            path.write_text('{"fast_mode": true, "permission_mode": ["bad"]}', encoding="utf-8")
            self.assertEqual(self.server.load_settings(), legacy)
            saved = {**legacy, "permission_mode": "read_only"}
            self.assertEqual(self.server.set_composer_permission_mode("read_only"), saved)
            self.assertEqual(self.server.save_settings({"fast_mode": 0, "permission_mode": []}), saved)
            with self.assertRaisesRegex(ValueError, "permission_mode must be one of:"):
                self.server.set_composer_permission_mode("unknown")
            with mock.patch.object(self.server.telemetry, "atomic_output", side_effect=OSError("write failed")):
                with self.assertRaisesRegex(OSError, "write failed"):
                    self.server.save_settings({"fast_mode": False, "permission_mode": "workspace_write"})
            self.assertEqual(read_json(path), saved)
            saved["fast_mode"] = False
            self.assertEqual(self.server.save_settings({"fast_mode": False}), saved)
            self.assertEqual(read_json(path), saved)
            self.assertEqual(bridge.broadcast_state.call_count, 3)

    def test_service_tier_config_uses_top_level_value_and_regex_fallback(self):
        path = self.root / ".codex" / "config.toml"
        path.parent.mkdir()
        user = self.root / "user"
        user.mkdir()
        (user / "config.toml").write_text('service_tier = "priority"\n', encoding="utf-8")
        path.write_text('[profile]\nservice_tier = "fast"\n', encoding="utf-8")
        with mock.patch.object(self.server, "detect_git_root", return_value=self.root), \
                mock.patch.object(self.server, "codex_home_dir", return_value=user):
            self.assertIsNone(self.server.parse_codex_service_tier(path))
            self.assertEqual(self.server.resolve_config_service_tier(self.root), ("priority", "user_config"))
            path.write_text("service_tier = 'fast' # comment\n[invalid\n", encoding="utf-8")
            self.assertEqual(self.server.resolve_config_service_tier(self.root), ("fast", "project_config"))
            self.assertEqual(self.server.parse_codex_config_toml(path), (None, None))

    def test_rollout_falls_back_to_turn_context_tier(self):
        path = self.root / "rollout.jsonl"
        path.write_text("\n".join(json.dumps(event) for event in (
            {"type": "turn_context", "payload": {"service_tier": " fast "}},
            {"type": "event_msg", "payload": {"type": "thread_settings_applied", "thread_settings": None}},
            {"type": "event_msg", "payload": {"type": "token_count"}},
        )), encoding="utf-8")
        with mock.patch.object(self.server, "find_rollout_file", return_value=path):
            self.assertEqual(self.server.probe_rollout_runtime(SESSION)["service_tier"], "fast")


class QuotaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = load_server()

    def test_window_labels(self):
        for minutes, label in [(10080, "7d"), (1440, "1d"), (300, "5h"), (45, "45m"),
                               (None, "secondary"), (0, "secondary"), (-1, "secondary"),
                               (True, "secondary"), (300.0, "secondary")]:
            with self.subTest(minutes=minutes):
                self.assertEqual(quota_sources.format_quota_window_label(minutes, "secondary"), label)

    def test_composer_refresh_notifies_on_success_and_surfaces_failure_with_cache(self):
        normalized = self.server.normalize_quota_payload(WEEKLY_QUOTA)
        bridge = mock.Mock()
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.multiple(self.server, STATE_ROOT=Path(directory), COMPOSER_BRIDGE=bridge), \
                mock.patch.object(quota_sources, "query_claude_quota", return_value=[]), \
                mock.patch.object(quota_sources, "query_agy_quota", return_value=[]), \
                mock.patch.object(self.server, "query_codex_quota", side_effect=[normalized, None]):
            expected = quota_sources.merge_quotas(normalized)
            self.assertEqual(self.server.refresh_composer_quota()["quota"], expected)
            with self.assertRaisesRegex(RuntimeError, "Could not refresh quota"):
                self.server.refresh_composer_quota()
            self.assertEqual(self.server.load_cached_quota(), quota_sources.merge_quotas(normalized))
            bridge.broadcast_state.assert_called_once_with()

    def test_normalizes_weekly_only_window(self):
        updated_at = "2026-11-28T10:00:00Z"
        self.assertEqual(self.server.normalize_quota_payload(WEEKLY_QUOTA, updated_at=updated_at), {
            "updated_at": updated_at, "limit_id": "codex", "plan_type": "prolite", "windows": [{
                "slot": "primary", "label": "7d", "used_percent": 78, "remaining_percent": 22,
                "window_duration_mins": 10080, "resets_at": 1796148683,
            }],
        })

    def test_sorts_dual_windows_by_duration(self):
        windows = self.server.normalize_quota_payload(DUAL_QUOTA)["windows"]
        self.assertEqual([(w["slot"], w["label"], w["remaining_percent"]) for w in windows],
                         [("secondary", "5h", 84), ("primary", "7d", 22)])

    def test_selects_codex_bucket_then_first_valid_bucket_then_fallback(self):
        by_limit_id = {"other": {"primary": {"usedPercent": 80}}, "codex": WEEKLY_QUOTA["rateLimits"]}
        payload = {**DUAL_QUOTA, "rateLimitsByLimitId": by_limit_id}
        self.assertEqual(self.server.normalize_quota_payload(payload)["plan_type"], "prolite")
        by_limit_id["codex"] = {"primary": {"usedPercent": True}}
        alternative = self.server.normalize_quota_payload(payload)
        self.assertEqual(alternative["limit_id"], "other")
        self.assertEqual(alternative["windows"][0]["remaining_percent"], 20)
        by_limit_id["other"] = None
        self.assertEqual(self.server.normalize_quota_payload(payload)["plan_type"], "pro")

    def test_validates_window_numbers_and_optional_fields(self):
        payload = {"rateLimits": {
            "limitId": " ", "planType": 123,
            "primary": {"usedPercent": -12, "windowDurationMins": True, "resetsAt": False},
            "secondary": {"usedPercent": 25.35, "windowDurationMins": 60, "resetsAt": 123.8},
        }}
        quota = self.server.normalize_quota_payload(payload)
        self.assertEqual(quota["limit_id"], "codex")
        self.assertIsNone(quota["plan_type"])
        self.assertEqual(quota["windows"], [
            {"slot": "secondary", "label": "1h", "used_percent": 25.35, "remaining_percent": 74.7,
             "window_duration_mins": 60, "resets_at": 123},
            {"slot": "primary", "label": "primary", "used_percent": 0, "remaining_percent": 100,
             "window_duration_mins": None, "resets_at": None},
        ])
        payload["rateLimits"]["primary"]["usedPercent"] = 103
        primary = self.server.normalize_quota_payload(payload)["windows"][-1]
        self.assertEqual((primary["used_percent"], primary["remaining_percent"]), (100, 0))

    def test_missing_or_invalid_payload_returns_none(self):
        for payload in (None, [], {}, {"rateLimits": "unavailable"},
                        {"rateLimits": {"primary": [], "secondary": {"usedPercent": "78"}}},
                        {"rateLimits": {"primary": {"usedPercent": True}}},
                        {"rateLimits": {"primary": {"usedPercent": float("nan")}}}):
            with self.subTest(payload=payload):
                self.assertIsNone(self.server.normalize_quota_payload(payload))

    def test_cache_path_uses_current_state_root(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(self.server, "STATE_ROOT", Path(directory)):
            cache_path = Path(directory) / "quota.json"
            self.assertEqual(self.server.quota_cache_path(), cache_path)
            cache_path.write_text('{"windows": []}', encoding="utf-8")
            self.assertIsNone(self.server.load_cached_quota())
            normalized = self.server.normalize_quota_payload(WEEKLY_QUOTA)
            cache_path.write_text(json.dumps(normalized), encoding="utf-8")
            self.assertEqual(self.server.load_cached_quota(), quota_sources.merge_quotas(normalized))


class TaskSummaryTests(unittest.TestCase):
    def test_last_round_finished_at_uses_completed_rounds(self):
        server = load_server()
        first = "2026-01-01T12:00:00Z"
        second = "2026-01-02T12:00:00Z"
        last = "2026-01-03T12:00:00Z"
        history = [{"round": 2, "finished_at": second}, {"round": 3, "finished_at": None},
                   {"round": 1, "finished_at": first}, {"round": 4, "finished_at": ""}]
        cases = [
            ("settled", {"round": 3, "finished_at": last, "rounds": history}, {}, last),
            ("initial run", {"round": 1, "finished_at": None}, {}, None),
            ("rework with metadata history", {"round": 3, "rounds": history},
             {"rounds": [{"round": 3, "finished_at": last}]}, second),
            ("rework with record history", {"round": 2, "finished_at": "", "rounds": []},
             {"rounds": [{"round": 1, "finished_at": first}]}, first),
            ("unnumbered history", {"round": 3},
             {"rounds": [{"finished_at": first}, {"finished_at": second}, {"finished_at": None}]}, second),
        ]
        for label, meta, record, expected in cases:
            with self.subTest(label=label):
                alive = label != "settled"
                meta = {**meta, "status": "running" if alive else "completed",
                        "updated_at": "2026-01-09T12:00:00Z"}
                summary = server.build_task_summary(meta, alive, SERVER.parent, record)
                self.assertEqual(summary["last_round_finished_at"], expected)


class FailureSummaryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = load_server()

    def test_clean_error_summary_formats_and_truncates(self):
        message = "\x1b[31mError: error: fatal: Thread/Resume: thread/resume failed:\x1b[0m\n  " + SESSION
        self.assertEqual(self.server.clean_error_summary(message), "thread/resume failed: 01234567")
        self.assertEqual(self.server.clean_error_summary(message, 14), "thread/resume…")

    def test_turn_failed_activity_uses_event_message(self):
        event = {"type": "turn.failed", "error": {"message": "Error: connection lost"}}
        kind, text = self.server.summarize_event(event)
        self.assertEqual((kind, text), ("error", "⚠ connection lost"))
        meta = {
            "recent_activities": [
                {"kind": kind, "text": text},
                {"kind": "error", "text": "turn.failed"},
                {"kind": "cmd_done", "text": "✓ git status"},
            ],
        }
        activity = self.server.latest_activity(meta, SERVER.parent, False, "failed")
        self.assertEqual(activity, {"kind": "error", "text": "connection lost"})
        event = {"type": "turn.failed", "error": {}, "message": "fallback event message"}
        self.assertEqual(self.server.summarize_event(event), ("error", "⚠ fallback event message"))

    def test_warning_events_are_excluded_from_error_activity(self):
        for message in ("Codex is ignoring a hook", "notice about --dangerously-bypass-hook-trust"):
            with self.subTest(message=message):
                error_event = {"type": "error", "message": message}
                self.assertIsNone(self.server.summarize_event(error_event))
                failure_event = {"type": "turn.failed", "error": {"message": message}}
                self.assertEqual(self.server.summarize_event(failure_event), ("error", "turn.failed"))


class ExecutableResolutionTests(unittest.TestCase):
    @unittest.skipIf(WINDOWS, "Unix executable lookup precedence")
    def test_resolution_order_uses_augmented_path_and_home_fallbacks(self):
        server = load_server()
        paths = ["/custom/codex", "/augmented/codex", "/opt/homebrew/bin/codex", "/usr/local/bin/codex",
                 "/test-home/.local/bin/codex", "/test-home/.npm-global/bin/codex"]
        candidates = set(paths)
        with mock.patch.dict(os.environ, {"CODEX_BIN": paths[0]}), \
                mock.patch.object(server, "build_env", return_value={"PATH": "/augmented"}), \
                mock.patch.object(server.Path, "home", return_value=Path("/test-home")), \
                mock.patch.object(shutil, "which", side_effect=lambda name, **kwargs: (
                    paths[1] if name == "codex" else (name if name in candidates else None)
                )) as which, \
                mock.patch.object(server.os.path, "isfile", side_effect=candidates.__contains__), \
                mock.patch.object(server.os, "access", return_value=True):
            for path in paths:
                self.assertEqual(server.resolve_codex_bin(), path)
                candidates.remove(path)
            with self.assertRaisesRegex(RuntimeError, "codex executable not found"):
                server.resolve_codex_bin()
            which.assert_any_call("codex", path="/augmented")

    @unittest.skipUnless(WINDOWS, "Native Windows executable lookup")
    def test_windows_resolution_preserves_drive_paths_and_prefers_native_exe(self):
        server = load_server()
        with tempfile.TemporaryDirectory() as root:
            shims = Path(root) / "npm shims"
            native = Path(root) / "原生 binary"
            shims.mkdir()
            native.mkdir()
            (shims / "codex.cmd").touch()
            executable = native / "codex.exe"
            executable.touch()
            original_path = os.pathsep.join(map(str, (shims, native)))
            with mock.patch.dict(os.environ, {"CODEX_BIN": str(shims / "codex.cmd"), "PATH": original_path}):
                self.assertEqual(server.build_env()["PATH"], original_path)
                self.assertEqual(server.resolve_codex_bin(), str(executable))


if __name__ == "__main__":
    unittest.main()
