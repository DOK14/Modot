"""User requirements, explicit task bindings and scoped public dialogue."""

# 主要引用方包括 `executor_core.py`。

import hashlib
import json
from pathlib import Path


def requirements_hash(material):
    # Workflow bookkeeping is not a change in what the user asked for.
    semantic = {key: material[key] for key in ("taskId", "revision", "entries", "requirements") if key in material}
    return hashlib.sha256(json.dumps(semantic, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


_PURE_RESUME_PHRASES = frozenset({
    "继续", "继续吧", "继续原任务", "接着做", "接着", "continue", "resume", "go on",
})


def is_substantive_resume_input(text, entries=()):
    """判断 resume 时用户是否带入了实质性新表述（非单纯“继续”口令、且与末条不完全重复）。"""
    if not isinstance(text, str):
        return False
    clean = text.strip()
    if not clean or clean.lower() in _PURE_RESUME_PHRASES:
        return False
    if entries and str(entries[-1].get("text") or "").strip() == clean:
        return False
    return True


def effective(previous, binding, original, incoming, checkpoint):
    """Persist user requirements and answers separately from compressed chat."""
    from . import evidence
    same = binding["kind"] != "new" and previous.get("taskId") == binding["id"]
    entries = list(previous.get("entries", [])) if same else []
    if not entries:
        entries.append(dict(kind="goal", text=evidence.redact(original)))
    if incoming and binding["kind"] not in {"new", "resume"}:
        redacted = evidence.redact(incoming)
        entry = dict(kind=binding["kind"], text=redacted)
        if checkpoint.get("waitQuestion"):
            entry["question"] = evidence.redact(checkpoint["waitQuestion"])
        # 对极短追加指令（如“补进去”），严格保持用户原话不改写，仅附上一条客观的上一轮答复摘录作上下文锚点。
        prev_final = checkpoint.get("final")
        if (binding["kind"] == "amend" and len(redacted.strip()) <= 24
                and isinstance(prev_final, str) and prev_final.strip()):
            entry["afterReply"] = _clip_middle(evidence.redact(prev_final.strip()), 90)
        entries.append(entry)
    material = dict(taskId=binding["id"], revision=binding["revision"], entries=entries)
    # 同一逻辑任务保留已整理要求；新增输入另标 normalizationPending，恢复本身不生成新要求。
    if same:
        for key in ("requirements", "normalizationHistory", "normalizedAt"):
            if key in previous:
                material[key] = previous[key]
        material["normalizationPending"] = (previous.get("normalizationPending", False)
            if binding["kind"] == "resume" else bool(incoming))
    return dict(material, contentHash=requirements_hash(material))


def restore_user_goals(checkpoint):
    """旧首问把开工时的资料也存成了目标。只用原消息的来源分段恢复用户原话。"""
    from .projects import RESOURCE_NOTICE
    tasks = checkpoint.get("dialogueTasks") or {}
    rows = [checkpoint, *tasks.get("tasks", {}).values(), *tasks.get("handoffs", {}).values()]
    pending = {}
    for row in rows:
        material = row.get("effectiveRequirements") or {}
        entries = material.get("entries")
        if entries and entries[0]["kind"] == "goal" and RESOURCE_NOTICE in entries[0]["text"]:
            pending.setdefault(entries[0]["text"], []).append(material)
    if not pending:
        return

    # 对照完整目标，不能按用户可能引用的提示词、目录名或编号截断正文。
    for msg in checkpoint.get("msgs", ()):
        if msg.get("role") != "user" or not isinstance(msg.get("content"), str):
            continue
        text = msg["content"]
        spans = msg.get("context_spans") or ()
        if not spans or spans[0][0] != "task" or not any(s[0] == "resources" for s in spans):
            continue
        _, start, end = spans[0]
        goal = text.removeprefix("[goal]\n")
        if goal not in pending or text[start:end] == goal:
            continue
        for material in pending.pop(goal):
            material["entries"][0]["text"] = text[start:end]
            material["contentHash"] = requirements_hash(material)
            if material is checkpoint.get("effectiveRequirements"):
                checkpoint["task"] = effective_text(material)
        if not pending:
            break


def effective_text(material):
    def _format_entry(entry):
        prefix = ""
        if entry.get("question"):
            prefix += "待答问题：" + str(entry["question"]) + "\n"
        if entry.get("afterReply"):
            prefix += "（紧接上一条答复：「" + str(entry["afterReply"]) + "」）\n"
        return "[" + entry["kind"] + "]\n" + prefix + entry["text"]

    history = "\n\n".join(_format_entry(entry) for entry in material["entries"])
    # 当前有效/撤销要求先于历史来源展示，待整理的新输入也保留，避免旧计划重新变成当前指令。
    if material.get("requirements"):
        active = "\n".join(i["id"] + ": " + i["text"] for i in material["requirements"] if i["status"] == "active")
        withdrawn = "\n".join(i["id"] + ": " + i["text"] for i in material["requirements"] if i["status"] == "withdrawn")
        pending = ("\n新增输入尚待整理，须同时满足或据明确更正更新以上义务：\n" + material["entries"][-1]["text"]
                   if material.get("normalizationPending") else "")
        return "当前有效要求：\n" + active + "\n已撤销（不再执行）：\n" + withdrawn + pending + "\n历史来源（不得重新当作当前指令）：\n" + history
    return history

def requirements_page(material, after=0):
    """One plain-text view for native and legacy readers; stored JSON stays intact."""
    from .workbench import Problem
    material = material or {}
    text = effective_text(dict(material, entries=material.get('entries') or []))
    if type(after) is not int or not 0 <= after <= len(text):
        raise Problem('invalid_cursor', '需求读取位置无效')
    end = min(after + 12000, len(text))
    return dict(ok=True, text=text[after:end], next=end, hasMore=end < len(text),
                taskId=material.get('taskId'), revision=material.get('revision'),
                contentHash=material.get('contentHash') or requirements_hash(material),
                entryCount=len(material.get('entries') or []))


def _goal_positions(messages, goal):
    if not goal:
        return []
    positions = []
    for index, message in enumerate(messages):
        text = message.get("content")
        if message.get("role") == "user" and isinstance(text, str) and (
                text == goal or any(text[left:right] in (goal, "[goal]\n" + goal)
                                    for name, left, right in message.get("context_spans", ())
                                    if name in ("task", "dialogue"))):
            positions.append(index)
    return positions


def _logged_start(directory, logical_run, messages):
    from . import event_index, evidence
    if not logical_run or directory is None or not (directory/'events.jsonl').is_file():
        return None
    with evidence.projection(directory) as (db, _):
        row = db.execute('SELECT data FROM progress_runs WHERE id=?', (logical_run,)).fetchone()
        ref = json.loads(row[0]).get('goalSource', {}).get('record', {}) if row else {}
    if 'offset' not in ref:
        return None
    rows, _, _ = event_index.page(
        directory/'events.jsonl', after_position=ref['offset']-1, limit=128, background_verify=False
    )
    if (not rows or rows[0].get('sourceOffset') != ref['offset'] or
            rows[0].get('run_id') != logical_run or rows[0].get('act') != 'user'):
        return None
    user = rows[0]
    goal = user.get('recordText') or (user.get('text') if not user.get('truncated') else None)
    positions = _goal_positions(messages, goal)
    if len(positions) == 1:
        return positions[0]
    # Identical user wording can start different tasks. Join the original run's
    # call ID to its owning user message instead of choosing a textual match.
    calls = {row['call_id'] for row in rows if row.get('act') == 'tool' and row.get('call_id')
             and row.get('run_id') == logical_run and not (row.get('agent_id') or row.get('childId'))}
    owners = set()
    user_position = None
    for index, message in enumerate(messages):
        if message.get('role') == 'user':
            user_position = index
        if user_position in positions and any(call.get('id') in calls for call in message.get('tool_calls') or []):
            owners.add(user_position)
    return owners.pop() if len(owners) == 1 else None


def message_start(checkpoint, kind, directory=None, *, text=""):
    """Index in the retained thread, independent of the model's working messages."""
    messages = checkpoint.get("msgs") or []
    if kind in {"new", "select"}:
        return len(messages)
    binding = checkpoint.get("taskInput") or {}
    if "messageStart" in binding:
        start = binding["messageStart"]
        if type(start) is not int or not 0 <= start <= len(messages):
            raise ValueError("当前任务的消息起点与会话记录不符")
        return start
    entries = (checkpoint.get("effectiveRequirements") or {}).get("entries") or []
    goal = next((item.get("text") for item in entries if item.get("kind") == "goal"), None)
    matches = _goal_positions(messages, goal)
    if len(matches) == 1:
        return matches[0]
    logged = _logged_start(directory, binding.get('id') or checkpoint.get('run_id'), messages)
    if logged is not None:
        return logged
    # With several potential user turns and no reliable join, expose the originals
    # through history and restore the effective requirement separately.
    turns = [i for i, msg in enumerate(messages) if msg.get('role') == 'user']
    return turns[0] if len(turns) == 1 else len(messages)


def lost_reads(checkpoint, current, directory, start, *, text=""):
    """Check scope before reusing messages that can quote earlier tool output."""
    from . import projects
    previous = (checkpoint.get("taskInput") or {}).get("readBindings")
    if previous is None:
        previous = projects.retained_run_reads(directory, checkpoint.get("run_id"), "executor")
    if previous is None:
        # A legacy checkpoint without a request scope can still identify a
        # resource in the original call. Unattributable outputs stay archived.
        previous = {}
        for msg in checkpoint.get("msgs", [])[start:]:
            for call in msg.get("tool_calls") or []:
                try:
                    args = json.loads(call["function"]["arguments"])
                    ids = args.get("resource_ids", [])
                    refs = ([args["resource_id"]] if "resource_id" in args else []) + ids
                    if not refs or not all(isinstance(rid, str) for rid in refs):
                        return True
                    previous.update(dict.fromkeys(refs))
                except (ValueError, TypeError, AttributeError, KeyError):
                    return True
    return not projects.covers_reads(current, previous)


def _previous_public_input(directory, run_id, seq):
    from . import event_index
    from .context_archive import dialogue_source, public_turn

    if not run_id:
        return ""
    # Existing checkpoints predate the sequence pointer. Only inspect a bounded
    # tail for those records, and omit the quote if its source cannot be confirmed.
    cursor = (dict(after=seq - 1, before=seq + 1, limit=1)
              if type(seq) is int and seq > 0 else dict(tail=True, limit=256))
    try:
        rows, _, _ = event_index.page(directory / "events.jsonl", background_verify=False, **cursor)
    except OSError:
        return ""
    for row in reversed(rows):
        if row.get("run_id") == run_id and row.get("act") == "user" and public_turn(row, 1):
            return dialogue_source(row)[0][:500]
    return ""


def _clip_middle(text, limit, *, head_ratio=0.4):
    if not isinstance(text, str):
        return ""
    text = text.strip()
    if len(text) <= limit:
        return text
    if limit <= 16:
        return text[:limit]
    head = max(1, int((limit - 5) * head_ratio))
    tail = max(1, limit - 5 - head)
    return text[:head] + "\n[…]\n" + text[-tail:]


def previous_public_exchange(checkpoint, directory):
    """Return one bounded public exchange and the scope needed to see it."""
    from . import projects
    from .evidence_redaction import redact

    final = checkpoint.get("final")
    if (checkpoint.get("status") != "success" or not checkpoint.get("public_reply_persisted")
            or not isinstance(final, str) or not final.strip()):
        return None
    task = checkpoint.get("taskInput") or {}
    run_id = checkpoint.get("run_id")
    bindings = task.get("readBindings")
    if bindings is None:
        bindings = projects.retained_run_reads(directory, run_id, "executor")
    if bindings is None:
        return None
    user = _previous_public_input(directory, run_id, task.get("userMessageSeq"))
    final = redact(final)
    if len(final) > 2000:
        final = final[:800] + "\n[…]\n" + final[-1200:]
    payload = {"上一条用户原话": user[:500]}
    model = str(checkpoint.get("model") or "").strip()
    if model:
        payload["回复模型"] = model
    payload["上一轮公开答复"] = final
    return json.dumps(payload, ensure_ascii=False), bindings


def recent_public_dialogue(checkpoint, directory, *, exclude_run_ids=None, exclude_task_id=None,
                           max_turns=8, max_pages=8):
    """Collect recent public user/assistant turns across runs with per-turn read scopes.

    Unlike single-turn previous_public_exchange, this preserves a rolling multi-turn
    window (including unfinished/paused runs) while stripping heavy tool outputs so
    lightweight conversation continuity survives short pings ("还在吗") and explicit
    topic switches without leaking revoked read scopes.
    """
    from . import event_index
    from .context_archive import dialogue_source, public_turn, reply_source
    from .evidence_redaction import redact

    excluded = {rid for rid in (exclude_run_ids or ()) if isinstance(rid, str) and rid}
    directory = Path(directory) if directory is not None else None
    events_path = (directory / "events.jsonl") if directory is not None else None

    # Gather bounded recent events walking backward in pages (fast even on huge logs).
    collected_rows = []
    if events_path is not None and events_path.is_file():
        before_pos = None
        seen_user_runs = set()
        for _ in range(max_pages):
            try:
                rows, _, _ = event_index.page(
                    events_path, tail=True, limit=400, before_position=before_pos, background_verify=False
                )
            except OSError:
                break
            if not rows:
                break
            collected_rows = rows + collected_rows
            for row in rows:
                rid = row.get("run_id")
                if isinstance(rid, str) and rid and rid not in excluded:
                    if row.get("act") == "user" and public_turn(row, 1):
                        seen_user_runs.add(rid)
            first_pos = rows[0].get("sourceOffset")
            if not isinstance(first_pos, int) or first_pos <= 0:
                break
            if len(seen_user_runs) >= max_turns + 1:
                break
            before_pos = first_pos

    runs = {}
    order = []
    for row in collected_rows:
        rid = row.get("run_id")
        if not isinstance(rid, str) or not rid or rid in excluded:
            continue
        if row.get("agent_id") or row.get("childId"):
            continue
        act = row.get("act")
        if act not in {"user", "say", "ask_human", "end", "task_input", "llm", "model_request_sent"}:
            continue
        bucket = runs.get(rid)
        if bucket is None:
            bucket = {
                "runId": rid, "taskId": "", "user": "", "reply": "",
                "status": "", "why": "", "question": "", "model": "", "replyTime": "",
            }
            runs[rid] = bucket
            order.append(rid)
        if act == "task_input":
            tid = row.get("id")
            if isinstance(tid, str) and tid:
                bucket["taskId"] = tid
        elif act == "llm":
            m = str(row.get("model") or "").strip()
            if m:
                bucket["model"] = m
        elif act == "model_request_sent":
            m = str(row.get("modelName") or "").strip()
            if m and not bucket["model"]:
                bucket["model"] = m
        elif act == "user" and public_turn(row, 1):
            text = dialogue_source(row)[0].strip()
            if text:
                bucket["user"] = text
        elif act == "say" and public_turn(row, 1):
            text = dialogue_source(row)[0].strip()
            if text:
                bucket["reply"] = text
                bucket["replyEvent"] = row
                m = str(row.get("model") or "").strip()
                if m:
                    bucket["model"] = m
                t_val = str(row.get("t") or "").strip()
                if t_val:
                    bucket["replyTime"] = t_val
        elif act == "ask_human":
            q = redact(str(row.get("question") or "")).strip()
            if q:
                bucket["question"] = q
                bucket["questionEvent"] = row
        elif act == "end":
            st = str(row.get("status") or "").strip()
            if st:
                bucket["status"] = st
            why = redact(str(row.get("why") or "")).strip()
            if why:
                bucket["why"] = why
                bucket["whyEvent"] = row

    # Fallback/supplement from latest checkpoint (handles legacy checkpoints or tests without say events).
    cp = checkpoint or {}
    cp_rid = cp.get("run_id")
    cp_task = cp.get("taskInput") or {}
    if isinstance(cp_rid, str) and cp_rid and cp_rid not in excluded:
        bucket = runs.get(cp_rid)
        if bucket is None:
            bucket = {
                "runId": cp_rid, "taskId": cp_task.get("id") or "", "user": "", "reply": "",
                "status": "", "why": "", "question": "", "model": "", "replyTime": "",
            }
            runs[cp_rid] = bucket
            order.append(cp_rid)
        if not bucket.get("model") and isinstance(cp.get("model"), str) and cp["model"].strip():
            bucket["model"] = cp["model"].strip()
        if not bucket["taskId"] and cp_task.get("id"):
            bucket["taskId"] = str(cp_task["id"])
        if not bucket["user"] and directory is not None:
            bucket["user"] = _previous_public_input(directory, cp_rid, cp_task.get("userMessageSeq")).strip()
        final = cp.get("final")
        if (not bucket["reply"] and cp.get("status") == "success"
                and cp.get("public_reply_persisted") and isinstance(final, str) and final.strip()):
            bucket["reply"] = redact(final).strip()
        if not bucket["status"] and cp.get("status"):
            bucket["status"] = str(cp.get("status"))
        if not bucket["question"] and isinstance(cp.get("waitQuestion"), str) and cp["waitQuestion"].strip():
            bucket["question"] = redact(cp["waitQuestion"]).strip()

    # Keep only non-excluded logical tasks with real public content.
    filtered = []
    for rid in order:
        bucket = runs[rid]
        if exclude_task_id and bucket["taskId"] == exclude_task_id:
            continue
        if bucket["user"] or bucket["reply"]:
            filtered.append(bucket)
    if not filtered:
        return None

    selected = filtered[-max_turns:]
    last_reply_idx = max((i for i, b in enumerate(selected) if b["reply"]), default=-1)
    entries = []
    for idx, bucket in enumerate(selected):
        entry = {}
        if bucket["user"]:
            entry["user"] = _clip_middle(bucket["user"], 600, head_ratio=0.6)
        if bucket["status"] and bucket["status"] != "success":
            entry["status"] = bucket["status"]
        if bucket.get("model"):
            entry["model"] = bucket["model"]
        if bucket.get("replyTime"):
            entry["replyTime"] = bucket["replyTime"]
        # 每条公开内容各自对应当时的请求。只保留来源和日志位置，后续每次发包再查授权。
        bindings = cp_task.get("readBindings") if bucket["runId"] == cp_rid else None
        requests = {}
        for field, limit in (("reply", 2000 if idx == last_reply_idx else 800), ("question", 300), ("why", 180)):
            if not bucket[field] or (field == "why" and "status" not in entry):
                continue
            event = bucket.get(field + "Event")
            if directory is not None and event:
                source = reply_source(event, directory, requests)
                if source is not None:
                    entry.setdefault("_sources", {})[field] = (source, event["sourceOffset"])
            if field in entry.get("_sources", {}) or bindings is not None:
                entry[field] = _clip_middle(bucket[field], limit, head_ratio=0.4 if field == "reply" else 0.6)
        if entry:
            entries.append((entry, bindings))
    return entries or None


def render_recent_dialogue(entries, live_bindings, *, directory=None, max_chars=6000):
    """Filter per-turn replies against live read bindings and pack into a bounded JSON block."""
    from . import context_archive, projects, workbench as W

    if not entries:
        return None
    allowed = root = None
    scopes = {}

    def readable(entry, field, fallback):
        nonlocal allowed, root
        origin = entry.get("_sources", {}).get(field)
        if origin is None:
            return fallback is not None and projects.covers_reads(live_bindings, fallback)
        source, offset = origin
        if projects.covers_reads(live_bindings, source.bindings):
            return True
        if directory is None:
            return False
        if allowed is None:
            thread = projects.conversation(directory.name)
            root = W.workspace(thread['workspaceId'])['path']
            allowed = projects.receipt_resources(directory.name)
        return context_archive.source_visible(source, offset, directory, allowed, scopes, root)

    visible = []
    for entry, reply_bindings in entries:
        item = {}
        if entry.get("user"):
            item["用户"] = entry["user"]
        if entry.get("reply") and readable(entry, "reply", reply_bindings):
            if entry.get("model"):
                item["回复模型"] = entry["model"]
            if entry.get("replyTime"):
                item["回复时间"] = entry["replyTime"]
            item["答复"] = entry["reply"]
        if entry.get("question") and readable(entry, "question", reply_bindings):
            item["待答问题"] = entry["question"]
        if entry.get("status") and "答复" not in item:
            if entry.get("model"):
                item["回复模型"] = entry["model"]
            item["状态"] = entry["status"]
            # B3：end.why 可能包含旧模型对已撤权资料的提问摘要，必须与答复/待答问题同受读权限闸门约束。
            if entry.get("why") and readable(entry, "why", reply_bindings):
                item["说明"] = entry["why"]
        if item:
            visible.append(item)
    if not visible:
        return None

    # Pack from newest backward within max_chars; always preserve at least the latest turn.
    kept = []
    for item in reversed(visible):
        trial = [item, *kept]
        encoded = json.dumps({"近期公开对话": trial}, ensure_ascii=False)
        if len(encoded) <= max_chars or not kept:
            kept = trial
        else:
            break
    return json.dumps({"近期公开对话": kept}, ensure_ascii=False)


def classify(text, checkpoint, *, steering=False, directory=None):
    """A message with history needs a main-model choice, regardless of its wording."""
    return "select" if checkpoint.get("run_id") else "new"


def bind(previous, kind, run_id, checkpoint, *, text="", directory=None):
    same = kind in {"answer", "answer_amend", "amend", "resume"} and checkpoint.get("run_id")
    result = {
        "id": (previous.get("id") or checkpoint["run_id"]) if same else run_id,
        "revision": (previous.get("revision", 1) + int(kind in {"answer_amend", "amend"})) if same else 1,
        "kind": kind,
        "previousRunId": checkpoint.get("run_id"),
        "previousStatus": checkpoint.get("status"),
        "questionRunId": checkpoint.get("run_id") if kind in {"answer", "answer_amend"} else None,
    }
    return result
