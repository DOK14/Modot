"""Stored drafts, reversible writebacks, task output directories and delivered files."""

from functools import lru_cache
import json
import os
from pathlib import Path
import re
import threading

from . import baseline, change_history, code_service as C, project_task_view as drafts, project_workroom
from . import project_transaction as transactions, projects, repository_staging as staging, workbench as W
from .filelock import FileLock
from .tools import current_call
from .windows_paths import io_path


def output_store():
    return W.home() / 'project-task-outputs'


def _output(ident):
    if not re.fullmatch(r'[0-9a-f]{32}', ident):
        raise W.Problem('invalid_output', '产物编号无效')
    store = output_store()
    marker = store / (ident + '.json')
    transactions._ordinary(marker.lstat())
    record = json.loads(marker.read_bytes())
    directory = store / ident
    if (store.resolve() != store or directory.resolve() != directory
            or transactions._key(directory) != record['directoryKey']):
        raise W.Problem('outputs_moved', '临时产物目录已变化', 409)
    return marker, directory, record


def output_directory(view):
    owner = view.parent or view
    scope = owner.record.get('delivery') or getattr(owner, 'output_scope', None)
    if not scope:
        return None
    store = output_store()
    ident = W.digest(json.dumps([scope['conversationId'], scope['taskId'], scope['resourceId'],
                                 str(owner.project)], ensure_ascii=False).encode())[:32]
    with FileLock(store / 'registry.lock'):
        try:
            _, directory, record = _output(ident)
        except FileNotFoundError:
            directory = store / ident
            directory.mkdir()
            record = dict(scope, projectPath=str(owner.project), directoryKey=transactions._key(directory))
            W.atomic_json(store / (ident + '.json'), record)
        if record['directoryKey'] != transactions._key(directory):
            raise W.Problem('outputs_moved', '临时产物目录已变化', 409)
        return directory


def _resource(session, scope, path, *, write=False, output=False):
    if scope.get('conversationId') != session:
        raise W.Problem('resource_denied', '当前会话没有该项目的访问权限', 403)
    thread = projects.conversation(session)
    permissions = projects._scope(thread)
    resource = next((row for row in permissions['resources']
                     if row['id'] == scope['resourceId'] and row['path'] == str(path)
                     and row['kind'] == 'code' and row['permission'] == 'read'), None)
    if output and not resource and not write:
        # 独立产物存放在应用内。只用现选项目根核实读取权，不让旧树参与写回或回滚。
        old = projects.reclaimed_receipts(thread, permissions).get(scope['resourceId'])
        if old and old['pathVersion'] == W.digest(str(path).encode()):
            resource = next(row for row in permissions['resources']
                            if (row.get('worktreeOf') or row['id']) == old['worktreeOf'])
    if not resource or thread.get('readonlyEvidence'):
        raise W.Problem('resource_denied', '当前会话没有该项目的访问权限', 403)
    inherited = permissions.get('checkoutAccess', {}).get('resourceId') == resource['id']
    if write and (thread.get('archived') or not (inherited or resource.get('write'))):
        raise W.Problem('write_permission_denied',
                        f'未写入 {path}。请在当前会话授予此目录的写入权限后重试。', 403)
    return thread, resource


def _read_allowed(session, scope, path, root, *, output=False):
    try:
        _, resource = _resource(session, scope, path, output=output)
        if root is not None:
            C.context_resource(root, resource['id'], register_workspace=False)
        return True
    except W.Problem:
        return False


def listing(session, *, root=None, session_dir=None):
    source = current_call() if root is not None else None
    task = source.get('logicalTaskId') or source.get('runId') if source else None
    rows = dict(drafts=[], rollbacks=[], outputs=[])
    views = list(drafts.recorded(session))
    reverted = {v.record['delivery'].get('reverts') for v in views if v.record['phase'] == 'published'}
    for view in views:
        record = view.record
        scope = record['delivery']
        if (task and task != scope['taskId']) or not _read_allowed(session, scope, view.project, root):
            continue
        published = record['phase'] == 'published'
        if not published and (not view.entries or scope.get('reverts')):
            continue
        saved = record['publishedKeys'] if published else view.entries
        values = [view.entries[key]['name'] for key in list(saved)[:40]]
        row = dict(id=view.marker.stem, taskId=scope['taskId'], projectPath=str(view.project),
                   branch=scope['checkout'].get('branch'), runId=record['task'][1], paths=values,
                   pathCount=len(saved), active=bool(drafts.owned(view) or record.get('backgroundShells')),
                   uncertain=record['phase'] == 'publishing',
                   updated=record.get('published') or record.get('updated') or record['created'])
        if published:
            rows['rollbacks'].append(dict(row, reverted=view.marker.stem in reverted))
        else:
            rows['drafts'].append(row)
    for marker in output_store().glob('*.json'):
        try:
            _, directory, record = _output(marker.stem)
            if ((task and record['taskId'] != task)
                    or not _read_allowed(session, record, Path(record['projectPath']), root, output=True)):
                continue
            entries = [path.name for _, path in zip(range(41), directory.iterdir())]
            if entries:
                rows['outputs'].append(dict(id=marker.stem, taskId=record['taskId'],
                    projectPath=record['projectPath'], directory=str(directory), names=entries[:40],
                    hasMore=len(entries) > 40, updated=directory.stat().st_mtime))
        except (W.Problem, OSError, ValueError, KeyError, TypeError):
            continue
    for values in rows.values():
        values.sort(key=lambda row: row['updated'], reverse=True)
    if session_dir is not None:
        from . import artifacts, imagine_jobs
        from .subtasks import validate_child

        session_artifacts = []
        session_video_jobs = []
        try:
            validate_child(session)
            try:
                session_artifacts = artifacts.list_session_artifacts(session, limit=20)
            except (W.Problem, OSError, KeyError):
                session_artifacts = []
            try:
                session_video_jobs = imagine_jobs.list_jobs(session, Path(session_dir), limit=20)['jobs']
            except (W.Problem, OSError, KeyError):
                session_video_jobs = []
        except W.Problem:
            pass
        rows['artifacts'] = session_artifacts
        rows['videoJobs'] = session_video_jobs
    return rows


def _write_targets(row):
    """只认实际写入，不能把检查或预览期间观察到的外部编辑列为成品。"""
    if row['state'] != 'observed':
        return
    targets = None
    for index, file in enumerate(row['files']):
        after = file['after']['kind']
        if file.get('attribution') != 'verified_file_write':
            # 大文件超过差异快照上限，不保留内容哈希。只有明确写回的目标
            # 才可列出当前磁盘文件，原始回执和差异的核验状态保持不变。
            if row['operation'] != 'write' or 'large' not in (file['before']['kind'], after):
                continue
            if targets is None:
                targets = {os.path.normcase(p) for p in row.get('capturePaths') or ()}
            if os.path.normcase(file['path']) not in targets or after not in ('large', 'text', 'binary', 'absent'):
                continue
        yield index, file['path'], after != 'absent'


class _WrittenFiles:
    """只留写入身份和顺序，不缓存授权、文件内容或文件是否还在。"""

    def __init__(self, session):
        self.session = session
        self.lock = threading.Lock()
        self.through = None
        self.latest = {}
        self.rows = ()

    def read(self):
        with self.lock, change_history.database() as db:
            # 首次按会话读取旧记录。后续按封存序号增量更新，不能用动作启动序号，
            # 否则第一次打开面板时仍在执行的操作，完成后就不会再被看到。
            db.execute('BEGIN')
            end = db.execute('SELECT COALESCE(MAX(seq), 0) FROM observations').fetchone()[0]
            if self.through == end:
                return self.rows
            if self.through is None:
                changes = db.execute('SELECT data FROM changes WHERE thread=?', (self.session,))
            else:
                changes = db.execute("""
                    SELECT c.data FROM observations o CROSS JOIN changes c ON c.id=o.change_id
                    WHERE o.seq>? AND c.thread=?
                """, (self.through, self.session))
            dirty = False
            for raw, in changes:
                row = json.loads(raw)
                rid, directory = row['resourceId'], row['resourcePath']
                order = row.get('observationOrder', 0), row.get('finished', row['started'])
                for index, path, present in _write_targets(row):
                    key = rid, directory, os.path.normcase(path)
                    if key in self.latest and self.latest[key][0] >= order:
                        continue
                    run = row['source'].get('runId') or ''
                    # 差异跳到这一次写入的留档。预览则从当前检出目录取文件。
                    item = (rid, directory, path, run, order[1], row['id'], index)
                    self.latest[key] = order, item if present else None
                    dirty = True
            if dirty:
                latest = sorted(self.latest.values(), key=lambda entry: entry[0], reverse=True)
                self.rows = tuple(item for _, item in latest if item is not None)
            self.through = end
            return self.rows


@lru_cache(maxsize=4)
def _file_index(home, session):
    return _WrittenFiles(session)


def files(session, offset):
    if offset < 0:
        raise W.Problem('invalid_cursor', '文件列表游标无效')
    view = project_workroom.context(session)
    if view['status'] != 'ready' or not io_path(W.home() / 'change-history.sqlite3').is_file():
        return dict(files=[], hasMore=False)
    roots = {(r['resourceId'], r['path']): r['name'] for r in view['roots']}
    protected = baseline.read_snapshot_guard()
    page = []
    for rid, directory, path, run, updated, change_id, index in _file_index(W.home(), session).read():
        if (rid, directory) not in roots:
            continue
        base = Path(directory)
        try:
            target = W.file_path_from_root(base, path)
            if target != base / path or protected(target) or not io_path(target).is_file():
                continue
        except (W.Problem, OSError, RuntimeError):
            continue
        if offset:
            offset -= 1
            continue
        if len(page) == 100:
            return dict(files=page, hasMore=True)
        page.append(dict(resourceId=rid, resourceName=roots[rid, directory], path=path, runId=run,
                         updated=updated, changeId=change_id, fileIndex=index))
    return dict(files=page, hasMore=False)


def _change(session, view, action):
    scope = view.record['delivery']
    thread, resource = _resource(session, scope, view.project, write=True)
    ws = W.workspace(scope['workspaceId'])
    checkout = W.file_workspace_state(ws)
    view.check_checkout(checkout)

    def live():
        _resource(session, scope, view.project, write=True)
        view.check_checkout()
        if W.file_workspace_state(ws) != checkout:
            raise W.Problem('checkout_changed', '写回期间工作树或分支已变化', 409)
        W.guard_workspace_writer(view.project, C.RuntimeView(), exclude_thread=session,
                                 allow_parallel_chat=W.parallel_project_chat(thread))
    def path_guard(name, write):
        return baseline.hit('write' if write else 'read', view.project / name, root=view.project)
    if action == 'rollback':
        ident, paths = view.revert(live, path_guard)
        return dict(ok=True, state='rolled_back', id=ident, paths=paths)
    view.checkout, view.guard, view.publish_guard, view.path_guard = checkout, live, live, path_guard
    view.metadata = thread, resource, ws, dict(sessionId=session, role='human', runId=view.record['task'][1])
    with FileLock(view.store / 'registry.lock'):
        view.assign_owner(view.record['task'])
    try:
        return drafts._publish(view)
    finally:
        if view.record['phase'] == 'open':
            view.park()


def route(session, parts, method, body, sv, query=None):
    if method == 'GET' and not parts:
        projects.conversation(session)
        return 200, listing(session)
    if method == 'GET' and parts == ['files']:
        try:
            offset = int(((query or {}).get('offset') or ['0'])[0])
        except (TypeError, ValueError):
            raise W.Problem('invalid_cursor', '文件列表游标无效')
        return 200, files(session, offset)
    if len(parts) != 2:
        raise W.Problem('not_found', '找不到草稿或临时产物入口', 404)
    kind, ident = parts
    if method == 'GET' and kind == 'outputs':
        _, directory, scope = _output(ident)
        _resource(session, scope, Path(scope['projectPath']), output=True)
        return 200, dict(directory=str(directory))
    action = body.get('action')
    if (method != 'POST' or body.get('confirm') is not True
            or (kind, action) not in {('outputs', 'clear'), ('drafts', 'discard'),
                                     ('drafts', 'writeback'), ('rollbacks', 'rollback')}):
        raise W.Problem('invalid_action', '请确认要执行的草稿或产物操作')
    directory = sv._resolve_sid(session)
    if not directory:
        raise W.Problem('not_found', '会话不存在', 404)
    with FileLock(Path(directory) / 'launch.lock'):
        if W.RT.status(directory)['active']:
            raise W.Problem('draft_busy', '当前会话还在运行，请先完成或停止再管理这些文件', 409)
        if kind == 'outputs':
            with FileLock(output_store() / 'registry.lock'):
                marker, target, scope = _output(ident)
                _resource(session, scope, Path(scope['projectPath']))
                staging._remove_entry(staging._kernel(), target, tuple(scope['directoryKey']))
                marker.unlink()
            return 200, dict(ok=True, state='cleared')
        view = transactions.View.load(drafts.store(), ident)
        scope = view.record.get('delivery', {})
        _resource(session, scope, view.project)
        if view.record.get('active') and not drafts.owned(view):
            transactions.recover(view.store, ident=ident)
            view = transactions.View.load(view.store, ident)
        expected = 'published' if kind == 'rollbacks' else 'open'
        if (view.record['phase'] != expected or drafts.owned(view) or view.record.get('mounts')
                or view.record.get('backgroundShells')):
            raise W.Problem('draft_busy', '这批改动仍在运行或写回状态待确认', 409)
        if action == 'discard':
            view.discard()
            return 200, dict(ok=True, state='discarded')
        return 200, _change(session, view, action)
