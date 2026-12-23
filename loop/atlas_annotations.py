"""Native Atlas annotations for the currently authorized checkout."""

from contextlib import contextmanager
import json
from pathlib import Path

from . import code_service, index, native_atlas, native_atlas_preview, projects, workbench as W
from .evidence_redaction import redact
from .filelock import FileLock
from .tools import Tool, current_call
from .windows_paths import io_path
from .working_context import atlas_basis

from atlas_core.annotations import AnnotationStore, StructuralIndex, symbol_fingerprints_map
from atlas_core.boundaries import BoundaryError
from atlas_core.graph import build_annotation_plan, build_graph, module_paths_map, submodule_paths_map
from atlas_core.shared_projects import SharedProjects, resolve_git_repository, shared_cache_root
from atlas_core.ts_extractor import TypeScriptExtractionError
from atlas_core.turns import TurnLedger, baseline_is_current


def _store(auth):
    return AnnotationStore(Path(auth["path"]), shared_cache_root())


@contextmanager
def _source_errors():
    with native_atlas._safe_errors():
        try:
            yield
        except (BoundaryError, TypeScriptExtractionError) as error:
            raise W.Problem("atlas_source_invalid", "图谱无法核对源码、边界配置或编译器", 409) from error


def _current(auth):
    with _source_errors():
        return native_atlas_preview.workspace_snapshots(auth)


# snapshots 是调用方读过的 HEAD、检出快照和源码，annotations 是待应用的标注列表。
# AnnotationStore 写入前会调用 before_replace，再核对源码版本与权限；guard 供后台任务检查取消和期限。
def _write(auth, snapshots, annotations, *, clear=False, guard=None):
    snapshot = snapshots[1]
    if redact(annotations) != annotations:
        raise W.Problem("atlas_arguments", "白话标注包含敏感凭据，无法保存")

    def before_replace():
        if guard is not None:
            guard()
        _, latest, _ = _current(auth)
        if latest.revision != snapshot.revision:
            raise W.Problem("atlas_changed", "已扫描的源码发生变化，请重新读取后再保存白话", 409)
        if guard is not None:
            guard()
        native_atlas._recheck(auth)

    with _source_errors():
        try:
            store = _store(auth)
            notes = store.load()
            # 旧模块关系只有整份标注文件的时间可供追溯。第一次局部保存会
            # 改写这个时间，需趁它还在，按旧关系自身的版本固定当时的调用。
            if not clear and store.has_legacy_relations(notes):
                versions = store.legacy_relation_versions(notes, snapshot.files)
                _, verified = store.load_legacy_relation_baselines(versions)
                if versions.keys() - verified:
                    native_atlas_preview.annotation_graph(auth, snapshots=snapshots, guard=guard)
            structure = StructuralIndex(snapshot)
            return store.apply(
                annotations, live_files=snapshot.files, live_modules=module_paths_map(snapshot),
                live_submodules=submodule_paths_map(snapshot, annotations=notes),
                live_symbols=symbol_fingerprints_map(snapshot), structural_fp_fn=structure.fingerprint,
                clear=clear, before_replace=before_replace,
            )
        except BoundaryError:
            raise
        except ValueError as error:
            raise W.Problem("atlas_arguments", str(error)) from error


# expected_revision 由副核心扫描时取得，read_fingerprints 记录这次模型实际读取过的相对文件及其指纹。
# 文件和符号型标注都必须能回到这些已读文件，才能交给共享白话存储。
def apply_sidecar_annotations(auth, expected_revision, annotations, *, read_fingerprints, guard=None):
    if guard is not None:
        guard()
    snapshots = _current(auth)
    snapshot = snapshots[1]
    if snapshot.revision != expected_revision or any(
        snapshot.files.get(path) != fingerprint for path, fingerprint in read_fingerprints.items()
    ):
        raise W.Problem("atlas_changed", "图谱解读依据的源码已修改，请重新读取", 409)
    if not isinstance(annotations, list) or not annotations or not read_fingerprints:
        raise W.Problem("atlas_arguments", "读取当前图谱源码后才能保存白话")
    for row in annotations:
        if not isinstance(row, dict):
            raise W.Problem("atlas_arguments", "白话标注必须为对象")
        kind = row.get("targetType", "file")
        if kind in {"file", "symbol"}:
            target = row.get("target")
            if not isinstance(target, str) or target.split("#", 1)[0] not in read_fingerprints:
                raise W.Problem("atlas_evidence_scope", "先读取标注对应的源码文件", 403)
    return _write(auth, snapshots, annotations, guard=guard)


def _authority(session, root, resource_id):
    atlas_basis(session, current_call() or {})
    thread, _, _, _ = code_service.context_resource(root, resource_id, register_workspace=False)
    return native_atlas.authority(thread["id"], resource_id, projects.scope(thread["id"])["revision"])


def annotate(session, root, resource_id, annotations, *, clear=False):
    auth = _authority(session, root, resource_id)
    snapshots = _current(auth)
    saved = _write(auth, snapshots, annotations, clear=clear)
    native_atlas_preview._queue_publication(auth)
    return {"ok": True, "revision": snapshots[1].revision, **saved}


def annotation_plan(session, root, resource_id, *, include_tests=True, symbol_scope="core"):
    auth = _authority(session, root, resource_id)
    with _source_errors():
        _, after, _, graph = native_atlas_preview.annotation_graph(auth)
    try:
        plan = build_annotation_plan(graph, include_tests=include_tests, symbol_scope=symbol_scope)
    except ValueError as error:
        raise W.Problem("atlas_arguments", str(error)) from error
    native_atlas._recheck(auth)
    out = {"ok": True, "revision": after.revision, **plan}
    if not after.files:
        out["notice"] = "当前目录未包含可索引的源码文件（如非代码/纯文档目录），暂无可标注的图谱项。"
    return out


def turn_owner(conversation_id, resource_id, checkout):
    """Index key only. The caller still needs the corresponding live Atlas authority."""
    scope = json.dumps([conversation_id, resource_id, str(checkout)], ensure_ascii=False)
    return W.digest(scope.encode("utf-8"))


def turn_ledger(auth, *, existing_only=False):
    checkout = Path(auth["path"])
    owner = turn_owner(auth["conversationId"], auth["resourceId"], checkout)
    cache = index.atlas_graph_path(checkout).parent / "atlas-turns" / owner
    # TurnLedger creates its cache directory. Listing other authorized sessions
    # must not initialize a ledger just because they share the current repository.
    if existing_only:
        target = cache / SharedProjects.project_id(checkout) / "turns" / "ledger.json"
        if not io_path(target, tree=True).is_file():
            return None
    return TurnLedger(checkout, cache, path_for_io=lambda path: io_path(path, tree=True))


def _verify_revision(auth, revision):
    _, latest, _ = _current(auth)
    if latest.revision != revision:
        raise W.Problem("atlas_changed", "源码已变化，请重新读取后再记录图谱版本", 409)


def pin_baseline(auth, title=None):
    if title is not None and not isinstance(title, str):
        raise W.Problem("atlas_arguments", "基线标题必须为文字")
    if redact(title) != title:
        raise W.Problem("atlas_arguments", "基线标题包含敏感凭据，无法保存")
    with _source_errors():
        ledger = turn_ledger(auth)
        with FileLock(ledger.ledger_path.with_suffix(".lock")):
            _, after, raw = _current(auth)
            try:
                saved = ledger.pin_baseline(
                    head_snapshot=after, head_blobs=raw, title=title or "已封存干净基线",
                    before_replace=lambda: _verify_revision(auth, after.revision),
                )
            except BoundaryError:
                raise
            except ValueError as error:
                raise W.Problem("atlas_arguments", str(error)) from error
    return {"ok": True, "revision": after.revision, "baselineId": saved["id"],
            "title": saved["title"], "fileCount": len(after.files)}


def _retained_base(auth, ledger, files, revision):
    checkout = Path(auth["path"])
    if not all(native_atlas.allowed_path(checkout, path) for path in files):
        raise W.Problem("resource_denied", "当前资料范围已不允许读取旧图谱轮次的源码", 403)
    raw = {path: ledger.read_blob(digest) for path, digest in files.items()}
    if any(content is None for content in raw.values()):
        raise W.Problem("atlas_source_unavailable", "旧轮次缺少封存源码，无法用它作为本轮起点", 409)
    base = native_atlas_preview.snapshot_from_sources(auth, raw)
    if base.revision != revision:
        raise W.Problem("atlas_changed", "旧轮次的封存源码与图谱版本不一致", 409)
    return base


def record_turn(auth, *, title, kind, **options):
    if redact([title, kind, options]) != [title, kind, options]:
        raise W.Problem("atlas_arguments", "图谱轮次包含敏感凭据，无法保存")
    with _source_errors():
        ledger = turn_ledger(auth)
        with FileLock(ledger.ledger_path.with_suffix(".lock")):
            before, after, before_raw, head_raw = native_atlas_preview.workspace_sources(auth)
            latest, baseline = ledger.latest_turn(), ledger.get_baseline()
            if baseline_is_current(baseline, latest):
                before = _retained_base(auth, ledger, baseline["files"], baseline["revision"])
                before_raw = {}
            elif latest:
                before = _retained_base(auth, ledger, latest["headFiles"], latest["headRevision"])
                before_raw = {}
            impact = build_graph(before, after)["overview"]["impact"]
            try:
                saved = ledger.record_turn(
                    base_snapshot=before, head_snapshot=after, title=title, kind=kind, impact=impact,
                    base_blobs={path: raw for path, raw in before_raw.items()
                                if before.files[path] != after.files.get(path)}, head_blobs=head_raw,
                    before_replace=lambda: _verify_revision(auth, after.revision), **options,
                )
            except BoundaryError:
                raise
            except ValueError as error:
                raise W.Problem("atlas_arguments", str(error)) from error
    return {"ok": True, "revision": after.revision, "turnId": saved["id"],
            "seq": saved["seq"], "topicId": saved["topicId"], "changedCount": len(saved["changedPaths"])}


def request_run_turn(session, root, resource_id, *, title, kind, **options):
    from . import project_task_view

    auth = _authority(session, root, resource_id)
    if not isinstance(title, str) or not title.strip() or kind not in ("behavior", "fix", "architecture"):
        raise W.Problem("atlas_arguments", "请提供图谱轮次标题和有效类型")
    if redact([title, kind, options]) != [title, kind, options]:
        raise W.Problem("atlas_arguments", "图谱轮次包含敏感凭据，无法保存")
    source = current_call() or {}
    with project_task_view.action_gate(resource_id):
        view = project_task_view.lookup(auth["conversationId"], resource_id)
        if view is not None:
            with view.lock:
                view.guard()
                if view.record.get("backgroundShells") or view.changes():
                    run_id, action_id = source["runId"], source["actionId"]
                    revision = view.revision()
                    recovery = session.load().get("atlasTurnSettlement") or {}
                    intents = recovery["intents"] if recovery.get("runId") == run_id else {}
                    intents[action_id] = dict(
                        auth=auth, revision=revision, arguments=dict(title=title, kind=kind, **options),
                        state="pending",
                    )
                    session.save(atlasTurnSettlement=dict(runId=run_id, intents=intents))
                    return {"ok": True, "state": "pending", "revision": revision,
                            "message": "已登记图谱轮次，等该版本写回后再封存。"}
    return record_turn(auth, title=title, kind=kind, **options)


def settle_run_turns(session, run_id, writebacks):
    recovery = session.load().get("atlasTurnSettlement") or {}
    if recovery.get("runId") != run_id:
        return []
    for intent in recovery["intents"].values():
        if intent["state"] in {"recorded", "skipped", "failed"}:
            continue
        auth = intent["auth"]
        matching = [row for row in writebacks if row.get("resourceId") == auth["resourceId"]]
        version = next((row for row in matching if row.get("revision") == intent["revision"]
                        and row["state"] == "published"), None)
        if intent["state"] == "processing":
            intent.update(state="failed", reason="上次记录中断，请在图谱时间轴核对是否已登记。")
        elif version is None:
            if any(row["state"] == "published" for row in matching):
                reason = "写回的是后来修改过的草稿版本。"
            else:
                reason = "这版草稿没有写回项目。"
            intent.update(state="skipped", reason=reason)
        else:
            intent["state"] = "processing"
            session.save(atlasTurnSettlement=recovery)
            try:
                native_atlas._recheck(auth)
                receipt = record_turn(auth, **intent["arguments"])
            except W.Problem as error:
                intent.update(state="failed", reason=error.message)
            except (OSError, ValueError):
                intent.update(state="failed", reason="源码已经写回，图谱轮次未能保存。")
            else:
                intent.update(state="recorded", receipt=receipt)
        session.save(atlasTurnSettlement=recovery)
    return [dict(actionId=action_id, title=" ".join(intent["arguments"]["title"].split())[:120], state=intent["state"],
                 **({"receipt": intent["receipt"]} if intent["state"] == "recorded" else {"reason": intent["reason"]}))
            for action_id, intent in recovery["intents"].items()]


_AUTO_TURN_CODE_SUFFIXES = frozenset({".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts"})
_AUTO_TURN_TAIL_MARKERS = (
    "\n用日常语言直接回答所问。",
    "\n这是独立的只读证据追问。",
    "\n\n本轮可读取的资料",
    "\n本轮可读取的资料",
    "\n\n[跨引擎",
)


def _infer_turn_kind(text: str) -> str:
    low = str(text or "").lower()
    if any(k in low for k in ("修复", "修好", "报错", "异常", "崩溃", "bug", "fix", "hotfix", "排错", "排查")):
        return "fix"
    if any(k in low for k in ("重构", "拆分", "架构", "模块", "抽象", "迁移", "refactor", "architecture", "split")):
        return "architecture"
    return "behavior"


def _compact_clean_line(raw: str, limit: int) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    cut = len(s)
    for marker in _AUTO_TURN_TAIL_MARKERS:
        pos = s.find(marker)
        if 0 <= pos < cut:
            cut = pos
    s = s[:cut].strip()
    line = next((ln.strip().lstrip("#-*• ").strip() for ln in s.splitlines() if ln.strip()), "")
    if not line:
        return ""
    return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"


def auto_record_git_turn_if_needed(
    conversation_id: str,
    resource_id: str,
    checkout_path: str,
    *,
    task_text: str = "",
    final_text: str = "",
    changed_paths: list[str] | tuple[str, ...] = (),
    engine_label: str = "",
) -> dict | None:
    """零模型负担兜底：仅在绑定 Git 的代码仓库且本轮确有源码文件改动、且模型尚未主动调用 atlas_record_turn 时自动记录可读摘要。"""
    if not conversation_id or not resource_id or not checkout_path:
        return None
    root = Path(checkout_path)
    if resolve_git_repository(root) is None:
        return None
    code_paths = [
        str(p).replace("\\", "/")
        for p in (changed_paths or ())
        if isinstance(p, str) and Path(p).suffix.casefold() in _AUTO_TURN_CODE_SUFFIXES
    ]
    if not code_paths:
        return None
    try:
        scope = projects.scope(conversation_id)
        auth = native_atlas.authority(conversation_id, resource_id, scope["revision"])
    except Exception:
        return None
    try:
        with _source_errors():
            ledger = turn_ledger(auth)
            with FileLock(ledger.ledger_path.with_suffix(".lock")):
                before, after, before_raw, head_raw = native_atlas_preview.workspace_sources(auth)
                latest, baseline = ledger.latest_turn(), ledger.get_baseline()
                # 若模型本轮已对当前源码版本主动调用过 atlas_record_turn，绝不重复自动记录
                if latest and latest.get("headRevision") == after.revision:
                    return None
                if baseline_is_current(baseline, latest):
                    before = _retained_base(auth, ledger, baseline["files"], baseline["revision"])
                    before_raw = {}
                elif latest:
                    before = _retained_base(auth, ledger, latest["headFiles"], latest["headRevision"])
                    before_raw = {}
                if before.revision == after.revision:
                    return None
                impact = build_graph(before, after)["overview"]["impact"]
                if not (impact.get("changedFileCount") or 0):
                    return None
                clean_title = _compact_clean_line(task_text, 44)
                if not clean_title:
                    first_name = Path(code_paths[0]).name
                    clean_title = (
                        f"改动 {first_name}"
                        if len(code_paths) == 1
                        else f"改动 {first_name} 等 {len(code_paths)} 个源码文件"
                    )
                reply_brief = _compact_clean_line(final_text, 140)
                files_brief = ", ".join(Path(p).name for p in code_paths[:4])
                if len(code_paths) > 4:
                    files_brief += f" 等 {len(code_paths)} 个文件"
                prefix = f"[{engine_label}] " if engine_label else ""
                summary = f"{prefix}{reply_brief}（涉及：{files_brief}）" if reply_brief else f"{prefix}自动归档代码改动：{files_brief}"
                if redact([clean_title, summary]) != [clean_title, summary]:
                    summary = f"{prefix}自动归档代码改动：{files_brief}"
                    clean_title = f"改动 {Path(code_paths[0]).name} 等 {len(code_paths)} 个文件"
                saved = ledger.record_turn(
                    base_snapshot=before,
                    head_snapshot=after,
                    title=clean_title,
                    kind=_infer_turn_kind(f"{clean_title} {reply_brief}"),
                    impact=impact,
                    summary=summary[:280],
                    base_blobs={
                        path: raw for path, raw in before_raw.items()
                        if before.files[path] != after.files.get(path)
                    },
                    head_blobs=head_raw,
                    before_replace=lambda: _verify_revision(auth, after.revision),
                )
        return {
            "ok": True,
            "auto": True,
            "turnId": saved["id"],
            "seq": saved["seq"],
            "title": saved["title"],
            "changedCount": len(saved["changedPaths"]),
        }
    except Exception:
        return None


def install(session, root, registry):
    text = {"type": "string"}
    nullable_text = {"type": ["string", "null"]}
    resource_id = {**text, "description": "当前会话中的代码资料 ID"}
    submodule = {"type": "object", "properties": {
        "id": text, "name": text, "paths": {"type": "array", "items": text},
        "summary": nullable_text, "isHub": {"type": "boolean"}, "isTest": {"type": "boolean"},
    }, "required": ["name", "paths"], "additionalProperties": False}
    note = {"type": "object", "properties": {
        "targetType": {"type": "string", "enum": ["module", "submodule", "file", "symbol", "relation"]},
        "target": {**text, "description": "图谱目标 ID。文件填相对路径，符号填 路径#符号，关系填 起点->终点"},
        "summary": nullable_text, "name": nullable_text, "detail": nullable_text,
        "capabilities": {"type": "array", "items": text},
        "submodules": {"type": ["array", "null"], "items": submodule},
    }, "required": ["targetType", "target"], "additionalProperties": False}
    registry.add(Tool(
        "atlas_annotate",
        "为当前图谱中的模块、子模块、文件、符号或关系保存白话说明。内容须来自实际读到的代码。",
        {"type": "object", "properties": {
            "resource_id": resource_id,
            "annotations": {"type": "array", "items": note},
            "clear": {"type": "boolean"},
        }, "required": ["resource_id", "annotations"], "additionalProperties": False},
        lambda resource_id, annotations, clear=False: annotate(session, root, resource_id, annotations, clear=clear),
        zone="offflow", kind="meta",
    ))
    registry.add(Tool(
        "atlas_annotation_plan",
        "查看当前检出目录 Atlas 的四层白话覆盖率和待标注项。",
        {"type": "object", "properties": {
            "resource_id": resource_id, "include_tests": {"type": "boolean"},
            "symbol_scope": {"type": "string", "enum": ["core", "all"]},
        }, "required": ["resource_id"], "additionalProperties": False},
        lambda resource_id, **options: annotation_plan(session, root, resource_id, **options),
        zone="offflow", kind="read", readonly=True,
    ))
    registry.add(Tool(
        "atlas_pin_baseline",
        "把当前已落盘的源码封存为本会话的图谱比较起点。",
        {"type": "object", "properties": {"resource_id": resource_id, "title": text},
         "required": ["resource_id"], "additionalProperties": False},
        lambda resource_id, title=None: pin_baseline(_authority(session, root, resource_id), title),
        zone="offflow", kind="meta",
    ))
    registry.add(Tool(
        "atlas_record_turn",
        "仅在绑定 Git 的代码仓库完成实质性代码改动收尾时顺手调用一次，写入人类可读的标题、前后行为变化与风险；单纯问答、只读排查或非 Git 目录请勿调用，也无需每次细微编辑重复调用。",
        {"type": "object", "properties": {
            "resource_id": resource_id, "title": text, "kind": {"type": "string", "enum": ["behavior", "fix", "architecture"]},
            "summary": text, "beforeAfter": {"type": "object", "properties": {"before": text, "after": text},
                                              "required": ["before", "after"], "additionalProperties": False},
            "flows": {"type": "array", "items": {"type": "object"}},
            "risks": {"type": "array", "items": {"type": "object"}},
            "topicId": text, "topicTitle": text,
        }, "required": ["resource_id", "title", "kind"], "additionalProperties": False},
        lambda resource_id, title, kind, **options: request_run_turn(
            session, root, resource_id, title=title, kind=kind, summary=options.get("summary", ""),
            before_after=options.get("beforeAfter"), flows=options.get("flows"), risks=options.get("risks"),
            topic_id=options.get("topicId"), topic_title=options.get("topicTitle"),
        ),
        zone="offflow", kind="meta",
    ))
