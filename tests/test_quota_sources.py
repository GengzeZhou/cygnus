"""Exercise plan usage parsing, CLI contracts, and cache merging without live accounts."""

import json
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from test_server import DUAL_QUOTA, WEEKLY_QUOTA, load_server

import quota_sources as quota


class UsageParserTests(unittest.TestCase):
    def test_claude_structured_report_preserves_scoped_windows(self):
        output = json.dumps([{"type": "system"}, {"usage_report": {"rate_limits": {"limits": [
            {"kind": "weekly_scoped", "group": "weekly", "percent": 81.5,
             "resets_at": "2026-12-11T16:00:00+00:00", "scope": {"model": {"display_name": "Fable"}}},
            {"kind": "weekly_all", "group": "weekly", "percent": 7.2, "resets_at": "2026-12-11T16:00:00Z"},
            {"kind": "session", "group": "session", "percent": -3, "resets_at": None},
            {"kind": "unrelated", "percent": 20},
            {"kind": "session", "percent": True},
        ]}}}])
        provider = quota.parse_claude_usage(output, updated_at="now")
        self.assertEqual((provider["id"], provider["source"], provider["plan_type"], provider["updated_at"]),
                         ("claude_code", "Claude Code", "subscription", "now"))
        self.assertEqual(provider["windows"], [
            {"slot": "session", "label": "5h", "used_percent": 0, "remaining_percent": 100,
             "window_duration_mins": 300, "resets_at": None},
            {"slot": "weekly", "label": "7d", "used_percent": 7.2, "remaining_percent": 92.8,
             "window_duration_mins": 10080, "resets_at": 1797004800},
        ])
        self.assertEqual(provider["scoped_windows"], [
            {"slot": "weekly_scoped", "label": "7d Fable", "used_percent": 81.5, "remaining_percent": 18.5,
             "window_duration_mins": 10080, "resets_at": 1797004800},
        ])

    def test_claude_falls_back_to_result_or_plain_text(self):
        text = "Current session: 5.8% used\nCurrent week (all models): 103% used"
        for output in (text, json.dumps([{"result": text}]), json.dumps({"result": text})):
            with self.subTest(output=output):
                windows = quota.parse_claude_usage(output)["windows"]
                self.assertEqual([(w["label"], w["used_percent"], w["remaining_percent"]) for w in windows],
                                 [("5h", 5.8, 94.2), ("7d", 100, 0)])
        self.assertIsNone(quota.parse_claude_usage('[{"result": "Usage is unavailable"}]'))
        self.assertIsNone(quota.parse_claude_usage(
            json.dumps([{"usage_report": {"rate_limits": {"limits": []}}, "result": text}])))

    def test_agy_structured_groups_round_percent_and_handle_exhaustion(self):
        output = json.dumps({"command": {"data": {"groups": [
            {"name": "Claude and GPT models", "buckets": [
                {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0, "reset_time": "2026-12-11T16:00:00Z"},
                {"id": "3p-5h", "window": "5h", "exhausted": True, "reset_time": "2026-12-11T16:00:00Z"},
            ]},
            {"name": "Google models", "buckets": [
                {"id": "gemini-weekly", "window": "weekly", "reset_time": "2026-12-11T16:00:00Z"},
                {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.92197,
                 "reset_time": "2026-12-11T18:00:00+02:00"},
            ]},
        ]}}})
        gemini, agy = quota.parse_agy_usage(output)
        self.assertEqual((gemini["id"], agy["id"]), ("gemini", "agy_claude"))
        self.assertEqual(gemini["windows"], [
            {"slot": "5h", "label": "5h", "used_percent": 8, "remaining_percent": 92,
             "window_duration_mins": 300, "resets_at": 1797004800},
        ])
        self.assertEqual([(w["label"], w["remaining_percent"]) for w in agy["windows"]], [("5h", 0), ("7d", 0)])

    def test_agy_falls_back_to_tsv_response_or_stdout(self):
        text = ("Group\tWindow\tRemaining\tReset\n"
                "Gemini models\tWeekly\t98%\t2026-12-11T16:00:00Z\n"
                "Gemini models\t5h\t92.2%\t2026-12-11T16:00:00Z\n"
                "Claude and GPT models\t5h\t100%\t-")
        for output in (text, json.dumps({"response": text})):
            with self.subTest(output=output):
                gemini, agy = quota.parse_agy_usage(output)
                self.assertEqual([(w["label"], w["used_percent"]) for w in gemini["windows"]], [("5h", 8), ("7d", 2)])
                self.assertIsNone(agy["windows"][0]["resets_at"])
        self.assertEqual(quota.parse_agy_usage("{}"), [])

    def test_cli_arguments_environment_and_timeouts(self):
        env = {"PATH": "/cli/bin", "CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "cli"}
        with mock.patch.object(quota, "build_env", side_effect=lambda: dict(env)), \
                mock.patch.object(quota, "find_usage_cli", side_effect=["claude-bin", "agy-bin"]) as discover, \
                mock.patch.object(quota.subprocess, "run", return_value=mock.Mock(stdout="{}")) as run:
            self.assertEqual(quota.query_claude_quota(timeout=3), [])
            self.assertEqual(quota.query_agy_quota(timeout=2), [])
        self.assertEqual([call.args[0] for call in discover.call_args_list], ["CLAUDE_BIN", "AGY_BIN"])
        claude, agy = run.call_args_list
        self.assertEqual(claude.args[0], [
            "claude-bin", "-p", "/usage", "--no-session-persistence", "--strict-mcp-config",
            "--mcp-config", '{"mcpServers":{}}', "--output-format", "json",
        ])
        self.assertEqual(agy.args[0], ["agy-bin", "-p", "/usage", "--output-format", "json", "--print-timeout", "8s"])
        self.assertEqual(claude.kwargs["env"], {"PATH": "/cli/bin"})
        self.assertEqual(agy.kwargs["env"], env)
        for call, timeout in ((claude, 3), (agy, 2)):
            self.assertEqual(call.kwargs["stdin"], subprocess.DEVNULL)
            self.assertEqual(call.kwargs["cwd"], tempfile.gettempdir())
            self.assertEqual(call.kwargs["timeout"], timeout)


class QuotaRefreshTests(unittest.TestCase):
    def test_parallel_refresh_preserves_unavailable_provider_and_orders_payload(self):
        server = load_server()
        now = int(time.time())
        stale_time = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 3601))
        current = quota.utc_now_iso()
        old_gemini = quota.make_provider("gemini", [quota.make_window("5h", "5h", 40)], stale_time)
        old_3p = quota.make_provider("agy_claude", [quota.make_window("7d", "7d", 3)], current)
        codex = quota.normalize_quota_payload(DUAL_QUOTA, updated_at=current)
        old_codex = quota.codex_provider(quota.normalize_quota_payload(WEEKLY_QUOTA, updated_at=stale_time))
        claude = quota.parse_claude_usage("Current session: 10% used", updated_at=current)
        arrived = threading.Barrier(3, timeout=2)

        def read_codex(timeout):
            arrived.wait()
            return codex

        def read_claude(timeout):
            arrived.wait()
            return [claude]

        def read_agy(timeout):
            arrived.wait()
            raise subprocess.TimeoutExpired("agy", timeout)

        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(server, "STATE_ROOT", Path(directory)), \
                mock.patch.object(server, "query_codex_quota", read_codex), \
                mock.patch.object(server, "log_err") as log, \
                mock.patch.object(quota, "query_claude_quota", read_claude), \
                mock.patch.object(quota, "query_agy_quota", read_agy):
            path = server.quota_cache_path()
            path.write_text(json.dumps({"providers": [old_3p, old_gemini, old_codex]}), encoding="utf-8")
            result = server.refresh_all_quotas(wait=True)
            log.assert_called_once_with("Could not refresh Antigravity quota: TimeoutExpired")
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), result)
            self.assertEqual(server.composer_state()["quota"], result)
            self.assertEqual(result["updated_at"], current)
            self.assertEqual(result["providers"], [claude, quota.codex_provider(codex),
                                                   {**old_gemini, "stale": True}, old_3p])
            self.assertEqual(result["windows"], codex["windows"])

    def test_stale_threshold_is_strict_and_success_clears_flag(self):
        epoch = 2000
        updated = "1970-01-01T00:33:20Z"
        claude = quota.make_provider("claude_code", [quota.make_window("5h", "5h", 1)], updated)
        data = {"providers": [claude]}
        self.assertNotIn("stale", quota.merge_quotas(data, now=epoch + 3600)["providers"][0])
        stale = quota.merge_quotas(data, now=epoch + 3601)
        self.assertTrue(stale["providers"][0]["stale"])
        new = {**claude, "updated_at": "1970-01-01T01:33:20Z"}
        self.assertEqual(quota.merge_quotas(stale, [new], now=epoch + 3601)["providers"], [new])
