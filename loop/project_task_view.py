"""Bind an isolated checkout to the live L0 run and its existing project authority."""

from contextlib import contextmanager, nullcontext
from contextvars import ContextVar, copy_context
import os
import re
import sqlite3
import threading
from pathlib import Path
from uuid import uuid4

from . import baseline, code_service as C, permissions, project_transaction, workbench as W
from .filelock import FileLock
from .tools import current_call, current_stop, reset_call, set_call

_lock = threading.RLock()
_views = {}
_gates = {}
_check_views = ContextVar('standalone_check_views', default=None)


@contextmanager
def check_scope(session, resource, *, use_task_view=True):
    if use_task_view and lookup(session, resource) is not None:
        yield
        return
    # An ordinary hosted check has no task transaction to publish. Drop its
    # private mount as soon as the command has finished, even if the host stays up.
    owned = {}
    token = _check_views.set(owned)
    try:
        yield
    finally:
        _check_views.reset(token)
        for view in owned.values():
            if view.record['phase'] == 'open' and not view.record.get('mounts'):
                view.discard()


def store():
    return W.home() / 'project-write-stages'


def recorded(session):
    directory = store()
    for marker in directory.glob('*.json'):
        try:
            view = project_transaction.View.load(directory, marker.stem)
        except (W.Problem, OSError, ValueError, KeyError, TypeError):
            continue
        if view.record.get('delivery', {}).get('conversationId') == session:
            yield view


def owned(view):
    record = view.record
    return record.get('active') and W.RT.identity(record['pid']) in (record['owner'], 'unknown')


def _resume_candidates(session, task):
    return (v for v in recorded(session) if v.record['phase'] in ('open', 'publishing')
            and v.record['delivery']['taskId'] == task and not v.record['delivery'].get('reverts'))


def _claim(project, key, delivery):
    directory = store()
    # Serialize discovery of a draft with creation, while leaving the recovery
    # registry lock free during construction of a new view.
    with FileLock(directory / 'claim.lock'):
        candidates = [v for v in _resume_candidates(key[0], delivery['taskId'])
                      if v.record['delivery']['resourceId'] == key[2] and v.project == project]
        if candidates:
            candidate = max(candidates, key=lambda v: v.record.get('updated', v.record['created']))
            ident = candidate.marker.stem
            if candidate.record.get('active') and not owned(candidate):
                project_transaction.recover(directory, ident=ident)
            with FileLock(directory / 'registry.lock'):
                try:
                    view = project_transaction.View.load(directory, ident)
                except FileNotFoundError:
                    view = None  # Recovery can release an empty view.
                if view is not None:
                    background = view.record.get('backgroundShells', {})
                    foreground_mount = any(mount.get('operationId') not in background
                                           for mount in view.record.get('mounts', ()))
                    if view.record['phase'] != 'open' or owned(view) or foreground_mount:
                        raise W.Problem('draft_busy', '上次写回尚未恢复或草稿仍在使用，请在草稿与产物中核对', 409)
                    view.check_checkout(delivery['checkout'])
                    view.assign_owner(key)
                    return view
        return project_transaction.View.create(directory, project, list(key), delivery=delivery)


def action_gate(resource):
    source = current_call() or {}
    if not source.get('nativeExecutor') or not source.get('runId') or _check_views.get() is not None:
        return nullcontext()
    key = source.get('sessionId'), source['runId'], resource
    with _lock:
        return _gates.setdefault(key, threading.RLock())


def lookup(conversation, resource):
    source = current_call() or {}
    if source.get('sessionId') != conversation:
        return None
    return for_run(conversation, source.get('runId'), resource)


def for_run(conversation, run, resource):
    with _lock:
        active = _check_views.get()
        return (_views if active is None else active).get((conversation, run, resource))


def check_state(ws, view, *, fingerprint_folder=True):
    if view is None:
        return W.check_source_state(ws, fingerprint_folder=fingerprint_folder)
    view.guard()
    state = W.file_workspace_state(ws)
    if not view.generation and state.get('available'):
        # An empty overlay on a Git checkout tests that checkout's actual revision.
        return W.check_source_state(ws)
    return dict(state, revision=view.revision(), folderObservation=True)


def for_action(root, thread, resource, ws, source, capability, *, stop=None, force_stage=False):
    key = thread['id'], source.get('runId'), resource['id']
    if not source.get('nativeExecutor') or not key[1]:
        return None
    with _lock:
        active = _check_views.get()
        views = _views if active is None else active
        v = views.get(key)
        if v is not None:
            v.guard()
            return v
        if not force_stage and not permissions.sandbox_draft(thread['id']):
            return None
        checkout = W.file_workspace_state(ws)
        delivery = dict(conversationId=key[0], taskId=source.get('logicalTaskId') or key[1],
                        resourceId=key[2], workspaceId=ws['id'], checkout=checkout)
        start_mode = permissions.profile(thread['id'])['mode']
        v = (_claim(Path(ws['path']), key, delivery) if active is None else
             project_transaction.View.create(store(), Path(ws['path']), list(key)))
        v.output_scope = delivery
        captured = copy_context()
        stop = stop or current_stop()
        v.checkout = checkout
        bound_checkout = C.checkout_snapshot(thread, resource)
        def access(need):
            if stop and stop():
                raise W.Problem('cancelled', '用户已停止本轮，已保留草稿', 409)
            if permissions.RANK[permissions.profile(key[0])['mode']] < permissions.RANK[start_mode]:
                raise W.Problem('approval_revoked', '本轮的权限已收紧', 403)
            _, actual, _, _ = C.context_resource(root, key[2], need, register_workspace=False,
                                                 bound_checkout=bound_checkout)
            if actual['path'] != ws['path']:
                raise W.Problem('resource_denied', '工作目录或授权已变化', 403)
        v.guard = lambda: captured.copy().run(access, None)
        def publish_guard():
            captured.copy().run(access, 'write')
            state = W.file_workspace_state(ws)
            if state != v.checkout:
                raise W.Problem('checkout_changed', '工作树或分支已变化，未写回，草稿已保留', 409)
            # View.publish 持有检出目录写锁，并在写入第一项之前核对整批文件的原版本。
            W.guard_workspace_writer(v.project, C.RuntimeView(), exclude_thread=thread['id'],
                                     allow_parallel_chat=W.parallel_project_chat(thread))
        v.publish_guard = publish_guard
        v.path_guard = lambda name, write: baseline.hit('write' if write else 'read', v.project / name, root=v.project)
        v.metadata = thread, resource, ws, source
        views[key] = v
        return v


def resume(root, session, run, task, stop, *, draft_ids=None):
    if not task or task.get('kind') == 'new':
        return []
    views = [v for v in _resume_candidates(session, task['id'])
             if draft_ids is None or v.marker.stem in draft_ids]
    if not views:
        return []
    resumed = []
    source = dict(sessionId=session, runId=run, role='executor', nativeExecutor=True,
                  logicalTaskId=task['id'], demandRevision=task['revision'])
    token = set_call(source)
    try:
        for view in views:
            rid = view.record['delivery']['resourceId']
            try:
                thread, resource, ws, _ = C.context_resource(root, rid)
                if Path(ws['path']) != view.project:
                    raise W.Problem('checkout_changed', '目前选择的目录与草稿所属目录不同', 409)
                active = for_action(root, thread, resource, ws, source, None, stop=stop, force_stage=True)
                resumed.append(dict(draftId=active.marker.stem, resourceId=rid, state='resumed'))
            except (W.Problem, OSError, ValueError) as error:
                resumed.append(dict(draftId=view.marker.stem, resourceId=rid, state='retained',
                                    reason=str(getattr(error, 'message', error))))
    finally:
        reset_call(token)
    return resumed


def disposable(v):
    child = project_transaction.View.create(v.store, v.project, v.record['task'])
    child.parent = v
    child.guard, child.path_guard = v.guard, v.path_guard
    return child


def pending_changes(session, run):
    """Cheap streaming check. Content hashes are compared only at settlement."""
    with _lock:
        selected = [view for key, view in _views.items() if key[:2] == (session, run)]
    for view in selected:
        with view.lock:
            if view.generation or view.record.get('backgroundShells'):
                return True
    from . import check_sessions
    return any(job.args.get('capture_changes') and (job.context['sessionId'], job.context['runId']) == (session, run)
               for job in check_sessions.owned_jobs())


def observe_checkout(view, cursor=None):
    from .directory_changes import changes

    try:
        return changes(view.project, cursor)
    except (OSError, ValueError):
        return None, None


def remember_delivery_check(view, operation, process, revision, cursor):
    if view is None:
        return
    with view.lock:
        action = operation['source'].get('actionId')
        if action and view.record['phase'] == 'open' and view.revision() == revision:
            view.delivery_checks[operation['id']] = (process, action, cursor)


def published_check_matches(session, fact, target):
    """Resolve the original check against a completed writeback of its stage."""
    from . import projects

    impact = fact['impact']
    process = impact['process']
    revision = process.get('revision')
    stage = re.fullmatch(r'stage:([0-9a-f]{32}):[1-9][0-9]*', revision) if isinstance(revision, str) else None
    if stage is None:
        return False
    try:
        view = project_transaction.View.load(store(), stage[1])
        record = view.record
        scope = record['delivery']
        proof = record.get('publishedCheckProof') or {}
        if (record['phase'] != 'published' or not record.get('publishedKeys')
                or record['task'] != [session, fact.get('runId'), target['id']]
                or scope['conversationId'] != session or scope['resourceId'] != target['id']
                or proof.get('stageRevision') != process['revision']
                or proof.get('stageRevision') != view.revision()
                or proof.get('publishedRevision') != target['revision']
                or proof['checks'].get(impact.get('operationId')) != [process.get('id'), fact['id']]):
            return False
        resource = next((r for r in projects.scope(session)['resources'] if r['id'] == target['id']), {})
        if resource.get('permission') != 'read' or resource.get('path') != record['project']:
            return False
        view.check_checkout()
        return True
    except (OSError, ValueError, W.Problem, KeyError, TypeError):
        return False


def note_check(v, process, report, *, passed, check_key, revision=None, exit_code=None,
               diagnostics=None, acceptance=False, pinned=False, started=None, matches_current=True):
    if v is None:
        return
    with v.lock:
        current = v.revision()
        revision = revision or current
        # Fixed views have their own durable operation receipts. Only the receipt
        # for the live draft may update this delivery summary.
        if pinned and (not matches_current or revision != current or v.record['phase'] != 'open'):
            return
        if started is not None and revision == current:
            order = v.record.get('checkResultOrder', {})
            if order.get('revision') != current:
                order = dict(revision=current, checks={})
            prior = order['checks'].get(check_key)
            if prior is not None and started <= prior:
                return
            order['checks'][check_key] = started
            v.record['checkResultOrder'] = order
        diagnostics = diagnostics or {}
        test = dict(processId=process, revision=revision, exitCode=exit_code,
                    state=report.get('state', 'not_reported'), counts=diagnostics.get('counts', {}))
        if diagnostics.get('outputFailure'):
            test['outputFailure'] = diagnostics['outputFailure']
        if diagnostics.get('reportedTotal'):
            test['log'] = [diagnostics['reportedTotal']['text']]
        elif diagnostics.get('firstFailure'):
            test['log'] = [diagnostics['firstFailure']['text']]
        elif diagnostics.get('logTail'):
            test['log'] = [entry['text'] for entry in diagnostics['logTail']]
        # A later directory listing on this stage is not a new test of that stage.
        latest = v.latest_test
        is_newest = (started is None or not latest or latest['revision'] != revision
                     or latest.get('started', 0) <= started)
        if is_newest and (acceptance or test['state'] != 'not_reported' or diagnostics.get('reportedTotal')
                          or not passed or not latest or revision != latest['revision']):
            if started is not None:
                test['started'] = started
            v.latest_test = test
        if test['state'] == 'failed' or test.get('outputFailure'):
            v.failed_checks[check_key] = test
            v.verified = None
        elif not passed or revision != current:
            v.verified = None
        elif test['state'] == 'passed':
            v.failed_checks.pop(check_key, None)
            if not v.failed_checks:
                v.verified = test['revision']
                v.verified_test = test
                v.last_check = process
        if v.record.get('delivery'):
            v.record['latestTest'] = v.latest_test
            v.record['failedChecks'] = v.failed_checks
            v.save()


def _publish(v):
    from . import change_history
    thread, resource, ws, source = v.metadata
    receipt = {}
    checks = {}
    before_write = None

    def prepare(plan):
        nonlocal before_write
        if v.delivery_checks:
            # The stage revision covers upper files. The checkout watch covers
            # lower files from check launch until the first writeback operation.
            before_write, _ = observe_checkout(v)
            checks.update({op: [process, action] for op, (process, action, cursor) in v.delivery_checks.items()
                           if before_write is not None and cursor == before_write})
        names = [e['name'] for e in plan if 'directory' not in (e['before'], e['after'])]
        if names:
            operation = dict(id=uuid4().hex, operation='write', source=source,
                             branch=v.checkout.get('branch'), target=dict(relative_paths=names))
            try:
                receipt['changeId'] = change_history.prepare(thread['id'], resource, ws, operation,
                                                             check=v.publish_guard, targets_only=True)
            except (OSError, W.Problem, sqlite3.Error):
                # The durable per-file originals in this transaction are the
                # rollback source. Optional diff history cannot veto writeback.
                receipt['historyUnavailable'] = True

    def finish(plan):
        if receipt.get('changeId'):
            verified = [dict(path=e['name'], before=e['before'], after=e['after']) for e in plan
                        if 'directory' not in (e['before'], e['after'])]
            try:
                change_history.finish(thread['id'], receipt['changeId'], ws, verified=verified)
            except (OSError, W.Problem, sqlite3.Error):
                receipt['historyUnavailable'] = True

    def prove_published(plan):
        if not checks:
            return
        from .project_file_publish import _names as swap_names

        try:
            allowed = {e['name'].casefold() for e in plan}
            for entry in plan:
                if ('directory' not in (entry['before'], entry['after'])
                        and max(entry['size'], entry['beforeSize']) > W.LIMIT):
                    allowed.update(path.relative_to(v.project).as_posix().casefold()
                                   for path in swap_names(entry, v.project / entry['name']))
            after_write, delta = observe_checkout(v, before_write)
            if not delta or any(name.casefold() not in allowed for name in delta):
                return
            for entry in plan:
                try:
                    with v.pinned(entry['name']) as path:
                        observed = v._current(path)
                except FileNotFoundError:
                    observed = None
                if observed != entry['after']:
                    return
            published = W.git_status(ws)['revision']
            final_cursor, _ = observe_checkout(v)
            if published and final_cursor == after_write:
                v.record['publishedCheckProof'] = dict(stageRevision=v.revision(),
                                                       publishedRevision=published, checks=checks)
                v.save()
        except (OSError, ValueError, W.Problem, sqlite3.Error):
            # The writeback is already durable. An unconfirmed proof only prevents reuse.
            v.record.pop('publishedCheckProof', None)

    try:
        applied = v.publish(v.publish_guard, prepare, finish, on_published=prove_published)
    except BaseException:
        if receipt.get('changeId'):
            change_history.mark_unknown(thread['id'], receipt['changeId'])
        raise
    if any('fileSwap' in entry for entry in v.entries.values()):
        receipt['cleanupPending'] = True
    if v.record.get('delivery'):
        receipt['rollbackId'] = v.marker.stem
    if v.verified == v.revision() and v.verified_test:
        receipt['verificationProcess'] = v.verified_test['processId']
    return dict(state='published', paths=applied, **receipt)


def settle(session, run, status, *, downloads=None):
    from . import check_sessions, project_processes
    for job in check_sessions.owned_jobs():
        if (job.context['sessionId'], job.context['runId']) == (session, run):
            if status != 'success':
                job.cancel.set()
            # Checks with their own view retain their own output and cleanup.
            # Only checks borrowing this draft need to release it for settlement.
            if job.uses_task_view:
                if pending_changes(session, run):
                    job.cancel.set()
                job.done.wait()
    outcomes = []
    readable = set()
    with _lock:
        selected = [(k,v) for k,v in list(_views.items()) if k[:2] == (session,run)]
        gates = {k: _gates.get(k, threading.RLock()) for k,_ in selected}
    for key,v in selected:
        with gates[key], v.lock:
            outcome = dict(resourceId=key[2], revision=v.revision())
            if len(selected) > 1:
                outcome['rootName'] = v.project.name
            try:
                background = v.record.get('backgroundShells', {})
                if background:
                    if all(project_processes.unconfirmed_receipt(session, operation) for operation in background):
                        has_changes = bool(v.changes())
                        outcome.update(state='retained', draftId=v.marker.stem, code='shell_receipt_unconfirmed',
                                       hasDraftChanges=has_changes,
                                       reason=('后台命令终态回执待核对。改动已保留在「草稿与产物」。'
                                               if has_changes else '后台命令终态回执待核对，可查看原日志。'))
                    else:
                        outcome.update(state='retained', draftId=v.marker.stem, code='background_command_running',
                                       reason='后台命令仍在运行，草稿留在「草稿与产物」。命令结束后可继续本任务或手动写回。')
                    outcomes.append(outcome)
                    continue
                paths = list(v.changes())
                if paths and v.record.get('interruptedShellRun') == run:
                    outcome.update(state='retained', draftId=v.marker.stem, code='background_command_stopped',
                                   paths=paths, reason='后台命令已中断，未写回。改动已保留为草稿。')
                    outcomes.append(outcome)
                    continue
                if paths and status != 'success':
                    # The run's stop flag may already be set. Parking never writes
                    # to the checkout and does not require a live execution grant.
                    if len(selected) > 1 and len(paths) == 1:
                        outcome['touchedPath'] = paths[0]
                    outcome.update(state='retained', draftId=v.marker.stem,
                                   reason=('等待用户回答，改动已保留为草稿' if status == 'needs_human'
                                           else '本轮未正常收尾，改动已保留为草稿'))
                    outcomes.append(outcome)
                    continue
                if not paths and not v.generation:
                    # A transfer can fail before staging any bytes. Only query read access
                    # to decide whether to name its target; there is no writeback here.
                    if downloads and downloads.concerns(key[2]):
                        try:
                            v.guard()
                        except (OSError, ValueError, W.Problem):
                            pass
                        else:
                            readable.add(key[2])
                    continue
                v.guard()
                readable.add(key[2])
                if not paths:
                    if len(selected) > 1 and len(v.entries) == 1:
                        # 只用来说明哪个文件已还原，不能计入净改动路径。
                        outcome['touchedPath'] = next(iter(v.entries.values()))['name']
                    # 续写被截断只影响回答的完成状态，已相互抵消的编辑仍应有回执。
                    if status in {'success', 'budget'} or (downloads and key[2] in downloads.received):
                        outcome.update(state='unchanged', paths=[], reason='暂存最终没有内容差异')
                        if v.latest_test:
                            outcome['test'] = v.latest_test
                        if downloads:
                            downloads.add_transfers(outcome, v.entries)
                        outcomes.append(outcome)
                    continue
                outcome.update(paths=paths, test=v.latest_test or dict(state='not_run'))
                if v.failed_checks:
                    outcome['failedTest'] = next(reversed(v.failed_checks.values()))
                outcome.update(_publish(v))
                if downloads:
                    downloads.add_transfers(outcome, v.entries)
                outcomes.append(outcome)
            except (OSError, ValueError, W.Problem) as exc:
                if getattr(exc, 'status', None) == 403 or isinstance(exc, PermissionError):
                    readable.discard(key[2])
                    outcome = dict(resourceId=key[2])
                state = 'unknown' if v.record['phase'] == 'publishing' else 'withheld'
                code = getattr(exc, 'code', 'write_permission_denied' if isinstance(exc, PermissionError) else 'writeback_failed')
                outcome.update(state=state, draftId=v.marker.stem, code=code,
                               reason=str(getattr(exc,'message',exc)))
                if getattr(exc, 'status', None) == 403 or isinstance(exc, PermissionError):
                    perm_label = 'Windows 文件权限' if os.name == 'nt' else '系统文件权限'
                    outcome['nextStep'] = f'请核对 {v.project} 的会话写入授权或{perm_label}，获得许可后可写回草稿。'
                if downloads and key[2] in readable:
                    downloads.add_transfers(outcome, v.entries)
                outcomes.append(outcome)
            finally:
                try:
                    if v.record.get('restores'):
                        from . import restorations
                        from .filelock import FileLock
                        committed = bool(outcomes and outcomes[-1].get('resourceId') == key[2] and outcomes[-1]['state'] == 'published')
                        for plan in v.record['restores']:
                            path = restorations.plan_path(plan)
                            with FileLock(path.with_suffix('.lock')):
                                value = restorations.load(session, plan)
                                if value.get('state') == 'applying' and value.get('source', {}).get('runId') == run:
                                    path_result = value['result']
                                    written = (v.project / path_result['path'])
                                    completed = committed and written.is_file() and W.digest(written.read_bytes()) == path_result['revision']
                                    value['state'] = path_result['state'] = 'completed' if completed else 'failed'
                                    path_result['staged'] = False
                                    W.atomic_json(path, value)
                    if v.record['phase'] == 'open':
                        if v.record.get('delivery') and (v.record.get('mounts') or outcome.get('state') in {'retained', 'withheld'}):
                            v.park()
                        elif not v.record.get('mounts'):
                            v.discard()
                except (OSError, ValueError, W.Problem):
                    # Cleanup/restore bookkeeping can be retried. Never erase an observed checkout outcome.
                    if outcomes and outcomes[-1].get('resourceId') == key[2]:
                        outcomes[-1]['cleanupPending'] = True
                finally:
                    with _lock:
                        _views.pop(key, None)
                        _gates.pop(key, None)
    return (downloads.blockers(readable) if downloads else []) + outcomes
