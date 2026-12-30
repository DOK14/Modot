"""Last-turn rewind route handler and end-to-end rewind orchestration."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import re
import shutil
import time
from typing import Any
import uuid

from . import _tr

def rewind_route(thread: dict[str, Any], body: Any, sv: Any) -> tuple[int, dict[str, Any]]:
    _tr()._assert_rewind_allowed(thread)
    if body is None:
        body = {}
    if not isinstance(body, dict):
        raise _tr().W.Problem("invalid_arguments", "撤回请求体必须是 JSON 对象")

    target = body.get("target", "last_turn")
    if target not in ("last_turn", "queued"):
        raise _tr().W.Problem("invalid_arguments", "target 仅支持 last_turn 或 queued")

    if "restoreFiles" in body and body["restoreFiles"] is not None and type(body["restoreFiles"]) is not bool:
        raise _tr().W.Problem("invalid_arguments", "restoreFiles 必须是布尔值")
    if "stopIfRunning" in body and body["stopIfRunning"] is not None and type(body["stopIfRunning"]) is not bool:
        raise _tr().W.Problem("invalid_arguments", "stopIfRunning 必须是布尔值")

    cid = thread["id"]
    run_dir = sv._resolve_sid(cid) if sv is not None and hasattr(sv, "_resolve_sid") else None
    if run_dir is None or not _tr().io_path(Path(run_dir)).is_dir():
        raise _tr().W.Problem("not_found", "会话运行目录不存在", 404)
    run_dir = Path(run_dir)

    if target == "queued":
        return _tr()._cancel_single_queued(thread, run_dir, body)
    if "rewindId" in body and (not isinstance(body["rewindId"], str)
                               or not re.fullmatch(r"[0-9a-f]{16}", body["rewindId"])):
        raise _tr().W.Problem("invalid_arguments", "rewindId 应为 16 位小写十六进制字符串")

    # Reserve the ID before stopping anything or clearing queued input. A client
    # can recover with this ID even if the process dies before returning a reply.
    rewind_id = body.get("rewindId") or uuid.uuid4().hex[:16]
    backup_dir = _tr()._backups_dir(run_dir) / rewind_id
    if "rewindId" in body and _tr()._rewind_history_path(run_dir).is_file():
        history = _tr().W.read(_tr()._rewind_history_path(run_dir)) or {}
        records = history.get("rewinds") or [] if isinstance(history, dict) else []
        if any(r.get("rewindId") == rewind_id for r in records if isinstance(r, dict)):
            raise _tr().W.Problem("rewind_id_conflict", "该撤回标识已使用，未重复执行", 409)
    try:
        backup_dir.mkdir(parents=True, exist_ok=False)
    except FileExistsError as exc:
        raise _tr().W.Problem("rewind_id_conflict", "该撤回标识已使用，未重复执行", 409) from exc
    try:
        return _tr()._rewind_last_turn(thread, body, sv, run_dir, backup_dir)
    finally:
        # Only a reservation that never produced a backup can be removed.
        try:
            backup_dir.rmdir()
        except OSError:
            pass


def _rewind_last_turn(thread: dict[str, Any], body: dict[str, Any], sv: Any,
                      run_dir: Path, backup_dir: Path) -> tuple[int, dict[str, Any]]:
    cid = thread["id"]
    rewind_id = backup_dir.name
    restore_files = True if body.get("restoreFiles") is None else bool(body["restoreFiles"])
    stop_if_running = True if body.get("stopIfRunning") is None else bool(body["stopIfRunning"])
    expected_generation = str(body.get("expectedGeneration") or "").strip()
    expected_run_id = str(body.get("expectedRunId") or "").strip()

    events_path = run_dir / "events.jsonl"

    # 停止前先做轻量并发代际/轮次校验，防止旧页面误杀新轮次
    if expected_generation:
        cur_gen = _tr()._current_generation(events_path)
        if cur_gen != expected_generation:
            raise _tr().W.Problem("generation_conflict", "会话历史已发生变化，请刷新后重试撤回", 409)
    if expected_run_id:
        preview_turn = _tr()._locate_last_user_turn(events_path)
        running_rid = str(_tr().W.RT.read(run_dir).get("run_id") or "").strip()
        preview_rid = (preview_turn or {}).get("runId") or ""
        if expected_run_id not in {preview_rid, running_rid}:
            raise _tr().W.Problem("run_mismatch", "最后一条用户消息已变化，请刷新后重试撤回", 409)

    # 阶段 0：全程无外层全局锁停止运行中的子进程与暖池，避免阻塞无关会话或引发回调互锁
    stopped_running = False
    if _tr()._is_run_active(run_dir, sv):
        if not stop_if_running:
            raise _tr().W.Problem("active_run", "当前会话正在运行，请先停止或启用 stopIfRunning", 409)
        _tr()._stop_running_for_rewind(thread, run_dir, sv)
        stopped_running = True

    # 阶段 1：仅获取单会话 launch.lock + rewind.lock 串行化本会话写操作
    with _tr()._session_launch_lock(run_dir) as admitted:
        if not admitted:
            raise _tr().W.Problem("launch_busy", "会话正在启动，请稍后重试撤回", 409)
        if _tr()._is_run_active(run_dir, sv):
            raise _tr().W.Problem("active_run", "会话仍有运行尚未退出，请稍后重试", 409)

        with _tr().FileLock(run_dir / "rewind.lock"):
            fresh_thread = (_tr().W.registry().get("threads") or {}).get(cid)
            if not isinstance(fresh_thread, dict):
                raise _tr().W.Problem("not_found", "对话不存在", 404)
            if fresh_thread.get("deletionPending"):
                raise _tr().W.Problem("archive_cleanup_pending", "会话正在删除，无法撤回", 409)
            _tr()._assert_rewind_allowed(fresh_thread)

            # 再次清理残留排队与插话/控制文件
            _tr()._cancel_all_waiting_queued(run_dir)
            for residual in ("interrupt.json", "think.txt", "thinking.txt", "stream.txt"):
                try:
                    _tr().io_path(run_dir / residual).unlink(missing_ok=True)
                except OSError:
                    pass
            try:
                from .. import control as CTRL

                CTRL.clear(run_dir)
            except Exception:
                pass

            if expected_generation:
                cur_gen = _tr()._current_generation(events_path)
                if cur_gen != expected_generation:
                    raise _tr().W.Problem("generation_conflict", "会话历史已发生变化，请刷新后重试撤回", 409)

            scanned_lines = _tr()._scan_event_lines(events_path)
            turn_info = _tr()._locate_last_user_turn(events_path)
            if turn_info is None:
                raise _tr().W.Problem("nothing_to_rewind", "当前会话没有可撤回的用户消息", 409)

            rewound_run_id = turn_info["runId"]
            if expected_run_id and rewound_run_id and rewound_run_id != expected_run_id:
                raise _tr().W.Problem("run_mismatch", "最后一条用户消息已变化，请刷新后重试撤回", 409)

            checkpoint = _tr().load_turn_checkpoint(run_dir, rewound_run_id) if rewound_run_id else None
            pre_generation = _tr()._current_generation(events_path)
            had_events = _tr().io_path(events_path).is_file()

            # 计算精确截断偏移（必要时安全对齐到检查点偏移）
            cut_offset = int(turn_info["cutOffset"])
            if checkpoint is not None:
                cp_off = int(checkpoint.get("eventsOffset", cut_offset))
                if 0 <= cp_off < cut_offset:
                    raw_all = _tr().io_path(events_path).read_bytes() if had_events else b""
                    middle = raw_all[cp_off:cut_offset]
                    safe_align = True
                    for raw_ln in middle.splitlines():
                        if not raw_ln.strip():
                            continue
                        try:
                            obj = json.loads(raw_ln)
                        except Exception:
                            safe_align = False
                            break
                        if not isinstance(obj, dict):
                            safe_align = False
                            break
                        if rewound_run_id and str(obj.get("run_id") or "").strip() != rewound_run_id:
                            safe_align = False
                            break
                        if obj.get("act") not in _tr()._PRELUDE_ACTS:
                            safe_align = False
                            break
                    if safe_align:
                        cut_offset = cp_off

            # 阶段 2：下游 forkOf 分叉前置校验（若会截断已被子分支引用的前缀，直接 409 拒绝且零修改）
            _tr()._assert_forks_allow_cut(cid, cut_offset, scanned_lines)

            # 阶段 3：构建完整备份目录 + 预备份全部工作区 after-blobs，并落盘初始 manifest.json
            orig_events_bytes = _tr().io_path(events_path).read_bytes() if had_events else b""
            if had_events:
                _tr()._atomic_write_bytes(backup_dir / "events.jsonl", orig_events_bytes)

            session_path = run_dir / "session.json"
            had_session = _tr().io_path(session_path).is_file()
            existing_session: dict[str, Any] = {}
            if had_session:
                raw_sess = _tr().io_path(session_path).read_bytes()
                _tr()._atomic_write_bytes(backup_dir / "session.json", raw_sess)
                try:
                    parsed_sess = json.loads(raw_sess.decode("utf-8"))
                    if isinstance(parsed_sess, dict):
                        existing_session = parsed_sess
                except Exception:
                    existing_session = {}

            runtime_path = run_dir / "runtime.json"
            had_runtime = _tr().io_path(runtime_path).is_file()
            if had_runtime:
                _tr()._atomic_write_bytes(backup_dir / "runtime.json", _tr().io_path(runtime_path).read_bytes())

            task_md_path = run_dir / "task.md"
            had_task_md = _tr().io_path(task_md_path).is_file()
            if had_task_md:
                _tr()._atomic_write_bytes(backup_dir / "task.md", _tr().io_path(task_md_path).read_bytes())

            cur_reg_thread = copy.deepcopy((_tr().W.registry().get("threads") or {}).get(cid) or {})
            thread_meta_backup = {
                k: copy.deepcopy(cur_reg_thread[k])
                for k in (
                    "engineBinding",
                    "cliEngineBinding",
                    "externalSessions",
                    "engineWatermarks",
                    "cliRewindNeedsContext",
                    "lastDiffSummary",
                )
                if k in cur_reg_thread
            }

            # 仅只读规划并预备份 workspace after-blobs，此时绝不改写任何工作区文件
            ws_plans, early_file_summary, planned_file_changes = _tr()._plan_workspaces_rollback(
                run_dir,
                checkpoint,
                restore_files=restore_files,
                cid=cid,
                thread=fresh_thread,
                events_path=events_path,
                cut_offset=cut_offset,
                run_id=rewound_run_id,
            )

            manifest_path = backup_dir / "manifest.json"
            backup_hashes = {"events.jsonl": _tr()._sha256_bytes(orig_events_bytes)} if had_events else {}
            for name, present in (("session.json", had_session), ("runtime.json", had_runtime), ("task.md", had_task_md)):
                if present:
                    backup_hashes[name] = _tr()._sha256_file_stream(backup_dir / name)[0]
            manifest: dict[str, Any] = {
                "version": 2,
                "rewindId": rewind_id,
                "createdAt": time.time(),
                "conversationId": cid,
                "rewoundRunId": rewound_run_id,
                "restoreFiles": restore_files,
                "cutOffset": cut_offset,
                "preRewindGeneration": pre_generation,
                "postRewindGeneration": "",
                "postRewindSize": cut_offset if had_events else 0,
                "postRewindTotal": 0,
                "hadEvents": had_events,
                "hadSession": had_session,
                "hadRuntime": had_runtime,
                "hadTaskMd": had_task_md,
                "backupHashes": backup_hashes,
                "threadMeta": thread_meta_backup,
                "plannedFileChanges": planned_file_changes,
                "appliedFileChanges": [],
                "fileChanges": planned_file_changes,
                "skippedFileChanges": [],
                "forkUpdates": [],
                "status": "preparing",
                "undone": False,
            }
            _tr().atomic_json(manifest_path, manifest)

            # 阶段 4：先截断 events.jsonl（Windows 读句柄占锁时自动降级就地校验截断），失败时零工作区改动
            try:
                with _tr().FileLock(run_dir / "events.lock"):
                    if had_events:
                        prefix_bytes = orig_events_bytes[:cut_offset]
                        _tr()._write_events_bytes_safe(events_path, prefix_bytes, is_truncate=True)
                    else:
                        _tr()._write_events_bytes_safe(events_path, b"", is_truncate=False)
            except OSError as exc:
                shutil.rmtree(backup_dir, ignore_errors=True)
                _tr()._gc_orphan_blobs(run_dir)
                raise _tr().W.Problem(
                    "events_locked",
                    f"会话日志正被其他进程独占锁定，未修改任何磁盘文件，请稍后重试（{exc}）",
                    409,
                ) from exc

            _, post_total, new_meta = _tr().EI.page(events_path, limit=1, tail=True, background_verify=False)
            _tr().EI.count_snapshot(events_path)
            new_generation = str(new_meta.get("generation") or "empty")
            post_events_size = int(_tr().io_path(events_path).stat().st_size) if _tr().io_path(events_path).is_file() else 0

            # 同步更新所有未受影响下游 forkOf 子分支的 generation，确保其持续 200 OK
            fork_updates = _tr()._sync_downstream_fork_generations(
                cid,
                max_preserved_offset=cut_offset,
                old_generations={pre_generation} if pre_generation else set(),
                new_generation=new_generation,
            )

            # 立即更新并落盘 manifest.json（含完整预备份 fileChanges），即使后续磁盘回滚遇异常也能一键 /rewind/undo
            manifest.update({
                "postRewindGeneration": new_generation,
                "postRewindSize": post_events_size,
                "postRewindTotal": int(post_total),
                "forkUpdates": fork_updates,
                "status": "events_committed",
            })
            _tr().atomic_json(manifest_path, manifest)

            # 阶段 5：关闭旧外部 CLI 暖池，清空所有历史引擎 externalSessionId/externalSessions 并标记 cliRewindNeedsContext
            closed_pools: dict[str, bool] = {}
            try:
                from .. import cli_warm_pool as _CWP

                closed_pools = _CWP.close_conversation_everywhere(cid, graceful=False) or {}
            except Exception:
                closed_pools = {}

            rewound_engine = str(turn_info.get("rewoundEngine") or "").strip().lower()
            cli_session_reset = False

            def _reset_cli_meta(data):
                nonlocal cli_session_reset
                th = (data.get("threads") or {}).get(cid)
                if not isinstance(th, dict):
                    return
                eb = th.get("engineBinding")
                ceb = th.get("cliEngineBinding")
                ext_map = th.get("externalSessions")
                wm_map = th.get("engineWatermarks")

                had_ext_sid = False

                if isinstance(eb, dict):
                    if eb.pop("externalSessionId", None):
                        had_ext_sid = True
                    eb_ext = eb.get("externalSessions")
                    if isinstance(eb_ext, dict):
                        if any(v for v in eb_ext.values()):
                            had_ext_sid = True
                        eb.pop("externalSessions", None)

                if isinstance(ceb, dict):
                    if ceb.pop("externalSessionId", None):
                        had_ext_sid = True
                    ceb_ext = ceb.get("externalSessions")
                    if isinstance(ceb_ext, dict):
                        if any(v for v in ceb_ext.values()):
                            had_ext_sid = True
                        ceb.pop("externalSessions", None)

                if isinstance(ext_map, dict):
                    if any(v for v in ext_map.values()):
                        had_ext_sid = True
                    th.pop("externalSessions", None)

                if isinstance(wm_map, dict):
                    for k in [k for k in list(wm_map.keys()) if str(k).startswith("cli:") or (rewound_engine and k == f"cli:{rewound_engine}")]:
                        wm_map.pop(k, None)
                    if not wm_map:
                        th.pop("engineWatermarks", None)

                is_cli_bound = bool(
                    (isinstance(eb, dict) and eb.get("kind") == "cli")
                    or (isinstance(ceb, dict) and (ceb.get("kind") == "cli" or ceb.get("engine")))
                )
                if had_ext_sid or any(closed_pools.values()):
                    cli_session_reset = True
                if had_ext_sid or is_cli_bound or any(closed_pools.values()):
                    th["cliRewindNeedsContext"] = True

            _tr().W.change_registry(_reset_cli_meta)

            # 恢复 session.json（优先检查点完整快照，无快照则由剩余 events.jsonl 重建）
            remaining_turns = int(turn_info["remainingTurns"])
            with _tr().FileLock(run_dir / "runtime.lock"), _tr().FileLock(run_dir / "state.lock"):
                restored_session: dict[str, Any] | None = None
                if checkpoint is not None:
                    if checkpoint.get("hasSessionSnapshot") and checkpoint.get("sessionBlob"):
                        raw_snap = _tr()._load_blob(run_dir, str(checkpoint["sessionBlob"]))
                        if raw_snap is not None:
                            try:
                                parsed_snap = json.loads(raw_snap.decode("utf-8"))
                                if isinstance(parsed_snap, dict):
                                    restored_session = parsed_snap
                            except Exception:
                                restored_session = None
                    if restored_session is None and not checkpoint.get("hasSessionSnapshot"):
                        # 第一轮之前尚无 session.json
                        try:
                            _tr().io_path(session_path).unlink(missing_ok=True)
                        except OSError:
                            pass
                        restored_session = None
                    elif restored_session is None:
                        restored_session = _tr()._rebuild_session_from_events(run_dir, existing_session, remaining_turns)
                else:
                    restored_session = _tr()._rebuild_session_from_events(run_dir, existing_session, remaining_turns)

                if restored_session is not None:
                    if _tr()._strip_cli_ext_sid_from_session(restored_session, rewound_engine):
                        cli_session_reset = True
                    if cli_session_reset or (
                        isinstance(cur_reg_thread.get("engineBinding"), dict)
                        and cur_reg_thread["engineBinding"].get("kind") == "cli"
                    ):
                        restored_session["cliRewindNeedsContext"] = True
                    _tr().atomic_json(session_path, restored_session)

                # 撤回至 0 轮时清空 task.md，避免下轮首次发送被 server._continue_unlocked 误判为采访回复
                if remaining_turns <= 0 and had_task_md:
                    try:
                        _tr()._atomic_write_bytes(task_md_path, b"\n")
                    except OSError:
                        pass

                # 清理 runtime.json 残留终态字段，避免前端误判为 failed/interrupted/waiting_approval
                if had_runtime:
                    try:
                        _tr().atomic_json(runtime_path, {"state": "idle"})
                    except OSError:
                        pass

            # 阶段 6：events.jsonl 已成功截断并落盘 manifest，现在执行两阶段磁盘文件回滚
            file_rollback, file_backup_changes = _tr()._execute_workspaces_rollback(
                run_dir, ws_plans, early_file_summary
            )

            # 阶段 6.5：将实际应用的文件回滚关联到 change_history 活动索引并写入持久日志（绝不删改历史 changes 原件）
            max_seq_at_rewind = 0
            try:
                from .. import change_history as _CH_LINK

                rw_effect = _CH_LINK.record_rewind_effect(
                    cid,
                    rewind_id,
                    rewound_run_id,
                    restore_files=restore_files,
                    file_rollback_status=file_rollback.get("status"),
                    applied_file_changes=file_backup_changes,
                    skipped_file_changes=file_rollback.get("skipped") or [],
                    created_at=manifest["createdAt"],
                )
                if isinstance(rw_effect, dict):
                    max_seq_at_rewind = int(rw_effect.get("maxSeqAtRewind") or 0)
                    _tr()._append_rewind_journal(run_dir, rw_effect)
            except Exception:
                pass

            # 阶段 7：刷新 thread.lastDiffSummary（Git 重算 / 非 Git 清空）并同步刷新/重置 会话记录.md
            if checkpoint is not None and restore_files:
                _tr()._refresh_thread_diff_summary(cid, checkpoint.get("workspaces"))
            elif remaining_turns <= 0:
                _tr()._refresh_thread_diff_summary(cid, None)
            _tr()._sync_conversation_record_safe(run_dir)

            # 落盘最终撤销清单（区分计划与实际执行结果）并裁剪历史备份（最多保留 3 份）
            manifest.update({
                "appliedFileChanges": file_backup_changes,
                "fileChanges": file_backup_changes,
                "skippedFileChanges": list(file_rollback.get("skipped") or []),
                "conflicts": list(file_rollback.get("conflicts") or []),
                "fileRollbackStatus": file_rollback.get("status"),
                "maxSeqAtRewind": max_seq_at_rewind,
                "status": "committed",
            })
            _tr().atomic_json(manifest_path, manifest)
            _tr()._prune_backups(run_dir, keep=_tr().MAX_BACKUPS)

            return 200, {
                "ok": True,
                "rewindId": rewind_id,
                "restoredText": turn_info["restoredText"],
                "restoredAttachments": turn_info["restoredAttachments"],
                "generation": new_generation,
                "remainingTurns": remaining_turns,
                "stoppedRunning": stopped_running,
                "cliSessionReset": cli_session_reset,
                "fileRollback": file_rollback,
            }
