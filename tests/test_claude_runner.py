"""Local-only Claude Code and routing tests, using the MCP stdio process."""

import json
import os
from pathlib import Path
import unittest
from unittest import mock

from test_server import ServerHarness, SESSION as CODEX_SESSION, read_json

import claude_runner
import quota_sources


SESSION = "24681357-abcd-4321-abcd-246813579abc"
MODEL = "claude-fable-5"
REPORT = {
    "status": "completed", "summary": "Implemented and verified the changes.",
    "files_changed": ["tracked.txt"], "commands_run": ["git status"],
    "tests_summary": "Fixture passed.", "open_issues": [],
}
USAGE = {
    "input_tokens": 22, "cached_input_tokens": 11, "cache_write_input_tokens": 5,
    "output_tokens": 8, "reasoning_output_tokens": 3, "total_tokens": 41,
}
MOCK_CLAUDE_TASK = f"""
import json
import os
import time

args = sys.argv[1:]
assert args[:7] == ["-p", "--output-format", "stream-json", "--verbose", "--strict-mcp-config",
                    "--mcp-config", '{{"mcpServers":{{}}}}'], args
assert "CLAUDECODE" not in os.environ and "CLAUDE_CODE_ENTRYPOINT" not in os.environ
assert "--no-session-persistence" not in args
session = {SESSION!r}
if "--resume" in args:
    assert args[args.index("--resume") + 1] == session, args
prompt = args[args.index("--") + 1] if "--" in args else sys.stdin.read()
assert "End your final response with a fenced" in prompt
assert "files_changed" in prompt and "open_issues" in prompt
assert "--" not in args or sys.stdin.read() == ""
spec = prompt.split("\\n\\nEnd your final response", 1)[0]
sync = Path(os.environ["MOCK_CODEX_SYNC"])
(sync / "claude-call.json").write_text(json.dumps({{"args": args, "prompt": prompt, "cwd": os.getcwd()}}),
                                       encoding="utf-8")

def emit(kind, **fields):
    print(json.dumps({{"type": kind, **fields}}), flush=True)

def wait_for(name):
    deadline = time.monotonic() + 15
    while not (sync / name).is_file():
        if time.monotonic() > deadline:
            raise RuntimeError("Timed out waiting for " + name)
        time.sleep(0.01)

def assistant(message_id, blocks, **usage):
    emit("assistant", message={{"id": message_id, "model": {MODEL!r}, "usage": usage, "content": blocks}})

emit("system", subtype="init", session_id=session, model={MODEL!r})
if spec == "observe":
    wait_for("release-init")
if spec == "cancel":
    wait_for("release-cancel")
if spec == "deny":
    emit("result", subtype="error_during_execution", is_error=True, errors=["Permission denied"], session_id=session)
    sys.exit(0)
if spec == "no-result":
    sys.exit(0)

bash = {{"type": "tool_use", "id": "bash-id", "name": "Bash", "input": {{"command": "git status --short"}}}}
assistant("message-a", [{{"type": "thinking", "thinking": "Inspect the repository."}}, bash],
          input_tokens=10, cache_creation_input_tokens=5, cache_read_input_tokens=11, output_tokens=1)
assistant("message-a", [
    bash,
    {{"type": "tool_use", "id": "read-id", "name": "Read", "input": {{"file_path": "tracked.txt"}}}},
    {{"type": "tool_use", "id": "grep-id", "name": "Grep", "input": {{"pattern": "original"}}}},
    {{"type": "tool_use", "id": "edit-id", "name": "Edit", "input": {{"file_path": str(Path.cwd() / "tracked.txt")}}}},
    {{"type": "tool_use", "id": "write-id", "name": "Write", "input": {{"file_path": str(Path.cwd() / "generated.txt")}}}},
], input_tokens=10, cache_creation_input_tokens=5, cache_write_input_tokens=5, cache_read_input_tokens=11,
   output_tokens=6, thinking_tokens=3)
emit("user", message={{"content": [
    {{"type": "tool_result", "tool_use_id": "bash-id", "content": "fixture command output"}},
    {{"type": "tool_result", "tool_use_id": "grep-id", "content": [{{"type": "text", "text": "fixture error"}}], "is_error": True}},
]}})
print("fixture non-JSON stdout", flush=True)
if spec == "observe":
    wait_for("release-tools")

if Path("tracked.txt").is_file():
    with Path("tracked.txt").open("a", encoding="utf-8") as stream:
        stream.write("handled by Claude\\n")
    Path("generated.txt").write_text("fixture", encoding="utf-8")
report = {REPORT!r}
text = "# Changes\\n\\n```json\\n" + json.dumps(report, indent=2) + "\\n```"
if "plain" in spec:
    text = "Follow-up in Markdown. " + "x" * 2200
assistant("message-b", [{{"type": "text", "text": text}}], input_tokens=7, output_tokens=2)
emit("result", subtype="success", result=text, session_id=session, is_error=False, usage={{"input_tokens": 9999}})
"""


def quota(claude=(), codex=()):
    return {"providers": [
        {"id": key, "updated_at": quota_sources.utc_now_iso(),
         "windows": [{"remaining_percent": remaining} for remaining in values]}
        for key, values in (("claude_code", claude), ("codex", codex), ("agy_claude", (100,)))
    ]}


def account(runner):
    return {"id": runner, "installed": True, "binary_path": runner, "logged_in": True}


class RoutingTests(unittest.TestCase):
    def test_explicit_provider_and_model_take_precedence(self):
        resolve = claude_runner.resolve_dispatch_runner
        self.assertEqual(resolve({"provider": "codex", "model": "fable"}, None, None)[0], "codex")
        self.assertEqual(resolve({"provider": "claude_code", "model": "gpt-5"}, None, None)[0], "claude_code")
        for model in ("Fable", "opus", "SONNET", "haiku", "Claude-opus-5"):
            with self.subTest(model=model):
                self.assertEqual(resolve({"model": model}, None, None),
                                 ("claude_code", f"claude_code (explicit model={model})"))
        for model in ("GPT-5", "codex", "Codex-Next", "o1-mini", "o3", "o4-mini"):
            with self.subTest(model=model):
                self.assertEqual(resolve({"provider": "auto", "model": model}, None, None)[0], "codex")
        with self.assertRaisesRegex(ValueError, "provider must be"):
            resolve({"provider": "antigravity"}, None, None)
        self.assertEqual(claude_runner.runner_hint({"model": "gpt-5"}, "claude_code")[0], "claude_code")

    def test_local_quota_refresh_omits_antigravity(self):
        with mock.patch.object(quota_sources, "query_claude_quota", return_value=[]), \
                mock.patch.object(quota_sources, "query_agy_quota") as hosted:
            quota_sources.collect_quotas(lambda **_: None, 1, self.fail, local_only=True)
        hosted.assert_not_called()

    def test_lower_window_headroom_threshold_and_word_boundaries(self):
        accounts = {"items": [account("claude_code"), account("codex"), account("antigravity")]}
        resolve = claude_runner.resolve_dispatch_runner
        runner, reason = resolve({}, quota((93, 98), (95, 78)), accounts)
        self.assertEqual((runner, reason), ("claude_code", "claude_code (93% quota left vs codex 78%)"))
        self.assertEqual(resolve({"spec": "Fix CSS"}, quota((93, 70), (75, 96)), accounts)[0], "codex")
        self.assertEqual(resolve({"title": "Improve the front-end layout"}, quota((56, 51), (55, 90)), accounts)[0],
                         "claude_code")
        self.assertEqual(resolve({"spec": "Build the query"}, quota((56, 51), (55, 90)), accounts)[0], "codex")
        self.assertEqual(resolve({"title": "CSS"}, quota((1,), (0,)), accounts)[0], "claude_code")
        self.assertEqual(resolve({"title": "CSS"}, quota((0,), (1,)), accounts)[0], "codex")

    def test_unknown_quota_missing_binary_and_signed_out_accounts(self):
        resolve = claude_runner.resolve_dispatch_runner
        accounts = {"items": [account("claude_code"), account("codex"), account("antigravity")]}
        self.assertEqual(resolve({}, quota((), (44,)), accounts)[0], "claude_code")
        self.assertEqual(resolve({}, quota((), (46,)), accounts)[0], "codex")
        accounts["items"][0]["logged_in"] = False
        self.assertEqual(resolve({}, quota((91,), (25,)), accounts)[0], "codex")
        accounts["items"][1]["logged_in"] = None
        self.assertEqual(resolve({}, None, accounts)[0], "codex")
        with self.assertRaisesRegex(ValueError, "no remaining quota"):
            resolve({}, quota((91,), (0,)), accounts)
        accounts["items"][1].update(installed=False, binary_path=None)
        with self.assertRaisesRegex(ValueError, "No connected local"):
            resolve({}, None, accounts)


class ClaudeRunnerTests(ServerHarness):
    claude_task_script = MOCK_CLAUDE_TASK

    def setUp(self):
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "cli"}):
            super().setUp()

    def seed_quota(self, claude, codex):
        self.state.mkdir(exist_ok=True)
        self.quota_cache.write_text(json.dumps(quota(claude, codex)), encoding="utf-8")

    def invocation(self):
        return read_json(self.sync / "claude-call.json")

    def test_auto_uses_quota_and_routes_spec_file_frontend_ties(self):
        self.seed_quota((93, 99), (78, 95))
        first = self.call("cygnus_dispatch", task_id="priority-claude", workdir=str(self.root), spec="Implement tests")
        self.assertEqual((first["runner"], first["provider"]), ("claude_code", "claude"))
        self.assertEqual(first["routing_reason"], "claude_code (93% quota left vs codex 78%)")

        self.seed_quota((96, 60), (99, 96))
        second = self.call("cygnus_dispatch", task_id="priority-codex", workdir=str(self.root), spec="CSS layout")
        self.assertEqual((second["runner"], second["provider"]), ("codex", "codex"))
        self.assertEqual(second["routing_reason"], "codex (96% quota left vs claude_code 60%)")

        settings = Path(self.env["CLAUDE_CONFIG_DIR"]) / "settings.json"
        settings.parent.mkdir()
        settings.write_text('{"model":"sonnet","effortLevel":"medium"}', encoding="utf-8")
        self.seed_quota((50, 87), (54, 77))
        spec_file = self.root / "design.md"
        spec_file.write_text("Update the SVG layout", encoding="utf-8")
        third = self.call("cygnus_dispatch", task_id="domain", workdir=str(self.root), spec_file=str(spec_file))
        self.assertEqual(third["runner"], "claude_code")
        args = self.invocation()["args"]
        self.assertEqual(args[args.index("--model") + 1], "fable")
        self.assertEqual(args[args.index("--effort") + 1], "high")

        self.call("cygnus_dispatch", task_id="settings", workdir=str(self.root), spec="test", provider="claude_code",
                  permission_mode="approve_for_me")
        args = self.invocation()["args"]
        self.assertEqual(args[args.index("--model") + 1], "sonnet")
        self.assertEqual(args[args.index("--effort") + 1], "medium")
        self.assertEqual(args[args.index("--permission-mode") + 1], "acceptEdits")

    def test_live_worktree_and_inherited_resume_with_large_plain_report(self):
        repo = self.make_repo()
        task_id = "claude-worktree"
        params = {"name": "cygnus_dispatch", "_meta": {"progressToken": "claude-progress"},
                  "arguments": {"task_id": task_id, "workdir": str(repo), "spec": "observe",
                                "model": "fable", "use_worktree": True}}
        pending = self.send("tools/call", params)
        init = self.await_meta(task_id, lambda item: item.get("session_id") == SESSION)
        self.assertEqual((init["runner"], init["effective_model"], init["model_source"]),
                         ("claude_code", MODEL, "runtime_stream"))
        self.assertEqual(init["routing_reason"], "claude_code (explicit model=fable)")
        self.assertIn("--dangerously-skip-permissions", self.invocation()["args"])
        worktree = Path(init["effective_workdir"])
        self.assertEqual(Path(self.invocation()["cwd"]), worktree)
        (self.sync / "release-init").touch()
        self.await_meta(task_id, lambda item: item["event_count"] >= 4)
        snapshot, _ = self.monitor(task_id=task_id, include_detail=True)
        self.assertEqual(snapshot["provider_counts"], {"claude": 1, "codex": 0, "gemini": 0})
        detail = snapshot["task_detail"]
        self.assertEqual(detail["prompts"][0]["text"], "observe")
        self.assertEqual(detail["runtime"]["usage"]["total_tokens"], 32)
        self.assertEqual(snapshot["selected_task"]["total_usage"]["total_tokens"], 32)
        self.assertTrue(any(item["kind"] == "reasoning" for item in detail["messages"]))
        commands = [item for item in detail["messages"] if item["kind"] == "command"]
        self.assertEqual(len(commands), 1)
        self.assertEqual(commands[0]["meta"]["command"], "git status --short")
        self.assertEqual(commands[0]["body"], "fixture command output")
        self.assertEqual(commands[0]["status"], "completed")
        searches = [item for item in detail["messages"] if item["kind"] == "search"]
        self.assertEqual({item["status"] for item in searches}, {"running", "failed"})
        (self.sync / "release-tools").touch()

        first = self.tool_result(pending)
        self.assertEqual(first["report"], REPORT)
        self.assertEqual(first["usage"], USAGE)
        self.assertEqual(first["worktree"]["branch"], f"cygnus/{task_id}")
        self.assertEqual((repo / "tracked.txt").read_text(encoding="utf-8"), "original\n")
        self.assertIn("handled by Claude", (worktree / "tracked.txt").read_text(encoding="utf-8"))
        self.assertIn(b"fixture non-JSON stdout", Path(first["artifacts"]["events_file"]).read_bytes())
        progress = [note["params"] for note in self.notifications if note["method"] == "notifications/progress"]
        self.assertEqual([item["progress"] for item in progress], list(range(len(progress))))
        self.assertTrue(any("git status --short" in item["message"] for item in progress))

        self.seed_quota((0,), (100,))
        feedback = "plain " + "界" * 24000
        second = self.call("cygnus_resume", task_id=task_id, provider="auto", feedback=feedback,
                           reasoning_effort="xhigh", permission_mode="read_only")
        self.assertEqual((second["runner"], second["round"], second["session_id"], second["workdir"]),
                         ("claude_code", 2, SESSION, str(worktree)))
        self.assertIn("inherited", second["routing_reason"])
        self.assertEqual(second["report"]["files_changed"], ["generated.txt", "tracked.txt"])
        self.assertEqual(len(second["report"]["summary"]), 2000)
        self.assertEqual(second["report"], read_json(Path(second["artifacts"]["report_file"])))
        self.assertEqual(second["total_usage"]["total_tokens"], USAGE["total_tokens"] * 2)
        invoked = self.invocation()
        args = invoked["args"]
        self.assertNotIn("--", args)
        self.assertTrue(invoked["prompt"].startswith(feedback))
        for flag, value in (("--resume", SESSION), ("--model", MODEL), ("--effort", "xhigh"), ("--permission-mode", "plan")):
            self.assertEqual(args[args.index(flag) + 1], value)

        # The managed task already represents this persisted Claude CLI session.
        transcript = Path(self.env["CYGNUS_CLAUDE_DIR"]) / "fake-project" / f"{SESSION}.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text(json.dumps({"type": "user", "message": {"content": "observe"}}) + "\n"
                              + json.dumps({"type": "assistant", "message": {"model": MODEL, "content": []}}) + "\n",
                              encoding="utf-8")
        snapshot, _ = self.monitor(task_id=task_id, include_detail=True)
        self.assertEqual(snapshot["total"], 1)
        self.assertEqual(snapshot["analytics"]["by_provider_overall"]["claude"]["task_count"], 1)
        detail = snapshot["task_detail"]
        self.assertEqual([prompt["text"] for prompt in detail["prompts"]], ["observe", feedback])
        self.assertEqual([item["meta"]["usage"]["total_tokens"] for item in detail["messages"]
                          if item["kind"] == "turn_status"], [41, 41])
        self.assertEqual({item["round"] for item in detail["messages"] if item["kind"] == "command"}, {1, 2})
        self.assertTrue(any(item["kind"] == "report" and item["body"] == REPORT["summary"] for item in detail["messages"]))

    def test_switching_provider_preserves_previous_round_detail(self):
        first = self.call("cygnus_dispatch", task_id="switch", workdir=str(self.root), spec="original",
                          provider="claude_code")
        self.assertEqual(first["session_id"], SESSION)
        second = self.call("cygnus_resume", task_id="switch", feedback="change providers", provider="codex")
        self.assertEqual((second["runner"], second["session_id"]), ("codex", CODEX_SESSION))
        invocation = read_json(self.state / "tasks" / "switch" / "mock-report-r2.json")
        self.assertNotIn("resume", invocation["args"])
        self.assertIn(REPORT["summary"], invocation["prompt"])
        self.assertIn("change providers", invocation["prompt"])
        snapshot, _ = self.monitor(task_id="switch", include_detail=True)
        self.assertAlmostEqual(snapshot["analytics"]["overall"]["cache_hit_rate"], 11 / (22 + 11 + 12))
        messages = snapshot["task_detail"]["messages"]
        self.assertTrue(any(m["round"] == 1 and m["kind"] == "command" for m in messages))
        self.assertTrue(any(m["round"] == 2 and m["kind"] == "report" for m in messages))

        third = self.call("cygnus_resume", task_id="switch", feedback="return to Claude",
                          provider="claude_code", session_id=SESSION)
        self.assertEqual((third["runner"], third["session_id"]), ("claude_code", SESSION))
        self.assertIn("--resume", self.invocation()["args"])

    def test_claude_errors_and_cancellation(self):
        failure = self.call("cygnus_dispatch", workdir=str(self.root), spec="deny", provider="claude_code", error=True)
        self.assertEqual((failure["status"], failure["exit_code"], failure["errors"]), ("failed", 0, ["Permission denied"]))
        missing = self.call("cygnus_dispatch", workdir=str(self.root), spec="no-result", provider="claude_code", error=True)
        self.assertIn("without a result event", missing["errors"][0])
        pending = self.send_tool("cygnus_dispatch", task_id="cancel-claude", workdir=str(self.root),
                                 spec="cancel", provider="claude_code")
        self.await_meta("cancel-claude", lambda item: item.get("session_id") == SESSION)
        self.assertTrue(self.call("cygnus_cancel", task_id="cancel-claude")["cancelled"])
        self.assertEqual(self.tool_result(pending)["status"], "cancelled")


if __name__ == "__main__":
    unittest.main()
