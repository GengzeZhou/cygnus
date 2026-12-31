"""Route tasks between CLI accounts and adapt the Claude Code and Antigravity print-mode streams."""

import json
import re

import account_onboarding
import external_sessions
import swarm_bridge
import telemetry
from quota_sources import is_number, nonempty_string
from cygnus_platform import WINDOWS, build_env


RUNNERS = {"claude_code": "claude", "codex": "codex", "agy_claude": "claude"}
RUNNER_ACCOUNTS = {"claude_code": "claude_code", "codex": "codex", "agy_claude": "antigravity"}
LOCAL_RUNNERS = ("claude_code", "codex")
ROUTING_FIELDS = ("runner", "provider", "routing_reason", "account_id", "account_label")
CLAUDE_ALIASES = ("fable", "opus", "sonnet", "haiku")
AGY_MODEL = re.compile(r"agy:|claude-(?:opus|sonnet)-5-5", re.I)
AGY_TIER = re.compile(r"-(low|medium|high|xhigh)$")
AGY_CLAUDE_MODEL = re.compile(r"(claude-(?:opus|sonnet)-5-5)(?:-(?:low|medium|high))?")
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


def model_hint(args):
    model = nonempty_string(args.get("model"))
    if model:
        hint = model.lower()
        if AGY_MODEL.match(hint):
            return "agy_claude", f"agy_claude (explicit model={model})"
        if hint in CLAUDE_ALIASES or hint.startswith("claude-"):
            return "claude_code", f"claude_code (explicit model={model})"
        if hint.startswith(("gpt-", "o1", "o3", "o4", "codex")):
            return "codex", f"codex (explicit model={model})"
    return None


def runner_hint(args, inherited=None):
    provider = args.get("provider", "auto")
    if provider not in ("auto", *RUNNERS):
        raise ValueError("provider must be auto, claude_code, codex, or agy_claude")
    if provider != "auto":
        return provider, f"{provider} (explicit provider)"
    if inherited:
        return inherited, f"{inherited} (inherited from previous round)"
    return model_hint(args)


def route_hint(args, inherited=None):
    """Apply a runner hint, letting a model that the inherited runner cannot serve override it."""
    hint = runner_hint(args, inherited)
    if inherited and args.get("provider", "auto") == "auto" and (requested := model_hint(args)):
        # Antigravity also accepts the Claude aliases.
        if requested[0] != inherited and (inherited, requested[0]) != ("agy_claude", "claude_code"):
            return requested
    return hint


def frontend_task(args):
    return any(FRONTEND.search(args.get(key) or "") for key in ("title", "spec", "feedback")
               if isinstance(args.get(key), str))


class LocalQuotaUnavailable(ValueError):
    """No local Claude Code or Codex account can accept an automatic dispatch."""


def runner_items(runner, cached_accounts):
    base = RUNNER_ACCOUNTS[runner]
    return [item for item in (cached_accounts or {}).get("items", []) if isinstance(item, dict)
            and isinstance(item.get("id"), str) and item["id"].partition(":")[0] == base]


def account_label(item):
    return next((label for key in ("account_label", "display_name", "label")
                 if (label := nonempty_string(item.get(key)))), None)


def account_pool(runner, cached_quota, cached_accounts):
    """List a runner's connected accounts with the headroom of their tightest quota window."""
    quota = account_onboarding.quota_entries(cached_quota)
    base = RUNNER_ACCOUNTS[runner]
    default = ((cached_accounts or {}).get("defaults") or {}).get(base, base)
    pool = []
    for item in runner_items(runner, cached_accounts):
        if not (item.get("binary_path") or item.get("installed")) or item.get("logged_in") is False:
            continue
        windows = quota.get(runner + item["id"][len(base):], {}).get("windows") or []
        values = [window.get("remaining_percent") for window in windows if isinstance(window, dict)]
        minimum = min((value for value in values if is_number(value)), default=None)
        pool.append({"account_id": item["id"], "account_label": account_label(item), "known": minimum is not None,
                     "headroom": 50.0 if minimum is None else max(0, min(100, minimum)),
                     "is_default": bool(item.get("is_default", item["id"] == default))})
    return pool


def best_account(pool):
    """Prefer the most headroom, or the default account when it is within five points."""
    if not pool:
        return None
    best = max(pool, key=lambda item: item["headroom"])
    preferred = next((item for item in pool if item["is_default"]), best)
    if best["headroom"] - preferred["headroom"] < 5 and (preferred["headroom"] > 0 or best["headroom"] <= 0):
        return preferred
    return best


def make_route(runner, reason, account_id, label=None):
    if not account_onboarding.is_primary(account_id):
        reason = reason.replace(runner, f"{runner} [{account_id}]", 1)
    return {"runner": runner, "provider": RUNNERS[runner], "routing_reason": reason,
            "account_id": account_id, "account_label": label}


def select_account(runner, reason, cached_quota, cached_accounts):
    """Choose an account for a fixed runner. An explicit choice stays allowed without quota."""
    if best := best_account(account_pool(runner, cached_quota, cached_accounts)):
        return make_route(runner, reason, best["account_id"], best["account_label"])
    base = RUNNER_ACCOUNTS[runner]
    account_id = ((cached_accounts or {}).get("defaults") or {}).get(base, base)
    item = next((item for item in runner_items(runner, cached_accounts) if item["id"] == account_id), {})
    return make_route(runner, reason, account_id, account_label(item))


def explicit_account_route(args, account, cached_accounts, inherited):
    """Resolve an account ID or profile slug, using the provider or model to settle a shared slug."""
    if not isinstance(account, str):
        raise ValueError("account must be a string")
    account = account.strip().lower().removesuffix(":default")
    provider = args.get("provider", "auto")
    hint = runner_hint(args) or ((inherited, "") if inherited else None)
    items = {item["id"]: item for runner in RUNNERS for item in runner_items(runner, cached_accounts)}
    if ":" in account or account in account_onboarding.ACCOUNT_IDS:
        account_onboarding.split_account_id(account)
        candidates = [account]
    elif provider != "auto" or account == "default":
        if not hint:
            raise ValueError("account 'default' requires a provider")
        base = RUNNER_ACCOUNTS[hint[0]]
        candidates = [base if account == "default" else f"{base}:{account}"]
    else:
        candidates = [account_id for account_id in items if account_id.partition(":")[2] == account]
        if len(candidates) > 1 and hint:
            base = RUNNER_ACCOUNTS[hint[0]]
            candidates = [item for item in candidates if item.partition(":")[0] == base] or candidates
        if len(candidates) > 1:
            raise ValueError(f"account '{account}' is ambiguous. Use one of: {', '.join(candidates)}")
    if not candidates or (items and candidates[0] not in items):
        raise ValueError(f"Unknown account '{account}'. Check cygnus_accounts for the configured profiles.")
    account_id, = candidates
    runner = next(name for name, base in RUNNER_ACCOUNTS.items() if base == account_id.partition(":")[0])
    if provider != "auto" and provider != runner:
        raise ValueError(f"account '{account_id}' cannot run provider {provider}")
    return make_route(runner, f"{runner} (explicit account)", account_id, account_label(items.get(account_id, {})))


def inherited_route(runner, reason, account_id, cached_quota, cached_accounts):
    """Keep the previous account unless its quota is known to be exhausted and another has headroom."""
    account_id = account_id or RUNNER_ACCOUNTS[runner]
    items = {item["id"]: item for item in runner_items(runner, cached_accounts)}
    pool = account_pool(runner, cached_quota, cached_accounts)
    current = next((item for item in pool if item["account_id"] == account_id), None)
    if items and (current is None or (current["known"] and current["headroom"] <= 0)):
        others = [item for item in pool if item["account_id"] != account_id and item["headroom"] > 0]
        if others:
            best = max(others, key=lambda item: (item["headroom"], item["is_default"]))
            cause = "no quota left" if current else "is signed out" if account_id in items else "was removed"
            return make_route(runner, f"{runner} (inherited runner, moved from {account_id}: {cause}, "
                                      f"{best['headroom']:g}% quota left on {best['account_id']})",
                              best["account_id"], best["account_label"])
        if account_id not in items:
            return select_account(runner, reason, cached_quota, cached_accounts)
    return make_route(runner, reason, account_id, account_label(items.get(account_id, {})))


def automatic_route(args, cached_quota, cached_accounts, allow_agy_fallback):
    local = {runner: best for runner in LOCAL_RUNNERS
             if (best := best_account(account_pool(runner, cached_quota, cached_accounts)))}
    headroom = {runner: best["headroom"] for runner, best in local.items()}

    def route(runner, detail):
        return make_route(runner, f"{runner} ({detail})", local[runner]["account_id"], local[runner]["account_label"])

    def estimate(accounts):
        return "" if all(item["known"] for item in accounts) else ", missing quota treated as 50%"

    if not any(value > 0 for value in headroom.values()):
        if allow_agy_fallback:
            hosted = best_account(account_pool("agy_claude", cached_quota, cached_accounts))
            if hosted and hosted["headroom"] > 0:
                return make_route("agy_claude", f"agy_claude (fallback, no local Claude Code or Codex quota left, "
                                  f"{hosted['headroom']:g}% AGY 3P quota left{estimate([hosted])})",
                                  hosted["account_id"], hosted["account_label"])
        if not headroom:
            raise LocalQuotaUnavailable("No connected local Claude Code or Codex CLI. "
                                        "Check cygnus_accounts to connect a subscription.")
        raise LocalQuotaUnavailable("Connected local CLI subscriptions have no remaining quota. "
                                    "Refresh cygnus_accounts for current limits and reset times.")

    note = estimate(local.values())
    best = max(headroom, key=headroom.get)
    if len(headroom) == 1:
        return route(best, f"only connected local CLI, {headroom[best]:g}% quota headroom{note}")

    claude, codex = headroom["claude_code"], headroom["codex"]
    other = "codex" if best == "claude_code" else "claude_code"
    if abs(claude - codex) >= 5 or headroom[other] == 0:
        return route(best, f"{headroom[best]:g}% quota left vs {other} {headroom[other]:g}%{note}")

    frontend = frontend_task(args)
    domain = "frontend task" if frontend else "default for general tasks"
    return route("claude_code" if frontend else "codex",
                 f"{domain}, quota gap below 5 points, Claude {claude:g}%, Codex {codex:g}%{note}")


def resolve_dispatch_route(args, cached_quota, cached_accounts, *, inherited=None, inherited_account=None,
                           allow_agy_fallback=True):
    """Choose the runner and account for a round.

    Precedence is an explicit account, the previous round, an explicit provider or model, then quota.
    """
    hint = route_hint(args, inherited)
    account = args.get("account")
    if account is not None and account != "":
        return explicit_account_route(args, account, cached_accounts, inherited)
    if not hint:
        return automatic_route(args, cached_quota, cached_accounts, allow_agy_fallback)
    runner, reason = hint
    if inherited == runner and args.get("provider", "auto") == "auto":
        return inherited_route(runner, reason, inherited_account, cached_quota, cached_accounts)
    return select_account(runner, reason, cached_quota, cached_accounts)


def resolve_dispatch_runner(args, cached_quota, cached_accounts, *, allow_agy_fallback=False):
    route = resolve_dispatch_route(args, cached_quota, cached_accounts, allow_agy_fallback=allow_agy_fallback)
    return route["runner"], route["routing_reason"]


def command_and_env(runner="claude_code", account_id=None, state_root=None):
    env = build_env()
    base = RUNNER_ACCOUNTS[runner]
    binary = account_onboarding.find_account_binary(base, env)
    if not binary:
        raise RuntimeError("agy executable not found. Set AGY_BIN or add the Antigravity CLI to PATH."
                           if runner == "agy_claude" else
                           "claude executable not found. Set CLAUDE_BIN or add Claude Code to PATH.")
    env = account_onboarding.account_env(account_id or base, state_root=state_root, base_env=env)
    # Preserve PATH and any caller-supplied DEVELOPER_DIR. Git works through the host environment.
    return binary, env


def effort_override(args, name="Claude Code"):
    effort = nonempty_string(args.get("reasoning_effort"))
    if effort and effort not in EFFORTS:
        raise ValueError(f"{name} reasoning_effort must be one of: {', '.join(EFFORTS)}")
    return effort


def command_args(meta, args, mode, *, session_id=None, previous_settings=None, frontend_default=False,
                 state_root=None):
    command = ["-p", "--output-format", "stream-json", "--verbose", "--strict-mcp-config",
               "--mcp-config", '{"mcpServers":{}}']
    config_dir = account_onboarding.config_home(meta.get("account_id") or "claude_code", build_env(), state_root)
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


def agy_model(args, previous_settings=None):
    """Resolve the Antigravity model with an effort it accepts.

    The CLI rejects an effort that differs from the model's tier suffix, and its Claude tiers stop at high.
    """
    requested = effort_override(args, "Antigravity CLI")
    previous = previous_settings or {}
    effort = requested or nonempty_string(previous.get("reasoning_effort"))
    tier = effort if effort in ("low", "medium") else "high"
    model = nonempty_string(args.get("model"))
    if model and model.lower().startswith("agy:"):
        model = nonempty_string(model[4:])
    if model:
        source, alias = "override", model.lower()
        if alias in CLAUDE_ALIASES:
            model = {"opus": f"claude-opus-5-5-{tier}", "haiku": "claude-sonnet-5-5-low"}.get(
                alias, f"claude-sonnet-5-5-{tier}")
        elif match := AGY_CLAUDE_MODEL.fullmatch(alias):
            model = alias if alias != match[1] else f"{alias}-{tier}"
    elif model := nonempty_string(previous.get("model")):
        source = "previous_round"
        if requested and (match := AGY_CLAUDE_MODEL.fullmatch(model)):
            model = f"{match[1]}-{tier}"
    else:
        source, model = "runner_default", f"claude-opus-5-5-{tier}"
    suffix = AGY_TIER.search(model)
    return model, source, suffix[1] if suffix else requested


def agy_command_args(meta, args, mode, *, session_id=None, previous_settings=None):
    model, model_source, effort = agy_model(args, previous_settings)
    override = nonempty_string(args.get("reasoning_effort"))
    effort_source = ("override" if override else
                     "previous_round" if nonempty_string((previous_settings or {}).get("reasoning_effort")) else
                     "runner_default")
    meta.update(model=nonempty_string(args.get("model")), effective_model=model, model_source=model_source,
                config_model=None, reasoning_effort=override, effective_reasoning_effort=effort,
                reasoning_effort_source=effort_source, config_reasoning_effort=None)
    command = ["--no-server", "--disable-slash-commands", "--output-format", "stream-json", "--model", model]
    if effort:
        command.extend(("--effort", effort))
    if mode == "full_access":
        command.append("--dangerously-skip-permissions")
    else:
        command.extend(("--mode", "plan" if mode == "read_only" else "accept-edits"))
    if session_id:
        command.extend(("--resume", session_id))
    return command


def agy_prompt_args(prompt, stdin_path, *, force_file=False):
    """Pass the prompt as an argument, or point to a file when it exceeds the command line limit."""
    prompt += REPORT_INSTRUCTIONS
    data = prompt.encode("utf-8")
    if not force_file and len(data) <= (10 * 1024 if WINDOWS else 48 * 1024) and "\0" not in prompt:
        return ["-p", prompt]
    stdin_path.write_bytes(data)
    return ["--add-dir", str(stdin_path.parent), "-p",
            f"Read and execute the complete specification in {stdin_path}. "
            "End your final response with the required fenced json report block."]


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
    name = "Claude Code"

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


    def activities(self, event, workdir):
        return list(activities(event, workdir))

    def error(self, event):
        return result_error(event) if event.get("type") == "result" else None

    def result_text(self):
        return nonempty_string(self.result.get("result")) or self.last_text


AGY_EDIT_TOOLS = ("edit_file", "write_file", "multi_replace_file_content")
AGY_SEARCH_TOOLS = ("read_file", "grep_search", "find_by_name", "list_dir")


def agy_step(event):
    step = event.get("step_update") if event.get("event") == "step_update" else None
    return step if isinstance(step, dict) else {}


def agy_result(event):
    result = event.get("result") if event.get("event") == "result" else None
    return result if isinstance(result, dict) else {}


def agy_result_error(result):
    if result.get("status") == "SUCCESS":
        return None
    return (nonempty_string(result.get("error")) or nonempty_string(result.get("finished_reason"))
            or nonempty_string(result.get("status")) or "Antigravity CLI returned an error")


def agy_usage(usage):
    count = external_sessions.token_count
    fresh, cached, output = (count(usage.get(key)) for key in ("input_tokens", "cache_read_tokens", "output_tokens"))
    return {"input_tokens": fresh, "cached_input_tokens": cached, "cache_write_input_tokens": 0,
            "output_tokens": output, "reasoning_output_tokens": count(usage.get("thinking_tokens")),
            "total_tokens": fresh + cached + output}


def agy_tool(step, workdir, created_at=None):
    """Project a tool step with the conventions used for native Antigravity transcripts."""
    info = swarm_bridge.as_object(step.get("tool_info"))
    name = nonempty_string(info.get("name")) or nonempty_string(step.get("tool_name")) or ""
    parameters = swarm_bridge.as_object(info.get("parameters"))
    output = external_sessions.text_content(info.get("output"))
    error = nonempty_string(info.get("error")) or nonempty_string(step.get("error"))
    state = step.get("state")
    failed = bool(error) or state in ("ERROR", "FAILED", "CANCELED", "CANCELLED")
    status = "FAILED" if failed else "DONE" if state == "DONE" else "RUNNING"
    call = {"name": "edit_file" if name in AGY_EDIT_TOOLS and name != "write_file" else name, "args": parameters}
    row = {"step_index": swarm_bridge.integer(step.get("step_index")), "created_at": created_at}
    item = swarm_bridge.tool_activity(call, row, {"status": status, "content": output or error}, workdir, "tool")
    if name in AGY_SEARCH_TOOLS:
        query = next((value for key in ("Path", "Query", "Pattern", "DirectoryPath", "AbsolutePath", "SearchPath")
                      if (value := nonempty_string(parameters.get(key)))), "")
        item.update(kind="search", title=swarm_bridge.compact(f"{item['title']} {query}", 240))
    if item["kind"] != "command":
        item["body"] = output or error or ""
    if len(item["body"]) > 4000:
        item["body"] = item["body"][:4000]
        item["meta"]["output_truncated" if item["kind"] == "command" else "truncated"] = True
    return item


def agy_activities(event, workdir, text=""):
    """Yield live activity for an event. The text argument holds a finished response."""
    if event.get("event") == "init":
        yield "turn", f"session {str(event.get('conversation_id') or '')[:8]}"
    step = agy_step(event)
    if step.get("step_type") == "tool" and step.get("state") == "ACTIVE":
        item = agy_tool(step, workdir)
        if item["kind"] == "command":
            yield "cmd_start", f"▶ {item['meta']['command'] or item['title']}"
        elif item["kind"] == "file_change":
            files = item["meta"].get("files")
            yield "file", f"✎ {files[0]['path'] if files else item['title']}"
        elif item["kind"] == "search":
            yield "search", f"🔎 {item['title']}"
        else:
            yield "tool", f"⚙ {item['title']}"
    elif step.get("step_type") == "agent_response" and step.get("state") == "DONE" and text:
        yield "message", f"💬 {text}"


class AgyEvents:
    name = "Antigravity CLI"

    def __init__(self):
        self.result = None
        self.last_text = ""
        self.texts = {}
        self.active_tools = set()
        self.usage_by_step = {}

    def update(self, event, meta, event_number):
        kind = event.get("event")
        if kind == "init":
            if session := nonempty_string(event.get("conversation_id")):
                meta["session_id"] = session
            if model := nonempty_string(swarm_bridge.as_object(event.get("init")).get("model")):
                meta.update(effective_model=model, model_source="runtime_stream")
            return True
        if kind == "result":
            result = self.result = agy_result(event)
            if session := nonempty_string(result.get("conversation_id")):
                meta["session_id"] = session
            # A resumed conversation reports the total of every turn, so count this round's steps instead.
            resumed = swarm_bridge.integer(result.get("num_turns")) > 1 and self.usage_by_step
            if isinstance(result.get("usage"), dict) and not resumed:
                meta["usage"] = agy_usage(result["usage"])
            return True
        step = agy_step(event)
        index, done = step.get("step_index"), step.get("state") == "DONE"
        if not isinstance(index, (int, str)):
            index = event_number
        if done and isinstance(step.get("usage"), dict):
            self.usage_by_step[index] = agy_usage(step["usage"])
            meta["usage"] = telemetry.sum_usage({"usage": usage} for usage in self.usage_by_step.values())
        if step.get("step_type") == "agent_response":
            self.texts[index] = self.texts.get(index, "") + external_sessions.text_content(step.get("text_delta"))
            if done and (text := self.texts[index].strip()):
                self.last_text = text
        return done

    def activities(self, event, workdir):
        step = agy_step(event)
        index = step.get("step_index")
        if step.get("step_type") == "tool" and step.get("state") == "ACTIVE":
            # A tool can report progress several times while it runs.
            if index in self.active_tools:
                return []
            self.active_tools.add(index)
        return list(agy_activities(event, workdir, self.texts.get(index, "").strip()))

    def error(self, event):
        return agy_result_error(agy_result(event)) if event.get("event") == "result" else None

    def result_text(self):
        return nonempty_string(self.result.get("response")) or self.last_text


STREAM_ADAPTERS = {"claude_code": ClaudeEvents, "agy_claude": AgyEvents}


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


def append_agy_round_stream(messages, path, number, workdir, usage):
    """Project Antigravity events into the live session timeline and attach tool results."""
    texts, emitted = {}, set()
    event_count = item_count = 0

    def add(position, item):
        nonlocal item_count
        key = (number, position)
        if key in messages:
            messages[key].update(item, round=number, stream_id=messages[key]["stream_id"], ts=messages[key]["ts"])
            return
        if position in emitted:
            return  # Completion of an item outside the retained window.
        emitted.add(position)
        item.update(round=number, stream_id=f"{number}-{position}")
        messages[key] = item
        item_count += 1
        if len(messages) > 250:
            messages.popitem(last=False)

    for event_count, event in enumerate(telemetry.jsonl(path), 1):
        created_at = event.get("timestamp")
        step = agy_step(event)
        index = step.get("step_index")
        if not isinstance(index, (int, str)):
            index = f"event-{event_count}"
        row = {"step_index": event_count, "created_at": created_at}
        if step.get("step_type") == "tool":
            add(f"step-{index}", agy_tool(step, workdir, created_at))
        elif step.get("step_type") == "agent_response":
            texts[index] = texts.get(index, "") + external_sessions.text_content(step.get("text_delta"))
            body = texts[index].strip()
            if step.get("state") == "DONE" and body:
                if report := parse_report(body):
                    item = swarm_bridge.stream_item(row, "text", "report", "Final Report", report["summary"], meta=report)
                else:
                    item = swarm_bridge.stream_item(row, "text", "message", "Assistant", body)
                add(f"step-{index}", item)
        elif event.get("event") == "result":
            if error := agy_result_error(agy_result(event)):
                add("result", swarm_bridge.stream_item(row, "result", "error", "Error", error, "failed"))
            else:
                details = {"usage": usage} if usage is not None else {}
                add("result", swarm_bridge.stream_item(row, "result", "turn_status", "Turn completed", "", meta=details))
    return item_count, event_count
