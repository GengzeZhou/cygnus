"""Project local Claude Code and Antigravity transcripts into monitor sessions."""

from collections import deque
from functools import lru_cache
from itertools import chain
import os
from pathlib import Path, PureWindowsPath
import re
import time

import swarm_bridge as bridge
import telemetry


SLUG = re.compile(r"[A-Za-z0-9._-]+")
LOCAL_WRAPPER = re.compile(
    r"<(local-command-[\w-]+|command-name|command-message|command-args)\b[^>]*>.*?</\1\s*>", re.S
)
XML_TAG = re.compile(r"</?[A-Za-z][\w:-]*(?:\s+[^<>]*)?/?>")
SEARCH_TOOLS = {"Read", "Grep", "Glob", "WebSearch"}


def claude_projects_root():
    override = os.environ.get("CYGNUS_CLAUDE_DIR")
    return Path(override).expanduser() if override is not None else Path.home() / ".claude" / "projects"


def safe_slug(value):
    return isinstance(value, str) and bool(SLUG.fullmatch(value)) and value not in (".", "..")


def matching_paths(root, pattern):
    try:
        return sorted(root.glob(pattern))
    except OSError:
        return []


def text_content(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(bridge.string(block.get("text")) for raw in content if
                         (block := bridge.as_object(raw)).get("type") == "text")
    return ""


def token_count(value):
    try:
        return max(0, int(value or 0))
    except (ValueError, TypeError, OverflowError):
        return 0


def claude_usage(usage):
    created = token_count(usage.get("cache_creation_input_tokens", usage.get("cache_write_input_tokens")))
    written = token_count(usage.get("cache_write_input_tokens", created))
    fresh = token_count(usage.get("input_tokens")) + created
    cached = token_count(usage.get("cache_read_input_tokens"))
    output = token_count(usage.get("output_tokens"))
    details = bridge.as_object(usage.get("output_tokens_details"))
    return {"input_tokens": fresh, "cached_input_tokens": cached, "cache_write_input_tokens": written,
            "output_tokens": output,
            "reasoning_output_tokens": token_count(usage.get("thinking_tokens", details.get("thinking_tokens"))),
            "total_tokens": fresh + cached + output}


def claude_tool(block, step, suffix, workspace):
    name = bridge.string(block.get("name"))
    args = bridge.as_object(block.get("input"))
    kind, title, meta = "tool", name or "Tool call", {}
    if name == "Bash":
        command = bridge.string(args.get("command"))
        kind, title = "command", bridge.string(args.get("description")) or bridge.compact(command) or "Run command"
        meta = {"command": command[:16000]}
    elif name in {"Write", "Edit", "MultiEdit"}:
        path = bridge.string(args.get("file_path"))[:4096]
        action = "write" if name == "Write" else "edit"
        kind, title = "file_change", f'{"Write" if action == "write" else "Edit"} {PureWindowsPath(path).name or "file"}'
        if path:
            meta = {"files": [{"kind": action, **bridge.file_metadata(path, workspace)}]}
    elif name in SEARCH_TOOLS:
        query = args.get("file_path") or args.get("pattern") or args.get("query")
        kind, title = "search", f"{name} {bridge.compact(query)}".rstrip()
    return bridge.stream_item(step, suffix, kind, title, "", "running", meta)


@lru_cache(maxsize=24)
def parse_claude(path, version):
    """Cache the bounded transcript and its projection for each on-disk version."""
    if not version:
        return None
    created_at = updated_at = None
    prompt = wrapper_prompt = model = workspace = branch = mode = ""
    recent = deque(maxlen=bridge.MAX_STREAM_ITEMS)
    tools = {}
    seen_blocks = {}
    usage_by_message = {}
    row_count = item_count = 0

    def add(item):
        nonlocal item_count
        recent.append(item)
        item_count += 1

    try:
        for head, tail in bridge.transcript_lines(path, version[1]):
            for raw in chain(head.split(b"\n"), tail.split(b"\n")):
                row = bridge.parse_object(raw)
                kind = row.get("type")
                if kind not in ("user", "assistant"):
                    continue
                row_count += 1
                date = bridge.string(row.get("timestamp")) or None
                if bridge.timestamp(date) is not None:
                    created_at = created_at or date
                    updated_at = date
                workspace = bridge.string(row.get("cwd")) or workspace
                branch = bridge.string(row.get("gitBranch")) or branch
                mode = bridge.string(row.get("permissionMode")) or mode
                message = bridge.as_object(row.get("message"))
                content = message.get("content")
                blocks = [bridge.as_object(block) for block in content] if isinstance(content, list) else []
                step = {"step_index": row_count, "created_at": date}
                if kind == "user":
                    if not row.get("isMeta"):
                        text = text_content(content).strip()
                        clean = LOCAL_WRAPPER.sub("", text).strip()
                        if clean:
                            if not prompt:
                                prompt = clean[:32001]
                            else:
                                add(bridge.stream_item(step, "user", "message", "User", clean))
                        elif text and not wrapper_prompt:
                            wrapper_prompt = XML_TAG.sub("", text).strip()[:32001]
                    for block in blocks:
                        if block.get("type") != "tool_result":
                            continue
                        item = tools.get(bridge.string(block.get("tool_use_id")))
                        if item is not None:
                            output = text_content(block.get("content"))
                            item.update(body=output[:32000], status="failed" if block.get("is_error") else "completed")
                            if len(output) > 32000:
                                item["meta"]["output_truncated" if item["kind"] == "command" else "truncated"] = True
                    continue

                candidate = bridge.string(message.get("model")).strip()
                if not candidate or candidate == "<synthetic>":
                    continue
                model = candidate
                message_id = bridge.string(message.get("id") or row.get("uuid")) or row_count
                if isinstance(message.get("usage"), dict):
                    usage_by_message[message_id] = claude_usage(message["usage"])
                for index, block in enumerate(blocks):
                    block_kind = block.get("type")
                    if block_kind == "tool_use":
                        tool_id = bridge.string(block.get("id"))
                        if tool_id and tool_id in tools:
                            continue
                        item = claude_tool(block, step, index, workspace)
                        if tool_id:
                            tools[tool_id] = item
                        add(item)
                    elif block_kind in ("thinking", "text") and (body := bridge.string(block.get(block_kind))):
                        key = (message_id, index, block_kind)
                        prior = seen_blocks.get(key)
                        if prior is not None and prior["body"] == body[:32000]:
                            continue
                        stream_kind, title = ("reasoning", "Reasoning") if block_kind == "thinking" else ("message", "Assistant")
                        item = bridge.stream_item(step, index, stream_kind, title, body)
                        if prior is not None and body.startswith(prior["body"]):
                            item["stream_id"] = prior["stream_id"]
                            prior.update(item)
                        else:
                            add(item)
                            seen_blocks[key] = item
    except OSError:
        return None
    prompt = prompt or wrapper_prompt
    if not model or not prompt:
        return None
    usage = telemetry.sum_usage({"usage": usage} for usage in usage_by_message.values())
    start, end = bridge.timestamp(created_at), bridge.timestamp(updated_at)
    duration = max(0, end - start) if start is not None and end is not None else None
    messages = list(recent)
    return {"model": model, "prompt": prompt, "workspace": workspace, "branch": branch, "mode": mode,
            "created_at": created_at, "updated_at": updated_at, "active_duration_seconds": duration,
            "event_count": row_count, "total_usage": usage, "working": any(item["status"] == "running" for item in tools.values()),
            "stream_messages": messages, "recent_activities": activity_items(messages), "total_stream_items": item_count,
            "messages_truncated": version[1] > bridge.TRANSCRIPT_LIMIT or item_count > len(recent)}


def auxiliary(path):
    return bridge.read_versioned_object(path, bridge.signature(path))


@lru_cache(maxsize=2048)
def transcript_summary(parser, *args):
    """Keep a larger summary cache without retaining every session's stream."""
    data = parser(*args)
    if data is None:
        return None
    return {key: value for key, value in data.items() if key != "stream_messages"}


def activity_items(messages):
    return [{"kind": item["kind"], "title": item["title"], "status": item["status"], "ts": item["ts"],
             "text": (bridge.compact(item["body"], 180) if item["kind"] == "message" else "") or item["title"]}
            for item in messages[-8:]]


@lru_cache(maxsize=128)
def prompt_labels(prompt, session_id):
    first_line = next((line for line in prompt.splitlines() if line.strip()), "")
    title = telemetry.extract_title(first_line, task_id=session_id, max_len=90)
    preview = telemetry.extract_prompt_preview(prompt, max_len=320) or bridge.compact(prompt, 320)
    return title, preview


def session_summary(session_id, source, data, model, project, workspace, version, now, feedback, *,
                    branch=None, permission=None, settled=None):
    updated = bridge.timestamp(data["updated_at"])
    created = bridge.timestamp(data["created_at"])
    mtime = version[2] / 1e9
    alive = settled is None and data["working"] and now - mtime < 25
    updated_at = telemetry.iso_timestamp(updated if updated is not None else mtime)
    created_at = telemetry.iso_timestamp(created) or updated_at
    elapsed = data["active_duration_seconds"]
    if alive:
        elapsed = round((elapsed or 0) + max(0, now - mtime), 2)
    recent = data["recent_activities"]
    latest = recent[-1] if recent else None
    prompt = data["prompt"]
    provider = model["provider"]
    badge = {"claude_code": "Claude Code", "swarm_worker": "Swarm"}.get(source, provider.title())
    task_id = ("claude:" if source == "claude_code" else "agy:") + session_id
    title, preview = prompt_labels(prompt, session_id)
    return {**model, "provider": provider, "source_kind": source, "source_badge": badge,
            "task_id": task_id, "session_id": session_id, "task_title": title, "prompt_preview": preview,
            "task_summary": preview, "created_at": created_at, "round_started_at": created_at, "updated_at": updated_at,
            "finished_at": None if alive else updated_at, "last_round_finished_at": None if alive else updated_at,
            "model": model["effective_model"], "effective_reasoning_effort": model["reasoning_effort"], "round": 1,
            "rework_count": 0, "status": "running" if alive else (settled or "completed"), "alive": alive,
            "project": project, "workdir": workspace or None, "worktree_branch": branch, "permission_mode": permission,
            "current_activity": latest["text"] if latest else None, "latest_activity": latest,
            "recent_activities": recent, "event_count": data["event_count"], "elapsed_seconds": elapsed,
            "total_duration_seconds": elapsed, "total_usage": data["total_usage"],
            "feedback": feedback.get(task_id, {})}


def claude_roots(state_root=None):
    """List the primary transcript directory and those of the secondary Claude Code profiles."""
    state_root = state_root if state_root is not None else telemetry.default_state_root()
    return [claude_projects_root(), *matching_paths(state_root, "profiles/claude_code/*/projects")]


def claude_sessions(roots, now, feedback, managed_sessions):
    for path in chain.from_iterable(matching_paths(root, "*/*.jsonl") for root in roots):
        if path.stem in managed_sessions or not safe_slug(path.stem):
            continue
        version = bridge.signature(path)[:3]
        source = (parse_claude, path, version)
        data = transcript_summary(*source)
        if data is None:
            continue
        workspace = data["workspace"]
        model = {**bridge.normalize_model(data["model"]), "provider": "claude"}
        summary = session_summary(path.stem, "claude_code", data, model, PureWindowsPath(workspace).name or path.parent.name,
                                  workspace, version, now, feedback, branch=data["branch"] or None,
                                  permission=data["mode"] or None)
        yield summary, {**data, "transcript_source": source}


def swarm_assignments(discovered):
    assignments = {}
    # Prefer the most recent roster when a conversation appears in multiple swarms.
    for swarm, directory, members, posts, _ in discovered:
        plan = bridge.as_object(auxiliary(directory / "plan.json").get("tasks"))
        finished = bridge.done_agents(posts)
        briefs, branches = {}, {}
        for post in posts:
            if post["kind"] == "brief" and (mentions := bridge.LEADING_MENTIONS.match(post["text"])):
                for target in bridge.MENTION.findall(mentions[1]):
                    if target != post["agent"]:
                        briefs.setdefault(target, post["text"][mentions.end():])
            if match := bridge.BRANCH_MENTION.search(post["text"]):
                branches[post["agent"]] = match[1]
        for name, member in members.items():
            cid = member.get("conversation_id")
            if not safe_slug(cid) or cid in assignments:
                continue
            assignment = bridge.string(plan.get(name)) or briefs.get(name) or briefs.get("all") or ""
            helper = any(bridge.string(value).lower() in bridge.HELPERS for value in (name, member.get("role")))
            status = None
            if name in finished or swarm["swarm_done"]:
                status = "completed"
            elif bridge.killed(member):
                status = "cancelled"
            assignments[cid] = (member, assignment, helper, status, branches.get(name))
        if safe_slug(swarm["swarm_id"]):
            assignments.setdefault(swarm["swarm_id"], ({}, "", False, "completed" if swarm["swarm_done"] else None, None))
    return assignments


def antigravity_sessions(root, discovered, now, feedback):
    memberships = swarm_assignments(discovered)
    metadata = {path.stem: auxiliary(path) for path in matching_paths(root, "*/.system_generated/subagents/*.json")}
    for path in matching_paths(root, "*/.system_generated/logs/transcript.jsonl"):
        cid = path.parents[2].name
        if not safe_slug(cid):
            continue
        member, assignment, helper, settled, branch = memberships.get(cid, ({}, "", False, None, None))
        subagent = metadata.get(cid, {})
        if settled is None and subagent.get("state") == "SUBAGENT_STATE_KILLED":
            settled = "cancelled"
        descriptor = subagent.get("subagentDescriptor")
        roles = [cid, descriptor, *[bridge.as_object(descriptor).get(key) for key in ("name", "role", "type")]]
        if helper or any(bridge.string(role).lower() in bridge.HELPERS for role in roles):
            continue
        version = bridge.signature(path)
        workspace = bridge.workspace_from_metadata(subagent)
        source = (bridge.parse_transcript, path, version, workspace)
        data = transcript_summary(*source)
        if not data["event_count"] or not data["total_usage"]["total_tokens"]:
            continue
        model = bridge.normalize_model(data["model"] or member.get("applied_model") or member.get("model"))
        if model["provider"] not in ("claude", "gemini"):
            continue
        workspace = workspace or data["file_workspace"]
        source_kind = "swarm_worker" if cid in memberships else "antigravity"
        data = {**data, "prompt": assignment[:32001] or data["prompt"]}
        summary = session_summary(cid, source_kind, data, model, PureWindowsPath(workspace).name or "Antigravity", workspace,
                                  version, now, feedback, branch=branch, settled=settled)
        yield summary, {**data, "transcript_source": source}


def discover_sessions(discovered, feedback, *, managed_claude_sessions=(), state_root=None):
    now = time.time()
    sessions = chain(claude_sessions(claude_roots(state_root), now, feedback, managed_claude_sessions),
                     antigravity_sessions(bridge.brain_root(), discovered, now, feedback))
    catalog = {}
    for summary, data in sessions:
        task_id = summary["task_id"]
        if task_id not in catalog or summary["updated_at"] > catalog[task_id][0]["updated_at"]:
            catalog[task_id] = (summary, data)
    return catalog


def build_detail(summary, data):
    parser, *args = data["transcript_source"]
    transcript = parser(*args)
    messages = transcript["stream_messages"].copy() if transcript else []
    config = {key: summary.get(key) for key in (
        "task_id", "session_id", "provider", "source_kind", "source_badge", "effective_model",
        "effective_reasoning_effort", "permission_mode", "project", "worktree_branch", "created_at",
        "round_started_at", "updated_at", "finished_at")}
    config.update(effective_workdir=summary["workdir"], round_count=1, rework_count=0)
    runtime = {key: summary.get(key) for key in (
        "status", "alive", "elapsed_seconds", "total_duration_seconds", "event_count", "current_activity", "latest_activity")}
    runtime.update(usage=telemetry.normalize_usage(summary["total_usage"]), rounds=[])
    prompt = data["prompt"]
    prompts = [{"round": 1, "kind": "dispatch", "filename": "Session prompt",
                "text": prompt[:32000], "truncated": len(prompt) > 32000}] if prompt else []
    return {"task_id": summary["task_id"], "task_title": summary["task_title"], "config": config, "runtime": runtime,
            "prompts": prompts, "messages": messages, "total_stream_items": data["total_stream_items"],
            "messages_truncated": data["messages_truncated"] or not transcript}
