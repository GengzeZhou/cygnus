"""Read-only projection of Antigravity's native swarm files for Cygnus."""

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict, deque
from datetime import datetime
from functools import lru_cache
import json
import os
from pathlib import Path, PureWindowsPath
import re
from urllib.parse import unquote, urlsplit


TRANSCRIPT_LIMIT = 4 * 1024 * 1024
TRANSCRIPT_HEAD = 64 * 1024
TRANSCRIPT_TAIL = 2 * 1024 * 1024
MAX_STREAM_ITEMS = 200
BOARD_POST_LIMIT = 240
EFFORT = re.compile(r"-(low|medium|high|xhigh|max|ultra)$", re.I)
MENTION = re.compile(r"(?<![\w@])@(#?[\w-]+(?:\.[\w-]+)*)")
LEADING_MENTIONS = re.compile(r"^\s*((?:@#?[\w-]+(?:\.[\w-]+)*[\s,:;-]*)+)")
INLINE_CODE = re.compile(r"`[^`\n]*`")
DONE_MARKER = re.compile(r"^\s*(?:@#?[\w-]+(?:\.[\w-]+)*[\s,:;-]*)*\[done\](?!\w)", re.I)
STALL_MARKER = re.compile(r"^\s*(?:@#?[\w-]+(?:\.[\w-]+)*[\s,:;-]*)*\[stall\](?!\w)", re.I)
TASK_TOKEN = re.compile(r"[\w-]+(?:\.+[\w-]+)*")
MANAGED_BRANCH = re.compile(r"(?<![\w/.-])(?:cygnus|codex)/([\w-]+(?:\.+[\w-]+)*)")
BOARD_REF = re.compile(r"#(\d{1,16})\b")
TASK_ID = re.compile(r'"task_id"\s*:\s*"([^"]+)"')
DISPATCH_TOOLS = {
    "mcp_cygnus_cygnus_cygnus_dispatch", "mcp_cygnus_cygnus_cygnus_resume",
    "mcp_cygnus_cygnus_dispatch", "mcp_cygnus_cygnus_resume",
    "mcp_codex-castor_codex_dispatch", "mcp_codex-castor_codex_resume",
    "cygnus_dispatch", "cygnus_resume", "codex_dispatch", "codex_resume",
}
HELPERS = {"monitor", "narrator"}
VERIFIER = re.compile(r"verif|review|judge|check|test|audit", re.I)
USER_REQUEST = re.compile(r"<USER_REQUEST>(.*?)</USER_REQUEST>", re.S)
FILE_TOOLS = {"read_file", "write_file", "edit_file", "view_file", "replace_file_content", "multi_replace_file_content"}


def brain_root():
    override = os.environ.get("ANTIGRAVITY_BRAIN_DIR")
    return Path(override).expanduser() if override else Path.home() / ".gemini" / "antigravity" / "brain"


def as_object(value):
    return value if isinstance(value, dict) else {}


def string(value):
    return value if isinstance(value, str) else ""


def integer(value):
    return value if type(value) is int else 0


def reject_constant(value):
    raise ValueError(value)


def parse_object(raw):
    try:
        return as_object(json.loads(raw, parse_constant=reject_constant))
    except (ValueError, RecursionError):
        return {}


def read_object(path):
    try:
        with path.open("rb") as stream:
            return parse_object(stream.read(1024 * 1024 + 1))
    except OSError:
        return {}


@lru_cache(maxsize=128)
def read_versioned_object(path, version):
    return read_object(path) if version else {}


def signature(path):
    try:
        stat = path.stat()
        return stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns
    except OSError:
        return ()


def timestamp(value):
    try:
        return datetime.fromisoformat(string(value).replace("Z", "+00:00")).timestamp()
    except (ValueError, OSError, OverflowError):
        return None


def compact(value, limit=150):
    value = " ".join(string(value).split())
    return value if len(value) <= limit else value[:limit - 1].rstrip() + "…"


def normalize_model(model, *, codex=False):
    raw = string(model).strip()
    base = EFFORT.sub("", raw)
    lower = raw.lower()
    provider = "codex" if codex else "claude" if "claude" in lower else "gemini" if "gemini" in lower else "agent"
    return {"provider": provider, "raw_model": raw or None, "effective_model": base or None,
            "reasoning_effort": lower[len(base) + 1:] or None}


def unwrap(value):
    for _ in range(3):
        if not isinstance(value, str) or not value.startswith('"'):
            break
        try:
            decoded = json.loads(value)
        except (ValueError, RecursionError):
            break
        if not isinstance(decoded, str):
            break
        value = decoded
    return value


@lru_cache(maxsize=12)
def read_board(path, version):
    if not version:
        return ()
    posts = {}
    try:
        with path.open("rb") as stream:
            for line in stream:
                row = parse_object(line)
                seq = integer(row.get("seq"))
                if seq > 0 and isinstance(row.get("agent"), str) and isinstance(row.get("text"), str):
                    posts[seq] = {key: row.get(key) for key in ("seq", "agent", "text", "time", "kind", "channel")}
    except OSError:
        pass
    return tuple(posts[seq] for seq in sorted(posts))


def killed(member):
    return member.get("killed") is True or str(member.get("phase", "")).upper() == "KILLED"


def is_done_post(text):
    return bool(DONE_MARKER.match(string(text)))


def done_agents(posts):
    return {post["agent"] for post in posts if is_done_post(post["text"])}


def is_coordinator(name, member):
    return name == "coordinator" or member.get("role") == "coordinator"


def discover_swarms(root=None):
    root = brain_root() if root is None else Path(root)
    swarms = []
    try:
        directories = list(root.glob("*/.system_generated/swarm"))
    except OSError:
        return swarms
    for directory in directories:
        try:
            is_dir = directory.is_dir()
        except OSError:
            continue
        if not is_dir:
            continue
        members_path = directory / "members.json"
        version = signature(members_path)
        data = read_versioned_object(members_path, version)
        members = {key: value for key, value in as_object(data.get("members")).items() if isinstance(value, dict)}
        meta_path = directory / "swarm.json"
        meta = read_versioned_object(meta_path, signature(meta_path))
        board_path = directory / "board.jsonl"
        posts = read_board(board_path, signature(board_path))
        if not (data or meta or posts):
            continue
        swarm_id = directory.parent.parent.name
        coordinators = {name for name, member in members.items() if is_coordinator(name, member)}
        workers = {name: member for name, member in members.items() if name not in coordinators
                   and name not in HELPERS and string(member.get("role")) not in HELPERS}
        # The coordinator is the user's main conversation and is never killed, so only workers end a swarm.
        all_workers_killed = bool(workers) and all(killed(member) for member in workers.values())
        done_seq = max((post["seq"] for post in posts
                        if post["agent"] in coordinators and is_done_post(post["text"])), default=None)
        finished = done_seq is not None or all_workers_killed
        # A brief or worker post after the coordinator's [done] starts another run on the same board.
        reopened = done_seq is not None and any(
            post["seq"] > done_seq and (post["kind"] == "brief" or post["agent"] in workers) for post in posts)
        settled = all_workers_killed or (done_seq is not None and not reopened)
        if workers:
            active = not settled and any(not killed(member) for member in workers.values())
        else:
            active = not settled and any(
                not killed(member) and name not in HELPERS and string(member.get("role")) not in HELPERS
                for name, member in members.items())
        last_post = next((post["time"] for post in reversed(posts) if timestamp(post["time"]) is not None), None)
        last_activity = timestamp(last_post) or (version[2] / 1e9 if version else None) or timestamp(meta.get("created_at")) or 0
        title = compact(data.get("title") or meta.get("title"), 240) or swarm_id
        summary = {"swarm_id": swarm_id, "title": title, "active": active, "swarm_done": finished,
                   "created_at": string(meta.get("created_at")) or None, "last_activity": last_post or (
                       datetime.fromtimestamp(last_activity).astimezone().isoformat() if last_activity else None)}
        swarms.append((summary, directory, members, posts, last_activity))
    swarms.sort(key=lambda item: (item[0]["active"], item[-1], item[0]["swarm_id"]), reverse=True)
    return swarms


def valid_id(value):
    # Member conversation IDs are directory names, never paths.
    return isinstance(value, str) and bool(re.fullmatch(r"[\w-]+", value))


def swarm_for_conversation(swarms, conversation_id):
    """Match Antigravity's swarm_board rule: the coordinator or any member conversation owns the swarm."""
    if not valid_id(conversation_id):
        return None
    return next((item for item in swarms if item[0]["swarm_id"] == conversation_id or any(
        member.get("conversation_id") == conversation_id for member in item[2].values())), None)


@lru_cache(maxsize=2048)
def head_has_user_request(path, head_size):
    # Only the first TRANSCRIPT_HEAD bytes are read, so the answer is stable once the head is full.
    try:
        with path.open("rb") as stream:
            return b"<USER_REQUEST>" in stream.read(head_size)
    except OSError:
        return False


def resolve_active_conversation(root=None, state_root=None, swarms=None):
    """Best-effort ID of the top-level conversation the user last used, from disk alone."""
    root = brain_root() if root is None else Path(root)
    # Worker and subagent conversations are children of the user's session, never the session itself.
    children = {member.get("conversation_id")
                for _, _, members, _, _ in (discover_swarms(root) if swarms is None else swarms)
                for name, member in members.items() if not is_coordinator(name, member)}
    transcripts = []
    try:
        children.update(path.stem for path in root.glob("*/.system_generated/subagents/*.json"))
        for path in root.glob("*/.system_generated/logs/transcript.jsonl"):
            cid = path.parent.parent.parent.name
            if cid not in children:
                try:
                    stat = path.stat()
                except OSError:
                    continue
                transcripts.append((stat.st_mtime, cid, path, min(stat.st_size, TRANSCRIPT_HEAD)))
    except OSError:
        pass
    best = None
    if state_root is not None:
        record = read_object(Path(state_root) / "active_conversation.json")
        cid, updated = record.get("conversation_id"), timestamp(record.get("updated_at"))
        if valid_id(cid) and cid not in children and updated is not None:
            best = (updated, cid)
    for mtime, cid, path, head_size in sorted(transcripts, key=lambda item: item[:2], reverse=True):
        if best and mtime <= best[0]:
            break
        if head_has_user_request(path, head_size):
            best = (mtime, cid)
            break
    return best[1] if best else None


def transcript_lines(path, size):
    with path.open("rb") as stream:
        if size <= TRANSCRIPT_LIMIT:
            yield b"", stream.read(size)
            return
        head = stream.read(TRANSCRIPT_HEAD).rpartition(b"\n")[0]
        offset = max(0, size - TRANSCRIPT_TAIL)
        stream.seek(offset - 1)
        starts_on_line = stream.read(1) == b"\n"
        tail = stream.read(size - offset)
        if not starts_on_line:
            tail = tail.partition(b"\n")[2]
        yield head, tail.rpartition(b"\n")[0]


def step_calls(step):
    calls = step.get("tool_calls")
    return [call for call in calls if isinstance(call, dict)] if isinstance(calls, list) else []


def dispatch_ids(step):
    for call in step_calls(step):
        args = as_object(call.get("args"))
        name = string(call.get("name"))
        if name == "call_mcp_tool":
            name = string(unwrap(args.get("ToolName")))
        if name in DISPATCH_TOOLS:
            task_id = unwrap(args.get("task_id"))
            if isinstance(task_id, str) and task_id:
                yield task_id
    if step.get("type") == "SYSTEM_MESSAGE":
        body = string(step.get("content")).replace(r'\"', '"')
        if "cygnus" in body or "codex-castor" in body:
            yield from TASK_ID.findall(body)


def file_metadata(path, workspace):
    if path.startswith("file://"):
        return {"path": unquote(path[7:]), "uri": path}
    candidate = Path(path)
    if not candidate.is_absolute() and workspace:
        candidate = Path(workspace) / path
    windows = PureWindowsPath(path)
    uri = windows.as_uri() if windows.is_absolute() else candidate.as_uri() if candidate.is_absolute() else None
    return {"path": path, "uri": uri}


def tool_path(args):
    return string(unwrap(args.get("Path") or args.get("TargetFile") or args.get("path")
                         or args.get("AbsolutePath") or args.get("FilePath") or args.get("file_path")))


TOOL_TITLES = {"read_file": "Read file", "search_web": "Search web", "swarm": "Manage swarm",
               "read_board": "Read board", "swarm_wait": "Wait for board messages"}
TIMESTAMP_HEADER = re.compile(r"^(?:Created|Completed) At:[^\n]*\r?\n?")
EXIT_CODE = re.compile(r"Command exited with code (-?\d{1,12})\b")


def tool_activity(call, step, result, workspace, index):
    name = string(call.get("name"))
    args = as_object(call.get("args"))
    summary = string(unwrap(args.get("toolSummary")))
    result_status = result.get("status")
    running = result_status == "RUNNING" or (not result and step.get("status") not in ("ERROR", "FAILED"))
    failed = (result_status or step.get("status")) in ("ERROR", "FAILED")
    status = "running" if running else "failed" if failed else "completed"
    kind, body, meta = "tool", "", {}
    short_name = name.removeprefix("mcp_cygnus_").removeprefix("mcp_codex-castor_")
    title = summary or TOOL_TITLES.get(name) or short_name.replace("_", " ").capitalize() or "Tool call"
    if name == "run_command":
        kind = "command"
        command = string(unwrap(args.get("CommandLine")))
        title = summary or compact(command) or "Run command"
        body = string(result.get("content") or result.get("error")).lstrip()
        while TIMESTAMP_HEADER.match(body):
            body = TIMESTAMP_HEADER.sub("", body, count=1).lstrip()
        match = EXIT_CODE.search(body)
        exit_code = int(match[1]) if match else None
        if exit_code and not running:
            status = "failed"
        meta = {"command": command[:16000], "exit_code": exit_code}
    elif name in ("write_file", "edit_file"):
        kind = "file_change"
        action = "write" if name == "write_file" else "edit"
        path = tool_path(args)
        basename = PureWindowsPath(path).name if path else "file"
        title = f"{'Wrote' if action == 'write' else 'Edited'} {basename}"
        if path:
            meta = {"files": [{"kind": action, **file_metadata(path[:4096], workspace)}]}
    elif name == "post_message":
        kind, title, meta = "message", "Board post", {"board_post": True}
        body = string(unwrap(args.get("text") or args.get("Text")))
    return stream_item(step, index, kind, title, body, status, meta)


def stream_item(step, suffix, kind, title, body, status="completed", meta=None):
    meta = {} if meta is None else meta
    if len(body) > 32000:
        meta = {**meta, "truncated": True, **({"output_truncated": True} if kind == "command" else {})}
    return {"stream_id": f'{step["step_index"]}-{suffix}', "round": 1,
            "ts": string(step.get("created_at")), "kind": kind, "title": compact(title, 240),
            "body": body[:32000], "status": status, "meta": meta}


@lru_cache(maxsize=24)
def parse_transcript(path, version, workspace=""):
    """Cache by file identity, including changes to existing RUNNING rows."""
    usage = dict.fromkeys(("input_tokens", "cached_input_tokens", "output_tokens"), 0)
    events = deque(maxlen=MAX_STREAM_ITEMS)
    pending = deque()
    dispatched = set()
    created_at = updated_at = model = None
    prior = None
    elapsed = 0
    step_count = item_count = 0
    waiting = working = False
    bounded = bool(version and version[1] > TRANSCRIPT_LIMIT)
    prompt = ""
    file_dirs = Counter()

    def add(item):
        nonlocal item_count
        events.append(item)
        item_count += 1

    def collect_context(step):
        nonlocal prompt
        if not prompt and (match := USER_REQUEST.search(string(step.get("content")))):
            prompt = match[1].strip()
        for call in step_calls(step):
            if call.get("name") in FILE_TOOLS:
                path = tool_path(as_object(call.get("args")))
                file = PureWindowsPath(path) if PureWindowsPath(path).drive else Path(path)
                if file.is_absolute():
                    file_dirs[str(file.parent)] += 1

    try:
        for head, content in transcript_lines(path, version[1]) if version else ():
            for raw in head.split(b"\n"):
                step = parse_object(raw)
                created_at = created_at or string(step.get("created_at")) or None
                model = string(step.get("model")) or model
                dispatched.update(dispatch_ids(step))
                collect_context(step)
            for raw in content.split(b"\n"):
                step = parse_object(raw)
                if not step:
                    continue
                collect_context(step)
                step.setdefault("step_index", step_count)
                step_count += 1
                created_at = created_at or string(step.get("created_at")) or None
                updated_at = string(step.get("created_at")) or updated_at
                current = timestamp(step.get("created_at"))
                if current is not None:
                    if prior is not None and not waiting and 0 <= current - prior <= 180:
                        elapsed += current - prior
                    prior = current
                dispatched.update(dispatch_ids(step))
                kind = step.get("type")
                working = step.get("status") == "RUNNING"
                if kind == "SYSTEM_MESSAGE":
                    waiting = False
                if kind == "PLANNER_RESPONSE":
                    model = string(step.get("model")) or model
                    for key, source in (("input_tokens", "input_tokens"), ("cached_input_tokens", "cache_read_tokens"),
                                        ("output_tokens", "output_tokens")):
                        usage[key] += max(0, integer(step.get(source)))
                    body = string(step.get("content"))
                    if body.strip():
                        add(stream_item(step, "message", "message", "Assistant", body,
                                        "running" if working else "completed"))
                    pending.clear()
                    for index, call in enumerate(step_calls(step)):
                        item = tool_activity(call, step, {}, workspace, index)
                        add(item)
                        pending.append((call, step, index, item))
                        if call.get("name") == "swarm_wait":
                            waiting = True
                elif kind == "GENERIC" and pending:
                    call, planner, index, item = pending.popleft()
                    item.update(tool_activity(call, planner, step, workspace, index))
    except OSError:
        pass
    usage["total_tokens"] = sum(usage.values())
    recent = []
    for item in list(events)[-8:]:
        text = compact(item["body"], 180) if item["kind"] == "message" else item["title"]
        recent.append({"kind": item["kind"], "title": item["title"], "text": text or item["title"],
                       "status": item["status"], "ts": item["ts"]})
    return {"created_at": created_at, "updated_at": updated_at, "model": model, "total_usage": usage,
            "prompt": prompt[:32001], "file_workspace": file_dirs.most_common(1)[0][0] if file_dirs else "",
            "active_duration_seconds": round(elapsed, 2), "event_count": step_count,
            "working": working or any(call.get("name") != "swarm_wait" and item["status"] == "running"
                                      for call, _, _, item in pending),
            "dispatched_codex_ids": sorted(dispatched), "recent_activities": recent,
            "stream_messages": list(events), "total_stream_items": item_count,
            "messages_truncated": bounded or item_count > len(events)}


def enrich_board(posts, members, task_ids):
    enriched = []
    for post in posts:
        seq, text = post["seq"], post["text"]
        lower = text.lower()
        unquoted = INLINE_CODE.sub(" ", text)
        kind = "brief" if post["kind"] == "brief" else "post"
        tag = ("brief" if kind == "brief" else "done" if is_done_post(text) else "stall" if STALL_MARKER.match(text)
               else "blocker" if "blocker" in lower else "review" if any(word in lower for word in (
                   "pass", "verification report", "pre-review")) else "handoff")
        mention_source = (LEADING_MENTIONS.match(unquoted)[1] if LEADING_MENTIONS.match(unquoted) else "") if kind == "brief" else unquoted
        targets = list(dict.fromkeys(target for target in MENTION.findall(mention_source) if (
            target in members or target == "all" or target.startswith("#")
        )))
        refs = sorted({int(ref) for ref in BOARD_REF.findall(text) if 1 <= int(ref) < seq})
        codex_refs = []
        if task_ids:
            tokens = set(TASK_TOKEN.findall(MANAGED_BRANCH.sub(" ", text)))
            tokens.update(MANAGED_BRANCH.findall(text))
            codex_refs = sorted(task_ids & tokens)
        preview = re.sub(r"^(?:\s|@[#\w.-]+(?:[:,])?|\[done\]|\*\*)+", "", text, flags=re.I)
        enriched.append({**post, "kind": kind, "channel": string(post["channel"]) or "main", "tag": tag,
                         "targets": targets, "refs": refs, "codex_refs": codex_refs,
                         "preview": compact(preview.replace("**", "")) or compact(text)})
    return enriched


def addressed_to(post, name):
    return post["agent"] != name and (name in post["targets"] or "all" in post["targets"])


def workspace_from_metadata(metadata):
    uris = metadata.get("workspaceUris")
    if not isinstance(uris, list):
        return ""
    for uri in uris:
        if string(uri).startswith("file://"):
            try:
                parts = urlsplit(uri)
                path = unquote(("//" + parts.netloc if parts.netloc else "") + parts.path)
                if os.name == "nt":
                    drive_path = path[1:] if re.match(r"^/[A-Za-z]:/", path) else path
                    return str(PureWindowsPath(drive_path))
                return path
            except ValueError:
                continue
    return ""


def member_workspace(directory, cid):
    if not valid_id(cid):
        return ""
    path = directory.parent / "subagents" / (cid + ".json")
    return workspace_from_metadata(read_versioned_object(path, signature(path)))


BRANCH_MENTION = re.compile(r"\bbranch\s*[:=]?\s*\x60?([\w.-]+(?:/[\w.-]+)+)", re.I)


def member_agent(name, member, transcript, workspace, assignment, own_posts, has_done, swarm_done, rank):
    role = string(member.get("role")) or "worker"
    coordinator = is_coordinator(name, member)
    helper = name in HELPERS or role in HELPERS
    alive = False
    if killed(member):
        status, label = ("completed", "Completed") if has_done else ("cancelled", "Killed")
    elif name == "monitor" or role == "monitor":
        status, label = "waiting", "Monitoring"
    elif transcript["working"]:
        status, label, alive = "working", "Working", True
    elif coordinator and swarm_done:
        status, label = "completed", "Completed"
    else:
        status, label = "waiting", f'Waiting (#{integer(member.get("last_read_seq"))})'
    model = normalize_model(member.get("applied_model") or member.get("model") or
                            member.get("desired_model") or transcript["model"])
    latest = transcript["recent_activities"][-1] if transcript["recent_activities"] else None
    branch = next((match[1] for post in reversed(own_posts) if (match := BRANCH_MENTION.search(post["text"]))), None)
    lane = 0 if coordinator else 2 if helper or VERIFIER.search(name + " " + role) else 1
    return {"agent_id": name, "name": name, "display_name": name, "handle": "@" + name, "kind": "swarm",
            **model, "effective_reasoning_effort": model["reasoning_effort"], "role": "coordinator" if coordinator else role,
            "lane": lane, "rank": rank, "conversation_id": member.get("conversation_id"), "workspace": workspace,
            "workspace_mode": member.get("workspace_mode"), "worktree_branch": branch,
            "status": status, "status_label": label, "alive": alive, "is_system_helper": helper,
            "is_replaced": not coordinator and killed(member) and not has_done, "has_done_post": has_done,
            "last_read_seq": integer(member.get("last_read_seq")), "task_summary": compact(assignment, 380),
            "total_usage": transcript["total_usage"], "elapsed_seconds": transcript["active_duration_seconds"],
            "active_duration_seconds": transcript["active_duration_seconds"],
            "total_duration_seconds": transcript["active_duration_seconds"], "latest_activity": latest,
            "recent_activities": transcript["recent_activities"], "dispatched_codex_ids": transcript["dispatched_codex_ids"]}


def codex_agent(task, rank):
    task_id = task["task_id"]
    model = normalize_model(task.get("effective_model") or task.get("model"), codex=True)
    model["provider"] = task.get("provider") or "codex"
    effort = task.get("effective_reasoning_effort") or task.get("reasoning_effort") or model["reasoning_effort"]
    status = task.get("status") or "unknown"
    latest = as_object(task.get("latest_activity"))
    recent = task.get("recent_activities") or []
    return {"agent_id": "codex:" + task_id, "name": task_id, "display_name": compact(task.get("task_title"), 240) or task_id,
            "handle": task_id, "kind": "codex", **model, "role": "codex-worker", "codex_task_id": task_id,
            "lane": 1, "rank": rank, "round": task.get("round"), "status": status, "status_label": status.capitalize(),
            "alive": bool(task.get("alive")), "effective_reasoning_effort": effort,
            "worktree_branch": task.get("worktree_branch") or as_object(task.get("worktree")).get("branch"),
            "worktree_active": bool(task.get("alive") and (as_object(task.get("worktree")).get("enabled") or task.get("worktree_branch"))),
            "total_usage": task.get("total_usage") or task.get("usage"), "elapsed_seconds": task.get("elapsed_seconds"),
            "total_duration_seconds": task.get("total_duration_seconds"),
            "task_summary": compact(task.get("prompt_preview") or task.get("task_summary"), 380),
            "latest_activity": {**latest, "text": compact(latest.get("text"), 180)} if latest else None,
            "recent_activities": [{"kind": entry.get("kind"), "text": compact(entry.get("text"), 180),
                                   "ts": entry.get("ts")} for entry in recent[-8:] if isinstance(entry, dict)]}


def build_topology(agents, posts, dispatched):
    ordered = sorted(agents, key=lambda agent: (agent["lane"], agent["rank"], agent["name"]))
    node_keys = ("agent_id", "name", "handle", "provider", "lane", "role", "is_system_helper", "is_replaced")
    nodes = [{key: agent[key] for key in node_keys if key in agent} for agent in ordered]
    by_id = {agent["agent_id"]: agent for agent in ordered}
    edges = {}

    def link(source, target, post=None):
        if source == target or source not in by_id or target not in by_id:
            return
        edge = edges.setdefault((source, target), {
            "source": source, "target": target, "count": 0, "seqs": [], "latest_seq": None, "latest_tag": "dispatch",
            "unread": False, "label": "dispatch", "preview": "Codex task dispatched", "only_brief": post is not None,
        })
        if post is None:
            edge["count"] += 1
            edge["only_brief"] = False
        elif not edge["seqs"] or edge["seqs"][-1] != post["seq"]:
            edge["count"] += 1
            edge["seqs"].append(post["seq"])
            edge.update(latest_seq=post["seq"], latest_tag=post["tag"], label=f'#{post["seq"]}', preview=post["preview"],
                        only_brief=edge["only_brief"] and post["kind"] == "brief",
                        unread=edge["unread"] or post["seq"] > by_id[target].get("last_read_seq", post["seq"]))

    coordinator = next((agent["agent_id"] for agent in ordered if agent["lane"] == 0), None)
    for agent in ordered:
        if agent["kind"] == "codex":
            task_id = agent["codex_task_id"]
            link(dispatched.get(task_id, coordinator), agent["agent_id"])
    for post in posts:
        targets = set(post["targets"])
        if "all" in targets:
            targets.update(agent["agent_id"] for agent in agents if agent["kind"] != "codex")
        for target in sorted(targets):
            link(post["agent"], target, post)
            for task_id in post["codex_refs"]:
                link("codex:" + task_id, target, post)
    return {"nodes": nodes, "edges": list(edges.values())}


def build_swarm_member_detail(agent, transcript, posts):
    name = agent["name"]
    incoming = [post for post in posts if addressed_to(post, name)]
    brief = next((post for post in incoming if post["kind"] == "brief"), None)
    followups = [post for post in incoming if post["kind"] != "brief" and (brief is None or post["seq"] > brief["seq"])]
    assignment = ([brief] if brief else []) + followups[-MAX_STREAM_ITEMS:]
    prompts = [{"round": index, "kind": "dispatch" if post is brief else "resume",
                "filename": f'{"brief" if post is brief else "board"}-#{post["seq"]}.md',
                "text": post["text"][:24000], "truncated": len(post["text"]) > 24000}
               for index, post in enumerate(assignment, 1)]
    config = {key: agent.get(key) for key in ("effective_model", "effective_reasoning_effort", "worktree_branch",
                                              "provider", "workspace_mode")}
    config.update(task_id=name, session_id=agent["conversation_id"], effective_workdir=agent["workspace"],
                  created_at=transcript["created_at"], updated_at=transcript["updated_at"], round_count=len(prompts) or 1)
    runtime = {key: agent.get(key) for key in ("status", "status_label", "alive", "elapsed_seconds",
                                               "total_duration_seconds", "latest_activity")}
    runtime.update(usage=transcript["total_usage"], event_count=transcript["event_count"], rounds=[])
    board_posts = [{**post, "text": post["text"][:1200]} for post in posts
                   if post["agent"] == name or addressed_to(post, name)][-32:]
    return {"task_id": name, "task_title": name, "is_swarm_member": True, "provider": agent["provider"],
            "config": config, "runtime": runtime, "prompts": prompts,
            "prompts_truncated": len(followups) > MAX_STREAM_ITEMS,
            "messages": transcript["stream_messages"].copy(), "total_stream_items": transcript["total_stream_items"],
            "messages_truncated": transcript["messages_truncated"], "board_posts": board_posts}


def replay_page(discovered, swarm_id, seq, before=False):
    """Read a bounded window around a replay cursor independently of the live board."""
    swarm = next((item for item in discovered if item[0]["swarm_id"] == swarm_id), None)
    if not swarm:
        return []
    _, _, members, posts, _ = swarm
    seqs = [post["seq"] for post in posts]
    index = bisect_right(seqs, seq) - 1 if before else bisect_left(seqs, seq)
    index = max(0, min(len(posts) - 1, index))
    window = [{**post, "text": post["text"][:2000]} for post in posts[max(0, index - 12):index + 13]]
    return enrich_board(window, members, set())


def build_swarm_snapshot(task_summaries=(), *, swarm_id=None, swarm_member=None, include_detail=False,
                         root=None, discovered=None, task_loader=None):
    """Build one roster, resolving only the Codex tasks referenced by that swarm."""
    root = brain_root() if root is None else Path(root)
    swarms = discover_swarms(root) if discovered is None else discovered
    output = {"swarms": [item[0] for item in swarms], "selected_swarm": None, "swarm_member_detail": None}
    if not swarms:
        return output
    summary, directory, members, raw_posts, _ = next(
        (item for item in swarms if item[0]["swarm_id"] == swarm_id), swarms[0])
    plan_path = directory / "plan.json"
    plan_data = read_versioned_object(plan_path, signature(plan_path))
    goal = as_object(plan_data.get("goal"))
    assignments = as_object(plan_data.get("tasks"))
    threads = plan_data.get("threads")
    threads = [as_object(thread) for thread in threads] if isinstance(threads, list) else []
    plan = {"goal": {"title": compact(goal.get("title"), 300), "line": compact(goal.get("line"), 600)},
            "tasks": {name: compact(assignments.get(name), 380) for name in members if name in assignments},
            "threads": [{"id": string(thread.get("id")), "title": compact(thread.get("title"), 180),
                         "goal": compact(thread.get("goal"), 380), "tasks": [
                             name for name in thread["tasks"] if isinstance(name, str)
                         ] if isinstance(thread.get("tasks"), list) else []} for thread in threads[:40] if thread]}
    catalog = {task["task_id"]: task for task in task_summaries if isinstance(task.get("task_id"), str)}
    posts = enrich_board(raw_posts, members, catalog.keys())
    worker_names = {name for name, member in members.items() if not is_coordinator(name, member)
                    and name not in HELPERS and string(member.get("role")) not in HELPERS}
    epoch_start_post = pending_start = None
    after_done = False
    for post in posts:
        if (post["kind"] != "brief" and is_coordinator(post["agent"], members.get(post["agent"], {}))
                and is_done_post(post["text"]) and not post["targets"]):
            after_done, pending_start = True, None
        elif after_done:
            pending_start = pending_start or post
            if post["kind"] == "brief" or post["agent"] in worker_names or post["agent"] in catalog:
                epoch_start_post, after_done = pending_start, False
    epoch_start_seq = epoch_start_post["seq"] if epoch_start_post else 1
    epoch_posts = [post for post in posts if post["seq"] >= epoch_start_seq]
    epoch_members = {name for post in epoch_posts for name in (post["agent"], *post["targets"])}
    epoch_refs = {task_id for post in epoch_posts for task_id in post["codex_refs"]}
    board_refs = {task_id for post in posts for task_id in post["codex_refs"]}
    epoch_has_work = bool(epoch_refs or epoch_members & worker_names)

    first_brief = next((post for post in posts if post["kind"] == "brief"), None)
    epoch_brief = next((post for post in epoch_posts if post["kind"] == "brief"), None)
    created = {}

    def post_time(post, brief):
        time = timestamp(post.get("time")) if post else None
        if time is not None or not brief:
            return time
        brief_time = timestamp(brief.get("time"))
        if brief_time is not None:
            return brief_time
        return min((created[name] for name in brief["targets"] if name in created), default=None)

    own_posts = defaultdict(list)
    briefs = {}
    for post in posts:
        own_posts[post["agent"]].append(post)
        if post["kind"] == "brief":
            for target in post["targets"]:
                briefs.setdefault(target, post["preview"])
    finished = done_agents(posts)
    agents, dispatched = [], {}
    ordered = sorted(members, key=lambda name: not is_coordinator(name, members[name]))
    for rank, name in enumerate(ordered):
        member = members[name]
        cid = member.get("conversation_id")
        workspace = member_workspace(directory, cid)
        path = root / cid / ".system_generated" / "logs" / "transcript.jsonl" if valid_id(cid) else directory
        transcript = parse_transcript(path, signature(path) if valid_id(cid) else (), workspace)
        if (started := timestamp(member.get("created_at")) or timestamp(transcript["created_at"])) is not None:
            created[name] = started
        for task_id in transcript["dispatched_codex_ids"]:
            dispatched.setdefault(task_id, name)
        assignment = assignments.get(name) or briefs.get(name) or briefs.get("all")
        agent = member_agent(name, member, transcript, workspace, assignment, own_posts[name],
                             name in finished, summary["swarm_done"], rank)
        agent["is_prior_epoch"] = (epoch_start_seq > 1 and name in worker_names
                                   and name not in epoch_members and not agent["alive"])
        agents.append(agent)
        if include_detail and swarm_member == name:
            output["swarm_member_detail"] = build_swarm_member_detail(agent, transcript, posts)
    epoch_start_ts = post_time(epoch_start_post, epoch_brief)
    first_swarm_brief_ts = post_time(first_brief, first_brief)
    for task_id in sorted((dispatched.keys() | board_refs) & catalog.keys()):
        task = task_loader(task_id) if task_loader else catalog[task_id]
        if task:
            agent = codex_agent(task, len(agents))
            finished_ts = next((time for key in ("finished_at", "updated_at", "created_at")
                                if (time := timestamp(task.get(key))) is not None), None)
            standalone = task_id not in board_refs
            dispatcher = dispatched.get(task_id)
            before_swarm = (standalone and dispatcher is not None
                            and is_coordinator(dispatcher, members[dispatcher])
                            and finished_ts is not None and first_swarm_brief_ts is not None
                            and finished_ts < first_swarm_brief_ts - 120)
            before_epoch = (finished_ts is not None and epoch_start_ts is not None
                            and finished_ts < epoch_start_ts - 120)
            agent["is_prior_epoch"] = (not agent["alive"] and task_id not in epoch_refs and
                                       (before_swarm or (epoch_start_seq > 1 and
                                                         (before_epoch or (standalone and epoch_has_work)))))
            agents.append(agent)
    workers = [agent for agent in agents if agent["role"] != "coordinator" and not agent.get("is_system_helper")]
    if all(agent["is_prior_epoch"] for agent in workers):
        for agent in workers:
            agent["is_prior_epoch"] = False
    topology = build_topology(agents, posts, dispatched)
    cursors = {agent["agent_id"]: agent["last_read_seq"] for agent in agents if agent["kind"] == "swarm"}
    unread = {seq for edge in topology["edges"] if edge["target"] in cursors
              for seq in edge["seqs"] if seq > cursors[edge["target"]]}
    head = posts[-1]["seq"] if posts else 0
    # The coordinator chatting on later, unrelated turns must not revive a finished swarm.
    live_workers = any(agent["alive"] and agent["role"] != "coordinator" and not agent.get("is_system_helper")
                       for agent in agents)
    active = summary["active"] or (not summary["swarm_done"] and live_workers)
    visible_posts = [{**post, "text": post["text"][:12000]} for post in posts[-BOARD_POST_LIMIT:]]
    output["selected_swarm"] = {**summary, "active": active, "plan": plan, "agents": agents, "topology": topology,
                                "board": visible_posts, "board_head": head, "board_count": len(posts),
                                "board_first": posts[0]["seq"] if posts else 0,
                                "board_truncated": len(visible_posts) < len(posts),
                                "handoff_count": sum(post["kind"] != "brief" for post in posts),
                                "unread_count": len(unread)}
    return output
