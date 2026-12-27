"""Native swarm fixtures and Cygnus contract tests."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from test_server import load_server
import swarm_bridge as bridge


class SwarmBridgeTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.brain = self.root / "brain"
        self.swarm = self.brain / "hybrid" / ".system_generated" / "swarm"
        self.swarm.mkdir(parents=True)
        self.workspace = self.root / "toolkit"
        self.task = {
            "task_id": "demo-expr-eval", "task_title": "AST evaluator", "status": "completed",
            "alive": False, "effective_model": "gpt-6.2-sol", "effective_reasoning_effort": "high",
            "worktree_branch": "codex/demo-expr-eval", "total_usage": {"total_tokens": 980},
        }
        self.write(self.swarm / "swarm.json", {"swarm_id": "hybrid", "created_at": "2026-12-04T11:25:00Z"})
        self.members = {
            "coordinator": {"conversation_id": "coord-cid", "role": "coordinator", "phase": "RUNNING",
                            "applied_model": "gemini-4-carbon-medium", "last_read_seq": 9},
            "claude-stats": {"conversation_id": "stats-cid", "role": "worker", "phase": "KILLED", "killed": True,
                            "applied_model": "claude-opus-5-5-high", "last_read_seq": 5},
            "claude-verifier": {"conversation_id": "verify-cid", "role": "worker", "phase": "RUNNING",
                               "model": "claude-sonnet-5-5-xhigh", "last_read_seq": 6},
            "retired-proxy": {"conversation_id": "proxy-cid", "role": "worker", "phase": "KILLED"},
            "monitor": {"conversation_id": "monitor-cid", "phase": "RUNNING", "last_read_seq": 5},
        }
        self.write(self.swarm / "members.json", {"title": "Hybrid toolkit", "members": self.members})
        self.write(self.swarm / "plan.json", {
            "goal": {"title": "Verify the toolkit", "line": "Build statistics and an AST evaluator."},
            "tasks": {"claude-stats": "Implement Welford statistics"},
            "threads": [{"id": "math", "title": "Toolkit", "goal": "Verify both components", "tasks": ["claude-stats"]}],
        })
        messages = [
            (1, "coordinator", "@claude-stats **Implement statistics**.", "brief"),
            (2, "coordinator", "@claude-verifier Independently verify the toolkit.", "brief"),
            (5, "claude-stats", "@claude-verifier [done] branch \x60claude/running-stats\x60 from #1.", None),
            (6, "claude-verifier", "@claude-stats PASS on #5 and #1. Ignore #6 and #10.", None),
            (8, "coordinator", "@claude-verifier, @#review Review codex/demo-expr-eval against #2 and #5.", None),
            (9, "coordinator", "@claude-stats Can you run the merge fixture from #6?", None),
        ]
        self.journal(self.swarm / "board.jsonl", [
            {"seq": seq, "agent": agent, "text": text, "kind": kind,
             "time": "2026-12-04 22:26:%02d" % seq, "channel": "review" if seq == 8 else None}
            for seq, agent, text, kind in messages
        ])
        self.write(self.swarm.parent / "subagents" / "stats-cid.json", {"workspaceUris": [self.workspace.as_uri()]})
        self.stats_steps = [
            self.step(0, "SYSTEM_MESSAGE", "11:25:00", content="Swarm member started"),
            self.step(1, "PLANNER_RESPONSE", "11:25:06", content="I will implement the running mean.",
                      input_tokens=100, cache_read_tokens=50, output_tokens=20,
                      tool_calls=[self.call("write_file", Path=json.dumps("stats.py")),
                                  self.call("run_command", CommandLine=json.dumps("python -m unittest"),
                                            toolSummary=json.dumps("Run unit tests"))]),
            self.step(2, "GENERIC", "11:25:08", content="Created file."),
            self.step(3, "GENERIC", "11:25:11", content="Created At: t\nCompleted At: t\nCreated At: t\n"
                                                     "Command exited with code -1.\n\nCommand output:\nOne failure."),
            self.step(4, "PLANNER_RESPONSE", "11:25:12", input_tokens=200, cache_read_tokens=10, output_tokens=2,
                      tool_calls=[self.call("post_message", text=json.dumps("@claude-verifier [done] Ready.")),
                                  self.call("swarm_wait", since="5")]),
            self.step(5, "GENERIC", "11:25:12", content="Posted."),
            self.step(6, "GENERIC", "11:25:13", content="Waiting."),
            self.step(7, "SYSTEM_MESSAGE", "11:26:20", content="Wake up"),
            self.step(8, "PLANNER_RESPONSE", "11:26:22", content="Ready for the merge fixture."),
            self.step(9, "PLANNER_RESPONSE", "11:56:20", content="Resumed after a long gap."),
        ]
        self.journal(self.transcript("stats-cid"), self.stats_steps)
        self.journal(self.transcript("coord-cid"), [
            self.step(0, "PLANNER_RESPONSE", "11:25:01", tool_calls=[
                self.call("mcp_cygnus_cygnus_dispatch", task_id=json.dumps("demo-expr-eval")),
                self.call("mcp_cygnus_cygnus_resume", task_id="demo-expr-eval"),
                self.call("mcp_cygnus_cygnus_cygnus_dispatch", task_id="plugin-dispatch"),
                self.call("mcp_cygnus_cygnus_cygnus_resume", task_id="plugin-resume"),
                self.call("mcp_codex-castor_codex_resume", task_id="resume-only")]),
            self.step(1, "GENERIC", "11:25:02", content="Dispatched."),
            self.step(2, "GENERIC", "11:25:03", content="Resumed."),
            self.step(3, "SYSTEM_MESSAGE", "11:25:12", content=r'Called tool "mcp_codex-castor_codex_dispatch"'
                      r' with result {\"task_id\":\"system-only\"}'),
        ])
        self.journal(self.transcript("verify-cid"), [
            self.step(0, "PLANNER_RESPONSE", "11:25:15", tool_calls=[self.call("run_command", CommandLine="python verify.py")]),
        ])

    @staticmethod
    def step(index, kind, time, **fields):
        return {"step_index": index, "type": kind, "status": "DONE", "created_at": "2026-12-04T" + time + "Z", **fields}

    @staticmethod
    def call(name, **args):
        return {"name": name, "args": args}

    @staticmethod
    def write(path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")

    @staticmethod
    def journal(path, entries):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(entry) + "\n" for entry in entries), encoding="utf-8")

    def transcript(self, cid):
        return self.brain / cid / ".system_generated" / "logs" / "transcript.jsonl"

    def snapshot(self, **kwargs):
        return bridge.build_swarm_snapshot([self.task], root=self.brain, **kwargs)

    def test_fork_ownership_native_exclusion_and_unflushed_dispatches(self):
        self.write(self.swarm.parent / "subagents" / "child.json", {})
        for cid, time in (("original", "10:00:00"), ("fork", "11:00:00"), ("child", "09:59:30")):
            ids = ["old", "new", "late", "override", "demo-expr-eval", "plugin-resume"]
            if cid == "child":
                ids.append("child-only")
            self.journal(self.transcript(cid), [
                self.step(0, "PLANNER_RESPONSE", time, tool_calls=[
                    self.call("cygnus_dispatch", task_id=task_id) for task_id in ids]),
                self.step(1, "PLANNER_RESPONSE", time, content="Settled"),
            ])
        tasks = [
            {"task_id": "old", "created_at": "2026-12-04T10:01:00Z", "coordinator_conversation_id": "fork",
             "coordinator_source": "disk"},
            {"task_id": "new", "created_at": "2026-12-04T10:01:01Z"},
            {"task_id": "late", "created_at": "2026-12-04T11:30:00Z"},
            {"task_id": "override", "coordinator_conversation_id": "fork", "coordinator_source": "route"},
            {"task_id": "fresh", "coordinator_conversation_id": "fresh-cid", "coordinator_source": "disk"},
            {"task_id": "child-only", "coordinator_conversation_id": "child", "coordinator_source": "disk"},
            {"task_id": "native", "coordinator_conversation_id": "stats-cid", "coordinator_source": "explicit"},
            {"task_id": "plugin-resume"}, self.task,
        ]
        self.assertEqual([item[0]["swarm_kind"] for item in bridge.discover_swarms(self.brain)], ["native"])
        discovered = bridge.discover_swarms(self.brain, task_summaries=iter(tasks))
        expected = {"original": ["old"], "fork": ["late", "new", "override"], "fresh-cid": ["fresh"]}
        self.assertEqual({s["swarm_id"] for s, _, _, _, _ in discovered}, {"hybrid", *expected})
        for cid, ids in expected.items():
            snapshot = bridge.build_swarm_snapshot(tasks, root=self.brain, discovered=discovered, swarm_id=cid)
            swarm = snapshot["selected_swarm"]
            self.assertEqual(swarm["swarm_kind"], "cygnus")
            self.assertEqual(swarm["agents"][0]["dispatched_codex_ids"], ids)
            self.assertEqual([a["codex_task_id"] for a in swarm["agents"][1:]], ids)
            self.assertEqual(swarm["agents"][0]["status_label"], "Completed")
            self.assertTrue(swarm["swarm_done"])
            self.assertEqual(sorted(ref for p in swarm["board"] for ref in p["codex_refs"]), ids)
            json.dumps(snapshot)

    @staticmethod
    def managed_task(name, start, end=None, project="studio", **extra):
        return {"task_id": name, "project": project, "coordinator_conversation_id": "studio-cid",
                "created_at": "2026-12-04T" + start + "Z", "alive": end is None,
                "finished_at": "2026-12-04T" + end + "Z" if end else None,
                "status": "completed" if end else "running", **extra}

    def test_managed_waves_stay_separate_across_95_second_review_gap(self):
        task = self.managed_task
        prior = [task("w1-backend-runtime-api", "23:00:00", "23:13:00"),
                 task("w1-paths-cluster", "23:00:00", "23:15:00"),
                 task("w1-sim-cleanup-tests", "23:00:00", "23:18:00")]
        for first_end, second_end, active in ((None, None, 2), ("23:22:00", None, 1),
                                               ("23:22:00", "23:25:00", 0)):
            with self.subTest(active=active):
                current = [task("w2-headless-episode-core", "23:19:35", first_end),
                           task("w2-wire-runtime-api", "23:19:35", second_end)]
                snapshot = bridge.build_swarm_snapshot(prior + current, root=self.brain, swarm_id="studio-cid")
                swarm = snapshot["selected_swarm"]
                workers = {a["codex_task_id"]: a["is_prior_epoch"] for a in swarm["agents"] if a["kind"] == "codex"}
                self.assertEqual(workers, {**{t["task_id"]: True for t in prior},
                                           **{t["task_id"]: False for t in current}})
                self.assertEqual((swarm["worker_count"], swarm["active_worker_count"]), (2, active))

    def test_managed_wave_boundaries_and_live_worker_before_settled_sibling(self):
        task = self.managed_task
        prior = task("prior", "09:00:00", "09:01:00")
        for start, expected in (("09:01:30", ["prior", "next"]), ("09:01:31", ["next"])):
            wave = bridge.current_wave([prior, task("next", start, "09:02:00")])
            self.assertEqual([t["task_id"] for t in wave], expected)

        live = task("live", "09:01:00", repo_root="/studio")
        unknown = task("unknown", "09:00:00", "invalid", project="other")
        other_repo = task("other-repo", "09:00:00", "09:01:00", repo_root="/elsewhere")
        sibling = task("sibling", "09:01:01", "09:01:10")
        later = task("later", "09:20:00", "09:21:00")
        wave = bridge.current_wave([other_repo, prior, unknown, live, sibling, later])
        self.assertEqual(wave, [prior, live, sibling, later])

    def test_managed_epochs_posts_and_topology(self):
        task = self.managed_task

        tasks = [
            task("old-wave", "09:00:00", "09:30:00"),
            task("nearby", "10:00:00", "10:03:59"),
            task("other", "10:01:00", "10:04:00", project="other"),
            task("done", "10:01:30", "10:04:00", report_summary="Green"),
            task("claude-ui", "10:04:00", provider="claude", task_title="UI work", prompt_preview="Build a tab",
                 worktree={"enabled": True, "branch": "cygnus/claude-ui"}),
            task("failed", "10:04:00", "10:04:30", status="failed", current_activity="Missing file"),
            task("codex-api", "11:00:00"),
        ]
        swarm = bridge.build_swarm_snapshot(reversed(tasks), root=self.brain, swarm_id="studio-cid")["selected_swarm"]
        self.assertEqual((swarm["title"], swarm["worker_count"], swarm["active_worker_count"]),
                         ("studio · 4 workers", 4, 2))
        self.assertEqual(swarm["created_at"], tasks[3]["created_at"])
        self.assertEqual(swarm["last_activity"], tasks[-1]["created_at"])
        self.assertEqual(swarm["plan"]["goal"], {"title": swarm["title"], "line": "4 Cygnus workers in studio"})
        agents = {a["name"]: a for a in swarm["agents"]}
        self.assertEqual({name for name, a in agents.items() if a["is_prior_epoch"]}, {"old-wave", "nearby", "other"})
        self.assertTrue(agents["claude-ui"]["worktree_enabled"])
        self.assertEqual((agents["claude-ui"]["provider"], agents["claude-ui"]["project"]), ("claude", "studio"))
        board = swarm["board"]
        self.assertEqual([post["seq"] for post in board], list(range(1, len(board) + 1)))
        self.assertEqual([post["time"] for post in board], sorted(post["time"] for post in board))
        brief = next(p for p in board if p["targets"] == ["claude-ui"])
        self.assertEqual(brief["text"], "@claude-ui UI work\nBuild a tab")
        self.assertEqual(brief["codex_refs"], ["claude-ui"])
        done = next(p for p in board if p["agent"] == "codex:done")
        self.assertEqual(done["text"], "@coordinator [done] done: Green")
        self.assertIn("@coordinator Blocker (failed) failed: Missing file", [p["text"] for p in board])
        edges = {(e["source"], e["target"]): e for e in swarm["topology"]["edges"]}
        dispatch = edges["coordinator", "codex:claude-ui"]
        self.assertEqual((dispatch["count"], dispatch["seqs"], dispatch["preview"]), (1, [brief["seq"]], brief["preview"]))
        self.assertEqual(edges["codex:done", "coordinator"]["seqs"], [done["seq"]])

        # A long-running worker extends the wave beyond the end of a later, shorter task.
        settled = [task("first", "09:00:00", "09:01:00"), task("long", "09:11:01", "09:40:00"),
                   task("short", "09:12:00", "09:13:00"), task("last", "09:40:30", "09:51:00")]
        swarm = bridge.build_swarm_snapshot(settled, root=self.brain, swarm_id="studio-cid")["selected_swarm"]
        self.assertEqual(swarm["worker_count"], 3)
        self.assertEqual([a["name"] for a in swarm["agents"] if a["is_prior_epoch"]], ["first"])

    def test_managed_wire_budget_keeps_current_worker_and_pinned_session(self):
        server = load_server()
        base = {"coordinator_conversation_id": "large", "status": "completed",
                "task_title": "界" * 200, "created_at": "2026-12-04T10:00:00Z"}
        tasks = [{**base, "task_id": f"old-{i}"} for i in range(500)]
        tasks.append({**base, "task_id": "z-live", "status": "running", "alive": True,
                      "created_at": "2026-12-04T12:00:00Z"})
        snapshot = bridge.build_swarm_snapshot(tasks, root=self.brain, swarm_id="large")
        summaries = [{"swarm_id": f"session-{i}", "title": "界" * 100} for i in range(1500)] + snapshot["swarms"]
        snapshot.update(swarms=summaries, archived_swarms=summaries.copy())
        server.fit_swarm_budget(snapshot, "Cygnus", include_detail=False)
        self.assertLess(server.wire_size(snapshot), 948_000)
        for key in ("swarms", "archived_swarms"):
            self.assertIn("large", {entry["swarm_id"] for entry in snapshot[key]})
        swarm = snapshot["selected_swarm"]
        self.assertIn("codex:z-live", {a["agent_id"] for a in swarm["agents"]})
        self.assertEqual(swarm["board"][-1]["targets"], ["z-live"])
        self.assertTrue(swarm["board_truncated"])

    def test_managed_detail_replay_and_analytics_keep_coordinator_source(self):
        server = load_server()
        tasks_root = self.root / "state" / "tasks"
        self.write(tasks_root / "local" / "meta.json", {
            "task_id": "local", "status": "completed", "runner": "claude_code", "title": "Build UI",
            "created_at": "2026-12-04T10:01:00Z", "finished_at": "2026-12-04T10:02:00Z",
            "requested_workdir": str(self.workspace),
        })
        self.journal(self.transcript("standalone"), [
            self.step(0, "USER_INPUT", "10:00:00", content="<USER_REQUEST>Make a dashboard</USER_REQUEST>"),
            self.step(1, "PLANNER_RESPONSE", "10:01:00", model="gemini-4-carbon-medium", input_tokens=12,
                      tool_calls=[self.call("cygnus_dispatch", task_id="local")]),
            self.step(2, "GENERIC", "10:02:00", content="Finished"),
        ])
        args = {"surface": "conversation", "swarm_id": "standalone", "conversation_id": "standalone", "limit": 0}
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_BRAIN_DIR": str(self.brain),
                                         "CYGNUS_CLAUDE_DIR": str(self.root / "claude")}), \
                mock.patch.multiple(server, STATE_ROOT=tasks_root.parent, TASKS_ROOT=tasks_root,
                                    load_cached_quota=mock.Mock(return_value={}), refresh_all_quotas=mock.Mock(),
                                    get_accounts_snapshot=mock.Mock(return_value={})):
            normal, _ = server.handle_cygnus_monitor({**args, "task_id": "agy:standalone"})
            detail, _ = server.handle_cygnus_monitor({**args, "swarm_member": "coordinator", "include_detail": True})
            replay, _ = server.handle_cygnus_monitor({**args, "replay_seq": 2})
        self.assertEqual(normal["selected_task"]["source_kind"], "antigravity")
        self.assertEqual(normal["selected_swarm"]["title"], "toolkit · Build UI")
        self.assertEqual(detail["swarm_member_detail"]["config"]["session_id"], "standalone")
        self.assertEqual(detail["selected_swarm"]["agents"][1]["provider"], "claude")
        self.assertEqual(replay["replay_posts"], normal["selected_swarm"]["board"])
        self.assertEqual(replay["replay_posts"][0]["targets"], ["local"])

    def test_native_members_board_plan_and_detail(self):
        snapshot = self.snapshot(swarm_member="claude-stats", include_detail=True)
        self.assertEqual(snapshot["swarms"][0]["title"], "Hybrid toolkit")
        swarm = snapshot["selected_swarm"]
        self.assertEqual(swarm["plan"]["goal"]["title"], "Verify the toolkit")
        self.assertEqual(swarm["plan"]["threads"][0]["tasks"], ["claude-stats"])
        agents = {agent["name"]: agent for agent in swarm["agents"]}
        stats = agents["claude-stats"]
        self.assertEqual((stats["effective_model"], stats["effective_reasoning_effort"], stats["provider"]),
                         ("claude-opus-5-5", "high", "claude"))
        self.assertEqual((stats["status"], stats["status_label"], stats["task_summary"], stats["worktree_branch"]),
                         ("completed", "Completed", "Implement Welford statistics", "claude/running-stats"))
        self.assertEqual(agents["retired-proxy"]["status"], "cancelled")
        self.assertTrue(agents["retired-proxy"]["is_replaced"])
        self.assertEqual(agents["monitor"]["status_label"], "Monitoring")
        self.assertEqual((agents["claude-verifier"]["status"], agents["claude-verifier"]["alive"]), ("working", True))
        self.assertEqual(stats["total_usage"], {"input_tokens": 300, "cached_input_tokens": 60,
                                                "output_tokens": 22, "total_tokens": 382})
        self.assertEqual(stats["active_duration_seconds"], 14)
        self.assertLessEqual(len(stats["recent_activities"]), 8)
        board = {post["seq"]: post for post in swarm["board"]}
        self.assertEqual(board[6]["refs"], [1, 5])
        self.assertEqual(board[8]["targets"], ["claude-verifier", "#review"])
        self.assertEqual(board[8]["channel"], "review")
        self.assertEqual(board[5]["tag"], "done")
        self.assertTrue(board[5]["preview"].startswith("branch"))
        self.assertEqual(board[8]["codex_refs"], ["demo-expr-eval"])
        self.assertEqual((swarm["board_count"], swarm["board_head"], swarm["handoff_count"], swarm["unread_count"]),
                         (6, 9, 4, 3))
        detail = snapshot["swarm_member_detail"]
        self.assertTrue(detail["is_swarm_member"])
        self.assertEqual([prompt["filename"] for prompt in detail["prompts"]], ["brief-#1.md", "board-#6.md", "board-#9.md"])
        command = next(item for item in detail["messages"] if item["kind"] == "command")
        self.assertEqual((command["title"], command["meta"]["command"], command["meta"]["exit_code"], command["status"]),
                         ("Run unit tests", "python -m unittest", -1, "failed"))
        self.assertNotIn("Created At:", command["body"])
        self.assertIn("One failure.", command["body"])
        write = next(item for item in detail["messages"] if item["kind"] == "file_change")
        self.assertEqual(write["meta"]["files"], [{"kind": "write", "path": "stats.py",
                                                  "uri": (self.workspace / "stats.py").as_uri()}])
        self.assertTrue(any(item["meta"].get("board_post") for item in detail["messages"]))
        self.assertIn(5, [post["seq"] for post in detail["board_posts"]])

    def test_codex_links_from_dispatch_resume_wakeup_and_board(self):
        linked = ["demo-expr-eval", "plugin-dispatch", "plugin-resume", "resume-only", "system-only"]
        tasks = [{**self.task, "task_id": task_id} for task_id in [*linked, "eval", "unrelated"]]
        swarm = bridge.build_swarm_snapshot(tasks, root=self.brain)["selected_swarm"]
        agents = {agent["agent_id"]: agent for agent in swarm["agents"]}
        self.assertEqual(agents["coordinator"]["dispatched_codex_ids"], linked)
        self.assertNotIn("codex:eval", agents)
        self.assertNotIn("codex:unrelated", agents)
        codex = agents["codex:demo-expr-eval"]
        self.assertEqual((codex["lane"], codex["kind"], codex["provider"], codex["handle"]),
                         (1, "codex", "codex", "demo-expr-eval"))
        self.assertEqual(codex["worktree_branch"], "codex/demo-expr-eval")
        edges = {(edge["source"], edge["target"]): edge for edge in swarm["topology"]["edges"]}
        self.assertEqual(edges[("coordinator", "codex:demo-expr-eval")]["latest_tag"], "dispatch")
        handoff = edges[("codex:demo-expr-eval", "claude-verifier")]
        self.assertEqual((handoff["seqs"], handoff["label"], handoff["unread"]), ([8], "#8", True))
        self.assertTrue(edges[("coordinator", "claude-stats")]["count"] > 1)
        # With no coordinator transcript, the board still links the task.
        self.transcript("coord-cid").unlink()
        edges = self.snapshot()["selected_swarm"]["topology"]["edges"]
        self.assertTrue(any(edge["source"] == "coordinator" and edge["target"] == "codex:demo-expr-eval" for edge in edges))

    def test_prior_epoch_keeps_current_references_live_workers_and_full_history(self):
        self.members.update({"captain": {"role": "coordinator"}, "reporter": {"role": "worker"},
                             "live-worker": {"conversation_id": "live-worker", "role": "worker"}})
        self.write(self.swarm / "members.json", {"members": self.members})
        self.journal(self.transcript("live-worker"), [
            self.step(0, "PLANNER_RESPONSE", "12:03:00", status="RUNNING", content="Still working"),
        ])
        self.journal(self.swarm / "board.jsonl", [
            {"seq": 1, "agent": "coordinator", "kind": "brief", "text": "@claude-stats First run"},
            {"seq": 5, "agent": "claude-stats", "text": "[done] demo-expr-eval and late-task"},
            {"seq": 10, "agent": "captain", "text": "[done] First run complete"},
            {"seq": 11, "agent": "coordinator", "time": "invalid", "text": "Starting work on the next run"},
            {"seq": 12, "agent": "coordinator", "kind": "brief", "text": "@claude-verifier Check demo-expr-eval-extra"},
            {"seq": 13, "agent": "coordinator", "text": "@reporter [done] Ready for review"},
            {"seq": 14, "agent": "reporter", "text": "Reviewed"},
            {"seq": 23, "agent": "coordinator", "text": "[done] Second run complete"},
            {"seq": 24, "agent": "monitor", "text": "Recorded the result"},
        ])
        tasks = [
            {**self.task, "created_at": "2026-12-04T11:20:00Z"},
            {**self.task, "task_id": "demo-expr-eval-extra", "updated_at": "2026-12-04T11:20:00Z"},
            {**self.task, "task_id": "late-task", "created_at": "2026-12-04T11:20:00Z",
             "updated_at": "2026-12-04T11:24:00Z"},
            {**self.task, "task_id": "system-only"},
            {**self.task, "task_id": "resume-only", "alive": True, "updated_at": "2026-12-04T10:00:00Z"},
        ]
        swarm = bridge.build_swarm_snapshot(tasks, root=self.brain)["selected_swarm"]
        prior = {agent["agent_id"] for agent in swarm["agents"] if agent["is_prior_epoch"]}
        self.assertEqual(prior, {"claude-stats", "retired-proxy", "codex:demo-expr-eval", "codex:system-only"})
        self.assertEqual(swarm["board_head"], 24)
        self.assertEqual(len(swarm["agents"]), len(swarm["topology"]["nodes"]))

    def test_worker_activity_can_start_an_epoch_without_another_brief(self):
        self.transcript("verify-cid").unlink()
        self.journal(self.swarm / "board.jsonl", [
            {"seq": 1, "agent": "coordinator", "kind": "brief", "text": "@claude-stats First run"},
            {"seq": 2, "agent": "coordinator", "text": "[done] First run complete"},
            {"seq": 3, "agent": "claude-verifier", "text": "Starting a new check", "time": "2026-12-04 11:40:00"},
            {"seq": 4, "agent": "coordinator", "text": "[done] Second run complete"},
        ])
        swarm = self.snapshot()["selected_swarm"]
        agents = {agent["agent_id"]: agent for agent in swarm["agents"]}
        self.assertTrue(agents["claude-stats"]["is_prior_epoch"])
        self.assertFalse(agents["claude-verifier"]["is_prior_epoch"])

    def test_pre_swarm_coordinator_dispatch_excludes_only_old_unreferenced_inactive_tasks(self):
        self.journal(self.swarm / "board.jsonl", [
            {"seq": 1, "agent": "coordinator", "kind": "brief", "text": "@claude-stats Review demo-expr-eval",
             "time": "2026-12-04T11:25:00Z"},
            {"seq": 2, "agent": "coordinator", "text": "@claude-stats [done] Handoff"},
            {"seq": 3, "agent": "claude-verifier", "text": "I verified the result"},
        ])
        self.journal(self.transcript("verify-cid"), [
            self.step(0, "PLANNER_RESPONSE", "11:21:00", tool_calls=[self.call("cygnus_dispatch", task_id="worker-task")]),
        ])
        old = {**self.task, "created_at": "2026-12-04T11:00:00Z", "updated_at": "2026-12-04T11:22:59Z"}
        tasks = [old, {**old, "task_id": "resume-only"}, {**old, "task_id": "system-only", "alive": True},
                 {**old, "task_id": "worker-task"}]
        swarm = bridge.build_swarm_snapshot(tasks, root=self.brain)["selected_swarm"]
        self.assertEqual({agent["agent_id"] for agent in swarm["agents"] if agent["is_prior_epoch"]}, {"codex:resume-only"})
        tasks[1]["updated_at"] = "2026-12-04T11:23:00Z"
        swarm = bridge.build_swarm_snapshot(tasks, root=self.brain)["selected_swarm"]
        self.assertFalse(any(agent["is_prior_epoch"] for agent in swarm["agents"]))

    def test_prior_epoch_fallback_keeps_workers_when_new_roster_has_no_matches(self):
        self.transcript("verify-cid").unlink()
        self.journal(self.swarm / "board.jsonl", [
            {"seq": 1, "agent": "coordinator", "kind": "brief", "text": "@claude-stats First run"},
            {"seq": 2, "agent": "coordinator", "text": "[done] First run complete"},
            {"seq": 3, "agent": "coordinator", "kind": "brief", "text": "@all Second run"},
        ])
        swarm = bridge.build_swarm_snapshot(root=self.brain)["selected_swarm"]
        self.assertFalse(any(agent["is_prior_epoch"] for agent in swarm["agents"]))

    def test_sorting_and_missing_or_malformed_files(self):
        archived = self.brain / "archived" / ".system_generated" / "swarm"
        self.write(archived / "members.json", {"title": "Archived", "members": {
            "coordinator": {"role": "coordinator", "phase": "RUNNING"}, "monitor": {"role": "monitor", "phase": "RUNNING"},
        }})
        self.journal(archived / "board.jsonl", [
            {"seq": 1, "agent": "coordinator", "text": "@all [done] Finished", "time": "2026-12-05T00:00:00Z"},
        ])
        with (archived / "board.jsonl").open("ab") as stream:
            stream.write(b'{"seq":2,"time":')
        snapshot = self.snapshot(swarm_id="archived")
        self.assertEqual([swarm["swarm_id"] for swarm in snapshot["swarms"]], ["hybrid", "archived"])
        self.assertFalse(snapshot["selected_swarm"]["active"])
        self.assertTrue(snapshot["selected_swarm"]["swarm_done"])
        self.assertEqual(snapshot["selected_swarm"]["board_count"], 1)
        self.assertEqual(snapshot["selected_swarm"]["agents"][0]["status"], "completed")
        self.assertIsNone(bridge.build_swarm_snapshot(root=self.root / "missing")["selected_swarm"])
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_BRAIN_DIR": str(self.brain)}):
            self.assertEqual(bridge.brain_root(), self.brain)

    def summary(self):
        return next(item[0] for item in bridge.discover_swarms(self.brain) if item[0]["swarm_id"] == "hybrid")

    def test_swarm_is_finished_once_every_worker_is_killed(self):
        self.assertEqual((self.summary()["active"], self.summary()["swarm_done"]), (True, False))
        workers = {name: {"conversation_id": name + "-cid", "role": "worker", "phase": "KILLED", "killed": True}
                   for name in ("alpha", "beta", "gamma", "delta", "epsilon")}
        members = {"coordinator": {"conversation_id": "coord-cid", "role": "coordinator", "killed": False},
                   **workers, "monitor": {"conversation_id": "monitor-cid", "role": "monitor", "killed": False}}
        self.write(self.swarm / "members.json", {"title": "Finished", "members": members})
        self.assertEqual((self.summary()["active"], self.summary()["swarm_done"]), (False, True))
        # The coordinator is the main conversation: a later unrelated turn must not revive the swarm.
        self.journal(self.transcript("coord-cid"), [
            self.step(0, "PLANNER_RESPONSE", "13:00:00", status="RUNNING", content="Answering another question"),
        ])
        swarm = self.snapshot()["selected_swarm"]
        agents = {agent["name"]: agent for agent in swarm["agents"]}
        self.assertTrue(agents["coordinator"]["alive"])
        self.assertEqual((swarm["active"], swarm["swarm_done"]), (False, True))

        members["alpha"] = {"conversation_id": "alpha-cid", "role": "worker", "phase": "RUNNING"}
        self.write(self.swarm / "members.json", {"title": "Running again", "members": members})
        self.assertEqual((self.summary()["active"], self.summary()["swarm_done"]), (True, False))
        self.write(self.swarm / "members.json", {"members": {"coordinator": members["coordinator"],
                                                             "monitor": members["monitor"]}})
        self.assertEqual((self.summary()["active"], self.summary()["swarm_done"]), (True, False))

    def test_coordinator_done_settles_a_swarm_until_another_run_starts(self):
        posts = [
            {"seq": 1, "agent": "coordinator", "kind": "brief", "text": "@claude-verifier First run"},
            {"seq": 2, "agent": "coordinator", "text": "[done] First run complete"},
        ]
        self.journal(self.swarm / "board.jsonl", posts)
        self.journal(self.transcript("verify-cid"), [
            self.step(0, "PLANNER_RESPONSE", "12:03:00", status="RUNNING", content="Still tidying up"),
        ])
        self.assertEqual((self.summary()["active"], self.summary()["swarm_done"]), (False, True))
        self.assertFalse(self.snapshot()["selected_swarm"]["active"])
        self.journal(self.swarm / "board.jsonl", posts + [{"seq": 3, "agent": "monitor", "text": "Recorded"}])
        self.assertFalse(self.summary()["active"])
        self.journal(self.swarm / "board.jsonl", posts + [
            {"seq": 3, "agent": "coordinator", "kind": "brief", "text": "@claude-verifier Second run"}])
        self.assertEqual((self.summary()["active"], self.summary()["swarm_done"]), (True, True))
        self.assertTrue(self.snapshot()["selected_swarm"]["active"])
        self.members["claude-verifier"]["killed"] = True
        self.write(self.swarm / "members.json", {"members": self.members})
        self.assertFalse(self.summary()["active"])

    def test_conversation_ownership_and_active_conversation_resolution(self):
        swarms = bridge.discover_swarms(self.brain)
        for cid in ("hybrid", "coord-cid", "stats-cid", "monitor-cid"):
            self.assertEqual(bridge.swarm_for_conversation(swarms, cid)[0]["swarm_id"], "hybrid")
        for cid in ("e1d80c07-new", "", None, 7, "../hybrid"):
            self.assertIsNone(bridge.swarm_for_conversation(swarms, cid))

        state = self.root / "state"
        self.assertIsNone(bridge.resolve_active_conversation(self.root / "missing", state))
        # Worker transcripts and subagents never count, however recent they are.
        self.assertIsNone(bridge.resolve_active_conversation(self.brain, state))
        request = self.step(0, "USER_INPUT", "11:00:00", content="<USER_REQUEST>\nHello\n</USER_REQUEST>")
        for cid, mtime in (("coord-cid", 1000), ("e1d80c07-new", 2000), ("no-request", 4000), ("stats-cid", 5000),
                           ("helper-cid", 6000)):
            self.journal(self.transcript(cid), [request if cid != "no-request" else self.step(0, "GENERIC", "11:00:00")])
            os.utime(self.transcript(cid), (mtime, mtime))
        self.write(self.swarm.parent / "subagents" / "helper-cid.json", {})
        self.assertEqual(bridge.resolve_active_conversation(self.brain), "e1d80c07-new")
        self.assertEqual(bridge.resolve_active_conversation(self.brain, state, swarms), "e1d80c07-new")
        os.utime(self.transcript("coord-cid"), (3000, 3000))
        self.assertEqual(bridge.resolve_active_conversation(self.brain, state), "coord-cid")

        record = state / "active_conversation.json"
        self.write(record, {"conversation_id": "e1d80c07-new", "updated_at": "1970-01-01T00:50:01Z"})
        self.assertEqual(bridge.resolve_active_conversation(self.brain, state), "e1d80c07-new")
        self.write(record, {"conversation_id": "56b75e68-unsent", "updated_at": "1970-01-01T00:40:00Z"})
        self.assertEqual(bridge.resolve_active_conversation(self.brain, state), "coord-cid")
        for invalid in ({"conversation_id": "stats-cid", "updated_at": "2030-01-01T00:00:00Z"},
                        {"conversation_id": "../escape", "updated_at": "2030-01-01T00:00:00Z"},
                        {"conversation_id": "e1d80c07-new", "updated_at": "soon"}, []):
            self.write(record, invalid)
            self.assertEqual(bridge.resolve_active_conversation(self.brain, state), "coord-cid")
        self.write(record, {"conversation_id": "56b75e68-unsent", "updated_at": "2030-01-01T00:00:00Z"})
        self.assertEqual(bridge.resolve_active_conversation(self.brain, state), "56b75e68-unsent")

    def test_only_retained_stream_items_are_rendered_and_results_stay_aligned(self):
        path = self.transcript("many-calls")
        steps = [
            self.step(40, "USER_INPUT", "11:25:00", content="<USER_REQUEST>Check</USER_REQUEST>"),
            self.step(41, "PLANNER_RESPONSE", "11:25:02", content="Starting", model="first",
                      input_tokens=7, cache_read_tokens=2, tool_calls=[
                          self.call("cygnus_dispatch", task_id="early"), self.call("swarm_wait")]),
            self.step(42, "SYSTEM_MESSAGE", "11:26:02", content="Wake up"),
            self.step(43, "PLANNER_RESPONSE", "11:26:04", output_tokens=5, content="Commands",
                      tool_calls=[self.call("run_command", CommandLine=f"echo {i}") for i in range(205)]),
        ]
        steps.extend(self.step(44 + i, "GENERIC", "11:26:05", content=f"result {i}") for i in range(204))
        self.journal(path, steps)
        with mock.patch.object(bridge, "tool_activity", wraps=bridge.tool_activity) as tool, \
                mock.patch.object(bridge, "stream_item", wraps=bridge.stream_item) as render:
            data = bridge.parse_transcript(path, bridge.signature(path))
        self.assertEqual(tool.call_count, bridge.MAX_STREAM_ITEMS)
        self.assertEqual(render.call_count, bridge.MAX_STREAM_ITEMS)
        self.assertEqual(data["total_stream_items"], 209)
        self.assertEqual(data["event_count"], len(steps))
        self.assertTrue(data["messages_truncated"])
        self.assertTrue(data["working"])
        self.assertEqual(data["active_duration_seconds"], 5)
        self.assertEqual(data["dispatched_codex_ids"], ["early"])
        self.assertEqual(data["total_usage"], {"input_tokens": 7, "cached_input_tokens": 2,
                                               "output_tokens": 5, "total_tokens": 14})
        messages = data["stream_messages"]
        self.assertEqual([item["stream_id"] for item in messages], [f"43-{i}" for i in range(5, 205)])
        self.assertEqual([item["body"] for item in messages], [f"result {i}" for i in range(5, 204)] + [""])
        self.assertEqual([a["status"] for a in data["recent_activities"]], ["completed"] * 7 + ["running"])
        with mock.patch.object(bridge, "stream_item", side_effect=AssertionError("Rendered ownership index")):
            context = bridge.dispatch_context(path, bridge.signature(path))
        self.assertEqual(context, {
            "model": "first", "prompt": "Check", "dispatched_codex_ids": ["early"],
            "created_at": steps[0]["created_at"], "updated_at": steps[-1]["created_at"],
        })

    def test_working_accounts_for_unrendered_pending_calls_and_planner_failure(self):
        for status, first, working in (("DONE", "run_command", True), ("DONE", "swarm_wait", False),
                                       ("FAILED", "run_command", False)):
            with self.subTest(status=status, first=first):
                path = self.transcript(status + first)
                self.journal(path, [{"type": "PLANNER_RESPONSE", "status": status, "tool_calls": [
                    self.call(first), *[self.call("swarm_wait") for _ in range(bridge.MAX_STREAM_ITEMS)],
                ]}])
                data = bridge.parse_transcript(path, bridge.signature(path))
                self.assertEqual(data["working"], working)
                self.assertEqual(data["stream_messages"][0]["stream_id"], "0-1")

    def test_large_transcript_keeps_creation_time_and_complete_tail(self):
        transcript = self.transcript("stats-cid")
        filler = self.step(10, "PLANNER_RESPONSE", "11:26:27", content="x" * (1024 * 1024))
        tail = [self.step(20 + i, "PLANNER_RESPONSE", "11:26:30", content="Tail " + str(i), input_tokens=2)
                for i in range(210)]
        self.journal(transcript, self.stats_steps[:2] + [filler] * 5 + tail)
        with transcript.open("ab") as stream:
            stream.write(b'{"step_index":999,"type":')
        detail = self.snapshot(swarm_member="claude-stats", include_detail=True)["swarm_member_detail"]
        self.assertEqual(detail["config"]["created_at"], "2026-12-04T11:25:00Z")
        self.assertEqual(len(detail["messages"]), 200)
        self.assertTrue(detail["messages_truncated"])
        self.assertEqual(detail["messages"][-1]["body"], "Tail 209")
        self.assertEqual(detail["runtime"]["usage"]["input_tokens"], 420)

    def test_cygnus_monitor_fast_detail_and_wire_budget(self):
        server = load_server()
        tasks_root = self.root / "state" / "tasks"
        self.write(tasks_root / "demo-expr-eval" / "meta.json", {**self.task, "title": self.task["task_title"]})
        self.journal(self.transcript("stats-cid"), self.stats_steps + [
            self.step(20 + i, "PLANNER_RESPONSE", "11:56:23", content=f"Item {i} " + "界" * 2100)
            for i in range(210)
        ])
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_BRAIN_DIR": str(self.brain), "CYGNUS_CLAUDE_DIR": str(self.root / "claude")}), \
                mock.patch.object(server, "TASKS_ROOT", tasks_root), \
                mock.patch.object(server, "STATE_ROOT", tasks_root.parent), \
                mock.patch.object(server, "load_cached_quota", return_value={}), \
                mock.patch.object(server, "get_accounts_snapshot", return_value={}), \
                mock.patch.object(server, "list_task_metadata", side_effect=AssertionError("Rebuilt task list")), \
                mock.patch.object(server, "send_result") as send:
            server.dispatch_tool_call(1, {"name": "cygnus_monitor", "arguments": {
                "limit": 0, "view": "swarm", "swarm_id": "hybrid", "swarm_member": "claude-stats", "include_detail": True,
            }})
        result = send.call_args.args[1]
        self.assertFalse(result["isError"])
        snapshot = result["structuredContent"]
        self.assertEqual(snapshot["tasks"], [])
        self.assertEqual(snapshot["swarms"][0]["swarm_id"], "hybrid")
        self.assertTrue(any(agent.get("codex_task_id") == self.task["task_id"] for agent in snapshot["selected_swarm"]["agents"]))
        detail = snapshot["swarm_member_detail"]
        self.assertEqual(detail["task_id"], "claude-stats")
        self.assertEqual(len(detail["messages"]), 200)
        self.assertTrue(detail["messages_truncated"])
        self.assertLess(server.wire_size({"jsonrpc": "2.0", "id": 1, "result": result}), 950_000)
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_BRAIN_DIR": str(self.brain), "CYGNUS_CLAUDE_DIR": str(self.root / "claude")}), \
                mock.patch.object(server, "TASKS_ROOT", tasks_root), \
                mock.patch.object(server, "STATE_ROOT", tasks_root.parent), \
                mock.patch.object(server, "load_cached_quota", return_value={}), \
                mock.patch.object(server, "get_accounts_snapshot", return_value={}), \
                mock.patch.object(server, "refresh_all_quotas"):
            normal, _ = server.handle_cygnus_monitor({"limit": 0})
        self.assertEqual(normal["total"], 2)
        self.assertEqual(normal["provider_counts"], {"codex": 1, "claude": 1, "gemini": 0})
        self.assertIsNone(normal["swarm_member_detail"])
        self.assertTrue(any(agent.get("codex_task_id") == self.task["task_id"] for agent in normal["selected_swarm"]["agents"]))

    def test_cygnus_monitor_replay_reaches_posts_before_the_live_board(self):
        self.journal(self.swarm / "board.jsonl", [
            {"seq": seq, "agent": "coordinator", "text": f"@claude-stats Post {seq}"}
            for seq in range(1, 302) if seq != 2
        ])
        swarm = self.snapshot()["selected_swarm"]
        self.assertTrue(swarm["board_truncated"])
        self.assertEqual((swarm["board_first"], swarm["board_head"]), (1, 301))
        self.assertGreater(swarm["board"][0]["seq"], 3)
        server = load_server()
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_BRAIN_DIR": str(self.brain)}), \
                mock.patch.object(server, "STATE_ROOT", self.root / "state"), \
                mock.patch.object(server, "get_accounts_snapshot", return_value={}):
            early, _ = server.handle_cygnus_monitor({"swarm_id": "hybrid", "replay_seq": 1})
        posts = early["replay_posts"]
        self.assertEqual([post["seq"] for post in posts[:2]], [1, 3])
        self.assertEqual(posts[0]["targets"], ["claude-stats"])
        self.assertLessEqual(len(posts), 25)


if __name__ == "__main__":
    unittest.main()
