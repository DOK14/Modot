"""Live authority for a tool bound to one interactive or scheduled L0 conversation and run."""

from . import permissions, projects, workbench as W
from .project_download import accepts_execution_thread
from .tools import current_call, current_stop


def live_guard(session, *, full=False):
    owner = current_call() or {}
    if (not session.run_id or owner.get('sessionId') != session.dir.name
            or owner.get('runId') != session.run_id or not owner.get('actionId')
            or owner.get('role') != 'executor' or not owner.get('nativeExecutor')):
        raise W.Problem('security_owner', '此操作仅供当前会话正在运行的主助手使用', 403)
    start_prof = permissions.profile(session.dir.name)
    revision = start_prof['revision']
    start_mode = start_prof['mode']
    start_sched = (projects.conversation(session.dir.name).get('scheduledRun') or {}).get('authority')

    def check():
        thread = projects.conversation(session.dir.name)
        run = permissions.current() or {}
        stop = current_stop()
        if not accepts_execution_thread(thread) or (stop and stop()) or run.get('stopped'):
            raise W.Problem('approval_revoked', '会话已停止或权限已变化，此次操作已取消', 403)
        scheduled = thread.get('scheduledRun')
        if scheduled:
            sched_auth = scheduled.get('authority') or {}
            now_mode = permissions.effective_mode()
            if (permissions.RANK[now_mode] < permissions.RANK[start_mode]
                    or sched_auth.get('mode') != (start_sched or {}).get('mode')
                    or (not sched_auth.get('independent')
                        and permissions.profile(session.dir.name)['revision'] != revision)):
                raise W.Problem('approval_revoked', '会话已停止或权限已变化，此次操作已取消', 403)
        elif permissions.profile(session.dir.name)['revision'] != revision:
            raise W.Problem('approval_revoked', '会话已停止或权限已变化，此次操作已取消', 403)
        if run.get('intentVersion') != 1 or not run.get('humanInput'):
            raise W.Problem('security_owner', '无法核对本轮用户消息', 403)
        if full:
            has_full = (permissions.effective_mode() == 'full' if scheduled
                        else permissions.effective_sandbox() == 'danger-full-access')
            if not has_full:
                raise W.Problem('local_read_denied', '项目外本机读取需要本轮有效的完全访问权限', 403)
        return thread

    check()
    return check
