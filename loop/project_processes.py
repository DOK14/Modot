"""Desktop-owned commands with a durable receipt and an optional staged checkout."""

from contextlib import nullcontext
from contextvars import copy_context
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
import warnings

from . import agent_gateway, baseline, check_sessions, code_service as C, control, permissions
from . import project_shell, project_task_view, project_transaction, workbench as W
from .tools import current_call, reset_call, set_call, set_stop
from .windows_paths import io_path


_jobs = {}
_lock = threading.Lock()
_RECEIPT_ERRORS = (W.Problem, OSError, sqlite3.Error, ValueError, RuntimeError)
_INTERRUPTED = {'approval_revoked', 'resource_denied', 'conversation_closed', 'security_stopped'}


def _receipt_path(operation_id):
    return W.home() / 'pending-shell-receipts' / (operation_id + '.json')


def _checkpoint(session, operation_id):
    if not re.fullmatch(r'[0-9a-f]{32}', operation_id):
        return {}
    record = W.read(_receipt_path(operation_id))
    if (isinstance(record, dict) and record.get('session') == session
            and isinstance(record.get('terminal'), dict)
            and record['terminal'].get('operationId') == operation_id
            and isinstance(record['terminal'].get('execution'), dict)):
        return record
    return {}


def unconfirmed_receipt(session, operation_id):
    record = _checkpoint(session, operation_id)
    if record.get('error'):
        return _unconfirmed(record['terminal'], record['error'])
    return None


def awaited_receipt(session, operation):
    """Return a deliverable result after durable settlement, or a visible failure."""
    if not operation.get('backgroundPublished'):
        record = _checkpoint(session, operation['id'])
        if record.get('error'):
            return _unconfirmed(record['terminal'], record['error'])
        if record:
            return None
    return dict(operation['result']) if operation['state'] != 'running' else None


def _unconfirmed(terminal, error):
    exit_code = terminal['execution'].get('exitCode')
    status = '命令已退出' if type(exit_code) is int else '命令的退出状态待核对'
    return dict(ok=False, code='shell_receipt_unconfirmed', operationId=terminal['operationId'],
                processId=terminal.get('processId'), receiptError=error,
                execution=dict(state='unknown', exitCode=exit_code),
                error=status + '，终态回执未完整保存。项目改动及输出按原记录核对，请勿重复执行。')


def _release_draft(view, operation, terminal):
    background = view.record.get('backgroundShells', {})
    operation_id = operation['id']
    if background.get(operation_id) != operation['owner']:
        return
    interrupted = (terminal['execution']['state'] == 'cancelled'
                   or terminal.get('code') in _INTERRUPTED)
    old_run = view.record.get('interruptedShellRun')
    view.record['backgroundShells'] = {key: owner for key, owner in background.items() if key != operation_id}
    run = operation['source']['runId']
    if interrupted and view.record.get('active') and view.record['task'][1] == run:
        view.record['interruptedShellRun'] = run
    try:
        view.save()
    except OSError:
        view.record['backgroundShells'] = background
        if old_run is None:
            view.record.pop('interruptedShellRun', None)
        else:
            view.record['interruptedShellRun'] = old_run
        raise


def _save_terminal(session, terminal, view):
    operation_id = terminal['operationId']
    operation = C.operation(session, operation_id)
    if operation['operation'] != 'shell':
        raise W.Problem('wrong_source', '原操作不属于后台命令', 409)
    if view is None and operation.get('draftId'):
        try:
            view = project_transaction.View.load(project_task_view.store(), operation['draftId'])
        except FileNotFoundError:
            pass  # The original draft was already released.
    if view is None:
        if operation['state'] == 'running':
            C.finish(session, operation_id, terminal['execution']['state'], terminal, only_running=True)
        return
    with view.lock:
        operation = C.operation(session, operation_id)
        if operation['state'] == 'running':
            C.finish(session, operation_id, terminal['execution']['state'], terminal, only_running=True)
            operation = C.operation(session, operation_id)
        _release_draft(view, operation, operation['result'])


def _retry_receipt(write):
    for delay in (.05, .15):
        try:
            return write()
        except _RECEIPT_ERRORS as error:
            if (isinstance(error, W.Problem) and error.code != 'code_busy'
                    or isinstance(error, (ValueError, RuntimeError))):
                raise
        time.sleep(delay)
    return write()


def _warn_receipt(operation_id, error):
    warnings.warn('后台命令回执恢复未完成：' + operation_id + ' ' + str(getattr(error, 'code', type(error).__name__)),
                  RuntimeWarning)


def _record_receipt_error(session, terminal, error):
    operation_id = terminal['operationId']
    reason = getattr(error, 'code', type(error).__name__)
    try:
        W.atomic_json(_receipt_path(operation_id), dict(session=session, terminal=terminal, error=reason))
    except OSError as checkpoint_error:
        _warn_receipt(operation_id, checkpoint_error)
    return _unconfirmed(terminal, reason)


def _delete_checkpoint(operation_id):
    try:
        io_path(_receipt_path(operation_id)).unlink(missing_ok=True)
    except OSError as error:
        _warn_receipt(operation_id, error)


def launch(root, resource_id=None, argv=None, timeout=None, outside_reason=None, yield_time_ms=None, await_result=False, cwd=None):
    context = current_call() or {}
    project_shell._validate_command(argv, timeout)
    location = {"cwd": cwd} if cwd is not None else {}
    if not (context.get('nativeExecutor') and os.environ.get('HARNESS_AGENT_URL')
            and os.environ.get('HARNESS_AGENT_TOKEN')):
        if yield_time_ms is not None or await_result:
            return dict(ok=False, code='host_required',
                        error='后台终端需要应用后端的运行服务，命令未启动。请从 Electron 会话启动。')
        return project_shell.run(root, resource_id, argv, timeout, outside_reason, **location)
    thread, resource, workspace, source, _ = project_shell._resolve_shell_target(root, resource_id, cwd)
    view = project_task_view.for_action(root, thread, resource, workspace, source, 'execute') if resource else None
    return agent_gateway.call('shell-start', resource_id=resource['id'] if resource else None,
                              argv=argv, timeout=timeout,
                              outside_reason=outside_reason, yield_time_ms=yield_time_ms,
                              await_result=await_result, draft_id=view.marker.stem if view else None, **location)


class Command:
    def __init__(self, root, source, resource_id, view, args, directory, operation_id, await_result, *,
                 checkout=None, command_snapshot=None):
        self.root, self.source, self.resource_id = root, source, resource_id
        self.view, self.args, self.directory, self.id = view, args, directory, operation_id
        self.key = (str(W.home()), operation_id)
        self.session = source['sessionId']
        self.checkout = Path(checkout) if checkout is not None else view.project
        self.command_snapshot = command_snapshot
        self.await_result = await_result
        self.mode = permissions.profile(self.session)['mode']
        self.cancel, self.done = threading.Event(), threading.Event()
        self.lock = threading.Lock()
        self.yielded = False
        self.process_id = None
        self.result = None

    @property
    def launched_snapshot(self):
        return self.command_snapshot if self.process_id else None

    def stop_reason(self):
        if self.cancel.is_set():
            return W.Problem('cancelled', '用户已停止命令，已保留草稿', 409)
        if permissions.RANK[permissions.profile(self.session)['mode']] < permissions.RANK[self.mode]:
            return W.Problem('approval_revoked', '会话执行权限已收紧，命令已停止', 403)

    def live(self):
        if reason := self.stop_reason():
            raise reason
        thread = W.registry()['threads'].get(self.session)
        if not thread or thread.get('archived'):
            raise W.Problem('conversation_closed', '会话已归档或删除，命令已停止', 409)
        if (scheduled := thread.get('scheduledRun')) and not bool((scheduled.get('authority') or {}).get('execute')):
            raise W.Problem('resource_denied', '当前定时计划未授权执行命令', 403)
        if self.resource_id is not None:
            _, resource, _, _ = C.context_resource(self.root, self.resource_id, 'execute', register_workspace=False,
                                                    bound_checkout=self.launched_snapshot)
            if Path(resource['path']) != self.checkout:
                raise W.Problem('resource_denied', '所选检出目录已变化，命令已停止', 403)
        if self.view is None and self.process_id is None and permissions.sandbox_draft(self.session):
            raise W.Problem('approval_revoked', '沙箱草稿已开启，宿主命令未启动，请重新发起。', 403)

    def launched(self, process):
        with self.lock:
            self.process_id = process['id']
            with C.database() as db:
                db.execute("UPDATE operations SET data=json_set(data,'$.processId',?) WHERE thread=? AND id=?",
                           (self.process_id, self.session, self.id))

    def snapshot(self):
        state = 'stopping' if self.cancel.is_set() else 'starting'
        if self.process_id and state != 'stopping':
            process = W.process_record(self.process_id)
            state = process['state'] if process['state'] in check_sessions.ACTIVE else 'finalizing'
        read_output = dict(tool='project_process', operation_id=self.id)
        if self.resource_id is not None:
            read_output['resource_id'] = self.resource_id
        result = dict(ok=True, background=True, operationId=self.id, processId=self.process_id,
                    execution=dict(state=state, exitCode=None),
                    readOutput=read_output,
                    awaitResult=self.await_result,
                    note=('宿主将交回原命令结果。可以先做独立工作，无需反复查询。' if self.await_result else
                          '命令由宿主继续运行。可读取日志或按原编号停止。'))
        if self.resource_id is not None:
            result['resourceId'] = self.resource_id
        if self.view is not None:
            result['networkAccess'] = 'offline'
        return result

    def run(self):
        token = set_call(self.source)
        previous_stop = set_stop(self.cancel.is_set)
        if self.view is not None:
            context = copy_context()
            self.view.guard = lambda: context.copy().run(self.live)
            self.view.path_guard = lambda name, write: baseline.hit(
                'write' if write else 'read', self.view.project / name, root=self.view.project)
            self.view.shell_operation = self.id
        try:
            self.live()
            result = project_shell._run(self.root, self.resource_id, **self.args, background=self)
        except W.Problem as error:
            result = dict(ok=False, code=error.code, error=error.message)
        except Exception as error:
            result = dict(ok=False, code='unknown' if self.process_id else 'shell_start_failed',
                          error='命令回执未确认：' + type(error).__name__)
        finally:
            set_stop(previous_stop)
            reset_call(token)
        self.finish(result)

    def finish(self, result):
        state = ('completed' if result['ok'] else 'cancelled' if result.get('code') in {'cancelled', 'sandbox_cancelled'}
                 else 'unknown' if result.get('code') == 'unknown' else 'failed')
        if result.get('code') == 'shell_timeout':
            state = 'timed_out'
        terminal = dict(result, operationId=self.id, processId=self.process_id,
                        execution=dict(state=state, exitCode=result.get('exitCode')))
        if self.resource_id is not None:
            terminal.setdefault('resourceId', self.resource_id)
        checkpoint = dict(session=self.session, terminal=terminal)
        try:
            try:
                W.atomic_json(_receipt_path(self.id), checkpoint)
            except OSError as error:
                _warn_receipt(self.id, error)
            _retry_receipt(lambda: _save_terminal(self.session, terminal, self.view))
            with self.lock:
                self.result = terminal
                yielded = self.yielded
            if yielded:
                _retry_receipt(lambda: check_sessions.publish_result(self.session, self.id, self.directory))
            _delete_checkpoint(self.id)
        except _RECEIPT_ERRORS as error:
            unconfirmed = _record_receipt_error(self.session, terminal, error)
            with self.lock:
                self.result = unconfirmed
            _warn_receipt(self.id, error)
        finally:
            self.done.set()
            with _lock:
                _jobs.pop(self.key, None)


def start(root, source, args, directory, validate_live):
    args = dict(args)
    wait_ms = check_sessions._milliseconds(args.pop('yield_time_ms', None), 'yield_time_ms', 1500)
    await_result = args.pop('await_result', False)
    resource_id, draft = args.pop('resource_id', None), args.pop('draft_id', None)
    cwd = args.get('cwd')
    if (set(args) - {'argv', 'timeout', 'outside_reason', 'cwd'}
            or not {'argv', 'timeout', 'outside_reason'} <= set(args) or not source.get('nativeExecutor')
            or type(await_result) is not bool):
        raise W.Problem('invalid_agent_call', '后台命令需要本轮原生执行者', 403)
    validate_live()
    project_shell._validate_command(args['argv'], args['timeout'])
    thread, resource, workspace, _, working_directory = project_shell._resolve_shell_target(root, resource_id, cwd)
    if (not thread.get('projectless') or source.get('role') != 'executor'
            or any(thread.get(k) for k in ('subtaskOf', 'readonlyEvidence', 'archived'))):
        raise W.Problem('shell_scope', '项目终端限当前用户会话的原生执行者', 403)
    if scheduled := thread.get('scheduledRun'):
        if not bool((scheduled.get('authority') or {}).get('execute')):
            raise W.Problem('resource_denied', '当前定时计划未授权执行命令', 403)
    if resource_id != (resource['id'] if resource else None):
        raise W.Problem('resource_denied', '所选检出目录已变化，命令未启动', 403)
    if not draft and permissions.sandbox_draft(thread['id']):
        raise W.Problem('approval_revoked', '沙箱草稿设置已变化，命令未启动，请重新发起。', 403)
    if cwd is not None:
        args['cwd'] = str(Path(workspace['path']) / working_directory)
    view = project_transaction.View.load(project_task_view.store(), draft) if draft else None
    operation = check_sessions.operation_identity(source)
    command = Command(root, source, resource_id, view, args, directory, operation, await_result,
                      checkout=workspace['path'], command_snapshot=C.checkout_snapshot(thread, resource))
    with view.lock if view is not None else nullcontext():
        runtime = W.RT.read(directory)
        if runtime.get('run_id') != source['runId']:
            raise W.Problem('wrong_source', '命令不属于当前运行，命令未启动', 403)
        if view is not None and (resource is None or view.record['phase'] != 'open'
                or not view.record.get('active') or view.record['task'] != [thread['id'], source['runId'], resource_id]
                or (view.record['pid'], view.record['owner']) != (runtime.get('pid'), runtime.get('identity'))
                or view.record.get('delivery', {}).get('taskId') != (source.get('logicalTaskId') or source['runId'])
                or Path(workspace['path']) != view.project or resource['id'] != resource_id):
            raise W.Problem('wrong_source', '暂存和命令不属于当前会话与检出目录', 403)
        owner = dict(pid=os.getpid(), identity=W.RT.identity(os.getpid()))
        op_source = dict(
            source,
            actor=source.get('actor') if source.get('actor') in ('agent', 'user') else 'agent',
            taskId=str(source.get('taskId') or source.get('logicalTaskId') or source.get('runId') or ''),
            threadId=str(source.get('threadId') or thread['id']),
            actionId=source.get('actionId'),
            runId=source.get('runId'),
        )
        prior = C.reserve_check(thread['id'], dict(id=operation, operation='shell', source=op_source, owner=owner,
            resourceId=resource_id, workspaceId=workspace['id'], draftId=draft, started=time.time(),
            beforeRevision=None, commandSnapshot=command.command_snapshot,
            state='running', backgroundArgs=args, awaitResult=await_result, target=dict(checkLabel='运行终端命令')))
        if prior is not None:
            if (prior.get('operation') != 'shell' or prior.get('backgroundArgs') != args
                    or prior.get('resourceId') != resource_id or prior.get('draftId') != draft
                    or prior.get('awaitResult', False) != await_result):
                raise W.Problem('process_identity_conflict', '原动作已用于其他命令', 409)
            return value(thread['id'], prior)
        try:
            if view is not None:
                view.record.setdefault('backgroundShells', {})[operation] = owner
                view.save()
        except OSError:
            C.finish(thread['id'], operation, 'failed',
                     dict(ok=False, code='shell_start_failed', error='无法记录后台命令归属，命令未启动。'))
            raise
    with _lock:
        _jobs[command.key] = command
    try:
        threading.Thread(target=command.run, name='project-command', daemon=True).start()
    except RuntimeError as error:
        command.finish(dict(ok=False, code='shell_start_failed', error=str(error)))
    # Only the start reply waits briefly. The host keeps the command across
    # subsequent messages and returns progress from the original process.
    watch = control.StopWatch(control.path(directory))
    end = time.monotonic() + wait_ms / 1000
    while not command.done.wait(max(0, min(.05, end - time.monotonic()))):
        if time.monotonic() >= end or watch():
            break
    with command.lock:
        if command.result is not None:
            return command.result
        with C.database() as db:
            db.execute("UPDATE operations SET data=json_set(data,'$.backgroundYielded',json('true')) WHERE thread=? AND id=?",
                       (command.session, operation))
        command.yielded = True
        return command.snapshot()


def value(session, operation):
    receipt = awaited_receipt(session, operation)
    if receipt is not None:
        return receipt
    key = (str(W.home()), operation['id'])
    with _lock:
        command = _jobs.get(key)
    if command:
        with command.lock:
            return command.result if command.done.is_set() else command.snapshot()
    return dict(ok=False, code='unknown', background=True, operationId=operation['id'],
                execution=dict(state='unknown', exitCode=None), error='原命令的回执待核对，请勿重复启动。')


def stop(session, operation_id):
    op = C.operation(session, operation_id)
    if op.get('operation') != 'shell':
        raise W.Problem('wrong_source', '此操作不属于当前会话的后台命令', 403)
    with _lock:
        command = _jobs.get((str(W.home()), operation_id))
    if command and not command.done.is_set():
        command.cancel.set()
        return dict(ok=True, state='stopping', operationId=operation_id)
    return dict(ok=op['state'] != 'running', state=op['state'] if op['state'] != 'running' else 'unknown',
                operationId=operation_id)


def query(root, source, args, directory, validate_live):
    args = dict(args)
    operation_id, resource_id = args.pop('operation_id', None), args.pop('resource_id', None)
    operation = args.pop('action', 'read')
    explicit_page = 'after' in args
    after = args.pop('after', 0)
    wait_ms = check_sessions._milliseconds(args.pop('wait_ms', None), 'wait_ms')
    if args or operation not in {'read', 'stop'} or type(after) is not int or after < 0:
        raise W.Problem('invalid_arguments', '提供原命令操作标识，选择读取或停止', 400)
    session = source['sessionId']
    op = C.operation(session, operation_id)
    if op.get('operation') != 'shell' or (resource_id is not None and op['resourceId'] != resource_id):
        raise W.Problem('wrong_source', '操作不属于当前会话与资源', 403)
    resource_id = op['resourceId']
    validate_live()
    if operation == 'stop':
        return stop(session, operation_id)
    snapshot = op.get('commandSnapshot')
    if op['resourceId'] is not None:
        _, _, workspace, _ = C.context_resource(root, resource_id, bound_checkout=snapshot)
        if op['workspaceId'] != workspace['id']:
            raise W.Problem('wrong_source', '所选检出目录已变化', 403)
    with _lock:
        command = _jobs.get((str(W.home()), operation_id))
    defer = wait_ms and not explicit_page and check_sessions.waits_in_loop(op, source)
    end = time.monotonic() + (0 if defer else wait_ms / 1000)
    watch = control.StopWatch(control.path(directory))
    while command and not watch() and time.monotonic() < end:
        if command.done.wait(min(.1, max(0, end - time.monotonic()))):
            break
        validate_live()
    validate_live()
    if resource_id is not None:
        C.context_resource(root, resource_id, register_workspace=False, bound_checkout=snapshot)
    receipt = value(session, C.operation(session, operation_id))
    if defer and (receipt.get('execution') or {}).get('state') in check_sessions.ACTIVE:
        receipt = dict(receipt, waitReason='required_background')
    if process_id := receipt.get('processId'):
        page = C.output_page(session, process_id, after)
        receipt = dict(receipt, output=page['text'], next=page['next'], hasMore=page['hasMore'])
    return receipt


def owned_jobs():
    home = str(W.home())
    with _lock:
        return [job for (root, _), job in _jobs.items() if root == home and not job.done.is_set()]


def recover():
    """Confirm lost ownership without taking over a PID or rerunning a command."""
    with C.database() as db:
        rows = db.execute("""SELECT thread,data FROM operations WHERE json_extract(data,'$.operation')='shell'
            AND (json_extract(data,'$.state')='running'
                 OR (json_extract(data,'$.backgroundYielded')=1
                     AND coalesce(json_extract(data,'$.backgroundPublished'),0)=0))""").fetchall()
    operations = {}
    for session, raw in rows:
        op = json.loads(raw)
        operations[op['id']] = (session, op)
    # A terminal DB row may still have a draft marker to clear, even if the
    # command never yielded a background reply.
    for path in io_path(W.home() / 'pending-shell-receipts', tree=True).glob('*.json'):
        operation_id = path.stem
        if operation_id in operations:
            continue
        record = W.read(path)
        session = record.get('session') if isinstance(record, dict) else None
        if not isinstance(session, str) or not _checkpoint(session, operation_id):
            continue
        try:
            op = C.operation(session, operation_id)
        except _RECEIPT_ERRORS as error:
            _warn_receipt(operation_id, error)
            continue
        if op['operation'] == 'shell':
            operations[operation_id] = (session, op)
    for operation_id, (session, op) in operations.items():
        try:
            _recover_terminal(session, op)
        except _RECEIPT_ERRORS as error:
            _warn_receipt(operation_id, error)


def _recover_terminal(session, op):
    operation_id = op['id']
    with _lock:
        if (str(W.home()), operation_id) in _jobs:
            return
    checkpoint = _checkpoint(session, operation_id)
    terminal = checkpoint.get('terminal')
    if op['state'] == 'running':
        owner = op['owner']
        if (W.RT.identity(owner['pid']) in (owner['identity'], 'unknown')
                and (not terminal or owner['pid'] != os.getpid())):
            return
        if not terminal:
            source = op['source']
            process = W.shell_process_for_action(session, source['runId'], source['actionId'],
                                                 process_id=op.get('processId'), historical=True) or {}
            terminal = dict(ok=False, code='unknown', operationId=operation_id,
                            processId=process.get('id') or op.get('processId'),
                            execution=dict(state='unknown', exitCode=process.get('exitCode')),
                            error='命令持有者已退出，最终结果待核对，草稿及已收到的日志已保留。')
    try:
        if checkpoint:
            _retry_receipt(lambda: _save_terminal(session, terminal, None))
        elif terminal:
            # An abandoned owner alone cannot confirm that its draft is reusable.
            _retry_receipt(lambda: C.finish(session, operation_id, 'unknown', terminal, only_running=True))
        directory = W.P.data_root() / 'runs' / session
        if (op.get('backgroundYielded') or not checkpoint) and io_path(directory).is_dir():
            _retry_receipt(lambda: check_sessions.publish_result(session, operation_id, directory))
    except _RECEIPT_ERRORS as error:
        if checkpoint:
            _record_receipt_error(session, terminal, error)
        raise
    if checkpoint:
        _delete_checkpoint(operation_id)
