"""Exercise account profiles, quota-pool routing, and the Antigravity Claude runner."""

import base64
import json
import os
import stat
import subprocess
import tempfile
import unittest
from collections import OrderedDict
from pathlib import Path
from unittest import mock

import test_server
from platform_fixture import WINDOWS, environment, script_executable
from test_claude_runner import REPORT
from test_server import SESSION, ServerHarness, load_server, read_json

import account_onboarding as accounts
import claude_runner
import external_sessions
import quota_sources
import telemetry

CID = "cb40098d-fc8c-4eb7-a6cb-ff3b56841396"
AGY_MODEL = "claude-opus-5-5-high"


def jwt(claims):
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"header.{payload}.secret-signature"


def account(account_id, **fields):
    return {"id": account_id, "installed": True, "binary_path": account_id, "logged_in": True,
            "is_default": ":" not in account_id, **fields}


def quota(**headroom):
    """Build a cache from names such as codex__team2=40, with None for a missing reading."""
    return {"providers": [
        {**quota_sources.make_provider(key.partition("__")[0], [], quota_sources.utc_now_iso()),
         "id": key.replace("__", ":"), "windows": [quota_sources.make_window("5h", "5h", 100 - value),
                                                   quota_sources.make_window("7d", "7d", 0)]}
        for key, value in headroom.items() if value is not None]}


def step(index, state, kind, **fields):
    return {"event": "step_update", "step_update": {"step_index": index, "state": state, "step_type": kind, **fields}}


def tool(index, state, name, parameters, **info):
    return step(index, state, "tool", tool_name=name, tool_info={"name": name, "parameters": parameters, **info})


class StateCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.state = self.root / "state"
        self.home = self.root / "home"
        self.home.mkdir()
        self.env = {key: value for key, value in environment().items() if key not in ("CODEX_HOME", "CLAUDE_CONFIG_DIR")}
        self.env.update(HOME=str(self.home), USERPROFILE=str(self.home))
        patch = mock.patch.object(accounts, "build_env", side_effect=lambda: self.env.copy())
        patch.start()
        self.addCleanup(patch.stop)

    def write(self, path, text="fixture"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path


class ProfileTests(StateCase):
    def test_registry_slugs_duplicates_defaults_and_order(self):
        add = lambda *args: accounts.add_profile(*args, self.state)
        self.assertEqual(add("codex", None, "Team 2 (EU)"), "codex:team-2-eu")
        self.assertEqual(add("codex", "codex:work", None), "codex:work")
        self.assertEqual(add("claude_code", None, None), "claude_code:account-2")
        self.assertEqual(add("claude_code", "default", None), "claude_code:account-3")
        self.assertEqual(add("antigravity", None, "备用"), "antigravity:account-2")
        with self.assertRaisesRegex(ValueError, "already exists"):
            add("codex", "WORK", None)
        for provider, name in (("gemini", None), ("codex", "claude_code:work")):
            with self.assertRaises(ValueError):
                add(provider, name, None)

        accounts.set_default_profile("codex:work", self.state)
        registry = accounts.load_profiles(self.state)
        self.assertEqual(registry["defaults"], {"claude_code": "claude_code", "codex": "codex:work",
                                                "antigravity": "antigravity"})
        self.assertEqual(accounts.account_ids(registry), [
            "claude_code", "claude_code:account-2", "claude_code:account-3",
            "codex", "codex:team-2-eu", "codex:work", "antigravity", "antigravity:account-2"])
        self.assertEqual(registry["profiles"][0]["display_name"], "Team 2 (EU)")

    def test_registry_ignores_entries_that_escape_the_profiles_directory(self):
        telemetry.write_meta(self.state / accounts.PROFILES_FILE, {
            "defaults": {"codex": "codex:../../x", "claude_code": 3},
            "profiles": [{"base_provider": "codex", "profile": name} for name in ("../../x", "default", "", 7, "ok")]
            + ["bad", {"base_provider": "gemini", "profile": "x"}],
        })
        registry = accounts.load_profiles(self.state)
        self.assertEqual([entry["id"] for entry in registry["profiles"]], ["codex:ok"])
        self.assertEqual(registry["defaults"]["codex"], "codex")
        for bad in ("codex:../x", "codex:", "codex:default", "gemini", None):
            with self.assertRaises(ValueError):
                accounts.profile_dir(bad, self.state)

    def test_account_resolution(self):
        for base, name in (("codex", "team2"), ("claude_code", "team2"), ("codex", "solo")):
            accounts.add_profile(base, name, None, self.state)
        resolve = lambda provider, name=None: accounts.resolve_account_id(provider, name, self.state)
        self.assertEqual(resolve("codex"), "codex")
        self.assertEqual(resolve("codex", "default"), "codex")
        self.assertEqual(resolve("codex", "team2"), "codex:team2")
        self.assertEqual(resolve("codex:team2"), "codex:team2")
        self.assertEqual(resolve(None, "claude_code:team2"), "claude_code:team2")
        self.assertEqual(resolve(None, "solo"), "codex:solo")
        for args in ((None, "team2"), ("codex", "missing"), ("codex", "claude_code:team2"), (None, None), ("bad",)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                resolve(*args)

    def test_profiles_share_configuration_but_never_credentials(self):
        sources = {
            "codex": (self.home / ".codex", ("config.toml", "AGENTS.md", "skills/a.md"),
                      ("auth.json", "auth.json.lock", "auth.lock", "state.sqlite", "state.sqlite-wal")),
            "claude_code": (self.home / ".claude", ("settings.json", "CLAUDE.md", "plugins/a.json"),
                            (".credentials.json", ".claude.json")),
            "antigravity": (self.home, (".gitconfig", ".ssh/config"),
                            (".gemini/antigravity-cli/antigravity-oauth-token", ".gemini/antigravity-cli/jetski_state.pbtxt")),
        }
        subdirs = {"codex": "sessions", "claude_code": "projects", "antigravity": ".gemini/antigravity-cli"}
        variables = {"codex": "CODEX_HOME", "claude_code": "CLAUDE_CONFIG_DIR", "antigravity": "HOME"}
        for base, (source, shared, secret) in sources.items():
            for name in (*shared, *secret):
                self.write(source / name)
        overrides = {"CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "cli", "ANTHROPIC_API_KEY": "k",
                     "CLAUDE_CODE_OAUTH_TOKEN": "k", "CODEX_API_KEY": "k"}
        self.env.update(overrides)
        for base, (source, shared, secret) in sources.items():
            with self.subTest(base=base):
                env = accounts.account_env(f"{base}:work", state_root=self.state)
                directory = self.state / "profiles" / base / "work"
                self.assertEqual(env[variables[base]], str(directory))
                if not WINDOWS:
                    self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
                self.assertTrue((directory / subdirs[base]).is_dir())
                for name in shared:
                    self.assertTrue((directory / name).is_file(), name)
                for name in secret:
                    self.assertFalse(os.path.lexists(directory / name), name)
                for name in accounts.CREDENTIAL_ENV[base]:
                    self.assertNotIn(name, env)
                self.assertEqual(accounts.account_env(f"{base}:work", state_root=self.state), env)
        self.assertNotIn("CLAUDECODE", accounts.account_env("claude_code"))
        self.assertEqual(accounts.account_env("claude_code")["ANTHROPIC_API_KEY"], "k")
        self.assertEqual(accounts.account_env("codex"), self.env)
        self.assertEqual(accounts.account_env("antigravity", base_env={"A": "1"}), {"A": "1"})

    def test_copy_fallback_excludes_secrets_and_host_keys(self):
        self.write(self.home / ".codex" / "config.toml")
        self.write(self.home / ".codex" / "plugins" / "tool" / "main.py")
        self.write(self.home / ".codex" / "plugins" / "tool" / "auth.json")
        self.write(self.home / ".ssh" / "id_ed25519")
        with mock.patch.object(Path, "symlink_to", side_effect=OSError("privilege not held")):
            accounts.account_env("codex:work", state_root=self.state)
            accounts.account_env("antigravity:work", state_root=self.state)
        profile = self.state / "profiles" / "codex" / "work"
        self.assertTrue((profile / "config.toml").is_file() and not (profile / "config.toml").is_symlink())
        self.assertTrue((profile / "plugins" / "tool" / "main.py").is_file())
        self.assertFalse((profile / "plugins" / "tool" / "auth.json").exists())
        self.assertFalse((self.state / "profiles" / "antigravity" / "work" / ".ssh").exists())

    def test_remove_deletes_only_the_profile_and_restores_the_default(self):
        shared = self.write(self.home / ".codex" / "skills" / "keep.md")
        accounts.add_profile("codex", "work", None, self.state)
        accounts.set_default_profile("codex:work", self.state)
        self.write(self.state / "profiles" / "codex" / "work" / "auth.json")
        with self.assertRaisesRegex(ValueError, "cannot be removed"):
            accounts.remove_profile("codex", self.state)
        accounts.remove_profile("codex:work", self.state)
        self.assertFalse((self.state / "profiles" / "codex" / "work").exists())
        self.assertTrue(shared.is_file())
        self.assertEqual(accounts.load_profiles(self.state)["defaults"]["codex"], "codex")
        self.assertEqual(accounts.load_profiles(self.state)["profiles"], [])

    @unittest.skipIf(WINDOWS, "requires symlink privileges")
    def test_remove_refuses_a_directory_outside_the_state_root(self):
        accounts.add_profile("codex", "work", None, self.state)
        outside = self.write(self.root / "outside" / "file").parent
        directory = self.state / "profiles" / "codex" / "work"
        accounts.shutil.rmtree(directory)
        directory.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, "Refusing to delete"):
            accounts.remove_profile("codex:work", self.state)
        self.assertTrue((outside / "file").is_file())

    def test_item_labels_and_commands_target_the_profile(self):
        accounts.add_profile("codex", "team2", "Team 2", self.state)
        accounts.add_profile("antigravity", "backup", None, self.state)
        accounts.set_default_profile("codex:team2", self.state)
        registry = accounts.load_profiles(self.state)
        item = accounts.account_item("codex:team2", "codex", registry=registry, state_root=self.state)
        self.assertEqual([item[key] for key in ("provider", "base_provider", "profile", "display_name", "label",
                                                "is_primary", "is_default", "removable")],
                         ["codex", "codex", "team2", "Team 2", "Codex CLI · Team 2", False, True, True])
        self.assertFalse(accounts.account_item("codex", "codex", registry=registry)["is_default"])
        agy = accounts.account_item("antigravity:backup", "agy", registry=registry, state_root=self.state)
        self.assertEqual(agy["label"], "Antigravity · backup")
        self.assertIn("agy login --no-browser", agy["alt_commands"][1]["command"])
        if not WINDOWS:
            prefix = f"CODEX_HOME={self.state}/profiles/codex/team2 "
            self.assertEqual(item["login_command"], prefix + "codex login")
            # The variable has to apply to codex rather than to the first command in the pipeline.
            self.assertEqual(item["alt_commands"][1]["command"],
                             f"printenv OPENAI_API_KEY | {prefix}codex login --with-api-key")
        with mock.patch.object(accounts, "WINDOWS", True):
            command = accounts.profile_command("codex:team2", "codex login", self.state)
            self.assertRegex(command, r"^\$env:CODEX_HOME='.+'; codex login$")


class ProbeTests(StateCase):
    def probe_codex(self, tokens, plan=None, output="Logged in using ChatGPT"):
        self.write(self.home / ".codex" / "auth.json", json.dumps({"tokens": tokens}))
        item = accounts.account_item("codex", "codex")
        with mock.patch.object(accounts, "run_probe", return_value=subprocess.CompletedProcess([], 0, output, "")):
            accounts.probe_codex(item, plan, self.env)
        return item

    def test_codex_identity_comes_from_token_claims_without_exposing_tokens(self):
        auth = {"chatgpt_plan_type": "pro", "organizations": [{"title": "Research"}]}
        item = self.probe_codex({"id_token": jwt({"email": "a@example.invalid", "https://api.openai.com/auth": auth})})
        self.assertEqual((item["account_label"], item["plan_type"], item["org_name"]), ("a@example.invalid", "pro", "Research"))
        self.assertNotIn("secret-signature", json.dumps(item))
        item = self.probe_codex({"access_token": jwt({"https://api.openai.com/profile": {"email": "b@example.invalid"}})}, "team")
        self.assertEqual((item["account_label"], item["plan_type"], item["org_name"]), ("b@example.invalid", "team", None))
        for tokens in (None, [], {"id_token": "broken"}, {"id_token": jwt(["list"])}, {"id_token": 3},
                       {"id_token": jwt({"email": 4, "https://api.openai.com/auth": {"organizations": [None]}})}):
            with self.subTest(tokens=tokens):
                self.assertEqual(self.probe_codex(tokens, "pro")["account_label"], "ChatGPT (pro)")
        item = self.probe_codex({"id_token": jwt({"email": "a@example.invalid"})}, output="Logged in using an API key")
        self.assertEqual(item["account_label"], "API Key")

    def test_antigravity_status_is_authoritative_and_models_is_a_fallback(self):
        responses = {}
        with mock.patch.object(accounts, "run_probe", side_effect=lambda _, args, *rest: responses[args]) as run:
            def probe(output, code):
                run.reset_mock()
                responses[("login", "--status")] = subprocess.CompletedProcess([], code, output, "")
                item = accounts.account_item("antigravity", "agy")
                accounts.probe_antigravity(item, {}, self.env, True)
                return item["logged_in"], item["account_label"], run.call_count

            responses[("models",)] = subprocess.CompletedProcess([], 0, "gemini-pro\n", "")
            self.assertEqual(probe("Signed in as a@example.invalid (Google OAuth).", 0), (True, "a@example.invalid", 1))
            self.assertEqual(probe("Error: not signed in; run 'agy login' to sign in", 1), (False, None, 1))
            self.assertEqual(probe("unknown command", 2), (True, "Google Account", 2))

    def test_snapshot_probes_each_profile_in_its_own_home(self):
        accounts.add_profile("codex", "team2", "Team 2", self.state)
        homes = {}

        def run(binary, args, env, timeout):
            homes.setdefault(args, []).append(env.get("CODEX_HOME"))
            if args == ("login", "status"):
                return subprocess.CompletedProcess([], 0, "Logged in" if env.get("CODEX_HOME") else "Not logged in", "")
            return None

        with mock.patch.object(accounts, "run_probe", side_effect=run), \
                mock.patch.object(accounts, "find_account_binary", side_effect=lambda base, env: base):
            snapshot = accounts.get_accounts_snapshot(None, state_root=self.state, refresh=True)
            self.assertEqual([(item["id"], item["status"]) for item in snapshot["items"]], [
                ("claude_code", "signed_out"), ("codex", "signed_out"), ("codex:team2", "connected"),
                ("antigravity", "signed_out")])
            self.assertEqual(set(homes[("login", "status")]), {None, str(self.state / "profiles" / "codex" / "team2")})
            local = accounts.get_local_accounts_snapshot(None, self.state)
            self.assertEqual(local, snapshot)
            accounts.set_default_profile("codex:team2", self.state)
            cached = accounts.load_accounts(self.state / "accounts.json")
            self.assertEqual(cached["defaults"]["codex"], "codex:team2")
            self.assertEqual([item["id"] for item in cached["items"] if item["is_default"]],
                             ["claude_code", "codex:team2", "antigravity"])
            # A changed registry invalidates the cached account list.
            accounts.add_profile("claude_code", "work", None, self.state)
            self.assertIsNone(accounts.load_accounts(self.state / "accounts.json"))

    def test_device_login_and_logout_use_the_profile_environment(self):
        log = self.root / "calls.jsonl"
        cli = script_executable(self.root / "codex", f"""#!/usr/bin/env python3
import json, os, sys, time
with open({str(log)!r}, "a", encoding="utf-8") as stream:
    stream.write(json.dumps([sys.argv[1:], os.environ.get("CODEX_HOME")]) + "\\n")
if "--device-auth" in sys.argv:
    print("Open https://example.invalid/device", flush=True)
    print("Enter this one-time code (expires in 15 minutes)\\n   ABCD-12345", flush=True)
    time.sleep(1.5)
""")
        accounts.add_profile("codex", "team2", None, self.state)
        with mock.patch.object(accounts, "find_account_binary", return_value=str(cli)), \
                mock.patch.object(accounts, "DEVICE_CAPTURE_TIMEOUT", 10):
            result = accounts.launch_login("codex:team2", state_root=self.state, auth_mode="device_auth")
            self.assertEqual((result["provider"], result["account_id"], result["auth_mode"], result["url"],
                              result["device_code"]),
                             ("codex", "codex:team2", "device_auth", "https://example.invalid/device", "ABCD-12345"))
            self.assertIn("codex login --device-auth", result["command"])
            agy_headless = accounts.launch_login("antigravity", state_root=self.state, auth_mode="device_auth")
            self.assertEqual((agy_headless["launched"], agy_headless["command"], agy_headless["url"]),
                             (False, "agy login --no-browser", None))
            self.assertTrue(accounts.logout("codex:team2", state_root=self.state))
            with self.assertRaisesRegex(ValueError, "auth_mode"):
                accounts.launch_login("codex", state_root=self.state, auth_mode="sms")
        home = str(self.state / "profiles" / "codex" / "team2")
        self.assertEqual([json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()],
                         [[["login", "--device-auth"], home], [["logout"], home]])
        self.assertIn("terminal", accounts.login_message("antigravity", "device_auth", "agy login --no-browser"))

    def test_api_key_login_pipes_the_key_to_the_profile_cli(self):
        log = self.root / "calls.jsonl"
        secret = "sk-fixture-SECRET-0123456789"
        cli = script_executable(self.root / "codex", f"""#!/usr/bin/env python3
import json, os, sys
key = sys.stdin.read()
exposed = any(key.strip() in value for value in [*sys.argv, *os.environ.values()])
with open({str(log)!r}, "a", encoding="utf-8") as stream:
    stream.write(json.dumps([sys.argv[1:], os.environ.get("CODEX_HOME"), key, exposed]) + "\\n")
""")
        accounts.add_profile("codex", "team2", None, self.state)
        self.env["CODEX_API_KEY"] = "sk-inherited"
        with mock.patch.object(accounts, "find_account_binary", return_value=str(cli)) as find:
            result = accounts.login_with_api_key("codex:team2", f"  {secret}\n", state_root=self.state)
            primary = accounts.login_with_api_key("codex", secret, state_root=self.state)
        self.assertEqual(find.call_args.args[0], "codex")
        self.assertEqual(result, {
            "provider": "codex", "account_id": "codex:team2", "auth_mode": "api_key", "launched": True, "signed_in": True,
            "url": None, "device_code": None, "command": None, "message": "API key saved and verified.",
        })
        self.assertEqual((primary["account_id"], primary["signed_in"]), ("codex", True))
        # The key reaches the CLI on stdin only, and the profile's CLI home keeps it apart from the primary account.
        home = str(self.state / "profiles" / "codex" / "team2")
        self.assertEqual([json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()], [
            [["login", "--with-api-key"], home, secret + "\n", False], [["login", "--with-api-key"], None, secret + "\n", False]])
        self.assertNotIn(secret, json.dumps([result, primary]))
        for path in self.state.rglob("*"):
            if path.is_file() and not path.is_symlink():
                self.assertNotIn(secret.encode(), path.read_bytes(), path)

        with mock.patch.object(accounts, "find_account_binary", return_value=str(cli)), \
                mock.patch.object(accounts.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
            accounts.login_with_api_key("codex:team2", secret, state_root=self.state)
        (command,), options = run.call_args
        self.assertEqual(command, [str(cli), "login", "--with-api-key"])
        self.assertEqual((options["input"], options["timeout"], options["capture_output"], options["env"]["CODEX_HOME"]),
                         (secret + "\n", 15.0, True, home))
        self.assertNotIn("CODEX_API_KEY", options["env"])

    def test_api_key_login_failures_never_reveal_the_key(self):
        log = self.root / "calls.log"
        secret = "sk-fixture-REJECTED-9876543210"
        cli = script_executable(self.root / "codex", f"""#!/usr/bin/env python3
import sys
key = sys.stdin.read().strip()
open({str(log)!r}, "a", encoding="utf-8").write("called\\n")
print("401 Unauthorized: " + key, flush=True)
print("error: invalid API key " + key, file=sys.stderr)
sys.exit(1)
""")
        accounts.add_profile("codex", "team2", None, self.state)
        failure = "Codex rejected the API key or could not complete sign-in."
        outcomes = [None, subprocess.TimeoutExpired(["codex", secret], 15.0, output=secret, stderr=secret), OSError(secret)]
        for outcome in outcomes:
            with self.subTest(outcome=type(outcome).__name__), \
                    mock.patch.object(accounts, "find_account_binary", return_value=str(cli)), \
                    self.assertRaises(ValueError) as raised:
                if outcome is None:
                    accounts.login_with_api_key("codex:team2", secret, state_root=self.state)
                else:
                    with mock.patch.object(accounts.subprocess, "run", side_effect=outcome):
                        accounts.login_with_api_key("codex:team2", secret, state_root=self.state)
            error = raised.exception
            self.assertEqual(str(error), failure)
            self.assertEqual((error.__cause__, error.__context__), (None, None))
            self.assertNotIn(secret, repr(error) + repr(error.args))
        self.assertEqual(log.read_text(encoding="utf-8"), "called\n")
        for path in self.state.rglob("*"):
            if path.is_file() and not path.is_symlink():
                self.assertNotIn(secret.encode(), path.read_bytes(), path)

        # Requests that cannot succeed are refused before any CLI runs.
        with mock.patch.object(accounts, "find_account_binary", return_value=str(cli)), \
                mock.patch.object(accounts.subprocess, "run") as run:
            for account_id in ("claude_code", "antigravity"):
                with self.assertRaisesRegex(ValueError, "^API key sign-in in Studio is only supported for Codex CLI$"):
                    accounts.login_with_api_key(account_id, secret, state_root=self.state)
            for value in ("", "  \n", None, 7, [secret]):
                with self.assertRaisesRegex(ValueError, "^api_key must be a non-empty string$"):
                    accounts.login_with_api_key("codex", value, state_root=self.state)
            with self.assertRaisesRegex(ValueError, "Unknown account"):
                accounts.login_with_api_key("codex:../x", secret, state_root=self.state)
        run.assert_not_called()
        with mock.patch.object(accounts, "find_account_binary", return_value=None):
            missing = accounts.login_with_api_key("codex:team2", secret, state_root=self.state)
        self.assertEqual(missing, {
            "provider": "codex", "account_id": "codex:team2", "auth_mode": "api_key", "launched": False,
            "command": "npm install -g @openai/codex", "message": "CLI is not installed yet. Run the install command first.",
        })
        with mock.patch.object(accounts, "find_account_binary", return_value=str(cli)), \
                self.assertRaisesRegex(ValueError, "^auth_mode must be browser, device_auth, or api_key$"):
            accounts.launch_login("codex", state_root=self.state, auth_mode="api_key")


class QuotaTests(StateCase):
    def test_profiles_are_polled_with_their_own_environment_and_labels(self):
        now = quota_sources.utc_now_iso()
        window = quota_sources.make_window("5h", "5h", 30)
        payload = {"updated_at": now, "limit_id": "codex", "plan_type": "pro", "windows": [window]}
        seen = []

        def codex(timeout, env=None):
            seen.append(("codex", env))
            return payload

        def query(*names):
            def run(timeout, env=None):
                seen.append((names[0], env))
                return [quota_sources.make_provider(name, [window], now) for name in names]
            return run

        profiles = [
            {"id": "codex:team2", "base_provider": "codex", "profile": "team2", "display_name": "Team 2",
             "account_label": "t@example.invalid"},
            {"id": "claude_code:work", "base_provider": "claude_code", "profile": "work", "display_name": None},
            {"id": "antigravity:backup", "base_provider": "antigravity", "profile": "backup", "display_name": "Backup"},
        ]
        with mock.patch.object(quota_sources, "query_claude_quota", query("claude_code")), \
                mock.patch.object(quota_sources, "query_agy_quota", query("gemini", "agy_claude")):
            collect = lambda **options: quota_sources.merge_quotas(None, quota_sources.collect_quotas(
                codex, 1, self.fail, profiles=profiles, env_for=lambda account_id: account_id, **options))
            merged = collect()
            local = collect(local_only=True)
        self.assertEqual([entry["id"] for entry in merged["providers"]], [
            "claude_code", "claude_code:work", "codex", "codex:team2", "gemini", "gemini:backup",
            "agy_claude", "agy_claude:backup"])
        entries = {entry["id"]: entry for entry in merged["providers"]}
        self.assertEqual(entries["codex"], quota_sources.codex_provider(payload))
        fields = ("provider", "base_provider", "account_id", "label", "source")
        self.assertEqual({key: tuple(entries[key][field] for field in fields) for key in entries if ":" in key}, {
            "claude_code:work": ("claude", "claude_code", "claude_code:work", "Claude · work", "Claude Code · work"),
            "codex:team2": ("codex", "codex", "codex:team2", "Codex · Team 2", "Codex CLI · t@example.invalid"),
            "gemini:backup": ("gemini", "antigravity", "antigravity:backup", "Gemini · Backup",
                              "Antigravity · Gemini · Backup"),
            "agy_claude:backup": ("claude", "antigravity", "antigravity:backup", "AGY 3P · Backup",
                                  "Antigravity · Claude & GPT · Backup"),
        })
        self.assertIn(("codex", "codex:team2"), seen)
        self.assertIn(("codex", None), seen)
        self.assertEqual([entry["id"] for entry in local["providers"]],
                         ["claude_code", "claude_code:work", "codex", "codex:team2"])

    def test_merge_prunes_entries_and_uses_the_default_codex_account(self):
        cached = {**quota(codex=10, codex__team2=70, gemini__old=5), "updated_at": "2026-12-31T00:00:00Z"}
        cached["providers"] += [{**cached["providers"][0], "id": key} for key in ("codex:", "codex:../x", "other:x", 3)]
        merge = quota_sources.merge_quotas
        self.assertEqual([entry["id"] for entry in merge(cached)["providers"]], ["codex", "codex:team2", "gemini:old"])
        self.assertEqual(merge(cached)["windows"][0]["remaining_percent"], 10)
        chosen = merge(cached, default_codex="codex:team2", remove_ids=["gemini:old"])
        self.assertEqual(chosen["windows"][0]["remaining_percent"], 70)
        self.assertEqual(len(chosen["providers"]), 2)
        self.assertEqual(merge(cached, default_codex="codex:gone")["windows"][0]["remaining_percent"], 10)
        self.assertIsNone(merge(quota(codex=1), remove_ids=["codex"]))

    def test_server_polls_signed_in_profiles_and_prunes_removed_ones(self):
        server = load_server()
        for name in ("in", "out", "fresh"):
            accounts.add_profile("codex", name, None, self.state)
        registry = accounts.load_profiles(self.state)
        items = [accounts.account_item(key, "bin", registry=registry, state_root=self.state)
                 for key in accounts.account_ids(registry)]
        for item in items:
            item["logged_in"] = item["id"] == "codex:in"
        telemetry.write_meta(self.state / "accounts.json", accounts.make_snapshot(items))
        # A browser sign-in stores credentials before the next account probe.
        self.write(self.state / "profiles" / "codex" / "fresh" / "auth.json", "{}")
        with mock.patch.object(server, "STATE_ROOT", self.state):
            self.assertEqual([entry["id"] for entry in server.quota_profiles()], ["codex:in", "codex:fresh"])
            telemetry.write_meta(self.state / "quota.json", quota(codex=20, codex__in=30, codex__gone=40))
            self.assertEqual([entry["id"] for entry in server.merge_cached_quota()["providers"]], ["codex", "codex:in"])
            server.merge_cached_quota(remove_ids=["codex", "codex:in"])
            self.assertIsNone(server.load_cached_quota())


class RouteTests(unittest.TestCase):
    ACCOUNTS = {"items": [account("claude_code"), account("claude_code:work"), account("codex"), account("codex:team2"),
                          account("antigravity"), account("antigravity:backup")]}

    def route(self, args=None, readings=None, items=None, **options):
        return claude_runner.resolve_dispatch_route(args or {}, quota(**(readings or {})),
                                                    items or self.ACCOUNTS, **options)

    def chosen(self, *args, **options):
        route = self.route(*args, **options)
        return route["runner"], route["account_id"]

    def test_automatic_selection_pools_accounts_across_providers(self):
        full = dict(claude_code=10, claude_code__work=40, codex=20, codex__team2=90)
        route = self.route(readings=full)
        self.assertEqual((route["runner"], route["provider"], route["account_id"]), ("codex", "codex", "codex:team2"))
        self.assertEqual(route["routing_reason"], "codex [codex:team2] (90% quota left vs claude_code 40%)")
        self.assertEqual(self.chosen({"spec": "CSS"}, {**full, "claude_code__work": 88}), ("claude_code", "claude_code:work"))
        # The default keeps close calls, but not once it is exhausted.
        self.assertEqual(self.chosen(readings={**full, "codex": 86}), ("codex", "codex"))
        self.assertEqual(self.chosen(readings=dict(claude_code=0, claude_code__work=0, codex=0, codex__team2=3)),
                         ("codex", "codex:team2"))

    def test_antigravity_fallback_requires_exhausted_local_accounts(self):
        spent = dict(claude_code=0, claude_code__work=0, codex=0, codex__team2=0, agy_claude=10, agy_claude__backup=60)
        route = self.route(readings=spent)
        self.assertEqual((route["runner"], route["provider"], route["account_id"]),
                         ("agy_claude", "claude", "antigravity:backup"))
        self.assertIn("fallback", route["routing_reason"])
        self.assertEqual(self.chosen(readings={**spent, "codex": 1}), ("codex", "codex"))
        with self.assertRaisesRegex(ValueError, "no remaining quota"):
            self.route(readings=spent, allow_agy_fallback=False)
        with self.assertRaisesRegex(ValueError, "no remaining quota"):
            self.route(readings={**spent, "agy_claude": 0, "agy_claude__backup": 0})
        hosted = {"items": self.ACCOUNTS["items"][-2:]}
        self.assertEqual(self.chosen(readings=spent, items=hosted), ("agy_claude", "antigravity:backup"))
        with self.assertRaisesRegex(ValueError, "No connected local"):
            self.route(readings=spent, items=hosted, allow_agy_fallback=False)
        with self.assertRaisesRegex(ValueError, "no remaining quota"):
            claude_runner.resolve_dispatch_runner({}, quota(**spent), self.ACCOUNTS)

    def test_explicit_provider_and_model_choose_the_best_account(self):
        readings = dict(codex=0, codex__team2=50, agy_claude=30, agy_claude__backup=32)
        self.assertEqual(self.chosen({"provider": "codex"}, readings), ("codex", "codex:team2"))
        self.assertEqual(self.chosen({"provider": "agy_claude"}, readings), ("agy_claude", "antigravity"))
        for model in ("claude-opus-5-5-high", "Claude-Sonnet-5-5-low", "agy:opus"):
            self.assertEqual(self.chosen({"model": model}, readings)[0], "agy_claude")
        self.assertEqual(self.chosen({"model": "claude-opus-5"}, readings)[0], "claude_code")
        # An explicit provider remains available without quota or account data.
        self.assertEqual(self.chosen({"provider": "codex"}, dict(codex=0, codex__team2=0)), ("codex", "codex"))
        route = claude_runner.resolve_dispatch_route({"provider": "agy_claude"}, None, None)
        self.assertEqual((route["account_id"], route["account_label"]), ("antigravity", None))
        with self.assertRaisesRegex(ValueError, "provider must be auto, claude_code, codex, or agy_claude"):
            self.route({"provider": "antigravity"})

    def test_explicit_account_forms_and_conflicts(self):
        items = {"items": [*self.ACCOUNTS["items"], account("claude_code:team2", account_label="t@example.invalid")]}
        cases = (
            ({"account": "codex:team2"}, ("codex", "codex:team2")),
            ({"account": "backup"}, ("agy_claude", "antigravity:backup")),
            ({"account": "team2", "provider": "claude_code"}, ("claude_code", "claude_code:team2")),
            ({"account": "team2", "model": "gpt-5"}, ("codex", "codex:team2")),
            ({"account": "default", "provider": "agy_claude"}, ("agy_claude", "antigravity")),
            ({"account": "antigravity"}, ("agy_claude", "antigravity")),
        )
        for args, expected in cases:
            with self.subTest(args=args):
                self.assertEqual(self.chosen(args, items=items), expected)
        self.assertEqual(self.route({"account": "claude_code:team2"}, items=items)["account_label"], "t@example.invalid")
        self.assertEqual(self.chosen({"account": "team2"}, items=items, inherited="codex"), ("codex", "codex:team2"))
        for args, error in (({"account": "team2"}, "ambiguous"), ({"account": "default"}, "requires a provider"),
                            ({"account": "nope"}, "Unknown account"), ({"account": "codex:nope"}, "Unknown account"),
                            ({"account": "codex:../x"}, "Unknown account"), ({"account": 3}, "must be a string"),
                            ({"account": "codex:team2", "provider": "claude_code"}, "cannot run provider")):
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, error):
                self.route(args, items=items)

    def test_inherited_account_moves_only_when_it_cannot_continue(self):
        chosen = lambda readings, current="codex", args=None, items=None: self.chosen(
            args, readings, items, inherited="codex", inherited_account=current)
        self.assertEqual(chosen(dict(codex=1, codex__team2=90)), ("codex", "codex"))
        self.assertEqual(chosen(dict(codex=0, codex__team2=90)), ("codex", "codex:team2"))
        self.assertEqual(chosen(dict(codex=0, codex__team2=90), None), ("codex", "codex:team2"))
        self.assertEqual(chosen(dict(codex=0, codex__team2=0, claude_code=99)), ("codex", "codex"))
        self.assertEqual(chosen(dict(codex__team2=90)), ("codex", "codex"))
        self.assertEqual(chosen(dict(codex=5), "codex:removed"), ("codex", "codex:team2"))
        route = self.route({}, dict(codex=0, codex__team2=90), inherited="codex")
        self.assertRegex(route["routing_reason"], r"^codex \[codex:team2\] \(inherited runner, moved from codex: no quota left")
        # A model for another CLI changes the runner. Claude aliases also work on Antigravity.
        self.assertEqual(chosen({}, args={"model": "claude-opus-5-5-high"})[0], "agy_claude")
        self.assertEqual(self.chosen({"model": "sonnet"}, inherited="agy_claude"), ("agy_claude", "antigravity"))


class AgyAdapterTests(unittest.TestCase):
    def test_models_and_efforts_never_conflict(self):
        previous = {"model": "claude-opus-5-5-high", "reasoning_effort": "high"}
        cases = (
            ({}, None, "claude-opus-5-5-high", "high"),
            ({"reasoning_effort": "xhigh"}, None, "claude-opus-5-5-high", "high"),
            ({"model": "opus", "reasoning_effort": "low"}, None, "claude-opus-5-5-low", "low"),
            ({"model": "agy:Sonnet", "reasoning_effort": "medium"}, None, "claude-sonnet-5-5-medium", "medium"),
            ({"model": "fable"}, None, "claude-sonnet-5-5-high", "high"),
            ({"model": "haiku", "reasoning_effort": "max"}, None, "claude-sonnet-5-5-low", "low"),
            ({"model": "claude-opus-5-5"}, None, "claude-opus-5-5-high", "high"),
            ({"model": "claude-sonnet-5-5-low", "reasoning_effort": "high"}, None, "claude-sonnet-5-5-low", "low"),
            ({"model": "agy:custom"}, None, "custom", None),
            ({}, previous, "claude-opus-5-5-high", "high"),
            ({"reasoning_effort": "low"}, previous, "claude-opus-5-5-low", "low"),
        )
        for args, prior, model, effort in cases:
            with self.subTest(args=args, prior=prior):
                meta = {}
                command = claude_runner.agy_command_args(meta, args, "full_access", previous_settings=prior)
                expected = ["--no-server", "--disable-slash-commands", "--output-format", "stream-json", "--model", model,
                            *(["--effort", effort] if effort else []), "--dangerously-skip-permissions"]
                self.assertEqual(command, expected)
                self.assertEqual((meta["effective_model"], meta["effective_reasoning_effort"]), (model, effort))
        with self.assertRaisesRegex(ValueError, "Antigravity CLI reasoning_effort"):
            claude_runner.agy_command_args({}, {"reasoning_effort": "huge"}, "full_access")
        for mode, value in (("read_only", "plan"), ("approve_for_me", "accept-edits"), ("workspace_write", "accept-edits")):
            command = claude_runner.agy_command_args({}, {}, mode, session_id=CID)
            self.assertEqual(command[-4:], ["--mode", value, "--resume", CID])

    def test_prompt_moves_to_a_file_when_too_large(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "input.txt"
            args = claude_runner.agy_prompt_args("short", path)
            self.assertEqual(args, ["-p", "short" + claude_runner.REPORT_INSTRUCTIONS])
            self.assertFalse(path.exists())
            for prompt in ("界" * 20000, "nul \0"):
                args = claude_runner.agy_prompt_args(prompt, path)
                self.assertEqual(args[:3], ["--add-dir", directory, "-p"])
                self.assertIn(str(path), args[3])
                self.assertEqual(path.read_bytes().decode("utf-8"), prompt + claude_runner.REPORT_INSTRUCTIONS)

    def test_events_track_text_usage_and_errors(self):
        events, meta = claude_runner.AgyEvents(), {}
        feed = lambda event: (events.update(event, meta, 1), events.activities(event, "/w"))[1]
        self.assertEqual(feed({"event": "init", "conversation_id": CID, "init": {"model": AGY_MODEL}}),
                         [("turn", "session cb40098d")])
        self.assertEqual((meta["session_id"], meta["effective_model"], meta["model_source"]),
                         (CID, AGY_MODEL, "runtime_stream"))
        command = {"CommandLine": "git status"}
        self.assertEqual(feed(tool(1, "ACTIVE", "run_command", command)), [("cmd_start", "▶ git status")])
        self.assertEqual(feed(tool(1, "ACTIVE", "run_command", command)), [])
        self.assertEqual(feed(tool(1, "DONE", "run_command", command, output="ok")), [])
        kinds = [feed(tool(index, "ACTIVE", name, {"Path": "/w/a.py"}))[0][0] for index, name in enumerate(
            ("edit_file", "write_file", "multi_replace_file_content", "read_file", "grep_search", "find_by_name",
             "list_dir", "invoke_subagent"), 2)]
        self.assertEqual(kinds, ["file"] * 3 + ["search"] * 4 + ["tool"])
        self.assertEqual(feed(step(20, "ACTIVE", "agent_response", text_delta="All ")), [])
        usage = {"input_tokens": 10, "cache_read_tokens": 4, "output_tokens": 3, "thinking_tokens": 1}
        self.assertEqual(feed(step(20, "DONE", "agent_response", text_delta="done\n", usage=usage)), [("message", "💬 All done")])
        self.assertEqual(events.last_text, "All done")
        self.assertEqual(meta["usage"], {"input_tokens": 10, "cached_input_tokens": 4, "cache_write_input_tokens": 0,
                                         "output_tokens": 3, "reasoning_output_tokens": 1, "total_tokens": 17})
        # The result of a resumed conversation counts the earlier turns too.
        total = {"input_tokens": 1000, "output_tokens": 1000}
        feed({"event": "result", "result": {"status": "SUCCESS", "num_turns": 2, "usage": total}})
        self.assertEqual(meta["usage"]["total_tokens"], 17)
        feed({"event": "result", "result": {"status": "SUCCESS", "num_turns": 1, "usage": total}})
        self.assertEqual(meta["usage"]["total_tokens"], 2000)
        self.assertEqual(events.result_text(), "All done")
        for result, error in (({"status": "SUCCESS"}, None), ({"status": "ERROR", "error": "bad model"}, "bad model"),
                              ({"status": "ERROR", "finished_reason": "MAX_TURNS"}, "MAX_TURNS"), ({}, "Antigravity CLI returned an error")):
            self.assertEqual(events.error({"event": "result", "result": result}), error)
        for event in ({}, {"event": "step_update", "step_update": None}, {"event": "result"}, {"event": "init", "init": 3}):
            claude_runner.AgyEvents().update(event, {}, 1)

    def test_timeline_attaches_results_to_tool_steps(self):
        failing = "Command exited with code 2.\n\nCommand output:\nmissing\n"
        events = [
            tool(1, "ACTIVE", "run_command", {"CommandLine": "ls /x"}),
            tool(2, "ACTIVE", "read_file", {"Path": "/w/a.txt"}),
            tool(1, "DONE", "run_command", {"CommandLine": "ls /x"}, output=failing),
            tool(2, "DONE", "read_file", {"Path": "/w/a.txt"}, output="x" * 5000),
            tool(3, "DONE", "multi_replace_file_content", {"TargetFile": "/w/b.txt"}),
            step(4, "ACTIVE", "agent_response", text_delta="Working"),
            step(4, "DONE", "agent_response", text_delta=" on it"),
            step(5, "DONE", "agent_response", text_delta="```json\n" + json.dumps(REPORT) + "\n```"),
            {"event": "result", "result": {"status": "SUCCESS"}},
            {"event": "result", "result": {"status": "ERROR", "error": "late"}},
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events.jsonl"
            path.write_text("\n".join(map(json.dumps, events)), encoding="utf-8")
            messages = OrderedDict()
            count, total = claude_runner.append_agy_round_stream(messages, path, 3, "/w", {"total_tokens": 5})
        items = list(messages.values())
        self.assertEqual((count, total), (6, 10))
        self.assertEqual([item["kind"] for item in items],
                         ["command", "search", "file_change", "message", "report", "error"])
        command, search, edit, message, report, _ = items
        self.assertEqual((command["status"], command["meta"]["command"], command["meta"]["exit_code"]), ("failed", "ls /x", 2))
        self.assertIn("missing", command["body"])
        self.assertEqual((search["status"], len(search["body"]), search["meta"]["truncated"]), ("completed", 4000, True))
        self.assertEqual(edit["meta"]["files"][0]["path"], "/w/b.txt")
        self.assertEqual((message["body"], report["body"]), ("Working on it", REPORT["summary"]))
        self.assertEqual({item["round"] for item in items}, {3})
        self.assertEqual(len({item["stream_id"] for item in items}), 6)


class SessionDiscoveryTests(StateCase):
    def test_profile_transcripts_are_discovered(self):
        primary = self.home / "projects"
        rows = [{"type": "user", "message": {"content": "hello"}},
                {"type": "assistant", "message": {"model": "claude-fable-5", "content": []}}]
        for root, name in ((primary, "one"), (self.state / "profiles" / "claude_code" / "work" / "projects", "two")):
            self.write(root / "repo" / f"{name}.jsonl", "\n".join(map(json.dumps, rows)))
        with mock.patch.dict(os.environ, {"CYGNUS_CLAUDE_DIR": str(primary),
                                          "ANTIGRAVITY_BRAIN_DIR": str(self.root / "brain")}):
            found = external_sessions.discover_sessions([], {}, state_root=self.state)
            self.assertEqual(set(found), {"claude:one", "claude:two"})
            found = external_sessions.discover_sessions([], {}, state_root=self.state, managed_claude_sessions={"two"})
            self.assertEqual(set(found), {"claude:one"})


MOCK_AGY = f"""#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
sync = Path(os.environ["MOCK_CODEX_SYNC"])
if args == ["login", "--status"]:
    if (sync / "agy-signed-in").exists():
        print("Signed in as agy@example.invalid (Google OAuth).")
        sys.exit(0)
    print("Error: not signed in; run 'agy login' to sign in", file=sys.stderr)
    sys.exit(1)
if args == ["--version"]:
    print("1.6.7")
    sys.exit(0)
if args[:2] == ["-p", "/usage"]:
    print("Claude and GPT models\\t5h\\t64%\\t-")
    sys.exit(0)
prompt = args[args.index("-p") + 1]
with (sync / "agy-calls.jsonl").open("a", encoding="utf-8") as stream:
    stream.write(json.dumps({{"args": args, "prompt": prompt, "home": os.environ["HOME"], "cwd": os.getcwd()}}) + "\\n")
resumed = "--resume" in args

def emit(event, **fields):
    print(json.dumps({{"event": event, **fields}}), flush=True)

def step(index, state, kind, **fields):
    emit("step_update", step_update={{"step_index": index, "state": state, "step_type": kind, **fields}})

emit("init", conversation_id={CID!r}, init={{"model": args[args.index("--model") + 1]}})
if prompt.startswith("deny"):
    emit("result", result={{"conversation_id": {CID!r}, "status": "ERROR", "response": "", "error": "Quota exceeded"}})
    sys.exit(1)
info = {{"name": "run_command", "parameters": {{"CommandLine": "git status"}}}}
step(1, "ACTIVE", "tool", tool_info=info)
step(1, "DONE", "tool", tool_info={{**info, "output": "clean tree"}})
text = "```json\\n" + json.dumps({REPORT!r}) + "\\n```"
usage = {{"input_tokens": 100, "cache_read_tokens": 20, "output_tokens": 30, "thinking_tokens": 5}}
step(2, "ACTIVE", "agent_response", text_delta=text)
step(2, "DONE", "agent_response", text_delta="\\n", usage=usage)
turns = 2 if resumed else 1
emit("result", result={{"conversation_id": {CID!r}, "status": "SUCCESS", "response": text, "num_turns": turns,
                       "usage": {{key: value * turns for key, value in usage.items()}}}})
"""
# Record the account that each Codex task ran on.
MOCK_CODEX = test_server.MOCK_CODEX.replace('session = "01234567', '''with (sync / "codex-homes.log").open("a", encoding="utf-8") as stream:
    stream.write(os.environ.get("CODEX_HOME", "") + "\\n")
session = "01234567''', 1)
MOCK_CODEX = MOCK_CODEX.replace('if args == ["--version"]:', '''key_login = Path(os.environ["CODEX_HOME"]) / "auth.json"
if args == ["login", "--with-api-key"]:
    key = sys.stdin.read().strip()
    with (sync / "api-key-homes.log").open("a", encoding="utf-8") as stream:
        stream.write(os.environ["CODEX_HOME"] + "\\n")
    if not key.startswith("sk-good"):
        print("error: invalid API key " + key, file=sys.stderr)
        sys.exit(1)
    key_login.write_text('{"auth_mode": "apikey"}', encoding="utf-8")
    sys.exit(0)
if args == ["login", "status"] and key_login.is_file():
    print("Logged in using an API key - sk-****", file=sys.stderr)
    sys.exit(0)
if args == ["--version"]:''', 1)


class MultiAccountServerTests(ServerHarness):
    def setUp(self):
        popen = subprocess.Popen

        def start(command, **options):
            self.env["AGY_BIN"] = str(script_executable(self.root / "mock-agy", MOCK_AGY))
            return popen(command, **options)

        with mock.patch.object(test_server, "MOCK_CODEX", MOCK_CODEX), \
                mock.patch.object(test_server.subprocess, "Popen", side_effect=start):
            super().setUp()

    def seed_quota(self, **headroom):
        self.state.mkdir(exist_ok=True)
        telemetry.write_meta(self.quota_cache, quota(**headroom))

    def dispatch(self, task_id, spec="Implement the query", **arguments):
        return self.call("cygnus_dispatch", task_id=task_id, workdir=str(self.root), spec=spec, **arguments)

    def codex_homes(self):
        return (self.sync / "codex-homes.log").read_text(encoding="utf-8").splitlines()

    def agy_calls(self):
        return [json.loads(line) for line in (self.sync / "agy-calls.jsonl").read_text(encoding="utf-8").splitlines()]

    def test_profile_lifecycle_actions(self):
        added = self.call("cygnus_accounts", action="add", provider="codex", label="Team 2")
        self.assertEqual((added["account_id"], added["added"]["label"], added["message"]),
                         ("codex:team-2", "Codex CLI · Team 2", "Added profile codex:team-2. Sign in to activate it."))
        self.assertEqual([item["id"] for item in added["accounts"]["items"]],
                         ["claude_code", "codex", "codex:team-2", "antigravity"])
        self.assertIn("already exists", self.call("cygnus_accounts", action="add", provider="codex",
                                                  account="team-2", error=True)["error"])
        self.seed_quota(codex=10, codex__team_2=1)
        cache = read_json(self.quota_cache)
        cache["providers"][1]["id"] = "codex:team-2"
        telemetry.write_meta(self.quota_cache, cache)

        chosen = self.call("cygnus_accounts", action="set_default", provider="codex:team-2")
        self.assertEqual(chosen["accounts"]["defaults"]["codex"], "codex:team-2")
        self.assertEqual(chosen["quota"]["windows"][0]["remaining_percent"], 1)
        self.assertEqual(read_json(self.quota_cache)["windows"], chosen["quota"]["windows"])

        login = self.call("cygnus_accounts", action="login", provider="codex", account="team-2")
        self.assertEqual((login["launched"], login["provider"], login["account_id"], login["auth_mode"], login["device_code"]),
                         (True, "codex", "codex:team-2", "browser", "TEST-1234"))
        self.assertIn("profiles", login["command"])
        failed = self.call("cygnus_accounts", action="logout", account="codex:team-2")
        self.assertIs(failed["logged_out"], False)

        self.assertIn("cannot be removed", self.call("cygnus_accounts", action="remove", provider="codex", error=True)["error"])
        removed = self.call("cygnus_accounts", action="remove", account="codex:team-2")
        self.assertTrue(removed["removed"])
        self.assertEqual(removed["accounts"]["defaults"]["codex"], "codex")
        self.assertEqual([entry["id"] for entry in removed["quota"]["providers"]], ["codex"])
        self.assertFalse((self.state / "profiles" / "codex" / "team-2").exists())

    def test_api_key_login_connects_the_profile_without_leaking_the_key(self):
        good, bad = "sk-good-FIXTURE-1234567890", "sk-bad-FIXTURE-0987654321"
        self.call("cygnus_accounts", action="add", provider="codex", label="Team 2")
        self.mock_quota.write_text(json.dumps(test_server.DUAL_QUOTA), encoding="utf-8")
        failure = {"error": "Codex rejected the API key or could not complete sign-in."}
        self.assertEqual(self.call("cygnus_accounts", action="login", account="codex:team-2", auth_mode="api_key",
                                   api_key=bad, error=True), failure)
        login = self.call("cygnus_accounts", action="login", provider="codex", account="team-2",
                          auth_mode="api_key", api_key=f" {good}\n")
        self.assertEqual({key: login[key] for key in ("launched", "signed_in", "provider", "account_id", "auth_mode", "message")}, {
            "launched": True, "signed_in": True, "provider": "codex", "account_id": "codex:team-2", "auth_mode": "api_key",
            "message": "API key saved and verified.",
        })
        # The reply already carries the probed account, so Studio shows it as connected at once.
        items = {item["id"]: item for item in login["accounts"]["items"]}
        self.assertEqual([(items[key]["status"], items[key]["auth_method"], items[key]["account_label"])
                          for key in ("codex:team-2", "codex")],
                         [("connected", "api_key", "API Key"), ("connected", "chatgpt", "ChatGPT (pro)")])
        self.assertEqual(login["accounts"], read_json(self.state / "accounts.json"))
        self.assertIn("codex:team-2", [entry["id"] for entry in login["quota"]["providers"]])
        home = str(self.state / "profiles" / "codex" / "team-2")
        self.assertEqual((self.sync / "api-key-homes.log").read_text(encoding="utf-8").splitlines(), [home, home])
        self.assertFalse((self.codex_home / "auth.json").exists())

        for arguments, message in (
            ({"provider": "claude_code", "api_key": good}, "API key sign-in in Studio is only supported for Codex CLI"),
            ({"provider": "codex"}, "api_key must be a non-empty string"),
            ({"provider": "codex", "api_key": "   "}, "api_key must be a non-empty string"),
            ({"provider": "codex", "api_key": 42}, "api_key must be a non-empty string"),
        ):
            self.assertEqual(self.call("cygnus_accounts", action="login", auth_mode="api_key", error=True, **arguments),
                             {"error": message})
        self.assertIn("auth_mode must be", self.call("cygnus_accounts", action="login", provider="codex",
                                                     auth_mode="sms", api_key=good, error=True)["error"])
        # Neither key may reach a reply, the server log, or any file that Cygnus writes.
        self.assertNotIn(good, json.dumps(login))
        leaked = [str(path) for path in self.state.rglob("*") if path.is_file() and not path.is_symlink()
                  and any(key.encode() in path.read_bytes() for key in (good, bad))]
        self.assertEqual(leaked, [])
        log = self.server_log()
        self.assertIn("Tool 'cygnus_accounts' failed", log)
        self.assertNotIn(good, log)
        self.assertNotIn(bad, log)

    def test_codex_fails_over_to_another_account_with_task_context(self):
        self.call("cygnus_accounts", action="add", provider="codex", account="team2")
        profile = str(self.state / "profiles" / "codex" / "team2")
        self.seed_quota(claude_code=5, codex=0, codex__team2=80)
        first = self.dispatch("pool")
        self.assertEqual((first["runner"], first["account_id"]), ("codex", "codex:team2"))
        self.assertIn("[codex:team2]", first["routing_reason"])

        same = self.call("cygnus_resume", task_id="pool", feedback="tighten it")
        self.assertEqual(same["account_id"], "codex:team2")
        self.assertIn("resume", read_json(self.state / "tasks/pool/mock-report-r2.json")["args"])

        self.seed_quota(claude_code=100, codex=60, codex__team2=0)
        moved = self.call("cygnus_resume", task_id="pool", feedback="finish it")
        self.assertEqual((moved["runner"], moved["account_id"], moved["session_id"]), ("codex", "codex", SESSION))
        call = read_json(self.state / "tasks/pool/mock-report-r3.json")
        self.assertNotIn("resume", call["args"])
        for text in ("# Original task\nImplement the query", "# Previous round summary\nHandled tighten it",
                     "# Review feedback\nfinish it"):
            self.assertIn(text, call["prompt"])
        self.assertEqual(self.codex_homes(), [profile, profile, str(self.codex_home)])

        snapshot, _ = self.monitor(task_id="pool", include_detail=True)
        self.assertEqual(snapshot["selected_task"]["account_id"], "codex")
        detail = snapshot["task_detail"]
        self.assertEqual(detail["config"]["account_id"], "codex")
        self.assertEqual([row["account_id"] for row in detail["runtime"]["rounds"]], ["codex:team2", "codex:team2", "codex"])

        explicit = self.call("cygnus_resume", task_id="pool", feedback="again", account="team2")
        self.assertEqual(explicit["account_id"], "codex:team2")
        self.assertNotIn("resume", read_json(self.state / "tasks/pool/mock-report-r4.json")["args"])

    def test_agy_claude_fallback_stream_and_resume(self):
        (self.sync / "agy-signed-in").touch()
        self.seed_quota(claude_code=0, codex=0, agy_claude=64)
        settings = self.state / "settings.json"
        settings.write_text('{"allow_agy_claude_fallback": false}', encoding="utf-8")
        self.assertIn("no remaining quota", self.call("cygnus_dispatch", workdir=str(self.root), spec="x", error=True)["error"])
        settings.unlink()

        first = self.dispatch("hosted", extra_writable_dirs=[str(self.sync)])
        self.assertEqual((first["runner"], first["provider"], first["account_id"], first["account_label"]),
                         ("agy_claude", "claude", "antigravity", "agy@example.invalid"))
        self.assertEqual((first["session_id"], first["effective_model"], first["report"]), (CID, AGY_MODEL, REPORT))
        self.assertEqual(first["usage"]["total_tokens"], 150)
        self.assertEqual(read_json(Path(first["artifacts"]["report_file"])), REPORT)
        second = self.call("cygnus_resume", task_id="hosted", feedback="check " + "界" * 20000,
                           reasoning_effort="low", permission_mode="read_only")
        self.assertEqual((second["runner"], second["effective_model"]), ("agy_claude", "claude-opus-5-5-low"))
        self.assertEqual((second["usage"]["total_tokens"], second["total_usage"]["total_tokens"]), (150, 300))
        one, two = self.agy_calls()
        self.assertEqual(one["cwd"], str(self.root))
        self.assertIn("--dangerously-skip-permissions", one["args"])
        self.assertEqual(one["args"][one["args"].index("--add-dir") + 1], str(self.sync))
        self.assertEqual(two["args"][two["args"].index("--resume") + 1], CID)
        self.assertEqual(two["args"][two["args"].index("--mode") + 1], "plan")
        self.assertIn("input-r2.txt", two["prompt"])

        snapshot, _ = self.monitor(task_id="hosted", include_detail=True)
        self.assertEqual((snapshot["selected_task"]["source_kind"], snapshot["selected_task"]["source_badge"]),
                         ("agy_claude", "AGY Claude"))
        self.assertEqual(snapshot["provider_counts"], {"claude": 1, "codex": 0, "gemini": 0})
        messages = snapshot["task_detail"]["messages"]
        self.assertEqual([item["body"] for item in messages if item["kind"] == "command"], ["clean tree"] * 2)
        self.assertEqual(sum(item["kind"] == "report" for item in messages), 2)

    def test_explicit_agy_provider_uses_the_profile_home_and_reports_errors(self):
        (self.sync / "agy-signed-in").touch()
        self.call("cygnus_accounts", action="add", provider="antigravity", account="backup")
        failure = self.call("cygnus_dispatch", workdir=str(self.root), spec="deny", provider="agy_claude",
                            account="backup", error=True)
        self.assertEqual((failure["account_id"], failure["status"], failure["errors"]),
                         ("antigravity:backup", "failed", ["Quota exceeded"]))
        self.assertEqual(self.agy_calls()[0]["home"], str(self.state / "profiles" / "antigravity" / "backup"))
        self.assertIn("reasoning_effort must be", self.call("cygnus_dispatch", workdir=str(self.root), spec="x",
                                                            provider="agy_claude", reasoning_effort="huge", error=True)["error"])

    def test_running_account_cannot_be_removed(self):
        self.call("cygnus_accounts", action="add", provider="codex", account="team2")
        pending = self.send_tool("cygnus_dispatch", task_id="busy", workdir=str(self.root), spec="slow",
                                 account="codex:team2")
        self.await_meta("busy", lambda meta: meta.get("session_id"))
        error = self.call("cygnus_accounts", action="remove", account="codex:team2", error=True)["error"]
        self.assertIn("is running busy", error)
        self.call("cygnus_cancel", task_id="busy")
        self.assertEqual(self.tool_result(pending)["status"], "cancelled")

    def test_tool_schemas_expose_accounts_and_the_new_runner(self):
        tools = {tool["name"]: tool["inputSchema"]["properties"]
                 for tool in self.receive(self.send("tools/list"))["result"]["tools"]}
        for name in ("cygnus_dispatch", "cygnus_resume"):
            self.assertEqual(tools[name]["provider"]["enum"], ["auto", "claude_code", "codex", "agy_claude"])
            self.assertEqual(tools[name]["account"]["type"], "string")
        properties = tools["cygnus_accounts"]
        self.assertEqual(set(properties), {"action", "provider", "account", "label", "auth_mode", "api_key"})
        self.assertEqual(properties["action"]["enum"],
                         ["status", "refresh", "login", "add", "remove", "set_default", "logout"])
        self.assertEqual(properties["auth_mode"]["enum"], ["browser", "device_auth", "api_key"])
        self.assertEqual(properties["api_key"]["type"], "string")


if __name__ == "__main__":
    unittest.main()
