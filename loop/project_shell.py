"""Native L0 project shell with per-conversation access and command approvals."""

from contextlib import ExitStack, contextmanager
import hashlib
import os
import re
from pathlib import Path
import stat
import tempfile
import time
from . import change_history, code_service as C, exclusive_file, permissions, repository_staging, safe_executor, workbench as W
from .filelock import FileLock
from .tools import current_stop
from .windows_paths import io_path, resolve_path


def inspect_git(root, resource_id, operation="status", directory=".", file=None, commit=None):
    """Inspect the selected checkout using the application's Git in every sandbox mode."""
    from . import baseline
    from .evidence_redaction import redact
    if not isinstance(directory, str) or not directory or (file is not None and not isinstance(file, str)):
        raise W.Problem("invalid_path", "请选择项目内的仓库或文件")
    _, resource, ws, _ = C.context_resource(root, resource_id, register_workspace=False)
    path = W.file_path(ws, directory)
    marker = path / ".git"
    native_marker = io_path(marker)
    if not io_path(path).is_dir() or path != Path(ws["path"]) and path != Path(ws["path"]) / directory:
        raise W.Problem("invalid_path", "请提供项目内的仓库目录")
    if baseline.hit("read", path) or native_marker.is_symlink() or native_marker.is_junction():
        raise W.Problem("resource_denied", "当前授权不能读取该仓库", 403)
    if not native_marker.is_dir() and not (
            native_marker.is_file() and resource.get("worktreeOf") and path == Path(ws["path"])):
        raise W.Problem("not_git_repository", "这个目录没有 Git 仓库；仓库在子目录时请选择该子目录")
    commands = {
        "status": ["status", "--short", "--branch", "--untracked-files=normal", "--ignore-submodules=all"],
        "branches": ["for-each-ref", "--count=100", "--format=%(HEAD) %(refname:short) %(objectname:short)", "refs/heads/"],
        "log": ["log", "-20", "--format=%h %s", "--no-notes", "--no-decorate", "--no-show-signature"],
        "diff": ["diff"], "staged": ["diff", "--cached"],
    }
    if operation == "show":
        ref = commit or "HEAD"
        if not isinstance(ref, str) or (ref != "HEAD" and not re.fullmatch(r"[a-fA-F0-9]{4,64}", ref)):
            raise W.Problem("invalid_commit", "请选择提交哈希或 HEAD")
        commands["show"] = ["show", "--no-notes", "--no-show-signature", "--no-ext-diff", "--no-textconv",
                            "--no-renames", "--format=%h %s", "--name-status", ref, "--"]
    if commit is not None and operation != "show":
        raise W.Problem("invalid_arguments", "查看单次提交时才需指定提交哈希")
    if operation not in commands or (file is not None and operation not in {"diff", "staged"}):
        raise W.Problem("invalid_arguments", "请选择状态、分支、提交或差异")
    args = commands[operation]
    if operation in {"diff", "staged"}:
        args += ["--no-color", "--no-ext-diff", "--no-textconv", "--ignore-submodules=all", "--no-renames"]
        if file is None:
            args += ["--stat"]
        else:
            target = W.file_path({"path": str(path)}, file)
            if target == path or io_path(target).is_dir() or baseline.hit("read", target):
                raise W.Problem("resource_denied", "请选择当前仓库内可读的具体文件", 403)
            args += ["--", target.relative_to(path).as_posix()]
    flags = ["--no-pager", "--no-optional-locks", "--no-lazy-fetch", "--no-replace-objects",
             "--literal-pathspecs", "--git-dir=" + str(marker), "--work-tree=" + str(path),
             "-c", "core.quotePath=false", "-c", "log.showSignature=false"]
    out = W.safe_git({"path": str(path)}, flags + args, check=False)
    C.context_resource(root, resource_id, register_workspace=False)
    raw = out.stdout if out.returncode == 0 else out.stderr
    return dict(ok=out.returncode == 0, exitCode=out.returncode, directory=directory, operation=operation,
                output=redact(raw[:32768].decode("utf8", "replace")), truncated=len(raw)>32768)


def _hash(path):
    with io_path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _scan(root, hidden):
    root = io_path(root, tree=True)
    files, dirs = {}, set()
    total = 0
    pending = [root]
    while pending:
        folder = pending.pop()
        for path in folder.iterdir():
            rel = path.relative_to(root).as_posix()
            name = path.name.casefold()
            if name in {".harness-check", ".venv", "venv", "__pycache__"}:
                continue
            if (rel.casefold() in hidden or name in safe_executor.EXCLUDED or name in safe_executor.SECRET_NAMES
                    or name.startswith((".env", ".modot-record-")) or name.endswith((".pem", ".key", ".pfx", ".p12"))):
                raise W.Problem("shell_protected_output", "命令改动包含受保护的路径，未写回项目", 403)
            info = path.lstat()
            if (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                    or stat.S_ISLNK(info.st_mode) or stat.S_ISREG(info.st_mode) and info.st_nlink != 1):
                raise W.Problem("shell_link", "命令产物包含链接，无法安全同步", 409)
            if stat.S_ISDIR(info.st_mode):
                pending.append(path)
                dirs.add(rel)
            elif stat.S_ISREG(info.st_mode):
                total += info.st_size
                if total > safe_executor.MAX_BYTES:
                    raise W.Problem("sandbox_capacity", "命令产物超过执行副本容量，未写回项目", 413)
                files[rel] = _hash(path)
            else:
                raise W.Problem("shell_file", "命令产物包含特殊文件，无法同步", 409)
            if len(files) + len(dirs) > safe_executor.MAX_FILES:
                raise W.Problem("sandbox_capacity", "命令产物条目过多，未写回项目", 413)
    return files, dirs


class WorkspaceChanges:
    def __init__(self, ws, staging, hidden, *, argv=None, imported_baselines=None):
        self.ws, self.staging, self.hidden = ws, staging, hidden
        self.argv = list(argv) if isinstance(argv, (list, tuple)) else argv
        self.changes, self.folders, self.removed_folders = {}, set(), set()
        self.imported = set()
        self.imported_baselines = dict(imported_baselines or {})
        self.started = time.time()
        self.root = Path(ws["path"])
        self.root_key = repository_staging._identity(io_path(self.root).lstat())
        self.checkout = W.file_workspace_state(ws)
        self.ready = False
        self.failure = None

    def capture_base(self, root):
        self.started = time.time()
        self.base, self.dirs = _scan(root, self.hidden)

    def collect(self, root):
        # Runs after the OS job has stopped every descendant. Never read a live writer.
        import shutil
        from .engines import workspace_diff as _WD_SH
        try:
            final, dirs = _scan(root, self.hidden)
        except W.Problem as error:
            self.failure = dict(ok=False, code=error.code, error=error.message)
            return self.failure
        self.final = final
        self.folders, self.removed_folders = dirs - self.dirs, self.dirs - dirs
        if self.argv:
            try:
                detected = _WD_SH.extract_copy_baselines_from_command(
                    self.argv,
                    root,
                    before_files=self.base,
                    turn_started_at=self.started,
                )
                for k_rel, k_val in detected.items():
                    self.imported_baselines.setdefault(k_rel, k_val)
            except Exception:
                pass
        ci_root = change_history._path_is_case_insensitive(str(root))
        baseline_by_key = {
            change_history._imported_path_key(k, case_insensitive=ci_root): (k, v)
            for k, v in self.imported_baselines.items()
            if k and v is not None
        }
        for rel in self.base.keys() | final.keys():
            if self.base.get(rel) == final.get(rel):
                continue
            target = None
            if rel in final:
                src = io_path(root / rel)
                if rel not in self.base:
                    rk = change_history._imported_path_key(rel, case_insensitive=ci_root)
                    b_pair = baseline_by_key.get(rk)
                    if b_pair is not None:
                        _, b_val = b_pair
                        b_hash = (
                            hashlib.sha256(b_val).hexdigest()
                            if isinstance(b_val, (bytes, bytearray))
                            else (b_val.get("hash") if isinstance(b_val, dict) else None)
                        )
                        if b_hash and b_hash == final.get(rel):
                            self.imported.add(rel)
                        else:
                            self.imported_baselines[rel] = b_val
                    else:
                        try:
                            if src.stat().st_mtime < self.started - change_history.IMPORTED_MTIME_GRACE_SEC:
                                self.imported.add(rel)
                        except OSError:
                            pass
                target = self.staging / str(len(self.changes))
                shutil.copyfile(src, io_path(target))
            self.changes[rel] = target
        self.ready = True
        return {"changedFiles": len(self.changes)}

    def apply(self, live, thread, resource, owner, process_id):
        if not (self.folders or self.removed_folders or self.changes):
            return dict(ok=True, applied=[])
        root = self.root
        def check():
            live()
            state = W.file_workspace_state(self.ws)
            if state.get("branch") == "(detached)":
                raise W.Problem("protected_branch", "当前处于游离 HEAD 状态，项目终端的结果尚未写回", 403)
            if state.get("protected") and permissions.effective_mode() == "ask":
                raise W.Problem("protected_branch", "请求批准模式下受保护分支禁止直接写回，请切到功能分支或调高权限档位", 403)
            if state != self.checkout:
                raise W.Problem("revision_conflict", "终端运行期间工作树或分支已切换，未使用旧版本", 409)

        def dest(rel):
            path = W.agent_file_path(self.ws, rel, write=True)
            if path != root / rel or any(os.path.isreserved(p) for p in Path(rel).parts):
                raise W.Problem("path_escape", "目标文件夹已重定向或文件名无效", 409)
            return path

        kernel = repository_staging._kernel()
        @contextmanager
        def pinned_parent(rel):
            with ExitStack() as pins:
                directory = root
                for part in Path(rel).parts[:-1]:
                    directory /= part
                    pins.enter_context(repository_staging._pin(kernel, directory))
                yield dest(rel)

        applied = []
        change_id = None
        receipts = []
        with FileLock(W.writer_lock_path(root), check=live), repository_staging._pin(kernel, root) as (_, info):
            if repository_staging._identity(info) != self.root_key or resolve_path(root, strict=True) != root:
                raise W.Problem("revision_conflict", "终端运行期间项目目录被替换", 409)
            check()
            W.guard_workspace_writer(root, C.RuntimeView(), exclude_thread=thread["id"])
            for rel in self.folders | self.removed_folders:
                p = io_path(dest(rel))
                if (rel in self.folders and p.exists()) or (rel in self.removed_folders and not p.is_dir()):
                    raise W.Problem("revision_conflict", "目录已被其他编辑者更改：" + rel, 409)
            for rel in self.changes:
                p = io_path(dest(rel))
                if (p.exists() and (not p.is_file() or p.stat().st_nlink != 1)
                        or (_hash(p) if p.is_file() else None) != self.base.get(rel)):
                    raise W.Problem("revision_conflict", "项目文件已被其他编辑者更改：" + rel, 409)
            if self.changes:
                operation = dict(id=process_id, operation="write", source=owner, branch=self.checkout["branch"],
                                 target=dict(relative_paths=sorted(self.changes)))
                change_id = change_history.prepare(thread["id"], resource, self.ws, operation,
                                                   check=live, targets_only=True)
            try:
                for rel in sorted(self.folders, key=lambda v: (v.count("/"), v)):
                    check()
                    with pinned_parent(rel) as target:
                        io_path(target).mkdir()
                    applied.append(rel + "/")
                for rel, source in sorted(self.changes.items()):
                    check()
                    with pinned_parent(rel) as target, FileLock(W.file_write_lock_path(self.ws, rel), check=live):
                        exclusive_file.write(target, root, source.read_bytes() if source else None,
                                             self.base.get(rel), safe_executor.MAX_BYTES)
                    receipts.append(dict(path=rel, before=self.base.get(rel), after=self.final.get(rel)))
                    applied.append(rel)
                for rel in sorted(self.removed_folders, key=lambda v: (-v.count("/"), v)):
                    check()
                    with pinned_parent(rel) as target:
                        io_path(target).rmdir()  # Never remove newly added user files.
                    applied.append(rel + "/")
            except (exclusive_file.Conflict, W.Problem, OSError) as error:
                if change_id:
                    change_history.mark_unknown(thread["id"], change_id)
                return dict(ok=False, code=getattr(error, "code", "shell_sync_conflict"),
                            error=getattr(error, "message", str(error)), applied=applied, changeId=change_id)
            if change_id:
                try:
                    change_history.finish(
                        thread["id"],
                        change_id,
                        self.ws,
                        verified=receipts,
                        imported_paths=self.imported,
                        imported_baselines=self.imported_baselines,
                    )
                except (OSError, W.Problem):
                    change_history.mark_unknown(thread["id"], change_id)
                    return dict(ok=False, code="history_unconfirmed", applied=applied, changeId=change_id)
        return dict(ok=True, applied=applied, changeId=change_id)


def _shell_session_scope(argv, cwd):
    """生成本会话可复用的命令白名单作用域（按可执行程序/子命令前缀 + 工作目录）。"""
    exe = Path(str(argv[0])).name.lower() if argv else ""
    sub = ""
    if exe in {"git", "git.exe", "npm", "npm.cmd", "pnpm", "pnpm.cmd", "yarn", "yarn.cmd", "cargo", "go", "dotnet"} and len(argv) >= 2:
        sub = " " + str(argv[1]).lower()
    elif exe in {"python", "python.exe", "python3", "python3.exe", "py", "py.exe"} and len(argv) >= 3 and argv[1] == "-m":
        sub = " -m " + str(argv[2]).lower()
    prefix = f"{exe}{sub}".strip()
    if not prefix:
        return None
    dir_name = Path(cwd).name or str(cwd)
    return dict(
        kind="shell-prefix",
        target=f"{prefix}@{str(Path(cwd).resolve()).replace(chr(92), '/').rstrip('/').lower()}",
        label=f"本会话允许在 {dir_name} 运行 {prefix}",
    )


def _resolve_shell_target(root, resource_id, cwd):
    """Resolve the authorized checkout and the command's directory inside it."""
    from . import baseline, local_file_access, projects
    from .tools import current_call

    source = current_call() or {}
    session_id = source.get("sessionId")
    if not session_id:
        raise W.Problem("identity_required", "运行终端命令需要有效会话身份", 403)
    thread = projects.conversation(session_id)
    if (not source.get("nativeExecutor") or source.get("role") != "executor"
            or any(thread.get(k) for k in ("subtaskOf", "readonlyEvidence", "archived"))):
        raise W.Problem("shell_scope", "项目终端限当前用户会话的原生执行者", 403)
    if scheduled := thread.get("scheduledRun"):
        if not bool((scheduled.get("authority") or {}).get("execute")):
            raise W.Problem("resource_denied", "当前定时计划未授权执行命令", 403)

    def checkout(selected):
        from .managed_checkouts import ensure_for_action
        result = C.context_resource(root, selected, "execute")
        actual = ensure_for_action(result[0], result[1])
        return result if actual == result[1]["id"] else C.context_resource(root, actual, "execute")

    if cwd:
        target_dir = local_file_access._local_path(cwd)
        if hit := baseline.hit("write", target_dir):
            raise W.Problem("resource_denied", f"工作目录触及安全底线（{hit.get('why', '受保护路径')}），禁止运行", 403)
        match = C.matching_code_resource(thread, target_dir, resource_id)
        if not match and resource_id:
            match = C.matching_code_resource(thread, target_dir)
        if match:
            selected, relative = match
            return (*checkout(selected), relative)
        if permissions.sandbox_draft(session_id):
            raise W.Problem("sandbox_draft_scope",
                            "沙箱草稿需要绑定终端工作目录。请先关联并选择该目录，或关闭沙箱草稿后再运行宿主终端。",
                            409)
        if not io_path(target_dir).is_dir():
            raise W.Problem("local_path_missing", "指定的工作目录不存在或不是文件夹。", 404)
        ws = W.register(str(target_dir))
        owner = dict(source, actor="agent", taskId=thread["taskId"], threadId=thread["id"])
        return thread, None, ws, owner, "."

    if not resource_id:
        code_roots = C.selected_code_resources(thread)
        if len(code_roots) == 1:
            resource_id = code_roots[0]["id"]
        else:
            raise W.Problem("invalid_arguments", "请提供 cwd（本机绝对工作目录）或 resource_id。")
    return (*checkout(resource_id), ".")


def run(root, resource_id=None, argv=None, timeout=None, outside_reason=None, *, cwd=None):
    from .project_task_view import action_gate
    _validate_command(argv, timeout)
    target = _resolve_shell_target(root, resource_id, cwd)
    resource = target[1]
    gate = action_gate(resource["id"]) if resource is not None else ExitStack()
    with gate:
        return _run(root, resource_id, argv, timeout, outside_reason, cwd=cwd, target=target)


def _validate_command(argv, timeout):
    if (not isinstance(argv, list) or not argv or any(not isinstance(a, str) or "\0" in a for a in argv)
            or timeout is not None and (type(timeout) is not int or timeout < 1)):
        raise W.Problem("invalid_command", "请提供 argv，指定超时时请使用正整数秒")


def _run(root, resource_id, argv, timeout, outside_reason, *, background=None, cwd=None, target=None):
    if target is None:
        _validate_command(argv, timeout)
        target = _resolve_shell_target(root, resource_id, cwd)
    thread, resource, ws, owner, working_directory = target
    actual_cwd = Path(ws["path"]) / working_directory
    mode = permissions.effective_sandbox()
    scheduled_auth = (thread.get("scheduledRun") or {}).get("authority") or {}
    scheduled_exec = bool(thread.get("scheduledRun") and scheduled_auth.get("execute"))
    if resource is not None and not resource.get("write") and not scheduled_exec:
        mode = "read-only"
    require_write = bool(resource is not None and (resource.get("write") if scheduled_exec else mode != "read-only"))
    start_mode = permissions.profile(thread["id"])["mode"]
    stop = current_stop()

    def live():
        if background:
            background.live()
        else:
            if stop and stop():
                raise W.Problem("cancelled", "用户已停止命令", 409)
            now_mode = permissions.profile(thread["id"])["mode"]
            if permissions.RANK[now_mode] < permissions.RANK[start_mode]:
                raise W.Problem("approval_revoked", "终端权限已收紧", 403)
            if thread.get("scheduledRun"):
                live_thread = W.registry()["threads"].get(thread["id"], {})
                if not bool(((live_thread.get("scheduledRun") or {}).get("authority") or {}).get("execute")):
                    raise W.Problem("resource_denied", "当前定时计划未授权执行命令", 403)
            if resource is not None:
                C.context_resource(root, resource["id"], "execute", register_workspace=False)
        if require_write:
            C.context_resource(root, resource["id"], "write", register_workspace=False,
                               bound_checkout=background.launched_snapshot if background else None)

    from .policy import Policy
    policy = Policy("trusted", root=Path(ws["path"]))
    allowed, why = policy.check("run_check", {"cmd": argv}, kind="exec")
    if not allowed:
        raise W.Problem("policy_denied", why, 403)
    grant = None
    from . import project_task_view
    # 只有用户显式开启「沙箱草稿」开关且位于绑定项目内时才挂载 Dokan 暂存视图；默认直跑宿主本机终端。
    project_view = (
        background.view if background
        else (project_task_view.for_action(root, thread, resource, ws, owner, 'execute') if resource is not None else None)
    )
    if (project_view is None or outside_reason is not None or mode == "danger-full-access") and argv[0].casefold() in {"git", "git.exe"}:
        executable = W.git_exe()
        if executable:
            argv = [executable, *argv[1:]]
    if project_view is None:
        if permissions.sandbox_draft(thread["id"]):
            raise W.Problem("sandbox_draft_scope", "本轮未取得沙箱草稿，命令未启动。", 409)
        if mode == "read-only" and not scheduled_exec:
            raise W.Problem("shell_scope", "当前目录为只读，无法运行宿主终端命令", 403)
        if not io_path(actual_cwd).is_dir():
            raise W.Problem("local_path_missing", "指定的工作目录不存在或不是文件夹。", 404)
        if mode != "danger-full-access":
            # ask / auto 档直跑宿主终端时走毫秒级规则引擎（auto）或会话白名单/一次审批（ask）。
            grant = permissions.authorize(
                dict(kind="host-shell", cwd=str(actual_cwd), argv=argv, reason=outside_reason or "运行本机终端命令"),
                validate_live=live,
                session_scope=_shell_session_scope(argv, actual_cwd),
            )
    live()
    isolated = project_view is not None
    with ExitStack() as staging:
        source_revision = None
        sync = None
        if isolated and project_view is None:
            source = W.check_source_state(ws)
            source_revision = W.selected_check_revision(source, False)
            if source.get("folderObservation") and not source_revision:
                raise W.Problem("folder_version_unavailable", "无法确认隔离命令的源目录版本，命令未启动", 409)
            if mode == "workspace-write":
                record = source.get("recordPath")
                if ws.get("recordBinding") and "recordPath" not in source:
                    from .conversation_record import check_view
                    with check_view(ws) as (record, _, _):
                        pass
                hidden = {str(record).casefold()} if record else set()
                folder = staging.enter_context(tempfile.TemporaryDirectory(prefix="modot-shell-writes-"))
                sync = WorkspaceChanges(ws, Path(folder), hidden, argv=argv)
        tested_stage = project_view.revision() if project_view is not None else None
        launch_workspace = ws if isolated else dict(ws, path=str(actual_cwd))
        with ExitStack() as starting:
            if not isolated:
                directory = resolve_path(ws["path"])
                starting.enter_context(W.writer_gate(directory, immediate=True))
                W.guard_workspace_writer(directory, C.RuntimeView(), host_launch=True)
                live()
            process = W.launch(launch_workspace, argv, source=owner, operation_id=owner.get("actionId"), check=live,
                               force_isolated=isolated, host_grant=grant if project_view is None else None,
                               expected_revision=source_revision, capture_host_revision=False, project_view=project_view,
                               working_directory=working_directory if isolated else ".",
                               readonly_source=mode == "read-only" or (scheduled_exec and resource is not None and not resource.get("write")), stage_material=sync.capture_base if sync else None,
                               retain_output=sync.collect if sync else None)
        deadline = time.monotonic() + timeout if timeout is not None else None
        ident = process["id"]
        interruption = None
        try:
            if background:
                background.launched(process)
            while W.process_record(ident)["state"] in {"starting","running","stopping"}:
                if interruption is None:
                    try:
                        live()
                        if deadline is not None and time.monotonic() >= deadline:
                            raise W.Problem("shell_timeout", f"命令超过指定的 {timeout} 秒，已停止。", 409)
                    except W.Problem as error:
                        interruption = error
                        W.stop_process(ident)
                time.sleep(.1)
        except BaseException:
            W.stop_process(ident)
            raise
        page = W.process_output(ident)
        row = page["process"]
        result = dict(ok=row["state"] == "completed" and row.get("exitCode") == 0,
                      exitCode=row.get("exitCode"), processId=ident, sandboxMode=mode,
                      isolation=row.get("isolation"), output=page["text"], hasMore=page["hasMore"])
        if resource is not None:
            result["resourceId"] = resource["id"]
        # 宿主权限监视器可能在下一次 live() 前先停掉进程，此时也要区分降权和用户停止。
        if background and interruption is None and row["state"] == "interrupted":
            interruption = background.stop_reason()
        if interruption:
            result.update(ok=False, code=interruption.code, error=interruption.message, processState=row["state"])
            if interruption.code == "shell_timeout":
                result['timeout'] = timeout
        elif row['state'] == 'interrupted':
            result.update(ok=False, code='cancelled', error='命令已停止，草稿已保留', processState=row["state"])
        elif row['state'] == 'unknown':
            result.update(ok=False, code='unknown', error='命令终态尚未确认', processState=row["state"])
        if project_view is not None:
            result['networkAccess'] = 'offline'
            if outside_reason is not None:
                result['executionScope'] = 'project-overlay'
                result['scopeNotice'] = '本次命令及子进程在离线项目暂存视图内执行。下载公网文件请使用宿主下载工具。'
            diagnostics = C.check_diagnostics(dict(process=row))
            report = diagnostics['testReport']
            project_task_view.note_check(project_view, ident, report, passed=result['ok'],
                                         check_key=C.check_key(dict(argv=argv, directory=working_directory)), revision=tested_stage,
                                         exit_code=row.get('exitCode'), diagnostics=diagnostics)
            if diagnostics.get('outputFailure'):
                result['outputFailure'] = diagnostics['outputFailure']
            result.update(projectRevision=project_view.revision(), testReport=report,
                          stagedFiles=list(project_view.changes())[:50])
        if sync and result["ok"]:
            if not sync.ready:
                if sync.failure:
                    result.update(sync.failure)
                    return result
                raise W.Problem("shell_sync_failed", "命令已退出，但未取得可核对的项目改动", 409)
            live()
            result.update(sync.apply(live, thread, resource, owner, ident))
        return result
