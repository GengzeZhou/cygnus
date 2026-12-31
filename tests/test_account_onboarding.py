"""Exercise account discovery, caching, and sign-in with isolated CLI fixtures."""

import datetime
import json
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from platform_fixture import environment, script_executable
from test_server import load_server

import account_onboarding as accounts
import quota_sources


def completed(stdout="", stderr="", returncode=0):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


class AccountOnboardingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name)
        self.cache = self.state / "accounts.json"
        self.binaries = {account_id: str(self.state / account_id) for account_id in accounts.ACCOUNT_IDS}
        self.env = {**environment(), "HOME": str(self.state), "USERPROFILE": str(self.state),
                    "CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "cli"}
        for patch in (
            mock.patch.object(accounts, "build_env", side_effect=lambda: self.env.copy()),
            mock.patch.object(accounts, "find_account_binary",
                              side_effect=lambda account_id, env: self.binaries.get(account_id)),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def refresh(self, quota=None):
        return accounts.get_accounts_snapshot(quota, state_root=self.state, refresh=True)

    def test_probes_run_in_parallel_and_map_the_public_snapshot(self):
        arrived = threading.Barrier(3, timeout=3)
        expires = "2026-12-23T06:11:17.877Z"
        responses = {
            ("auth", "status", "--json"): (5.0, completed(json.dumps({
                "loggedIn": True, "authMethod": "claude.ai", "email": "test@example.invalid",
                "orgName": "Team", "subscriptionType": "team", "planTier": "pro", "loginExpiresAt": expires,
            }))),
            ("login", "status"): (5.0, completed(stderr="Logged in using ChatGPT")),
            ("login", "--status"): (4.0, completed("flag provided but not defined: -status", returncode=2)),
            ("models",): (6.0, completed('{"models": ["gemini-pro"]}')),
        }

        def run(command, **options):
            binary, *args = command
            self.assertEqual(options["cwd"], tempfile.gettempdir())
            self.assertEqual(options["stdin"], subprocess.DEVNULL)
            if binary == self.binaries["claude_code"]:
                self.assertNotIn("CLAUDECODE", options["env"])
                self.assertNotIn("CLAUDE_CODE_ENTRYPOINT", options["env"])
            if args == ["--version"]:
                self.assertEqual(options["timeout"], 4.0)
                return completed("1.2.3\n")
            if args != ["models"]:  # The Antigravity fallback follows its sign-in check.
                arrived.wait()
            timeout, result = responses[tuple(args)]
            self.assertEqual(options["timeout"], timeout)
            return result

        window = quota_sources.make_window("5h", "5h", 5)
        now = quota_sources.utc_now_iso()
        quota = {"providers": [
            quota_sources.make_provider("codex", [window], now, plan_type="promax"),
            quota_sources.make_provider("gemini", [window], now),
        ]}
        with mock.patch.object(accounts.subprocess, "run", side_effect=run) as probe:
            snapshot = self.refresh(quota)
        self.assertEqual(probe.call_count, 7)
        self.assertEqual(set(snapshot), {"updated_at", "connected_count", "total_count", "needs_onboarding", "defaults", "items"})
        self.assertEqual((snapshot["connected_count"], snapshot["total_count"], snapshot["needs_onboarding"]),
                         (3, 3, False))
        claude, codex, agy = snapshot["items"]
        self.assertEqual([item["id"] for item in snapshot["items"]], list(accounts.ACCOUNT_IDS))
        for item in snapshot["items"]:
            self.assertEqual(set(item), {
                "id", "provider", "label", "subtitle", "installed", "binary_path", "version", "logged_in", "status",
                "auth_method", "account_label", "org_name", "plan_type", "expires_at", "supports_browser_login",
                "install_command", "login_command", "alt_commands", "docs_url",
                "base_provider", "profile", "display_name", "is_primary", "is_default", "removable",
            })
            self.assertEqual([item[key] for key in ("base_provider", "profile", "display_name", "is_primary",
                                                    "is_default", "removable")],
                             [item["id"], "default", None, True, True, False])
            self.assertTrue(item["installed"] and item["logged_in"] and item["supports_browser_login"])
            self.assertEqual(item["status"], "connected")
            self.assertEqual(item["version"], "1.2.3")
        self.assertEqual([claude[key] for key in ("auth_method", "account_label", "org_name", "plan_type", "expires_at")],
                         ["claude.ai", "test@example.invalid", "Team", "team", expires])
        self.assertEqual((codex["auth_method"], codex["account_label"], codex["plan_type"]),
                         ("chatgpt", "ChatGPT (promax)", "promax"))
        self.assertEqual((agy["auth_method"], agy["account_label"], agy["plan_type"]), ("google", "Google Account", None))
        self.assertEqual(json.loads(self.cache.read_text(encoding="utf-8")), snapshot)

    def test_quota_fallback_yields_to_authoritative_status(self):
        now = quota_sources.utc_now_iso()
        window = quota_sources.make_window("5h", "5h", 5)
        quota = {"providers": [quota_sources.make_provider(key, [window], now)
                               for key in ("claude_code", "agy_claude")]}
        results = {
            ("auth", "status", "--json"): completed("bad JSON", returncode=2),
            ("login", "--status"): completed("unknown command", returncode=2),
            ("models",): completed("Please sign in first"),
            ("login", "status"): completed("Logged in using an API key"),
            ("--version",): completed(),
        }
        with mock.patch.object(accounts, "run_probe", side_effect=lambda _, args, env, timeout: results[args]) as run:
            cached = accounts.probe_account(accounts.account_item("antigravity", self.binaries["antigravity"]),
                                            quota, self.env, False)
            self.assertTrue(cached["logged_in"])
            self.assertEqual([call.args[1] for call in run.call_args_list], [("login", "--status"), ("--version",)])

            claude, codex, agy = self.refresh(quota)["items"]
            self.assertEqual((claude["status"], claude["account_label"]), ("connected", "Anthropic API"))
            self.assertEqual((codex["status"], codex["auth_method"], codex["account_label"]),
                             ("connected", "api_key", "API Key"))
            self.assertEqual(agy["status"], "signed_out")

            results[("auth", "status", "--json")] = completed('{"loggedIn": false}', returncode=1)
            results[("login", "status")] = completed("Not logged in")
            results[("models",)] = completed('{"status": "SUCCESS"}', returncode=1)
            self.assertTrue(self.refresh(quota)["needs_onboarding"])

            results[("auth", "status", "--json")] = None
            quota["providers"][0]["updated_at"] = "2000-01-01T00:00:00Z"
            self.assertTrue(self.refresh(quota)["needs_onboarding"])

    def test_missing_stale_and_fresh_cache_reads(self):
        for initial in (None, "2000-01-01T00:00:00Z"):
            with self.subTest(initial=initial):
                self.cache.unlink(missing_ok=True)
                if initial:
                    stale = accounts.make_snapshot([accounts.account_item(key, None) for key in accounts.ACCOUNT_IDS])
                    stale["updated_at"] = initial
                    self.cache.write_text(json.dumps(stale), encoding="utf-8")
                self.binaries.clear()
                started, release = threading.Event(), threading.Event()
                original_refresh = accounts.refresh_accounts

                def blocked_refresh(*args, **kwargs):
                    started.set()
                    if not release.wait(timeout=3):
                        raise RuntimeError("Test did not release the account refresh")
                    return original_refresh(*args, **kwargs)

                with mock.patch.object(accounts, "refresh_accounts", side_effect=blocked_refresh) as refresh:
                    try:
                        snapshot = accounts.get_accounts_snapshot(None, state_root=self.state)
                        self.assertTrue(snapshot["needs_onboarding"])
                        self.assertEqual([item["status"] for item in snapshot["items"]], ["missing_cli"] * 3)
                        if initial:
                            self.assertEqual(snapshot["updated_at"], initial)
                            accounts.build_env.assert_not_called()
                        self.assertTrue(started.wait(timeout=3))
                        accounts.get_accounts_snapshot(None, state_root=self.state)
                        refresh.assert_called_once()
                    finally:
                        release.set()
                        with accounts.REFRESH_LOCK:
                            pass
                accounts.build_env.reset_mock()

                with mock.patch.object(accounts, "build_env") as discover:
                    fresh = accounts.get_accounts_snapshot(None, state_root=self.state)
                    discover.assert_not_called()
                parsed = datetime.datetime.fromisoformat(fresh["updated_at"].replace("Z", "+00:00"))
                self.assertLess(abs(time.time() - parsed.timestamp()), accounts.CACHE_TTL)
                self.assertEqual(fresh, json.loads(self.cache.read_text(encoding="utf-8")))

    def test_windows_command_hints_and_missing_cli_result(self):
        self.binaries.clear()
        with mock.patch.object(accounts, "WINDOWS", True), mock.patch.object(accounts.subprocess, "Popen") as popen:
            server = load_server()
            with mock.patch.object(server, "STATE_ROOT", self.state):
                result = server.handle_cygnus_accounts({"action": "login", "provider": "claude_code"})
            self.assertIs(result["launched"], False)
            self.assertEqual(result["message"], "CLI is not installed yet. Run the install command first.")
            self.assertEqual(result["command"], "irm https://claude.ai/install.ps1 | iex")
            codex = result["accounts"]["items"][1]
            self.assertEqual(codex["alt_commands"][1]["command"], "$env:OPENAI_API_KEY | codex login --with-api-key")
            self.assertIsNone(result["quota"])
            popen.assert_not_called()
            with accounts.REFRESH_LOCK:
                pass

    def test_launch_continues_after_return_and_captures_partial_line_output(self):
        release = self.state / "release"
        ready = self.state / "ready"
        finished = self.state / "finished"
        cli = script_executable(self.state / "claude", f"""#!/usr/bin/env python3
import os
import sys
import time
from pathlib import Path
assert sys.argv[1:] == ["auth", "login"]
assert "CLAUDECODE" not in os.environ and "CLAUDE_CODE_ENTRYPOINT" not in os.environ
assert sys.stdin.read() == ""
print("Open https://example.invalid/login?flow=test", flush=True)
print("Enter this one-time code (expires in 15 minutes):\\n\\x1b[32mABCD-1234\\x1b[0m", end="", flush=True)
Path({str(ready)!r}).touch()
release = Path({str(release)!r})
deadline = time.monotonic() + 15
while not release.exists() and time.monotonic() < deadline:
    time.sleep(0.01)
Path({str(finished)!r}).touch()
""")
        self.binaries["claude_code"] = str(cli)
        popen = subprocess.Popen

        def start_fixture(*args, **kwargs):
            process = popen(*args, **kwargs)
            deadline = time.monotonic() + 5
            while not ready.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            if not ready.exists():
                release.touch()
                output, _ = process.communicate(timeout=5)
                self.fail(f"Login fixture did not start: {output!r}")
            return process

        try:
            with mock.patch.object(accounts.subprocess, "Popen", side_effect=start_fixture):
                launched = accounts.launch_login("claude_code")
            self.assertEqual(launched["url"], "https://example.invalid/login?flow=test")
            self.assertEqual(launched["device_code"], "ABCD-1234")
            self.assertTrue(launched["launched"])
            self.assertFalse(finished.exists())
        finally:
            release.touch()
            deadline = time.monotonic() + 3
            while not finished.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
        self.assertTrue(finished.exists())


if __name__ == "__main__":
    unittest.main()
