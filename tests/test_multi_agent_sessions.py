"""Unified monitor coverage using isolated native transcript fixtures."""

import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

from test_server import load_server

import external_sessions


class MultiAgentSessionsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / "home"
        self.claude = self.home / ".claude" / "projects"
        self.brain = self.home / ".gemini" / "antigravity" / "brain"
        self.state = self.root / "state"
        self.server = load_server()
        environment = mock.patch.dict(os.environ, {
            "HOME": str(self.home), "USERPROFILE": str(self.home),
            "ANTIGRAVITY_BRAIN_DIR": str(self.brain), "CYGNUS_CLAUDE_DIR": str(self.claude),
        })
        state = mock.patch.multiple(self.server, STATE_ROOT=self.state, TASKS_ROOT=self.state / "tasks",
                                    load_cached_quota=mock.Mock(return_value={}), refresh_all_quotas=mock.Mock(),
                                    get_accounts_snapshot=mock.Mock(return_value={}))
        for patch in (environment, state):
            patch.start()
            self.addCleanup(patch.stop)

    @staticmethod
    def write(path, *rows, journal=False):
        path.parent.mkdir(parents=True, exist_ok=True)
        contents = "\n".join(json.dumps(row) for row in rows)
        path.write_text(contents + ("\n" if journal else ""), encoding="utf-8")
        return path

    def monitor(self, **args):
        snapshot, _ = self.server.handle_cygnus_monitor(args)
        return snapshot

    def test_claude_streaming_usage_outputs_and_feedback(self):
        workspace = self.root / "edge-gateway"
        source = workspace / "auth.py"
        user = {"type": "user", "cwd": str(workspace), "gitBranch": "claude/auth", "permissionMode": "default",
                "timestamp": "2026-12-01T09:00:00+01:00", "message": {"role": "user", "content": [
                    {"type": "text", "text": "<local-command-stdout>session restored</local-command-stdout>"},
                    {"type": "text", "text": "Refactor token validation\nKeep the current unauthenticated response."},
                ]}}
        assistant = {"type": "assistant", "uuid": "row1", "timestamp": "2026-12-01T09:00:10+01:00", "message": {
            "id": "same-message", "model": "claude-opus-5-5", "usage": {"input_tokens": 44, "output_tokens": 1},
            "content": [{"type": "thinking", "thinking": "Check the middleware chain."}]}}
        tools = {**assistant, "uuid": "row2", "message": {**assistant["message"],
            "usage": {"input_tokens": 44, "cache_creation_input_tokens": 11, "cache_read_input_tokens": 101,
                      "output_tokens": 7, "output_tokens_details": {"thinking_tokens": 2}},
            "content": assistant["message"]["content"] + [
                {"type": "tool_use", "id": "bash", "name": "Bash",
                 "input": {"command": "pytest -q", "description": "Run gateway tests"}},
                {"type": "tool_use", "id": "write", "name": "Write", "input": {"file_path": str(source)}},
                {"type": "tool_use", "id": "edit", "name": "Edit", "input": {"file_path": "routes.py"}},
            ]}}
        final = {**assistant, "uuid": "row3", "timestamp": "2026-12-01T09:00:14+01:00", "message": {
            "model": "claude-opus-5-5", "usage": {"input_tokens": 2, "output_tokens": 3},
            "content": [{"type": "text", "text": "Investigating the failing fixture."}]}}
        result = {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "bash", "content": [{"type": "text", "text": "fixture failed"}], "is_error": True},
            {"type": "tool_result", "tool_use_id": "write", "content": "Wrote auth.py"},
            {"type": "tool_result", "tool_use_id": "edit", "content": "Edited routes.py"},
        ]}}
        task_id = "claude:auth"
        path = self.write(self.claude / "project-slug" / "auth.jsonl", {"type": "summary"},
                          {**user, "isMeta": True, "message": {"content": "Ignore me"}}, user,
                          assistant, tools, result, final, journal=True)
        self.write(path.with_name("no-prompt.jsonl"), final, journal=True)
        self.write(path.with_name("no-model.jsonl"), user, {"type": "assistant", "message": {"model": "<synthetic>"}}, journal=True)
        snapshot = self.monitor(task_id=task_id, include_detail=True)
        self.assertEqual(snapshot["total"], 1)
        self.assertEqual(snapshot["provider_counts"], {"claude": 1, "codex": 0, "gemini": 0})
        summary = snapshot["selected_task"]
        self.assertEqual((summary["provider"], summary["source_kind"], summary["source_badge"]),
                         ("claude", "claude_code", "Claude Code"))
        self.assertEqual((summary["task_title"], summary["project"], summary["worktree_branch"]),
                         ("Refactor token validation", "edge-gateway", "claude/auth"))
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(summary["created_at"], "2026-12-01T08:00:00Z")
        detail = snapshot["task_detail"]
        self.assertEqual(detail["config"]["effective_workdir"], str(workspace))
        self.assertEqual(detail["config"]["permission_mode"], "default")
        self.assertEqual(detail["prompts"][0]["text"], "Refactor token validation\nKeep the current unauthenticated response.")
        usage = detail["runtime"]["usage"]
        self.assertEqual((usage["input_tokens"], usage["cached_input_tokens"], usage["output_tokens"],
                          usage["reasoning_output_tokens"], usage["total_tokens"]), (57, 101, 10, 2, 168))
        reasoning, bash, write, edit, response = detail["messages"]
        self.assertEqual((reasoning["kind"], response["kind"]), ("reasoning", "message"))
        self.assertEqual((bash["kind"], bash["title"], bash["status"], bash["meta"]["command"], bash["body"]),
                         ("command", "Run gateway tests", "failed", "pytest -q", "fixture failed"))
        self.assertEqual(write["meta"]["files"], [{"kind": "write", "path": str(source), "uri": source.as_uri()}])
        self.assertEqual(edit["meta"]["files"][0]["uri"], (workspace / "routes.py").as_uri())
        first = external_sessions.parse_claude.cache_info()
        self.monitor(task_id=task_id, include_detail=True, limit=0)
        self.assertEqual(external_sessions.parse_claude.cache_info().misses, first.misses)

        feedback, error = self.server.handle_cygnus_feedback({"task_id": task_id, "rating": 4, "verdict": "accepted"})
        self.assertFalse(error)
        self.server.handle_cygnus_feedback({"task_id": task_id, "tags": ["verified"], "notes": "Fixture reproduced."})
        with self.assertRaisesRegex(ValueError, "rating"):
            self.server.handle_cygnus_feedback({"task_id": task_id, "rating": 6})
        with self.assertRaisesRegex(ValueError, "verdict"):
            self.server.handle_cygnus_feedback({"task_id": task_id, "verdict": "bad"})
        with self.assertRaises(ValueError):
            self.monitor(task_id="claude:../auth")
        with self.assertRaises(ValueError):
            self.server.handle_cygnus_feedback({"task_id": "agy:../auth", "rating": 5})
        saved = json.loads((self.state / "external_feedback.json").read_text(encoding="utf-8"))[task_id]
        self.assertEqual({key: value for key, value in saved.items() if key != "updated_at"}, {
            "rating": 4, "verdict": "accepted", "tags": ["verified"], "notes": "Fixture reproduced.",
        })
        self.assertGreaterEqual(saved["updated_at"], feedback["feedback"]["updated_at"])
        updated = self.monitor()["tasks"][0]
        self.assertEqual(updated["feedback"], saved)
        self.assertEqual(self.monitor()["analytics"]["by_provider_overall"]["claude"]["avg_rating"], 4)

    def test_pending_claude_tool_controls_liveness_without_reparsing(self):
        path = self.write(self.claude / "demo" / "pending.jsonl", {"type": "user", "message": {"content": "Run tests"}},
                          {"type": "assistant", "message": {"model": "claude-fable-5-2", "id": "one",
                           "content": [{"type": "tool_use", "id": "pending", "name": "Bash", "input": {"command": "pytest"}}]}},
                          journal=True)
        active = self.monitor()
        self.assertTrue(active["tasks"][0]["alive"])
        self.assertEqual(active["active_count"], 1)
        self.assertEqual(active["analytics"]["overall"]["task_count"], 0)
        stale = time.time() - 30
        os.utime(path, (stale, stale))
        self.assertEqual(self.monitor()["tasks"][0]["status"], "completed")
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"type": "user", "message": {
                "content": [{"type": "tool_result", "tool_use_id": "pending", "content": "Tests passed"}]}}) + "\n")
        snapshot = self.monitor(task_id="claude:pending", include_detail=True)
        self.assertFalse(snapshot["selected_task"]["alive"])
        self.assertEqual(snapshot["task_detail"]["messages"][0]["body"], "Tests passed")

    def test_large_claude_session_keeps_the_prompt_and_bounded_tail(self):
        path = self.write(self.claude / "demo" / "large.jsonl",
                          {"type": "user", "message": {"content": "Check all emitted events"}}, journal=True)
        with path.open("a", encoding="utf-8") as stream:
            for index in range(45):
                stream.write(json.dumps({"type": "attachment", "content": "a" * 100000, "index": index}) + "\n")
            stream.write(json.dumps({"type": "assistant", "message": {
                "id": "tail", "model": "claude-sonnet-5-5", "usage": {"output_tokens": 4},
                "content": [{"type": "text", "text": "Reached the end."}],
            }}) + "\n")
        detail = self.monitor(task_id="claude:large", limit=0, include_detail=True)["task_detail"]
        self.assertEqual(detail["prompts"][0]["text"], "Check all emitted events")
        self.assertEqual(detail["messages"][0]["body"], "Reached the end.")
        self.assertTrue(detail["messages_truncated"])

    def test_native_sessions_feed_provider_breakdown_and_matrix(self):
        worker_root = self.brain / "parent" / ".system_generated"
        repo = self.root / "gateway"
        self.write(worker_root / "swarm" / "members.json", {"members": {
            "claude-auth": {"conversation_id": "worker"},
            "narrator": {"conversation_id": "helper"},
        }})
        self.write(worker_root / "swarm" / "plan.json", {"tasks": {"claude-auth": "Refactor auth middleware"}})
        self.write(worker_root / "subagents" / "worker.json", {"workspaceUris": [repo.as_uri()]})
        self.write(worker_root / "subagents" / "subagent.json", {"workspaceUris": [(self.root / "sandbox").as_uri()]})
        for cid, model, tokens in (("worker", "claude-opus-5-5-high", 100), ("main", "gemini-4-carbon-medium", 200),
                                   ("subagent", "gemini-4-carbon-medium", 100), ("helper", "claude-opus-5-5", 50),
                                   ("empty", "gemini-4-carbon-medium", 0)):
            self.write(self.brain / cid / ".system_generated" / "logs" / "transcript.jsonl",
                       {"type": "USER_INPUT", "content": "Header\n<USER_REQUEST>Check rollout safety</USER_REQUEST>",
                        "created_at": "2026-12-01T08:00:00Z"},
                       {"type": "PLANNER_RESPONSE", "model": model, "status": "DONE",
                        "input_tokens": tokens, "cache_read_tokens": tokens // 2, "output_tokens": tokens // 10,
                        "tool_calls": [{"name": "read_file", "args": {"AbsolutePath": str(repo / "README.md")}}],
                        "created_at": "2026-12-01T08:00:30Z"},
                       {"type": "GENERIC", "status": "DONE", "content": "Read.",
                        "created_at": "2026-12-01T08:00:34Z"}, journal=True)
        self.write(self.state / "tasks" / "codex-ci" / "meta.json", {
            "task_id": "codex-ci", "status": "completed", "model": "gpt-6.2-sol", "reasoning_effort": "high",
            "finished_at": "2026-12-01T08:01:00Z",
            "usage": {"input_tokens": 100, "cached_input_tokens": 80, "output_tokens": 10, "total_tokens": 110},
        })
        self.server.handle_cygnus_feedback({"task_id": "agy:main", "rating": 5})
        self.server.handle_cygnus_feedback({"task_id": "agy:worker", "rating": 4, "round": 1})
        worker = self.monitor(task_id="agy:worker", include_detail=True, limit=1)
        self.assertEqual([task["task_id"] for task in worker["tasks"]], ["codex-ci"])
        self.assertEqual(worker["tasks"][0]["source_kind"], "codex_cli")
        self.assertEqual(worker["total"], 4)
        self.assertEqual(worker["provider_counts"], {"claude": 1, "codex": 1, "gemini": 2})
        self.assertEqual(worker["selected_task"]["source_kind"], "swarm_worker")
        self.assertEqual(worker["selected_task"]["source_badge"], "Swarm")
        self.assertEqual(worker["selected_task"]["project"], "gateway")
        self.assertEqual(worker["task_detail"]["prompts"][0]["text"], "Refactor auth middleware")
        swarm_detail = self.monitor(swarm_id="parent", swarm_member="claude-auth", include_detail=True,
                                    limit=0)["swarm_member_detail"]
        self.assertEqual((swarm_detail["feedback_id"], swarm_detail["feedback"]["rating"]), ("agy:worker", 4))
        standalone = self.monitor(task_id="agy:main", include_detail=True, limit=0)
        self.assertEqual(standalone["selected_task"]["provider"], "gemini")
        self.assertEqual(standalone["selected_task"]["source_kind"], "antigravity")
        self.assertEqual(standalone["task_detail"]["config"]["effective_workdir"], str(repo))
        self.assertEqual(standalone["task_detail"]["prompts"][0]["text"], "Check rollout safety")
        self.assertEqual(self.monitor(task_id="agy:subagent")["selected_task"]["project"], "sandbox")
        stats = worker["analytics"]
        self.assertEqual(stats["overall"]["task_count"], 4)
        self.assertEqual(stats["overall"]["total_tokens"], 750)
        self.assertEqual(stats["by_provider_overall"]["gemini"]["avg_rating"], 5)
        providers = {row["provider"]: row for row in stats["by_provider"]}
        self.assertEqual(providers["gemini"]["task_count"], 2)
        self.assertEqual(providers["claude"]["cached_input_tokens"], 50)
        self.assertAlmostEqual(providers["claude"]["cache_hit_rate"], 1 / 3)
        self.assertAlmostEqual(providers["codex"]["cache_hit_rate"], .8)
        self.assertEqual({(row["provider"], row["model"], row["reasoning_effort"], row["task_count"])
                          for row in stats["by_model_effort"]}, {
            ("gemini", "gemini-4-carbon", "medium", 2), ("claude", "claude-opus-5-5", "high", 1),
            ("codex", "gpt-6.2-sol", "high", 1),
        })

    def test_empty_home_uses_default_roots_and_reports_zero(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("CYGNUS_CLAUDE_DIR")
            os.environ.pop("ANTIGRAVITY_BRAIN_DIR")
            self.assertEqual(external_sessions.claude_projects_root(), self.claude)
            snapshot = self.monitor()
        self.assertEqual(snapshot["tasks"], [])
        self.assertEqual(snapshot["total"], 0)
        self.assertEqual(snapshot["analytics"]["overall"]["task_count"], 0)
