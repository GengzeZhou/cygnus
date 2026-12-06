"""Route local CLI tasks and adapt Claude Code's print-mode stream."""

import json
import os
import re
from pathlib import Path

import account_onboarding
import external_sessions
import swarm_bridge
import telemetry
from quota_sources import is_number, nonempty_string
from cygnus_platform import WINDOWS, build_env


RUNNERS = {"claude_code": "claude", "codex": "codex"}
ROUTING_FIELDS = ("runner", "provider", "routing_reason")
FRONTEND = re.compile(r"(?<![a-z0-9])(?:front[ -]?end|ui|css|html|layout|design|svg)(?![a-z0-9])", re.I)
EFFORTS = ("low", "medium", "high", "xhigh", "max")
REPORT_INSTRUCTIONS = (
    "\n\nEnd your final response with a fenced `json` block containing exactly these fields: "
    '`status` ("completed", "partial", "blocked", or "failed"), `summary` (string), '
    "`files_changed` and `commands_run` (arrays of strings), `tests_summary` (string), "
    "and `open_issues` (array of strings).\n"
)
REPORT_BLOCK = re.compile(r"^[ \t]*```json[ \t]*\r?\n(.*?)^[ \t]*```[ \t]*\r?$", re.M | re.S | re.I)


def recorded_runner(meta):
    runner = meta.get("runner")
    if isinstance(runner, str) and runner in RUNNERS:
        return runner
    return "claude_code" if meta.get("provider") in ("claude", "claude_code") else "codex"


def runner_hint(args, inherited=None):
    provider = args.get("provider", "auto")
    if provider not in ("auto", *RUNNERS):
        raise ValueError("provider must be auto, claude_code, or codex")
    if provider != "auto":
        return provider, f"{provider} (explicit provider)"
    if inherited:
        return inherited, f"{inherited} (inherited from previous round)"
    model = nonempty_string(args.get("model"))
    if model:
        hint = model.lower()
        if hint in ("fable", "opus", "sonnet", "haiku") or hint.startswith("claude-"):
            return "claude_code", f"claude_code (explicit model={model})"
        if hint.startswith(("gpt-", "o1", "o3", "o4", "codex")):
            return "codex", f"codex (explicit model={model})"
    return None


def frontend_task(args):
    return any(FRONTEND.search(args.get(key) or "") for key in ("title", "spec", "feedback")
               if isinstance(args.get(key), str))


def resolve_dispatch_runner(args, cached_quota, cached_accounts):
    if hint := runner_hint(args):
        return hint

    quota = account_onboarding.quota_entries(cached_quota)
    accounts = {item["id"]: item for item in (cached_accounts or {}).get("items", [])
                if isinstance(item, dict) and item.get("id") in ("claude_code", "codex")}
    headroom = {}
    unknown = set()
    for runner, account in accounts.items():
        if not (account.get("binary_path") or account.get("installed")) or account.get("logged_in") is False:
            continue
        windows = quota.get(runner, {}).get("windows") or []
        values = [window.get("remaining_percent") for window in windows if isinstance(window, dict)]
        minimum = min((value for value in values if is_number(value)), default=None)
        if minimum is None:
            unknown.add(runner)
        headroom[runner] = 50.0 if minimum is None else max(0, min(100, minimum))

    if not headroom:
        raise ValueError("No connected local Claude Code or Codex CLI. Check cygnus_accounts to connect a subscription.")
    best = max(headroom, key=headroom.get)
    if headroom[best] <= 0:
        raise ValueError("Connected local CLI subscriptions have no remaining quota. "
                         "Refresh cygnus_accounts for current limits and reset times.")
    estimate = ", missing quota treated as 50%" if unknown else ""
    if len(headroom) == 1:
        return best, f"{best} (only connected local CLI, {headroom[best]:g}% quota headroom{estimate})"

    claude, codex = headroom["claude_code"], headroom["codex"]
    other = "codex" if best == "claude_code" else "claude_code"
    if abs(claude - codex) >= 5 or headroom[other] == 0:
        return best, f"{best} ({headroom[best]:g}% quota left vs {other} {headroom[other]:g}%{estimate})"

    frontend = frontend_task(args)
    runner = "claude_code" if frontend else "codex"
    domain = "frontend task" if frontend else "default for general tasks"
    return runner, f"{runner} ({domain}, quota gap below 5 points, Claude {claude:g}%, Codex {codex:g}%{estimate})"


def command_and_env():
    env = build_env()
    binary = account_onboarding.find_account_binary("claude_code", env)
    if not binary:
        raise RuntimeError("claude executable not found. Set CLAUDE_BIN or add Claude Code to PATH.")
    env.pop("CLAUDECODE", None)
    env.pop("CLAUDE_CODE_ENTRYPOINT", None)
    # Preserve PATH and any caller-supplied DEVELOPER_DIR. Git works through the host environment.
    return binary, env


def effort_override(args):
    effort = nonempty_string(args.get("reasoning_effort"))
    if effort and effort not in EFFORTS:
        raise ValueError(f"Claude Code reasoning_effort must be one of: {', '.join(EFFORTS)}")
    return effort


def command_args(meta, args, mode, *, session_id=None, previous_settings=None, frontend_default=False):
    command = ["-p", "--output-format", "stream-json", "--verbose", "--strict-mcp-config",
               "--mcp-config", '{"mcpServers":{}}']
    config_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()
    try:
        settings = telemetry.read_meta(config_dir / "settings.json") or {}
    except OSError:
        settings = {}
    for field, setting, flag, default in (("model", "model", "--model", "fable"),
                                          ("reasoning_effort", "effortLevel", "--effort", "high")):
        configured = nonempty_string(settings.get(setting))
        override = nonempty_string(args.get(field)) if field == "model" else effort_override(args)
        previous = nonempty_string((previous_settings or {}).get(field))
        if field == "reasoning_effort":
            configured = configured if configured in EFFORTS else None
        value = override or previous or (None if frontend_default else configured) or default
        source = ("override" if override else "previous_round" if previous else
                  "user_config" if configured and not frontend_default else "runner_default")
        meta.update({field: override, f"effective_{field}": value,
                     f"{field}_source": source, f"config_{field}": configured})
        command.extend((flag, value))

    if mode == "full_access":
        command.append("--dangerously-skip-permissions")
    else:
        command.extend(("--permission-mode", "plan" if mode == "read_only" else "acceptEdits"))
    if session_id:
        command.extend(("--resume", session_id))
    return command


def prompt_input(prompt, stdin_path, *, force_stdin=False):
    prompt += REPORT_INSTRUCTIONS
    data = prompt.encode("utf-8")
    # Windows has a shorter command line limit that includes argument quoting.
    if force_stdin or len(data) > (12 * 1024 if WINDOWS else 64 * 1024) or "\0" in prompt:
        stdin_path.write_bytes(data)
        return [], stdin_path
    return ["--", prompt], None


def message_blocks(event):
    message = event.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []


def activities(event, workdir):
    kind = event.get("type")
    if kind == "system" and event.get("subtype") == "init":
        yield "turn", f"session {str(event.get('session_id') or '')[:8]}"
    if kind != "assistant":
        return
    for index, block in enumerate(message_blocks(event)):
        block_type = block.get("type")
        if block_type == "tool_use":
            step = {"step_index": 0, "created_at": None}
            item = external_sessions.claude_tool(block, step, index, workdir)
            if item["kind"] == "command":
                yield "cmd_start", f"▶ {item['meta']['command'] or item['title']}"
            elif item["kind"] == "file_change":
                yield "file", f"✎ {item['title']}"
            elif item["kind"] == "search":
                yield "search", f"🔎 {item['title']}"
            else:
                yield "tool", f"⚙ {item['title']}"
        elif block_type == "text" and isinstance(block.get("text"), str):
            yield "message", f"💬 {block['text']}"
        elif block_type == "thinking":
            yield "thinking", "💭 reasoning..."


def result_error(event):
    subtype = nonempty_string(event.get("subtype"))
    if event.get("is_error") or (subtype and subtype != "success"):
        errors = event.get("errors")
        detail = "; ".join(error for error in errors if isinstance(error, str)) if isinstance(errors, list) else ""
        return nonempty_string(event.get("result")) or detail or subtype or "Claude Code returned an error"
    return None


class ClaudeEvents:
    def __init__(self):
        self.result = None
        self.last_text = ""
        self.usage_by_message = {}
        self.total_usage = dict.fromkeys(telemetry.TOKEN_FIELDS, 0)

    def update(self, event, meta, event_number):
        kind = event.get("type")
        if kind == "result" or (kind == "system" and event.get("subtype") == "init"):
            if session := nonempty_string(event.get("session_id")):
                meta["session_id"] = session
            if kind == "result":
                self.result = event
                usage = event.get("usage")
                if not self.usage_by_message and isinstance(usage, dict):
                    meta["usage"] = external_sessions.claude_usage(usage)
                return True
            message = event
        elif kind == "assistant" and isinstance(event.get("message"), dict):
            message = event["message"]
            if isinstance(message.get("usage"), dict):
                key = nonempty_string(message.get("id") or event.get("uuid")) or event_number
                usage = external_sessions.claude_usage(message["usage"])
                previous = self.usage_by_message.get(key, {})
                self.usage_by_message[key] = usage
                for field, value in usage.items():
                    self.total_usage[field] += value - previous.get(field, 0)
                meta["usage"] = self.total_usage.copy()
            if text := external_sessions.text_content(message.get("content")).strip():
                self.last_text = text
        elif kind == "user":
            return any(block.get("type") == "tool_result" for block in message_blocks(event))
        else:
            return False

        model = nonempty_string(message.get("model"))
        if model and model != "<synthetic>" and not event.get("parent_tool_use_id"):
            meta.update(effective_model=model, model_source="runtime_stream")
        return True


def parse_report(text):
    blocks = [match[1] for match in REPORT_BLOCK.finditer(text)]
    for candidate in reversed([text, *blocks]):
        try:
            report = json.loads(candidate)
        except ValueError:
            continue
        if not isinstance(report, dict) or report.keys() != {
            "status", "summary", "files_changed", "commands_run", "tests_summary", "open_issues",
        }:
            continue
        if (report["status"] in ("completed", "partial", "blocked", "failed")
                and all(isinstance(report[key], str) for key in ("summary", "tests_summary"))
                and all(isinstance(report[key], list) and all(isinstance(item, str) for item in report[key])
                        for key in ("files_changed", "commands_run", "open_issues"))):
            return report
    return None


def append_round_stream(messages, path, number, workdir, usage):
    """Project Claude events into the live session timeline and attach tool results."""
    tools, seen_text = {}, set()
    event_count = item_count = 0

    def add(index, item):
        nonlocal item_count
        key = (number, event_count, index)
        item.update(round=number, stream_id=f"{number}-{event_count}-{index}")
        messages[key] = item
        item_count += 1
        if len(messages) > 250:
            messages.popitem(last=False)
        return key

    for event_count, event in enumerate(telemetry.jsonl(path), 1):
        kind = event.get("type")
        step = {"step_index": event_count, "created_at": event.get("timestamp")}
        for index, block in enumerate(message_blocks(event)):
            block_type = block.get("type")
            if kind == "assistant" and block_type == "tool_use":
                tool_id = nonempty_string(block.get("id"))
                if tool_id not in tools:
                    key = add(index, external_sessions.claude_tool(block, step, index, workdir))
                    if tool_id:
                        tools[tool_id] = key
            elif kind == "assistant" and block_type in ("thinking", "text"):
                body = nonempty_string(block.get(block_type))
                if not body:
                    continue
                message_id = nonempty_string(event["message"].get("id")) or event_count
                key = (message_id, block_type, hash(body))
                if key in seen_text:
                    continue
                seen_text.add(key)
                if block_type == "thinking":
                    item = swarm_bridge.stream_item(step, index, "reasoning", "Reasoning", body)
                elif report := parse_report(body):
                    item = swarm_bridge.stream_item(step, index, "report", "Final Report", report["summary"], meta=report)
                else:
                    item = swarm_bridge.stream_item(step, index, "message", "Assistant", body)
                add(index, item)
            elif kind == "user" and block_type == "tool_result":
                tool_id = nonempty_string(block.get("tool_use_id"))
                if item := messages.get(tools.get(tool_id)):
                    output = external_sessions.text_content(block.get("content"))
                    item.update(body=output[:4000], status="failed" if block.get("is_error") else "completed")
                    if len(output) > 4000:
                        item["meta"]["output_truncated" if item["kind"] == "command" else "truncated"] = True
        if kind == "result":
            if error := result_error(event):
                add(0, swarm_bridge.stream_item(step, 0, "error", "Error", error, "failed"))
            else:
                details = {"usage": usage} if usage is not None else {}
                add(0, swarm_bridge.stream_item(step, 0, "turn_status", "Turn completed", "", meta=details))
    return item_count, event_count
