"""Isolated tests for the CLI and MCP App observability surfaces."""

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from platform_fixture import run_node_fixture  # noqa: E402


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
MONITOR = ROOT / "mcp" / "monitor.html"
sys.path.insert(0, str(SCRIPTS))

import watch


class TaskFixture(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.state = self.home / "cygnus"
        self.codex = self.home / "codex"
        self.codex.mkdir()
        self.env = {
            **os.environ, "HOME": str(self.home), "CYGNUS_STATE_DIR": str(self.state),
            "CODEX_HOME": str(self.codex), "PYTHONUTF8": "1",
        }
        self.env.pop("NO_COLOR", None)
        self.now = datetime.now(timezone.utc)
        self.stamp = self.iso(0)

    def iso(self, seconds_ago):
        return (self.now - timedelta(seconds=seconds_ago)).isoformat(timespec="seconds").replace("+00:00", "Z")

    def task(self, name, legacy=False, **overrides):
        path = self.state / "tasks" / name
        path.mkdir(parents=True, exist_ok=True)
        meta = {
            "task_id": name, "round": 1, "status": "running", "pid": os.getpid(),
            "created_at": self.iso(3600), "updated_at": self.stamp, "finished_at": None,
            "session_id": None, "model": None, "reasoning_effort": None,
            "requested_workdir": "/checkout", "effective_workdir": "/worktree",
            "worktree": {"branch": f"cygnus/{name}"}, "last_event": "turn.started",
        }
        if not legacy:
            meta.update(
                effective_model="gpt-6.2-sol", effective_reasoning_effort="high",
                model_source="runtime_rollout", reasoning_effort_source="runtime_rollout",
                config_model="gpt-6.2-sol", config_reasoning_effort="high",
                round_started_at=self.iso(102), current_activity="▶ python3 -m unittest",
                recent_activities=[{"ts": self.stamp, "kind": "cmd_start", "text": "▶ prior command"}],
            )
        temporary = path / "meta.tmp"
        temporary.write_text(json.dumps({**meta, **overrides}), encoding="utf-8")
        temporary.replace(path / "meta.json")
        return path

    def config(self):
        (self.codex / "config.toml").write_text(
            'model = "configured-model" # default\nmodel_reasoning_effort = \'xhigh\'\n'
            '[profiles.test]\nmodel = "profile-only"\n', encoding="utf-8",
        )

    def rollout(self, session, payload):
        folder = self.codex / "sessions" / "2025" / "04" / "01"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"rollout-2025-04-01T00-00-00-{session}.jsonl"
        with path.open("w", encoding="utf-8") as stream:
            for context in ({"model": "old-turn", "effort": "low"}, payload):
                stream.write(json.dumps({"type": "turn_context", "payload": context}) + "\n")
            # The newest context can be several chunks behind a large later event.
            stream.write(json.dumps({"type": "response_item", "payload": "a" * 140000}) + "\n")
            stream.write('{"type":"turn_context","payload":')
        return path

    def command(self, script, *args):
        return [sys.executable, str(SCRIPTS / f"{script}.py"), *args]

    def run_cli(self, script, *args, stdin=""):
        result = subprocess.run(
            self.command(script, *args), input=stdin, encoding="utf-8",
            capture_output=True, env=self.env, timeout=5, check=True,
        )
        self.assertEqual(result.stderr, "")
        return result.stdout

    def write_events(self, path, round_num, events):
        log = path / f"events-r{round_num}.jsonl"
        log.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
        return log


class StatuslineTests(TaskFixture):
    def test_idle_and_corrupt_state_stay_silent(self):
        self.assertEqual(self.run_cli("statusline"), "")
        path = self.task("broken")
        (path / "meta.json").write_text("{broken", encoding="utf-8")
        self.task("done", status="completed")
        self.assertEqual(self.run_cli("statusline"), "")

    def test_statusline_renders_and_clips_to_stdin_width(self):
        self.task("live", current_activity="▶ python3 -m unittest " + "界" * 50)
        output = self.run_cli("statusline", "--no-color", stdin='{"terminal_width": 69}').strip()
        self.assertRegex(output, r"^⚙ codex \[live\] gpt-6\.2-sol·high · 01:[45][0-9] · ▶ python3")
        self.assertTrue(output.endswith("…"))
        self.assertLessEqual(sum(2 if char == "界" else 1 for char in output), 69)
        self.assertNotIn("\x1b", output)
        self.assertEqual(self.run_cli("statusline", "--no-color", "--width", "1"), "…\n")

    def test_no_color_environment_and_default_ansi(self):
        self.task("live")
        self.assertIn("\x1b[", self.run_cli("statusline"))
        self.env["NO_COLOR"] = ""
        self.assertNotIn("\x1b[", self.run_cli("statusline"))

    def test_marks_effort_override_and_uses_current_round_start(self):
        self.task("override", config_reasoning_effort="xhigh")
        output = self.run_cli("statusline", "--no-color")
        self.assertIn("gpt-6.2-sol·high* · 01:4", output)

    def test_legacy_rollout_prefers_latest_context_over_request_and_config(self):
        self.config()
        self.task("legacy", legacy=True, session_id="legacy-session", model="requested-model", reasoning_effort="low")
        self.rollout("legacy-session", {
            "model": "new-runtime", "collaboration_mode": {"settings": {"reasoning_effort": "high"}},
        })
        output = self.run_cli("statusline", "--no-color")
        self.assertIn("new-runtime·high* · 01:00:0", output)
        self.assertIn("turn.started", output)

    def test_non_runtime_fields_are_probed_independently(self):
        self.config()
        self.task("live", session_id="mixed", model_source="override")
        self.rollout("mixed", {"model": "true-model", "effort": "low"})
        snapshot = json.loads(self.run_cli("statusline", "--json"))
        self.assertEqual(snapshot["active_count"], 1)
        task = snapshot["tasks"][0]
        self.assertEqual(task["effective_model"], "true-model")
        self.assertEqual(task["effective_reasoning_effort"], "high")

    def test_resume_keeps_overrides_until_current_round_context_arrives(self):
        for with_offset in (True, False):
            with self.subTest(with_offset=with_offset):
                session = f"resume-{with_offset}"
                rollout = self.rollout(session, {})
                prior = {"type": "turn_context", "payload": {"model": "old-model", "effort": "low"},
                         # With an offset, even an old entry within the clock tolerance must be skipped.
                         "timestamp": self.iso(1 if with_offset else 30)}
                rollout.write_text(json.dumps(prior) + "\n", encoding="utf-8")
                stat = rollout.stat()
                boundary = {"_rollout_round_start": [str(rollout), stat.st_ino, stat.st_size]} if with_offset else {}
                self.task("resumed", round=2, round_started_at=self.stamp, session_id=session,
                          model="override-model", reasoning_effort="high", effective_model="override-model",
                          effective_reasoning_effort="high", model_source="override",
                          reasoning_effort_source="override", **boundary)

                def settings():
                    task, = json.loads(self.run_cli("statusline", "--json"))["tasks"]
                    return (task["effective_model"], task["effective_reasoning_effort"],
                            task["model_source"], task["reasoning_effort_source"])

                self.assertEqual(settings(), ("override-model", "high", "override", "override"))
                current = {"type": "turn_context", "payload": {"model": "runtime-model", "effort": "xhigh"}}
                if not with_offset:
                    current["timestamp"] = self.iso(1)
                with rollout.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(current) + "\n")
                self.assertEqual(settings(), ("runtime-model", "xhigh", "runtime_rollout", "runtime_rollout"))

    def test_requested_and_config_fallback_with_explicit_paths(self):
        self.config()
        self.task("legacy", legacy=True, model="requested-model")
        self.env["CODEX_HOME"] = str(self.home / "absent-config")
        self.env["CYGNUS_STATE_DIR"] = str(self.home / "absent-state")
        output = self.run_cli("statusline", "--state-dir", str(self.state), "--codex-home", str(self.codex),
                              "--no-color")
        self.assertIn("requested-model·xhigh*", output)

    def test_dead_pid_and_finished_task_display(self):
        child = subprocess.Popen([sys.executable, "-c", "pass"], env=self.env)
        child.wait(timeout=5)
        self.task("stale", pid=child.pid)
        self.task("done", status="completed", duration_seconds=30)
        self.assertEqual(self.run_cli("statusline", "--no-color"), "")
        self.assertEqual(json.loads(self.run_cli("statusline", "--json")), {"active_count": 0, "tasks": []})
        output = self.run_cli("statusline", "--all", "--no-color")
        self.assertIn("[done] gpt-6.2-sol·high · 00:30 · completed", output)
        self.assertNotIn("stale", output)

    def test_line_limit_prioritizes_recent_tasks(self):
        self.task("older", updated_at=self.iso(4))
        self.task("newer", status="starting")
        output = self.run_cli("statusline", "--max-lines", "1", "--no-color")
        self.assertIn("[newer]", output)
        self.assertNotIn("[older]", output)
        self.assertTrue(output.endswith("+1 more codex tasks\n"))

    def test_open_stdin_pipe_does_not_block(self):
        process = subprocess.Popen(
            self.command("statusline", "--demo", "--no-color"), stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self.env, text=True,
        )
        with process:
            try:
                process.wait(timeout=3)
                self.assertEqual(process.returncode, 0)
                self.assertIn("cygnus-observability", process.stdout.read())
                self.assertEqual(process.stderr.read(), "")
            finally:
                if process.poll() is None:
                    process.kill()


class WatchTests(TaskFixture):
    def test_dashboard_shows_live_details_and_finished_summary(self):
        entries = [{"ts": self.stamp, "text": f"prior activity {number}"} for number in range(5)]
        self.task("live", config_reasoning_effort="xhigh", recent_activities=entries)
        self.task("done", status="completed", duration_seconds=15, usage={"input_tokens": 1000, "output_tokens": 5})
        output = self.run_cli("watch", "--once", "--no-color")
        for text in ("CYGNUS · LIVE WATCH", "Active: 1 · Total: 2", "● RUNNING  live  r1  01:4",
                     "gpt-6.2-sol · high [runtime_rollout] · ≠ config.toml (xhigh)", "cygnus/live",
                     "Current Activity: ▶ python3 -m unittest", "prior activity 1", "prior activity 4",
                     "✓ COMPLETED  done", "00:15", "1,005 tokens"):
            with self.subTest(text=text):
                self.assertIn(text, output)
        self.assertNotIn("prior activity 0", output)
        self.assertNotIn("\x1b", output)
        self.assertLess(output.index("live  r1"), output.index("done  r1"))
        self.assertNotIn("done  r1", self.run_cli("watch", "--once", "--active-only"))

    def test_snapshot_enriches_legacy_settings_and_activities(self):
        self.config()
        path = self.task("legacy", legacy=True, session_id="session", worktree={"branch": "codex/legacy"})
        self.task("done", legacy=True, status="completed", pid=None)
        self.rollout("session", {"model": "runtime-model", "effort": "medium"})
        self.write_events(path, 1, [{"type": "item.completed", "item": {
            "type": "agent_message", "text": "A legacy activity", }}])
        snapshot = json.loads(self.run_cli("watch", "--once", "--json", "--limit", "1", "--active-only"))
        self.assertEqual((snapshot["active_count"], snapshot["total"]), (1, 2))
        task = snapshot["tasks"][0]
        self.assertEqual(task["effective_model"], "runtime-model")
        self.assertEqual(task["effective_reasoning_effort"], "medium")
        self.assertEqual(task["reasoning_effort_source"], "runtime_rollout")
        self.assertEqual(task["config_model"], "configured-model")
        self.assertEqual(task["config_reasoning_effort"], "xhigh")
        self.assertEqual(task["worktree_branch"], "codex/legacy")
        self.assertEqual(task["recent_activities"][0]["text"], "💬 A legacy activity")

    def test_follow_formats_codex_events_and_reports_terminal_status(self):
        path = self.task("done", status="failed", exit_code=1, config_reasoning_effort="xhigh")
        wrapped = """/bin/zsh -lc 'printf "%s" "a b"'"""
        self.write_events(path, 1, [
            {"type": "item.started", "timestamp": "2025-04-01T12:23:34Z",
             "item": {"type": "command_execution", "command": wrapped}},
            {"type": "item.completed", "item": {"type": "command_execution", "command": wrapped, "exit_code": 0}},
            {"type": "item.completed", "item": {"type": "command_execution", "command": "/bin/zsh -lc false",
                                               "exit_code": 1}},
            {"type": "item.completed", "item": {"type": "file_change", "changes": [
                {"path": "scripts/watch.py", "kind": "update"}, {"path": "notes.txt", "kind": "add"}]}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "Reviewed\nthe output."}},
            {"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 12, "cached_input_tokens": 8}},
        ])
        output = self.run_cli("watch", "--follow", "done", "--no-color")
        for text in ("FOLLOW  done  r1", "/worktree · cygnus/done", "gpt-6.2-sol · high [runtime_rollout]",
                     "≠ config.toml (xhigh)", '[12:23:34] ▶ printf "%s" "a b"',
                     '✓ printf "%s" "a b" (exit 0)', "✗ false (exit 1)",
                     "✎ changed scripts/watch.py, notes.txt", "💬 Reviewed the output.",
                     "112 tokens (100 input, 12 output, 8 cached)", "✗ failed (exit 1)"):
            with self.subTest(text=text):
                self.assertIn(text, output)
        self.assertNotIn("/bin/zsh", output)

    def test_follow_auto_uses_latest_finished_when_idle(self):
        self.task("older", updated_at=self.iso(10), status="completed")
        self.task("newest", status="cancelled", round=3)
        output = self.run_cli("watch", "-f", "--no-color")
        self.assertIn("FOLLOW  newest  r3", output)
        self.assertIn("⊘ cancelled", output)

    def test_long_commands_are_truncated_in_dashboard_and_follow(self):
        prefix = "python3 - <<'PY'"
        opening, closing = prefix + "\n", "\nPY\n"
        command = opening + "#" * (300 - len(opening) - len(closing)) + closing
        item = {"type": "command_execution", "command": "/bin/zsh -lc " + shlex.quote(command), "exit_code": 0}
        path = self.task("long-command", legacy=True)
        self.write_events(path, 1, [{"type": "item.completed", "item": item}])

        dashboard = self.run_cli("watch", "--once", "--no-color")
        activity = next(line.strip() for line in dashboard.splitlines() if prefix in line)
        self.assertTrue(activity.startswith(f"✓ {prefix} "))
        self.assertTrue(activity.endswith("…"))
        self.assertLessEqual(len(activity), 140)

        self.task("long-command", legacy=True, status="completed")
        follow = self.run_cli("watch", "--follow", "long-command", "--no-color")
        snippet = next(line.split("] ✓ ", 1)[1] for line in follow.splitlines() if prefix in line)
        self.assertTrue(snippet.startswith(prefix + " "))
        self.assertTrue(snippet.endswith("… (exit 0)"))
        self.assertEqual(len(snippet.removesuffix(" (exit 0)")), 140)

    def test_follow_stays_open_and_reads_new_round_without_repeating_events(self):
        path = self.task("task", status="completed")
        self.write_events(path, 1, [{"type": "turn.completed"}])
        log = self.home / "watch.out"
        with log.open("w", encoding="utf-8") as output, subprocess.Popen(
            self.command("watch", "-f", "task", "--keep-open", "--interval", "0.02"),
            stdout=output, stderr=subprocess.PIPE, env=self.env, text=True,
        ) as process:
            try:
                self.wait_for_output(log, "\n✓ completed", process)
                self.task("task", round=2, status="running")
                partial = self.write_events(path, 2, [])
                partial.write_text('{"type":"item.completed","item":{"type":"agent_message",', encoding="utf-8")
                self.wait_for_output(log, "FOLLOW  task  r2", process)
                with partial.open("a", encoding="utf-8") as stream:
                    stream.write('"text":"Second round"}}\n')
                self.wait_for_output(log, "💬 Second round", process)
                self.task("task", round=2, status="completed")
                final = self.wait_for_output(log, "💬 Second round\n✓ completed", process)
                self.assertEqual(final.count("turn.completed"), 1)
                self.assertEqual(final.count("💬 Second round"), 1)
                if os.name != "nt":
                    process.send_signal(signal.SIGINT)
                    self.assertEqual(process.wait(timeout=3), 0)
                else:
                    process.terminate()
                    process.wait(timeout=3)
                self.assertEqual(process.stderr.read(), "")
            finally:
                if process.poll() is None:
                    process.kill()

    def test_follow_keeps_partial_event_when_round_metadata_is_behind(self):
        path = self.task("task", status="completed")
        partial = path / "events-r2.jsonl"
        # The first poll sees the round 1 metadata and the new round 2 log.
        partial.write_text('{"type":"item.completed","item":{"type":"agent_message",', encoding="utf-8")

        def resume_round(_interval):
            if poll.call_count == 2:
                raise KeyboardInterrupt
            self.task("task", round=2, status="running")
            with partial.open("a", encoding="utf-8") as stream:
                stream.write('"text":"Second round"}}\n')

        args = SimpleNamespace(state_dir=self.state, codex_home=self.codex, follow="task", keep_open=True, interval=0.02)
        output = io.StringIO()
        with redirect_stdout(output), mock.patch.object(watch.time, "sleep", side_effect=resume_round) as poll:
            with self.assertRaises(KeyboardInterrupt):
                watch.follow(args, color=False)

        self.assertEqual(output.getvalue().count("💬 Second round"), 1)

    def wait_for_output(self, path, text, process):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and process.poll() is None:
            output = path.read_text(encoding="utf-8", errors="replace")
            if text in output:
                return output
            time.sleep(0.01)
        self.fail(f"Expected {text!r} in {path.read_text(encoding='utf-8')!r}")


class MonitorDocument(HTMLParser):
    def __init__(self, text):
        super().__init__()
        self.doctype = ""
        self.tags = []
        self.scripts = []
        self.in_script = False
        self.feed(text)
        self.close()

    def handle_decl(self, declaration):
        self.doctype = declaration.lower()

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))
        if tag == "script":
            self.in_script = True
            self.scripts.append("")

    def handle_endtag(self, tag):
        if tag == "script":
            self.in_script = False

    def handle_data(self, data):
        if self.in_script:
            self.scripts[-1] += data


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.html = MONITOR.read_text(encoding="utf-8")
        self.document = MonitorDocument(self.html)

    def test_html5_document_has_no_external_dependencies(self):
        self.assertEqual(self.document.doctype, "doctype html")
        self.assertLess(MONITOR.stat().st_size, 10 * 1024 * 1024)
        tags = [tag for tag, _ in self.document.tags]
        for tag in ("html", "head", "title", "style", "body", "main", "script"):
            self.assertEqual(tags.count(tag), 1, tag)
        for tag, attrs in self.document.tags:
            self.assertNotIn(tag, ("base", "link", "iframe", "source"))
            self.assertFalse({"src", "srcset"} & attrs.keys())
            self.assertFalse(any(key.startswith("on") for key in attrs))
        self.assertIsNone(re.search(r"https?://|@import\b|\burl\s*\(", self.html, re.IGNORECASE))

    def test_mcp_bridge_methods_and_listener_order(self):
        script, = self.document.scripts
        for token in ("ui/initialize", "ui/notifications/initialized", "2026-01-26",
                      "ui/notifications/tool-result", "ui/notifications/host-context-changed",
                      "ui/notifications/tool-input", "ping", "tools/call", "cygnus_monitor", "cygnus_cancel",
                      "structuredContent", "availableDisplayModes", "postMessage"):
            with self.subTest(token=token):
                self.assertIn(token, script)
        self.assertLess(script.index('window.addEventListener("message"'), script.index('method: "ui/initialize"'))

    def test_monitor_views_controls_and_theme(self):
        buttons = {attrs.get("id") for tag, attrs in self.document.tags if tag == "button"}
        self.assertTrue({"show-tasks", "show-analytics", "all", "active-only", "rated", "unrated"} <= buttons)
        self.assertFalse({"pause", "refresh"} & buttons)
        self.assertNotRegex(self.html, r"(?i)>\s*(?:pause|refresh)\s*</button>")
        for token in ("include_detail", "task_detail", "Configuration", "Runtime Status", "Message Stream",
                      'data-theme="dark"', "--color-background-primary", "--font-sans", "prefers-color-scheme: dark"):
            self.assertIn(token, self.html)
        self.assertNotIn("innerHTML", self.html)
        self.assertLess(MONITOR.stat().st_size, 220 * 1024)

    def test_conversation_pane_scopes_the_swarm_view_to_its_session(self):
        script, = self.document.scripts
        for token in ('const surface = () => hostCanMessage ? "conversation" : "global";',
                      "args.surface = surface();",
                      "if (hostConversationId) args.conversation_id = hostConversationId;",
                      "(swarmPinned || !hostCanMessage) && swarmId",
                      "data.active_conversation_id !== activeConversationId",
                      "if (!swarmPinned) swarmId = selectedSwarm?.swarm_id || \"\";",
                      'homeView = selectedSwarm?.active ? "swarm" : "tasks";',
                      '!("active_conversation_id" in data)',
                      "No active swarm in this session.", "Past swarms (", "← Current session"):
            with self.subTest(token=token):
                self.assertIn(token, script)
        # A stale auto-selected swarm must never ride along on a conversation-scoped poll.
        self.assertNotIn("if (swarmId) args.swarm_id = swarmId;", script)
        self.assertNotIn('homeView = swarms.length ? "swarm" : "tasks";', script)

    def test_monitor_rating_filters(self):
        script, = self.document.scripts
        for token in ("function isRated(task)", "task?.feedback?.rating != null && task.feedback.rating > 0",
                      'if (filter === "rated") return isRated(task);',
                      'if (filter === "unrated") return !isRated(task);',
                      "No rated tasks.", "No unrated tasks."):
            with self.subTest(token=token):
                self.assertIn(token, script)

    def test_monitor_plan_usage_is_the_rightmost_masthead_control(self):
        tags = {attrs.get("id"): (tag, attrs) for tag, attrs in self.document.tags if "id" in attrs}
        trigger = tags["usage-trigger"][1]
        self.assertEqual((trigger["type"], trigger["aria-controls"], trigger["aria-expanded"]),
                         ("button", "usage-popover", "false"))
        self.assertIn("hidden", tags["usage-popover"][1])
        masthead = re.search(r'<header class="masthead">([\s\S]*?)</header>', self.html)[1]
        self.assertRegex(masthead, r'id="plan-usage"')
        self.assertRegex(masthead, r'</section>\s*</div>\s*$')
        self.assertNotRegex(masthead, r'id="(?:active-chip|active-dot|active|total)"')
        self.assertRegex(self.html, r'\.usage\s*\{[^}]*margin-inline-start:\s*auto;')
        script, = self.document.scripts
        for token in ('if ("quota" in data) acceptQuota(data.quota)', 'quota: demoQuota(params.get("quota"))',
                      'byId("usage-refresh").addEventListener("click", refreshQuota)',
                      "function render() {\n\trenderQuota();\n\trenderFilterCounts();"):
            self.assertIn(token, script)

    def test_monitor_filter_tabs_have_plain_initial_labels(self):
        filters = re.search(r'<div[^>]*id="filters"[^>]*>([\s\S]*?)</div>', self.html)[1]
        buttons = re.findall(r'<button[^>]*id="([^"]+)"[^>]*>(.*?)</button>', filters)
        self.assertEqual([(name, re.sub(r"<[^>]+>", "", label)) for name, label in buttons],
                         [("all", "All"), ("active-only", "Active"), ("filter-claude", "Claude"),
                          ("filter-codex", "Codex"), ("filter-gemini", "Gemini"), ("rated", "Rated"), ("unrated", "Unrated")])

    def test_monitor_quota_palette_uses_theme_colors_and_transitions(self):
        for selector, colors in ((":root", ("#1e9e4a", "#885900", "#dc362e")),
                                 (':root[data-theme="dark"]', ("#4ade80", "#facc15", "#f87171"))):
            rules = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", self.html)[1]
            for color, value in zip(("green", "yellow", "red"), colors):
                self.assertIn(f"--quota-{color}: {value};", rules)
                self.assertIn(f".quota-window.{color}, .usage-peak.{color}", self.html)
        self.assertIn('prefers-reduced-motion: reduce', self.html)
        self.assertIn('transition: width 240ms ease;', self.html)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for monitor rendering verification")
    def test_monitor_renders_filter_counts_and_refreshes_quota_windows(self):
        script, = self.document.scripts
        render_code = "\n".join(script[script.index(start):script.index(end)] for start, end in (
            ("function node(", "function sourceLabel("), ("function demoQuota(", "function demoAnalytics("),
            ("function isRated(", "function sameRound("), ("function renderFilterCounts(", "function render()"),
            ("function taskProvider(", "function providerBadge("),
        ))
        harness = """
const assert = require("node:assert/strict");
function element(tag) {
  return {tag, children: [], style: {}, attributes: {}, dataset: {},
    get firstElementChild() { return this.children[0]; },
    get lastElementChild() { return this.children.at(-1); },
    get childElementCount() { return this.children.length; },
    append(...children) { this.children.push(...children); for (const child of children) if (typeof child === "object") child.parent = this; },
    replaceChildren(...children) { this.children = []; this.append(...children); },
    querySelectorAll() { return []; },
    prepend(child) { this.children.unshift(child); child.parent = this; },
    remove() { this.parent.children.splice(this.parent.children.indexOf(this), 1); },
    setAttribute(name, value) { this.attributes[name] = value; }};
}
const providers = ["claude", "codex", "gemini"];
const controls = Object.fromEntries(["plan-usage", "usage-summary", "usage-details", "usage-updated",
  "usage-refresh", "usage-used", "usage-left", "usage-error",
  "all", "active-only", "rated", "unrated", ...providers.map(p => "filter-" + p)]
  .map(id => [id, element("button")]));
const byId = id => controls[id];
const strip = byId("usage-summary");
const refreshButton = byId("usage-refresh");
const active = byId("active-only");
active.append(element("span"));
for (const provider of providers) byId("filter-" + provider).append(element("span"));
const document = {createElement: element};
let quota = null, accounts = null, refreshingQuota = false, disposed = false, preview = true, quotaMode = "used", quotaRenderKey;
const localStorage = new Map();
localStorage.setItem = localStorage.set.bind(localStorage);
const location = {search: "?quota=weekly"};
let tasks = [], count = 0, total = 0, providerCounts = null;
let reply;
function call(name, args) {
  assert.equal(name, "cygnus_monitor");
  assert.deepEqual(args, {limit: 0, refresh_quota: true});
  return new Promise(resolve => { reply = resolve; });
}
const toolPayload = result => result.structuredContent;
function showNotice(message) { throw new Error(message); }
"""
        assertions = """
function verifyFilterCounts() {
  renderFilterCounts();
  assert.equal(byId("all").textContent, "All (0)");
  assert.equal(active.lastElementChild.textContent, "Active (0)");
  assert.equal(active.childElementCount, 1);
  assert.equal(byId("rated").textContent, "Rated (0)");
  assert.equal(byId("unrated").textContent, "Unrated (0)");
  assert.equal(byId("filter-claude").lastElementChild.textContent, "Claude (0)");

  tasks = [{feedback: {rating: 4}}, {feedback: {rating: 0}}, {}, {feedback: {rating: 5}}];
  count = 1;
  total = 8;
  providerCounts = {claude: 3, gemini: 2, codex: 3};
  renderFilterCounts();
  assert.equal(byId("all").textContent, "All (8)");
  assert.equal(active.lastElementChild.textContent, "Active (1)");
  assert.equal(active.childElementCount, 2);
  const dot = active.firstElementChild;
  assert.equal(dot.tag, "i");
  assert.equal(dot.className, "dot running");
  assert.equal(byId("rated").textContent, "Rated (2)");
  assert.equal(byId("unrated").textContent, "Unrated (2)");
  assert.equal(byId("filter-claude").lastElementChild.textContent, "Claude (3)");
  renderFilterCounts();
  assert.equal(active.firstElementChild, dot);
  count = 0;
  renderFilterCounts();
  assert.equal(active.lastElementChild.textContent, "Active (0)");
  assert.equal(active.childElementCount, 1);
}

async function verifyQuota() {
  renderQuota();
  assert.equal(strip.children[0], "Plan Usage");
  quota = demoQuota("weekly");
  renderQuota();
  assert.deepEqual(strip.children.slice(1).map(item => item.children[1].textContent),
    ["Claude", "Codex", "team2", "Gemini", "AGY 3P"]);
  const codexWindow = () => strip.children[2].lastElementChild;
  const values = item => [item.children[0].textContent, item.children[1].textContent,
    item.children[2].children[0].style.width, item.className];
  assert.deepEqual(values(codexWindow()), ["7d", "78%", "78%", "quota-window yellow"]);
  assert.equal(byId("usage-details").childElementCount, 5);
  assert.equal(byId("usage-details").firstElementChild.lastElementChild.lastElementChild.firstElementChild.textContent, "7d Fable");
  assert.equal(resetLabel(null, "5h"), "rolling 5h");

  setQuotaMode("left");
  assert.equal(localStorage.get("cygnus.quotaMode"), "left");
  assert.deepEqual(values(codexWindow()), ["7d", "22%", "22%", "quota-window yellow"]);
  setQuotaMode("used");
  assert.deepEqual([quotaTier(50), quotaTier(50.1), quotaTier(80), quotaTier(80.1)], ["green", "yellow", "yellow", "red"]);
  quota.updated_at = "2020-01-01T00:00:00Z";
  await refreshQuota();
  assert.notEqual(quota.updated_at, "2020-01-01T00:00:00Z");

  preview = false;
  const refresh = refreshQuota();
  assert.equal(refreshButton.disabled, true);
  reply({structuredContent: {quota: demoQuota()}});
  await refresh;
  assert.equal(refreshButton.disabled, false);
  assert.deepEqual(strip.children[2].children.slice(3).map(values),
    [["5h", "16%", "16%", "quota-window green"], ["7d", "78%", "78%", "quota-window yellow"]]);
}
verifyFilterCounts();
verifyQuota().catch(error => { process.stderr.write(String(error.stack)); process.exitCode = 1; });
"""
        result = run_node_fixture(harness + render_code + assertions)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for monitor rendering verification")
    def test_monitor_manages_multiple_accounts_inline(self):
        # A sandboxed MCP App pane cannot open browser dialogs, so every account flow stays inline.
        self.assertNotRegex(self.html, r"(?<![\w.])(?:window\.)?(?:prompt|confirm|alert)\(")
        # Account rows carry working controls, not a read-only dump of CLI commands.
        for token in ("Switch account", "alt_commands", "login_command", "acct-steps"):
            self.assertNotIn(token, self.html)
        script, = self.document.scripts
        code = "\n".join(script[script.index(start):script.index(end)] for start, end in (
            ("function node(", "function sourceLabel("), ("function button(", "function statusBadge("),
            ("function configuration(", "function runtimePanel("), ("function providerClass(", "function agentRole("),
            ("function aria(", "function restoreFocus("), ("const acctMsg = {};", "function stop() {"),
            ("function demoQuota(", "function demoAnalytics("), ("function demoAccounts(", "function demoDetail("),
        ))
        harness = """
const assert = require("node:assert/strict");
function element(tag) {
  return {tag, children: [], style: {}, attributes: {}, dataset: {}, listeners: {}, value: "",
    get firstChild() { return this.children[0]; },
    append(...children) { this.children.push(...children); },
    replaceChildren(...children) { this.children = children; },
    contains() { return false; },
    focus() { document.activeElement = this; },
    querySelector(tag) { return all(this, item => item.tag === tag)[0]; },
    querySelectorAll() { return []; },
    addEventListener(type, listener) { this.listeners[type] = listener; },
    setAttribute(name, value) { this.attributes[name] = value; }};
}
function all(root, match, found = []) {
  for (const child of root.children) if (typeof child === "object") {
    if (match(child)) found.push(child);
    all(child, match, found);
  }
  return found;
}
const text = item => typeof item === "string" ? item : (item.textContent ?? "") + item.children.map(text).join("");
const controls = {};
const byId = id => controls[id] ||= element("div");
const document = {createElement: element, activeElement: null};
const location = {href: "preview://studio", search: ""};
const localStorage = {setItem() {}};
function Option(label, value) { return Object.assign(element("option"), {textContent: label, value}); }
const providers = ["claude", "codex", "gemini"];
let quota = null, accounts = null, refreshingQuota = false, disposed = false, preview = false, quotaMode = "used", quotaRenderKey;
const calls = [], opened = [];
let reply = () => ({});
const call = async (name, args) => { calls.push([name, args]); return reply(args); };
const request = async (method, params) => { opened.push([method, params]); };
const toolPayload = result => result.structuredContent;
const swanAvatar = () => element("span"), copyText = async () => {}, panel = () => element("section");
const sourceLabel = value => value, fastMode = () => false, localTime = value => value;
const cap = value => value, ago = () => "2026-01-01T00:00:00Z";
function showNotice(message) { throw new Error(message); }
function render() { renderAccounts(); }
const flush = () => new Promise(resolve => setImmediate(resolve));
const cards = () => all(byId("accounts"), item => item.className?.startsWith("panel acct-card"));
const card = title => cards().find(item => text(item.querySelector("h3")) === title);
const slots = root => all(root, item => item.className?.startsWith("acct-slot"));
const slot = id => slots(byId("accounts")).find(item => item.dataset.account === id);
const byClass = (root, name) => all(root, item => item.className === name);
const buttons = root => all(root, item => item.tag === "button");
const labels = root => buttons(root).map(text);
async function press(root, label) {
  const control = buttons(root).find(item => text(item) === label);
  assert.ok(control, `${label} in ${JSON.stringify(labels(root))}`);
  control.listeners.click({});
  await flush();
}
const lastCall = () => calls.at(-1)[1];
"""
        assertions = """
function item(id, extra = {}) {
  const [base, profile] = id.split(":");
  return {id, base_provider: base, profile: profile || "default", display_name: null, is_primary: !profile, is_default: !profile,
    removable: !!profile, subtitle: base + " plan", installed: true, logged_in: true, status: "connected", version: null,
    account_label: id + "@example.com", install_command: "install " + base, ...extra};
}
const window = (label, used) => ({label, used_percent: used, remaining_percent: 100 - used, resets_at: null});
const usage = (id, provider, label, extra = {}) =>
  ({id, provider, label, source: label + " source", windows: [window("5h", 10), window("7d", 20)], ...extra});
const snapshot = (items, extra = {}) => ({structuredContent: {accounts: {connected_count: items.filter(it => it.status === "connected").length,
  total_count: items.length, items,
  defaults: Object.fromEntries(items.filter(it => it.is_default).map(it => [it.base_provider, it.id]))}, ...extra}});
const signedOut = {status: "signed_out", logged_in: false};
const fixture = () => [item("claude_code"), item("claude_code:work", {...signedOut, display_name: "Work"}),
  item("codex", {version: "codex-cli 0.177.4"}), item("codex:team2", {version: "codex-cli 0.177.4", org_name: "Acme", plan_type: "team"}),
  item("antigravity"), item("antigravity:alt", {removable: undefined})];
const fullQuota = () => ({updated_at: "2026-01-01T00:00:00Z", providers: [usage("claude_code", "claude", "Claude"),
  usage("codex", "codex", "Codex"), usage("codex:team2", "codex", "Codex · Team 2", {account_id: "codex:team2"}),
  usage("gemini", "gemini", "Gemini"), usage("agy_claude", "claude", "AGY 3P"),
  usage("gemini:alt", "gemini", "Gemini Alt", {account_id: "antigravity:alt"}),
  usage("agy_claude:alt", "claude", "AGY Alt", {account_id: "antigravity:alt"})]});
const show = items => { accounts = snapshot(items).structuredContent.accounts; render(); };
const title = id => text(slot(id).querySelector("strong"));
const status = id => all(slot(id), it => it.className?.startsWith("status")).map(it => [it.className, text(it)])[0];

async function verifyCards() {
  // The server marks the default per provider on the accounts snapshot, not on each quota entry.
  quota = fullQuota();
  show(fixture());
  // One card per provider holds every account of that CLI as a stacked switcher row.
  assert.deepEqual(cards().map(it => [text(it.querySelector("h3")), slots(it).map(row => row.dataset.account)]),
    [["Claude Code", ["claude_code", "claude_code:work"]], ["Codex CLI", ["codex", "codex:team2"]],
      ["Antigravity", ["antigravity", "antigravity:alt"]]]);
  const head = name => card(name).children[0].children.slice(2).map(text);
  assert.deepEqual(head("Codex CLI"), ["v0.177.4", "2 Connected", "+ Add Account"]);
  assert.deepEqual(head("Claude Code"), ["1 / 2 Connected", "+ Add Account"]);
  assert.equal(text(card("Codex CLI")).split("0.177.4").length, 2);
  // A connected row is named after its signed-in identity. A signed-out one falls back to its label.
  assert.deepEqual(["codex", "codex:team2", "claude_code:work"].map(title),
    ["codex@example.com", "codex:team2@example.com", "Work"]);
  assert.equal(text(slot("codex:team2").querySelector("p")), "codex:team2 · Acme · team");
  const chip = id => all(slot(id), it => it.tag === "code").map(text);
  assert.deepEqual([chip("codex:team2"), chip("codex")], [["codex:team2"], []]);
  assert.deepEqual([status("codex"), status("claude_code:work")],
    [["status completed", "Connected"], ["status fast-pill", "Signed Out"]]);
  assert.deepEqual(slots(byId("accounts")).map(row => row.className),
    ["acct-slot on", "acct-slot", "acct-slot on", "acct-slot", "acct-slot on", "acct-slot"]);
  // Each row shows only its own profile's quota. Antigravity profiles pair a Gemini and a Claude entry.
  const bars = id => byClass(slot(id), "quota-label").map(text);
  assert.deepEqual(bars("codex"), ["5h", "7d"]);
  assert.deepEqual(bars("codex:team2"), ["5h", "7d"]);
  assert.deepEqual(bars("antigravity"), ["Gemini 5h", "Gemini 7d", "AGY 3P 5h", "AGY 3P 7d"]);
  assert.deepEqual(bars("antigravity:alt"), ["Gemini Alt 5h", "Gemini Alt 7d", "AGY Alt 5h", "AGY Alt 7d"]);
  assert.deepEqual(bars("claude_code:work"), []);
  // Connected and signed-out rows have real controls and no terminal command rows or text inputs.
  assert.equal(all(byId("accounts"), it => it.className?.startsWith("cmd") || ["input", "details", "select"].includes(it.tag)).length, 0);
  for (const [id, expected] of [["claude_code", ["Re-authenticate", "Verify", "Sign Out"]],
    ["codex", ["Re-authenticate", "Verify", "Sign Out"]],
    ["codex:team2", ["Use as Default", "Re-authenticate", "Verify", "Sign Out", "Remove"]],
    ["antigravity:alt", ["Use as Default", "Re-authenticate", "Verify", "Sign Out", "Remove"]],
    ["claude_code:work", ["Use as Default", "Sign In in Browser", "Verify", "Remove"]]]) {
    assert.deepEqual(labels(slot(id)), expected, id);
  }

  reply = () => snapshot(fixture());
  await press(byId("accounts"), "↻ Verify All Accounts");
  assert.deepEqual(calls.at(-1), ["cygnus_accounts", {action: "refresh"}]);
  await press(slot("codex:team2"), "Verify");
  assert.deepEqual(lastCall(), {action: "refresh", provider: "codex", account: "codex:team2"});
  await press(slot("claude_code:work"), "Sign In in Browser");
  assert.deepEqual(lastCall(), {action: "login", provider: "claude_code", account: "claude_code:work"});
  await press(slot("antigravity"), "Sign Out");
  assert.deepEqual(lastCall(), {action: "logout", provider: "antigravity", account: "antigravity"});
}

function verifyStates() {
  // An account with a spent window is flagged, however many other windows still have room.
  quota = fullQuota();
  quota.providers[1].windows = [window("5h", 3), window("7d", 100)];
  quota.providers[3].windows = [window("7d", 100)];
  show(fixture());
  assert.deepEqual(status("codex"), ["status fast-pill", "0% Left"]);
  assert.deepEqual(status("codex:team2"), ["status completed", "Connected"]);
  // Antigravity still has its Claude pool, so one empty pool does not mark the account as spent.
  assert.deepEqual(status("antigravity"), ["status completed", "Connected"]);
  quota.providers[4].windows = [window("5h", 100), window("7d", 4)];
  acctKey = null;
  render();
  assert.deepEqual(status("antigravity"), ["status fast-pill", "0% Left"]);
  quota = fullQuota();

  // The install command is the only terminal command on the page, shown once for a missing CLI.
  const missing = {...signedOut, installed: false, status: "missing_cli"};
  show([item("claude_code", signedOut), item("codex", missing), item("codex:team2", missing), item("antigravity", signedOut)]);
  assert.deepEqual(card("Codex CLI").children[0].children.slice(2).map(text), ["CLI Not Installed"]);
  const commands = all(byId("accounts"), it => it.className?.startsWith("cmd"));
  assert.deepEqual(commands.map(it => [it.className, text(it.querySelector("code"))]), [["cmd sh", "install codex"]]);
  assert.deepEqual([labels(slot("codex")), labels(slot("codex:team2"))], [["Verify"], ["Use as Default", "Verify", "Remove"]]);
  assert.deepEqual(status("codex"), ["status failed", "CLI Not Installed"]);
  // Each CLI offers only the sign-in modes it supports.
  assert.equal(title("claude_code"), "Primary Account");
  assert.deepEqual(labels(slot("claude_code")), ["Sign In in Browser", "Verify"]);
  assert.deepEqual(labels(slot("antigravity")), ["Sign In in Browser", "Device Code", "Verify"]);
  assert.deepEqual(card("Claude Code").children[0].children.slice(2).map(text), ["0 / 1 Connected", "+ Add Account"]);
  show([item("codex", signedOut)]);
  assert.deepEqual(cards().length, 1);
  assert.deepEqual(labels(slot("codex")), ["Sign In in Browser", "Device Code", "API Key", "Verify"]);
  show(fixture());
}

async function verifyAdd() {
  const forms = () => byClass(byId("accounts"), "row banner");
  assert.equal(forms().length, 0);
  await press(card("Claude Code"), "+ Add Account");
  assert.deepEqual(labels(forms()[0]), ["Add & Sign In", "Create Slot", "Cancel"]);
  // Opening another provider's drawer moves the form into that provider's card.
  await press(card("Codex CLI"), "+ Add Account");
  assert.equal(forms().length, 1);
  const form = byClass(card("Codex CLI"), "row banner")[0], label = form.querySelector("input");
  assert.deepEqual(labels(form), ["Add & Sign In", "Add with Device Code", "Create Slot", "Cancel"]);
  assert.equal(label.placeholder, "Account label (e.g. work, team2)");
  assert.equal(document.activeElement, label);
  // A redraw while the form is open reuses the same field, so a half-typed label survives a poll.
  label.value = "  Team 3 ";
  accounts = {...accounts, updated_at: "later"};
  render();
  assert.equal(all(byId("accounts"), it => it.tag === "input")[0], label);
  reply = () => ({isError: true, content: [{text: "Account codex:team-3 already exists"}]});
  await press(form, "Create Slot");
  assert.deepEqual(lastCall(), {action: "add", provider: "codex", label: "Team 3"});
  assert.deepEqual(byClass(card("Codex CLI"), "usage-error").map(text), ["Account codex:team-3 already exists"]);
  assert.equal(all(byId("accounts"), it => it.tag === "input")[0], label);

  // Add & Sign In creates the profile and goes straight on to the browser sign-in for it.
  const added = (id, extra) => [...fixture().slice(0, 4), item(id, {...signedOut, ...extra}), ...fixture().slice(4)];
  const chain = (id, extra, login) => args => args.action === "add" ? snapshot(added(id, extra), {account_id: id})
    : {structuredContent: {launched: true, account_id: id, ...login}};
  let before = calls.length;
  reply = chain("codex:team-3", {display_name: "Team 3"}, {message: "Browser sign-in opened."});
  await press(form, "Add & Sign In");
  assert.deepEqual(calls.slice(before).map(entry => entry[1]), [{action: "add", provider: "codex", label: "Team 3"},
    {action: "login", provider: "codex", account: "codex:team-3", auth_mode: "browser"}]);
  assert.equal(forms().length, 0);
  assert.equal(title("codex:team-3"), "Team 3");
  assert.deepEqual(byClass(slot("codex:team-3"), "banner").map(text), ["Browser sign-in opened."]);
  assert.deepEqual(byClass(card("Codex CLI"), "usage-error"), []);

  before = calls.length;
  await press(card("Codex CLI"), "+ Add Account");
  reply = chain("codex:account-2", {}, {message: "Enter the code.", device_code: "WXYZ-9876", url: "device://codex"});
  await press(card("Codex CLI"), "Add with Device Code");
  assert.deepEqual(calls.slice(before).map(entry => entry[1]), [{action: "add", provider: "codex"},
    {action: "login", provider: "codex", account: "codex:account-2", auth_mode: "device_auth"}]);
  assert.equal(title("codex:account-2"), "account-2");
  assert.match(text(byClass(slot("codex:account-2"), "banner")[0]), /^Enter the code\\.Device codeWXYZ-9876/);

  // Create Slot stops after adding. Enter in the label field is the same as Add & Sign In.
  before = calls.length;
  await press(card("Claude Code"), "+ Add Account");
  reply = chain("claude_code:account-2", {}, {});
  await press(card("Claude Code"), "Create Slot");
  assert.deepEqual(calls.slice(before).map(entry => entry[1]), [{action: "add", provider: "claude_code"}]);
  assert.equal(forms().length, 0);
  before = calls.length;
  await press(card("Antigravity"), "+ Add Account");
  reply = chain("antigravity:lab", {}, {});
  Object.assign(forms()[0].querySelector("input"), {value: "Lab"}).listeners.keydown({key: "Enter"});
  await flush();
  assert.deepEqual(calls.slice(before).map(entry => entry[1]), [{action: "add", provider: "antigravity", label: "Lab"},
    {action: "login", provider: "antigravity", account: "antigravity:lab", auth_mode: "browser"}]);
  // A failed add never starts a sign-in.
  before = calls.length;
  await press(card("Antigravity"), "+ Add Account");
  reply = () => ({isError: true, content: [{text: "nope"}]});
  await press(card("Antigravity"), "Add & Sign In");
  assert.equal(calls.length, before + 1);
  await press(forms()[0], "Cancel");
  assert.equal(forms().length, 0);
  show(fixture());
}

async function verifySignIn() {
  show([...fixture().slice(0, 4), item("codex:new", signedOut), ...fixture().slice(4)]);
  reply = () => ({structuredContent: {launched: true, provider: "codex", account_id: "codex:new", command: "codex login --device-auth",
    url: "device://sign-in", device_code: "ABCD-1234", message: "Enter the code to finish signing in."}});
  await press(slot("codex:new"), "Device Code");
  assert.deepEqual(lastCall(), {action: "login", provider: "codex", account: "codex:new", auth_mode: "device_auth"});
  const banner = byClass(slot("codex:new"), "banner")[0];
  assert.equal(text(banner), "Enter the code to finish signing in.Device codeABCD-1234CopyOpen sign-in page ↗");
  assert.equal(byClass(slot("codex"), "banner").length, 0);
  await press(banner, "Open sign-in page ↗");
  assert.deepEqual(opened, [["ui/open-link", {url: "device://sign-in"}]]);
  // A flow that needs a terminal hands over the command to run, marked as a shell snippet.
  reply = () => ({structuredContent: {launched: false, command: "agy login --no-browser", message: "Run this in a terminal."}});
  await press(slot("antigravity"), "Re-authenticate");
  await press(slot("antigravity"), "Device Code");
  assert.deepEqual(all(slot("antigravity"), it => it.className === "cmd sh").map(it => text(it.querySelector("code"))),
    ["agy login --no-browser"]);

  // The API key form is a real password field that signs the account in.
  const secret = "sk-fixture-secret-123";
  let before = calls.length;
  await press(slot("codex:new"), "API Key");
  const form = byClass(slot("codex:new"), "row banner")[0], field = form.querySelector("input");
  assert.deepEqual([field.type, field.placeholder, document.activeElement === field, labels(form)],
    ["password", "sk-...", true, ["Save Key", "Cancel"]]);
  await press(form, "Save Key");
  assert.equal(calls.length, before);
  field.value = ` ${secret} `;
  accounts = {...accounts, updated_at: "poll"};
  render();
  assert.equal(byClass(slot("codex:new"), "row banner")[0].querySelector("input").value, ` ${secret} `);
  reply = () => ({isError: true, content: [{text: "Codex rejected the API key or could not complete sign-in."}]});
  await press(form, "Save Key");
  assert.deepEqual(lastCall(), {action: "login", provider: "codex", account: "codex:new", auth_mode: "api_key", api_key: secret});
  assert.deepEqual(byClass(slot("codex:new"), "usage-error").map(text), ["Codex rejected the API key or could not complete sign-in."]);
  assert.equal(byClass(slot("codex:new"), "row banner")[0], form);
  const keyed = [...fixture().slice(0, 4), item("codex:new", {auth_method: "api_key", account_label: "API Key"}), ...fixture().slice(4)];
  reply = () => snapshot(keyed, {launched: true, signed_in: true, auth_mode: "api_key", message: "API key saved and verified."});
  field.listeners.keydown({key: "Enter"});
  await flush();
  assert.deepEqual(lastCall(), {action: "login", provider: "codex", account: "codex:new", auth_mode: "api_key", api_key: secret});
  // Once saved, the key is gone from the page and from every piece of Studio state.
  assert.equal(all(byId("accounts"), it => it.tag === "input").length, 0);
  assert.equal(acctForm, null);
  assert.equal((text(byId("accounts")) + JSON.stringify([acctMsg, accounts, acctKey])).includes(secret), false);
  assert.deepEqual([title("codex:new"), status("codex:new"), text(slot("codex:new").querySelector("p"))],
    ["API Key", ["status completed", "Connected"], "codex:new"]);
  assert.deepEqual(byClass(slot("codex:new"), "banner").map(text), ["API key saved and verified."]);
  assert.equal(labels(slot("codex:new")).includes("API Key"), false);

  // Re-authenticate opens the sign-in modes that the CLI supports, and closes again.
  const modes = id => labels(slot(id)).filter(label => /OAuth|Device|API/.test(label));
  assert.deepEqual(modes("codex"), []);
  await press(slot("codex"), "Re-authenticate");
  assert.deepEqual([modes("codex"), modes("codex:team2")], [["Browser OAuth", "Device Code", "API Key"], []]);
  await press(slot("codex"), "Re-authenticate");
  assert.deepEqual(modes("codex"), []);
  await press(slot("claude_code"), "Re-authenticate");
  assert.deepEqual(modes("claude_code"), ["Browser OAuth"]);
  reply = () => ({structuredContent: {launched: true, message: "Browser sign-in opened."}});
  await press(slot("claude_code"), "Browser OAuth");
  assert.deepEqual(lastCall(), {action: "login", provider: "claude_code", account: "claude_code"});
  assert.deepEqual(modes("claude_code"), []);
  await press(slot("codex"), "Re-authenticate");
  await press(slot("codex"), "API Key");
  assert.equal(byClass(slot("codex"), "row banner")[0].querySelector("input").type, "password");
  await press(slot("codex"), "Cancel");
  assert.equal(all(byId("accounts"), it => it.tag === "input").length, 0);

  // Use as Default switches the provider's active account in one click.
  reply = () => snapshot(fixture().map(it => it.base_provider === "codex" ? {...it, is_default: it.id === "codex:team2"} : it));
  await press(slot("codex:team2"), "Use as Default");
  assert.deepEqual(lastCall(), {action: "set_default", provider: "codex", account: "codex:team2"});
  assert.deepEqual(["codex", "codex:team2"].map(id => [slot(id).className, labels(slot(id)).includes("Use as Default"),
    byClass(slot(id), "pill info").map(text)]), [["acct-slot", true, []], ["acct-slot on", false, ["Default"]]]);
}

async function verifyRemove() {
  const before = calls.length, id = "antigravity:alt";
  await press(slot(id), "Remove");
  assert.equal(calls.length, before);
  assert.deepEqual(labels(slot(id)).filter(label => /Remove|Cancel/.test(label)), ["Confirm Remove", "Cancel"]);
  assert.equal(labels(slot("claude_code:work")).includes("Confirm Remove"), false);
  await press(slot(id), "Cancel");
  assert.equal(calls.length, before);
  assert.equal(labels(slot(id)).includes("Confirm Remove"), false);
  await press(slot(id), "Remove");
  reply = () => snapshot(fixture().filter(it => it.id !== id));
  await press(slot(id), "Confirm Remove");
  assert.deepEqual(lastCall(), {action: "remove", provider: "antigravity", account: id});
  assert.equal(slot(id), undefined);
  assert.deepEqual([cards().length, slots(byId("accounts")).length], [3, 5]);
}

function verifyQuotaAndTasks() {
  const pills = () => byId("usage-summary").children.slice(1).map(pill => [text(pill.children[1]), pill.dataset.alt, pill.dataset.extra]);
  const headings = () => byId("usage-details").children.map(section => text(section.children[0]));
  // Only a provider's default account keeps its full meters in the strip.
  accounts = {...accounts, defaults: {...accounts.defaults, codex: "codex:team2"}};
  renderQuota();
  assert.deepEqual(pills(), [["Claude", "false", "false"], ["primary", "true", "false"], ["Codex · Team 2", "false", "false"],
    ["Gemini", "false", "false"], ["AGY 3P", "false", "true"], ["alt", "true", "false"], ["alt", "true", "true"]]);
  assert.deepEqual(headings(), ["Claude source", "Codex source", "Codex · Team 2 sourceteam2Default", "Antigravity · GeminiDefault",
    "AGY 3P sourceDefault", "Gemini Alt sourcealt", "AGY Alt sourcealt"]);
  // With no saved choice, the primary profile is the default. A flag on the entry itself wins.
  accounts = {...accounts, defaults: undefined};
  renderQuota();
  assert.deepEqual(pills().slice(1, 3), [["Codex", "false", "false"], ["team2", "true", "false"]]);
  quota.providers = [usage("codex", "codex", "Codex", {is_default: false}), usage("codex:team2", "codex", "Codex", {is_default: true})];
  renderQuota();
  assert.deepEqual(pills().map(pill => pill[1]), ["true", "false"]);
  assert.deepEqual(headings(), ["Codex source", "Codex sourceteam2Default"]);
  // The Antigravity Claude pool gives way to any Claude Code account on a narrow strip.
  for (const [id, extra] of [["claude_code:work", "true"], ["codex", "false"]]) {
    quota.providers = [usage(id, "claude", "Claude"), usage("agy_claude:alt", "claude", "AGY 3P")];
    renderQuota();
    assert.equal(byId("usage-summary").children.at(-1).dataset.extra, extra);
  }

  const badge = task => [taskProvider(task), taskBadge(task).className, text(taskBadge(task))];
  assert.deepEqual(badge({provider: "claude", source_kind: "agy_claude", source_badge: "AGY Claude"}),
    ["claude", "pill provider-badge provider-claude", "AGY Claude"]);
  assert.deepEqual(badge({source_kind: "agy_claude"}), ["claude", "pill provider-badge provider-claude", "AGY Claude"]);
  assert.deepEqual(badge({provider: "agy_claude"}), ["claude", "pill provider-badge provider-claude", "Claude"]);
  assert.deepEqual(badge({provider: "claude", source_kind: "claude_code", source_badge: "Claude Code"}).slice(1),
    ["pill provider-badge provider-claude", "Claude Code"]);
  assert.deepEqual(badge({source_kind: "codex_cli"}), ["codex", "pill provider-badge provider-codex", "Codex"]);
  const sample = demoTasks();
  assert.deepEqual(sample.filter(task => task.source_kind === "agy_claude").map(task => [task.provider, task.source_badge]),
    [["claude", "AGY Claude"]]);
  assert.equal(sample[0].account_id, "codex:team2");

  const account = (config, task) => {
    const pairs = configuration(config, task).children[0].children;
    const at = pairs.findIndex(it => it.tag === "dt" && text(it) === "Account");
    return at < 0 ? null : text(pairs[at + 1]);
  };
  assert.equal(account({task_id: "a", account_label: "Team 2", account_id: "codex:team2"}), "Team 2 · codex:team2");
  assert.equal(account({task_id: "a", account_label: "dev@example.com", account_id: "codex"}), "dev@example.com");
  assert.equal(account({task_id: "a", account_id: "claude_code:work"}), "claude_code:work");
  assert.equal(account({task_id: "a", account_id: "codex"}), null);
  assert.equal(account({task_id: "a"}, {account_label: "Work", account_id: "claude_code:work"}), "Work · claude_code:work");
}

async function verifyPreview() {
  preview = true;
  calls.length = 0;
  assert.deepEqual(demoAccounts(true).items.map(it => [it.id, it.status, it.is_default]),
    [["claude_code", "signed_out", true], ["codex", "missing_cli", true], ["antigravity", "signed_out", true]]);
  accounts = demoAccounts(false);
  quota = demoQuota();
  const ids = () => accounts.items.map(it => it.id);
  const defaults = () => accounts.items.filter(it => it.is_default).map(it => it.id);
  const compact = () => (renderQuota(), byId("usage-summary").children.slice(1).map(pill => text(pill.children[1]) + pill.dataset.alt));
  // The sample data opens on a Codex pool with two accounts, where the second one is the default.
  assert.deepEqual(accounts.items.map(it => [it.id, it.account_label, it.plan_type, it.status]),
    [["claude_code", "dev@example.com", "Team", "connected"], ["codex", "personal@example.com", "Pro", "connected"],
      ["codex:team2", "team2@example.com", "Team", "connected"], ["antigravity", "dev@example.com", undefined, "connected"]]);
  assert.deepEqual([defaults(), accounts.connected_count], [["claude_code", "codex:team2", "antigravity"], 4]);
  assert.deepEqual(compact(), ["Claudefalse", "primarytrue", "Codex · Team 2false", "Geminifalse", "AGY 3Pfalse"]);
  render();
  assert.deepEqual(cards().map(it => slots(it).map(row => [row.dataset.account, row.className])),
    [[["claude_code", "acct-slot on"]], [["codex", "acct-slot"], ["codex:team2", "acct-slot on"]], [["antigravity", "acct-slot on"]]]);
  assert.deepEqual(all(slot("codex:team2"), it => it.className === "usage-numbers").map(text), ["18% used · 82% left", "12% used · 88% left"]);
  assert.deepEqual(card("Codex CLI").children[0].children.slice(2).map(text), ["v2.1.1", "2 Connected", "+ Add Account"]);

  // Add & Sign In works on the sample data too.
  await press(card("Claude Code"), "+ Add Account");
  byClass(card("Claude Code"), "row banner")[0].querySelector("input").value = "Work";
  await press(card("Claude Code"), "Add & Sign In");
  assert.deepEqual(ids(), ["claude_code", "claude_code:work", "codex", "codex:team2", "antigravity"]);
  assert.deepEqual([accounts.connected_count, accounts.total_count, acctForm, status("claude_code:work")[1]], [5, 5, null, "Connected"]);
  await accountAction("add", "+claude_code", {provider: "claude_code", label: "Work"});
  assert.equal(acctMsg["+claude_code"].message, "claude_code:work already exists.");
  assert.equal(accounts.items.length, 5);
  assert.deepEqual(byClass(card("Claude Code"), "usage-error").map(text), ["claude_code:work already exists."]);
  assert.equal((await accountAction("add", "+codex", {provider: "codex", label: "Key"})).account_id, "codex:key");
  assert.equal(status("codex:key")[1], "Signed Out");
  await accountAction("login", "codex:key", {provider: "codex", account: "codex:key", auth_mode: "api_key", api_key: "sk-preview"});
  assert.deepEqual([status("codex:key")[1], title("codex:key"), acctMsg["codex:key"].message], ["Connected", "API Key", "Signed in (preview)."]);
  assert.equal(JSON.stringify([accounts, acctMsg]).includes("sk-preview"), false);
  await accountAction("remove", "codex:key", {provider: "codex", account: "codex:key"});

  await accountAction("set_default", "codex", {provider: "codex", account: "codex"});
  assert.deepEqual(defaults(), ["claude_code", "codex", "antigravity"]);
  assert.deepEqual(compact(), ["Claudefalse", "Codexfalse", "team2true", "Geminifalse", "AGY 3Pfalse"]);
  await accountAction("set_default", "codex:team2", {provider: "codex", account: "codex:team2"});
  await accountAction("login", "antigravity", {provider: "antigravity", account: "antigravity", auth_mode: "device_auth"});
  assert.deepEqual([acctMsg.antigravity.device_code, acctMsg.antigravity.url, accounts.connected_count], ["CYGN-2026", location.href, 5]);
  await accountAction("logout", "claude_code:work", {provider: "claude_code", account: "claude_code:work"});
  assert.equal(accounts.connected_count, 4);
  await accountAction("login", "claude_code:work", {provider: "claude_code", account: "claude_code:work"});
  await accountAction("refresh", "antigravity", {provider: "antigravity", account: "antigravity"});
  assert.equal(accounts.connected_count, 5);
  await accountAction("remove", "codex:team2", {provider: "codex", account: "codex:team2"});
  assert.deepEqual(ids(), ["claude_code", "claude_code:work", "codex", "antigravity"]);
  assert.deepEqual(defaults(), ["claude_code", "codex", "antigravity"]);
  assert.deepEqual(compact(), ["Claudefalse", "Codexfalse", "Geminifalse", "AGY 3Pfalse"]);
  assert.deepEqual([calls.length, cards().length, slots(byId("accounts")).length], [0, 3, 4]);
}

(async () => {
  await verifyCards();
  verifyStates();
  await verifyAdd();
  await verifySignIn();
  await verifyRemove();
  verifyQuotaAndTasks();
  await verifyPreview();
})().catch(error => { process.stderr.write(String(error.stack)); process.exitCode = 1; });
"""
        result = run_node_fixture(harness + code + assertions)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_monitor_project_groups_sheets_and_polling(self):
        elements = {attrs["id"]: (tag, attrs) for tag, attrs in self.document.tags if "id" in attrs}
        self.assertEqual(elements["home-layer"][0], "main")
        for level, name in [(2, "detail-layer"), (3, "sub-layer")]:
            tag, attrs = elements[name]
            self.assertEqual(tag, "div")
            self.assertEqual(attrs["role"], "dialog")
            self.assertEqual(attrs["aria-modal"], "true")
            self.assertIn("hidden", attrs)
            self.assertIn(f"level-{level}", attrs["class"].split())
        script, = self.document.scripts
        for token in ("projectExpansion = new Map()", 'setAttribute("aria-expanded"', "projectName(task)",
                      "event.target === detailLayer", "event.target === subLayer", "homeLayer.inert",
                      'fullViewButton("prompt")', 'fullViewButton("stream")', 'back.id = "back-sub"',
                      "count > 0 || live(selectedTask()) ? 1000 : 8000", "setInterval(tick, 1000)",
                      "{limit: 0, task_id: selected, include_detail: true}", "{limit: 200}",
                      "task.last_round_finished_at || task.finished_at",
                      'new Option("Undecided", "")',
                      "cardModel(task)"):
            with self.subTest(token=token):
                self.assertIn(token, script)
        self.assertNotIn('new Option("Verdict", "")', script)
        self.assertNotIn("updated_at", re.search(r"^const lastFinished = .*", script, re.MULTILINE)[0])
        self.assertNotIn("Show full prompt", self.html)
        self.assertNotIn("Override · config ", self.html)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for monitor rendering verification")
    def test_monitor_keeps_project_and_active_order_stable_until_round_finishes(self):
        script, = self.document.scripts
        render_code = "\n".join(script[script.index(start):script.index(end)] for start, end in (
            ("function live(", "function sameRound("),
            ("function projectName(", "function cardSeconds("),
            ("const compactNumber", "// Markdown stays text throughout."),
            ("function taskProvider(", "function providerBadge("),
        ))
        harness = """
const assert = require("node:assert/strict");
function node(tag, className = "", textContent = "") {
  return {tag, className, textContent, children: [], dataset: {}, classList: {add() {}},
    get firstChild() { return this.children[0]; },
    get lastChild() { return this.children.at(-1); },
    append(...children) { for (const child of children) this.insertBefore(child, null); },
    insertBefore(child, next) {
      if (child.parent) child.remove();
      this.children.splice(next ? this.children.indexOf(next) : this.children.length, 0, child);
      child.parent = this;
    },
    remove() { this.parent.children.splice(this.parent.children.indexOf(this), 1); this.parent = null; },
    replaceChildren(...children) { this.children = []; this.append(...children); },
    querySelector(selector) { return this.children.find(child => "." + child.className === selector); },
    setAttribute(name, value) { this[name] = value; }};
}
const elements = Object.fromEntries(["live-section", "project-section", "projects", "task-empty"]
  .map(id => [id, node("div")]));
const byId = id => elements[id];
const activeGrid = node("div");
byId("live-section").append(node("div"), activeGrid);
byId("project-section").append(byId("projects"));
const button = (label, action, cls) => node("button", cls, label);
const icon = () => node("i");
const groupTitle = (name, count) => node("h2", "", name + " " + count);
function renderCards(grid, members) {
  grid.replaceChildren(...members.map(task => {
    const card = node("article");
    card.dataset.task = task.task_id;
    return card;
  }));
}
const projectExpansion = new Map();
const receivedResult = true;
let tasks, filter;
"""
        assertions = """
const timestamp = day => `2026-01-${String(day).padStart(2, "0")}T12:00:00Z`;
const projects = byId("projects");
function verifyProjects(expected) {
  renderTasks();
  assert.deepEqual(projects.children.map(section => section.dataset.project), expected, filter);
}
function verifyProjectDate(index, finishedAt) {
  const info = projects.children[index].firstChild.lastChild.textContent;
  const expected = finishedAt ? "— tok · " + projectDate.format(Date.parse(finishedAt)) : "— tok";
  assert.equal(info, expected, filter);
}

for (filter of ["all", "unrated", "rated"]) {
  const feedback = filter === "rated" ? {rating: 5} : null;
  const alpha = {task_id: "alpha", project: "Alpha", status: "completed", finished_at: timestamp(2), feedback};
  const alphaAnchor = {...alpha, task_id: "alpha-anchor", finished_at: timestamp(1)};
  const beta = {...alphaAnchor, task_id: "beta", project: "Beta"};
  const alphaLive = {task_id: "alpha-live", project: "Alpha", status: "running", round: 1,
    created_at: timestamp(3), round_started_at: timestamp(4), feedback};
  const betaLive = {...alphaLive, task_id: "beta-live", project: "Beta",
    created_at: timestamp(3), round_started_at: null};
  tasks = [beta, betaLive, alphaAnchor, alpha, alphaLive];
  for (const [alphaUpdate, betaUpdate] of [[5, 4], [5, 6], [7, 6]]) {
    alphaLive.updated_at = timestamp(alphaUpdate);
    betaLive.updated_at = timestamp(betaUpdate);
    tasks.reverse();
    verifyProjects(["Alpha", "Beta"]);
    verifyProjectDate(0, timestamp(2));
    verifyProjectDate(1, timestamp(1));
    if (filter === "all") {
      assert.deepEqual(activeGrid.children.map(card => card.dataset.task), ["alpha-live", "beta-live"]);
    }
  }

  Object.assign(betaLive, {status: "completed", finished_at: timestamp(8)});
  verifyProjects(["Beta", "Alpha"]);
  verifyProjectDate(0, timestamp(8));

  Object.assign(alpha, {status: "running", round: 2, round_started_at: timestamp(9),
    finished_at: null, last_round_finished_at: timestamp(2), updated_at: timestamp(9)});
  verifyProjects(["Beta", "Alpha"]);
  verifyProjectDate(1, timestamp(1));

  Object.assign(alpha, {status: "completed", finished_at: timestamp(10), last_round_finished_at: timestamp(10)});
  verifyProjects(["Alpha", "Beta"]);
  verifyProjectDate(0, timestamp(10));
}

filter = "unrated";
tasks = [{task_id: "initial", project: "Initial", status: "running", round: 1,
  created_at: timestamp(3), updated_at: timestamp(9)}];
verifyProjects([]);
assert.deepEqual(activeGrid.children.map(card => card.dataset.task), ["initial"]);
"""
        result = run_node_fixture(harness + render_code + assertions)
        self.assertEqual(result.returncode, 0, result.stderr)

    def bridge_fixture(self, scenario):
        """Run the pane's real polling and host-message code against a recorded MCP host."""
        script, = self.document.scripts
        code = "\n".join(script[script.index(start):script.index(end)] for start, end in (
            ("function hostConversation(", "function hostContext("), ("function schedule(", "function node("),
            ("function tick(", "function switchView("), ('window.addEventListener("message"', "let previewSwarms = [];"),
            ('document.addEventListener("visibilitychange"', "\nif (preview) {"),
        ))
        harness = """
const assert = require("node:assert/strict");
const timers = new Map(), calls = [], snapshots = [], pending = new Map(), parentWindow = {};
const views = ["swarm", "tasks", "analytics", "accounts"];
let nextTimer = 1, ticks = 0, onMessage;
const setTimeout = (run, delay) => { timers.set(nextTimer, delay); return nextTimer++; };
const clearTimeout = id => timers.delete(id);
const delays = () => [...timers.values()];
const document = {hidden: false, listeners: {}, querySelectorAll: () => [],
  addEventListener(type, listener) { this.listeners[type] = listener; }};
const window = {addEventListener(type, listener) { onMessage = listener; }};
const preview = false, parentOrigin = "*";
let ready, disposed, refreshInFlight, refreshQueued, inFlightKey, pollTimer, resizeObserver, generation, count;
let selected, memberSelection, missingSelected, homeView, viewChosen, hostConversationId, inputConversationId;
let swarmPinned, swarmId, hostCanMessage, selectedSwarm;
function reset() {
  ready = disposed = refreshInFlight = refreshQueued = swarmPinned = viewChosen = hostCanMessage = missingSelected = false;
  hostConversationId = inputConversationId = inFlightKey = swarmId = selected = "";
  memberSelection = selectedSwarm = null;
  homeView = "tasks";
  generation = ticks = calls.length = snapshots.length = 0;
  count = 1;
  timers.clear();
  document.hidden = false;
}
const surface = () => hostCanMessage ? "conversation" : "global";
const live = task => !!task, selectedTask = () => null, selectedSession = () => null;
const call = (name, args) => new Promise(resolve => calls.push({name, args, resolve}));
const toolPayload = result => result?.structuredContent ?? null;
const setSnapshot = data => Array.isArray(data?.tasks) && !!snapshots.push(data);
const hostContext = context => hostConversation(context);
const switchView = () => { generation++; refresh(); };
const switchSwarmMemberDetail = switchView;
function showNotice(text) { assert.equal(text, ""); }
function post() {}
function stop() { disposed = true; }
function updateQuotaCountdowns() { ticks++; }
const send = data => onMessage({data: {jsonrpc: "2.0", ...data}, source: parentWindow, origin: "null"});
const notify = (name, params) => send({method: "ui/notifications/" + name, params});
const start = () => { reset(); send({id: 1, result: {hostContext: {}, hostCapabilities: {message: {}}}}); };
async function reply(index, data = {tasks: []}) {
  calls[index].resolve({structuredContent: data});
  await new Promise(resolve => setImmediate(resolve));
}
"""
        result = run_node_fixture(harness + code + scenario + """
main().catch(error => { process.stderr.write(String(error.stack)); process.exitCode = 1; });
""")
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for monitor polling verification")
    def test_monitor_pauses_while_hidden_and_skips_duplicate_refreshes(self):
        self.bridge_fixture("""
async function main() {
  start();
  assert.equal(calls.length, 1);
  // The host's tool input and result arrive at once and want the snapshot that is already in flight.
  notify("tool-input", {arguments: {}});
  notify("tool-result", {structuredContent: {tasks: []}});
  notify("tool-result", {structuredContent: {tasks: [], total: 0, active_conversation_id: null}});
  assert.equal(calls.length, 1);
  assert.equal(refreshQueued, false);
  assert.deepEqual(delays(), []);
  await reply(0);
  assert.equal(calls.length, 1);
  assert.deepEqual(delays(), [1000]);

  refresh();
  refresh();
  assert.equal(calls.length, 2);
  assert.equal(refreshQueued, false);
  selected = "task-1";
  refresh();
  assert.equal(refreshQueued, true);
  await reply(1);
  assert.deepEqual(calls.map(item => item.args).slice(1), [{limit: 200, view: "tasks", surface: "conversation"},
    {limit: 0, task_id: "task-1", include_detail: true, view: "tasks", surface: "conversation"}]);
  // The same arguments after a state change still need a fresh reply.
  generation++;
  refresh();
  assert.equal(refreshQueued, true);
  await reply(2);
  assert.equal(calls.length, 4);
  assert.equal(snapshots.length, 3);

  document.hidden = true;
  await reply(3);
  assert.deepEqual([refreshInFlight, inFlightKey, delays()], [false, "", []]);
  schedule();
  tick();
  assert.deepEqual([delays(), ticks], [[], 0]);
  document.hidden = false;
  document.listeners.visibilitychange();
  assert.deepEqual([calls.length, ticks], [5, 1]);
  await reply(4);
  assert.deepEqual(delays(), [1000]);
  document.hidden = true;
  document.listeners.visibilitychange();
  assert.deepEqual(delays(), []);
  disposed = true;
  document.hidden = false;
  document.listeners.visibilitychange();
  assert.deepEqual([calls.length, ticks], [5, 1]);
}
""")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for monitor scope verification")
    def test_monitor_keeps_its_conversation_when_the_host_sends_no_id(self):
        self.assertLess(MONITOR.stat().st_size, 220 * 1024)
        self.bridge_fixture("""
async function main() {
  reset();
  const space = "com.google.antigravity/";
  for (const key of ["conversationId", "cascadeId"]) {
    for (const source of [{[key]: "direct"}, {[space + key]: "direct"}, {[space + "context"]: {[key]: "direct"}}]) {
      hostConversationId = "";
      hostConversation(source);
      assert.equal(hostConversationId, "direct", JSON.stringify(source));
    }
  }
  hostConversation({conversationId: "conversation", cascadeId: "cascade"});
  assert.equal(hostConversationId, "conversation");
  hostConversation({conversationId: "", cascadeId: "cascade"});
  assert.equal(hostConversationId, "cascade");
  for (const source of [undefined, null, {}, {conversationId: 7}, {cascadeId: null}]) hostConversation(source);
  assert.equal(hostConversationId, "cascade");
  hostConversation({conversationId: ""});
  assert.equal(hostConversationId, "");

  // A pane opened without arguments never locks onto the conversation the server guessed from disk.
  start();
  notify("tool-input", {arguments: {}});
  notify("tool-result", {structuredContent: {tasks: [], active_conversation_id: "guessed"}});
  await reply(0, {tasks: [], active_conversation_id: "guessed"});
  refresh();
  assert.equal(hostConversationId, "");
  assert.equal(calls.some(item => "conversation_id" in item.args), false);

  // Over Remote SSH the host context has no ID, so the tool call that opened the pane names its conversation.
  start();
  assert.deepEqual(calls[0].args, {limit: 200, view: "tasks", surface: "conversation"});
  notify("tool-input", {arguments: {conversation_id: "../other"}});
  notify("tool-input", {arguments: {conversation_id: 7}});
  assert.deepEqual([hostConversationId, generation, refreshQueued], ["", 0, false]);
  notify("tool-input", {arguments: {conversation_id: "conv-a"}});
  assert.deepEqual([hostConversationId, generation, refreshQueued], ["conv-a", 1, true]);
  notify("tool-result", {structuredContent: {tasks: [], active_conversation_id: "conv-a"}});
  // The reply fetched before the ID was known describes another session and is dropped.
  await reply(0, {tasks: [], active_conversation_id: "guessed"});
  assert.deepEqual(snapshots.map(data => data.active_conversation_id), ["conv-a"]);
  assert.equal(calls.length, 2);
  assert.equal(calls[1].args.conversation_id, "conv-a");
  await reply(1, {tasks: [], active_conversation_id: "conv-a"});

  notify("host-context-changed", {theme: "dark"});
  notify("host-context-changed", {conversationId: ""});
  assert.equal(hostConversationId, "conv-a");
  assert.equal(calls.length, 2);
  notify("host-context-changed", {cascadeId: "conv-b"});
  assert.equal(calls[2].args.conversation_id, "conv-b");
  await reply(2);
  notify("host-context-changed", {conversationId: ""});
  assert.equal(calls[3].args.conversation_id, "conv-a");
}
""")

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for monitor rendering verification")
    def test_monitor_pond_draws_a_swarm_without_workers(self):
        script, = self.document.scripts
        code = "\n".join(script[script.index(start):script.index(end)] for start, end in (
            ("function pondLayout(", "function graphSvg("), ("const pondSlots = ", "let labelMeasure;"),
        ))
        harness = """
const assert = require("node:assert/strict");
function svgElement(tag, attrs = {}, text = "") {
  return {tag, attrs, text, children: [], style: {}, append(...children) { this.children.push(...children); }};
}
const graphSvg = (width, height) => svgElement("svg", {width, height});
const swanState = agent => agent.state;
const labels = [];
const svgControl = (el, label) => labels.push(label);
const labelWidth = label => label.length * 6, clipLabel = label => label, pondSwanLabel = agent => agent.name;
function selectTrack() {}
function pondScene() {}
function drawMessageArc() {}
function patchKeyed() {}
function positionSwan() {}
function pressed() {}
const selectedTrack = "", replaySeq = null;
function draw(width, tracks) {
  let svg;
  const layer = {children: []};
  labels.length = 0;
  drawPond({children: [null, {}], firstElementChild: {replaceWith(next) { svg = next; }}, lastElementChild: layer}, width, tracks, []);
  const seen = [];
  (function walk(el) {
    seen.push(el.text, ...Object.values(el.attrs).map(String));
    el.children.forEach(walk);
  })(svg);
  for (const value of seen) assert.doesNotMatch(value, /NaN|Infinity|undefined/, value);
  return seen;
}
"""
        assertions = """
const lead = {agent_id: "lead", name: "coordinator", state: "waiting"};
const worker = {agent_id: "worker", name: "builder", state: "landed"};
for (const width of [96, 160, 208, 320, 520, 900]) {
  const {coves, height} = pondLayout(width, []);
  assert.equal(coves.length, 1);
  for (const value of [height, ...["x", "y", "w", "h"].map(key => coves[0][key])]) assert.ok(Number.isFinite(value), width);
  assert.deepEqual(pondFlock(coves[0], {id: "coordinator", agents: []}, 2), []);
  for (const agents of [[], [lead]]) {
    const seen = draw(width, [{id: "coordinator", title: "Lead", agents}]);
    assert.deepEqual(labels, ["Lead"]);
    assert.equal(seen.some(value => value.includes("0/0")), false);
  }
}
const seen = draw(520, [{id: "coordinator", title: "Lead", agents: [lead]}, {id: "claude", title: "Claude", agents: [worker]},
  {id: "thread:1", title: "Planned", agents: []}]);
assert.deepEqual(labels, ["Lead, 1 of 1 complete", "Claude, 1 of 1 complete", "Planned"]);
assert.equal(seen.filter(value => value === "· 1/1").length, 2);
"""
        result = run_node_fixture(harness + code + assertions)
        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for JavaScript syntax verification")
    def test_inline_javascript_syntax(self):
        script, = self.document.scripts
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "monitor.js"
            path.write_text(script, encoding="utf-8")
            result = subprocess.run(["node", "--check", str(path)], text=True, capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
