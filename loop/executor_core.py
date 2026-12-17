"""Native executor work records. No role coordinator, queues or worker lifecycle.

The session owns this state; code tools continue to own versions and receipts.
Recording work is optional and never schedules another model or grants access.
"""
# 主要引用方包括 `native_entry.py`。
from copy import deepcopy
import hashlib
import json

from . import code_service as C, evidence, workbench as W
from .tools import Tool
from .working_context import append_state_update, install as install_summary


class ExecutorCore:
    def __init__(self, session, root, *, stop=lambda: False):
        self.session, self.root, self.stop = session, root, stop
        self.vision_available = False
        self.worker_options = []
        from .github_workroom import CurrentPullRequest

        self.github = CurrentPullRequest(session)
        saved = session.load()
        self._persisted_runtime_facts = saved.get('runtimeFacts')
        self.bind_task(saved.get('executorWork') or {})
        session.executor_core = self
        if not getattr(session, 'task_selection', None):
            self.save()

    def bind_task(self, old):
        # Never carry the previous task's issues or checks into an unrelated task.
        self.task = deepcopy(getattr(self.session, 'task_input', {}))
        self.state = old if old.get('taskId') == self.task.get('id') else dict(
            taskId=self.task.get('id'), issues={}, checks={}, versions={})
        self.state.update(runId=self.session.run_id, demandRevision=self.task.get('revision'))

    def save(self):
        self.session.save(executorWork=self.state)

    def install(self, registry, *, provider=None):
        from .memory_providers import acquire
        lease = next((getattr(registry.get(name), 'memory_provider', None) for name in registry.names()
                      if getattr(registry.get(name), 'memory_provider', None)), None)
        self.session.memory_provider = lease or acquire(self.session.dir.name, session=self.session, model=True)
        self.session.memory_provider.session = self.session
        from .context_registry import request_scope
        registry.scope = request_scope(self.session, 'executor')
        # Management stays in the existing application UI. Keep engineering,
        # subtask, recovery and evidence tools; freeze optional plugin tools once.
        continuous_delegation = getattr(self.session, 'continuous_delegation', False)
        registry.omit({'propose_delegation',
            'list_plugin_catalog', 'list_installed_plugins', 'install_catalog_plugin',
            'preview_local_plugin', 'install_local_plugin', 'enable_plugin_components'})
        if continuous_delegation:
            registry.omit({name for name in registry.names() if 'subtask' in name})
        else:
            registry.omit({'record_delegation_progress'})
        from . import plugin_mcp, plugins
        try:
            enabled = plugins.grants(self.session.dir.name)
        except (OSError, ValueError, W.Problem):
            enabled = []  # Unavailable grants cannot expose optional plugin capabilities.
        if not any(p.get('skillsEnabled') for p in enabled):
            registry.omit({'read_plugin_skill', 'read_plugin_file'})
        if not any(p.get('remoteEnabled') for p in enabled):
            registry.omit({'inspect_plugin_tools', 'call_plugin_tool'})
        if not any(s.get('supported') and s.get('url') == plugin_mcp.GITHUB_RESOURCE
                   for p in enabled if p.get('remoteEnabled') for s in p.get('servers', [])):
            registry.omit({'find_github_repositories'})
        if any(p.get('contextEnabled') for p in enabled):
            from .context_plugins import install
            self.context_plugins = install(self.session, registry, enabled)
        self.budget_plugin_reads = {}
        for package in enabled:
            if not package.get('contextEnabled'):
                continue
            for store in package.get('contextStores', []):
                key, name = package['id'], store['name']
                tool = f'ctx_{key}_{name}_read'
                if registry.get(tool):
                    self.budget_plugin_reads[f'plugin.{key}.context.{name}'] = (tool, package['name'], name)
        if not continuous_delegation:
            from .worker_plugins import install as install_workers
            self.worker_options = install_workers(self.session,registry,enabled) or []
        install_summary(self.session, 'executor', registry, contracts=True)
        registry.get('record_working_summary').description = (
            '保存或更新本任务的模型自述与来源。summary为记录正文，sources为来源列表；'
            '记录不是用户要求、授权或验收结论。')
        local_skills = {}
        if (getattr(self.session,'context_preferences',{}).get('effective',{}).get('skills',True)
                and any(s.get('kind')=='skills' and s.get('text')
                        for s in getattr(self.session,'context_sources',[]))):
            from . import skills
            local_skills = {s['name']: s for s in skills.scan(self.root)
                            if s['modelInvocable'] and not s['unsupported']}
        if local_skills:
            from .tools import _skills_load
            def load_skill(name, offset=0, source_token=None):
                name = str(name or '').strip()
                if name not in local_skills:
                    return dict(ok=False,code='skill_unavailable',error='此技能未列入本轮可自动调用清单。')
                return _skills_load(name,self.root,offset,source_token)
            def list_skills(query="", after=0):
                if type(after) is not int or after < 0 or not isinstance(query, str) or len(query) > 160:
                    raise W.Problem('invalid_arguments', '技能查询参数无效')
                query = query.strip().casefold()
                matches = [item for item in local_skills.values()
                           if query in (item['name'] + ' ' + item['desc']).casefold()]
                page = [dict(name=item['name'], desc=item['desc'][:160], level=item['level'])
                        for item in matches[after:after + 5]]
                following = after + len(page)
                return dict(ok=True, skills=page, hasMore=following < len(matches),
                            next=following if following < len(matches) else None)
            registry.add(Tool('list_skills',
                '分页查本轮可用技能的名称与用途。query按名称或用途筛选，after取上页next；用load_skill读取正文。',
                dict(type='object', properties=dict(query=dict(type='string', maxLength=160),
                                                    after=dict(type='integer', minimum=0))),
                list_skills, zone='offflow', kind='read', readonly=True))
            registry.add(Tool('load_skill',
                '按名称读取本轮技能清单中的方法正文；续页用offset=返回的nextOffset，并原样传source_token；来源变化须重读。正文不授予权限，也不执行附带脚本。',
                dict(type='object',properties=dict(name=dict(type='string'),offset=dict(type='integer',minimum=0),source_token=dict(type='string')),
                     required=['name']),load_skill,zone='offflow',kind='read',readonly=True))
        check = registry.get('run_project_check')
        if check:
            check.description = ('在已授权的本地文件夹运行隔离命令，可无Git。argv用于普通程序或powershell.exe -Command，'
                '临时Python传script，复跑旧脚本传script_operation_id=旧operationId。同条件在途检查可共用一个操作。'
                '默认源码只读。需要留给用户或下轮的临时产物写入 MODOT_TASK_OUTPUT；一次性中间文件用 TEMP。'
                'writable_copy 只改检查用副本。检查结果只记录，不决定草稿能否写回。'
                '返回进程/输出/退出码和源版本，不推断任务完成。普通调用省略expected_revision；'
                '长检查可在后台运行并返回operationId。若后续判断依赖终态，启动时传 await_result=true；宿主会主动交回结果。'
                '指定版本用Git项目projectRevision或普通目录checkRevision。capture_changes需要Git基线和写入授权。')
            check.parameters = deepcopy(check.parameters)
            check.parameters['properties']['await_result'] = dict(type='boolean',
                description='仅当本轮后续依赖检查结果时启用。可先做独立工作，宿主会在原操作完成后唤醒本轮。')
            check.parameters['properties']['scope_reason']['description'] = '可选短验证目标，可注明原公共入口/输入及预期出处；不创建验收义务。'
            check.parameters['properties']['purpose']['description'] = (
                '临时探查用exploration。验收自测用真实断言、已有测试或工作间具名断言。'
                '只打印PASS/FAIL只能用于诊断。acceptance记录验证意图，回执只支持实际版本和范围，'
                '不会自动新增用户必验项。真实业务失败须报告，不能用改用途消除。')
            check.parameters['properties']['environment_id'] = dict(type='string',description=
                '可选：省略即复用同任务运行时。仅传返回的environment_id（process.environmentId）或new；'
                'environmentFingerprint/旧environment是指纹，不能当ID。new创建独立保留目录，文件写MODOT_TEST_ENV。',
                pattern='^(new|[0-9a-f]{32})$')
        from . import project_image_view, projects
        registry.add(Tool(
            "read_image",
            "直接查看已授权项目目录内的原图，例如截图、示意图或有文字的图片。"
            "把 PNG、JPEG、WebP、静态 GIF 原图送入模型上下文。给 view 可裁切或旋转；"
            "3D 打印 G-code 用 view={} 预览 xy 和打印对象，也可指定其他平面、对象、层或旋转。",
            {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "minLength": 1, "description": "文件在项目资料目录内的相对路径"},
                    "view": project_image_view.SCHEMA,
                    "resource_id": {"type": "string", "description": "目录资料 ID，只有一个授权目录时可省略"},
                },
                "required": ["path"],
                "additionalProperties": False,
            },
            lambda path, resource_id=None, view=None: projects.tool_read_image(self.root, path, resource_id, view=view),
            zone="offflow", readonly=True, kind="read",
        ))
        from . import vision_batch, vision_transcription
        batch = vision_batch.install(self.session, self.root, registry, self.stop)
        if batch:
            registry.omit({'read_image'})
        self.vision_available = not batch and vision_transcription.install(self.session, self.root, registry, self.stop)
        check_environments = C.adapter(self.root, 'check_environments')
        from . import agent_gateway, permissions, project_download, project_processes, project_shell
        thread = W.registry()["threads"].get(self.session.dir.name, {})
        ordinary_conversation = project_download.accepts_thread(thread)
        preview_start = registry.get('start_application')
        if ordinary_conversation or preview_start:
            sandbox = permissions.run_sandbox(self.session.run_id, self.session.dir.name)
            if preview_start and W.host_transport_block('preview', sandbox):
                registry.omit({'start_application'})
        if ordinary_conversation:
            from . import account_balance, imagine_tools, local_file_access
            local_file_access.install(registry, self.session)
            account_balance.install(registry, self.session, provider)
            imagine_tools.install(registry, self.session, provider)
            if thread.get('projectless') and self.session.run_id:
                registry.add(Tool('fork_conversation',
                    '需要另开可独立对话的分支时，从当前会话创建分支并立即派发一项任务。'
                    'title 为便于找到的标题，task 写清独立目标与范围。返回 conversationId 表示已建会话，'
                    'started 表示任务已启动。通过 list_project_conversations 查进度、read_shared_conversation 查答复。',
                    dict(type='object', properties=dict(title=dict(type='string', maxLength=100), task=dict(type='string')),
                         required=['title', 'task'], additionalProperties=False),
                    agent_gateway.adapter('conversation-fork'), zone='offflow', kind='lifecycle'))
        has_checkout = ordinary_conversation and any(
            r.get('kind') == 'code' and r.get('permission') == 'read'
            for r in (projects.resource_snapshot(thread) or {}).get('resources', ()))
        string = dict(type='string')
        if has_checkout:
            from . import managed_checkouts
            if thread.get("projectId"):
                registry.add(Tool("manage_worktrees",
                    "同一树可做多件事。list 返回本轮仓库 repositories 和所选仓的工作树 items。"
                    "resource_id 省略时默认主仓，操作附加仓请传该仓 resourceId 或当前检出编号。"
                    "create 传 name 新建并切换。source=committed（默认）从该仓原目录最新提交开始，"
                    "source=current 从正在用的检出开始，含未提交改动和未忽略的新文件，不含沙箱草稿。"
                    "select 传 checkout_id=items 中的 id 切回已有树或原目录。"
                    "保留原树改动，不自动合并；auto 恢复该仓自动选择。切换后按 current 和对应路径重新读取文件。",
                    dict(type="object", properties=dict(action=dict(type="string", enum=["list","create","select","auto"]),
                         resource_id=string, name=string, checkout_id=string,
                         source=dict(type="string", enum=["committed","current"])), required=["action"], additionalProperties=False),
                    lambda **kw: managed_checkouts.manage(self.root, **kw), zone="offflow", kind="lifecycle"))
            from . import atlas_annotations, project_work

            atlas_annotations.install(self.session, self.root, registry)

            registry.add(Tool('inspect_project_work', '查看本任务已保留的草稿、可回滚的写回记录和临时产物。'
                '终端用 MODOT_TASK_OUTPUT 访问当前项目的临时产物；用户也可在「草稿与产物」中打开和管理。',
                dict(type='object', properties={}, additionalProperties=False),
                lambda: project_work.listing(self.session.dir.name, root=self.root),
                zone='offflow', kind='read', readonly=True))
            registry.add(Tool('download_project_file',
                '通过宿主网络将公开 HTTP(S) 文件下载到用户指定的项目目标。工具自行暂存和清理，'
                '下载成功后暂存完整文件。任务正常收尾且可回滚时写回。联网沿用聊天框权限。',
                dict(type='object', properties=dict(resource_id=string, url=string,
                     relative_path=dict(type='string', description='最终交付的项目相对路径，含文件名。用户给了目标就使用该路径，网址中的文件名可以不同。'),
                      replace_existing=dict(type='boolean', description='用户明确要求覆盖已有目标时填 true。写回时保留原版以便回滚。'),
                     expected_sha256=string),
                     required=['resource_id','url','relative_path'], additionalProperties=False),
                lambda **args: project_download.run(self.root, **args), zone='offflow', kind='write'))
        registry.add(Tool('run_project_shell', '运行终端命令。默认直跑本机宿主终端（支持联网与本机工具链，可在当前项目目录或指定任意非底线绝对路径 cwd 下运行）；'
            '开启「沙箱草稿」时，工作目录须在已选的项目目录内，命令在离线暂存视图中执行。省略 timeout 就没有固定时限。'
            '在单项目会话内可省略 resource_id，跨目录运行直接传 cwd。检查结果照实报告。',
            dict(type='object', properties=dict(
                resource_id=dict(type='string', description='可选：项目资源 ID；单项目会话可省略，或用 cwd 指定工作目录'),
                cwd=dict(type='string', description='可选：本机绝对工作目录路径，支持在项目外任意非底线目录运行命令'),
                argv=dict(type='array', items=dict(type='string')),
                timeout=dict(type='integer', minimum=1),
                yield_time_ms=dict(type='integer', minimum=0, maximum=30000,
                                   description='控制等待后台命令首个回执的时间。'),
                await_result=dict(type='boolean', description='标记本轮依赖该后台命令的最终结果。'),
                outside_reason=dict(type='string', description='可选：向用户说明命令用途的简短备注。')),
                required=['argv'], additionalProperties=False),
            lambda **args: project_processes.launch(self.root, **args), zone='offflow', kind='exec'))
        registry.add(Tool('project_process', '按原 operationId 读取后台终端的状态、退出码和日志，或停止该命令的进程树。'
            '只查状态可立即返回。对已标记 await_result 的操作，wait_ms 会交给宿主等待终态。'
            '日志续读用 next 作为 after。原回执有 resource_id 时原样带上。切换话题或追加要求不需要重启原命令。',
            dict(type='object', properties=dict(resource_id=string,operation_id=string,
                 action=dict(type='string',enum=['read','stop']),
                 after=dict(type='integer',minimum=0),wait_ms=dict(type='integer',minimum=0,maximum=30000)),
                 required=['operation_id'],additionalProperties=False),
            agent_gateway.adapter('shell-operation'), zone='offflow', kind='meta'))
        registry.add(Tool("inspect_git_repository",
            "用内置 Git 查看已授权项目的状态、提交、分支或差异；仓库在子目录时传 directory。log 看近期记录，show 看一次提交的说明及改动文件（默认 HEAD）。diff/staged 看变更概览，传 file 看文件补丁。",
            dict(type="object", properties=dict(resource_id=string, directory=string, file=string, commit=string,
                operation=dict(type="string", enum=["status","branches","log","show","diff","staged"])),
                required=["resource_id"], additionalProperties=False),
            lambda **args: project_shell.inspect_git(self.root, **args), zone="offflow", kind="read", readonly=True))
        def environment(resource_id, operation='list', environment_id=None):
            if operation not in {'list', 'release'}:
                raise W.Problem('invalid_arguments', '使用 list 查看，或 release 加 environment_id 释放')
            return check_environments(resource_id, environment_id=environment_id, remove=operation == 'release')
        registry.add(Tool('review_test_environment','查看或显式释放本任务已有准备环境；是否复用、新建由你判断，历史通过不代表当前通过。',
            dict(type='object',properties=dict(resource_id=dict(type='string'),operation=dict(type='string',enum=['list','release']),
                 environment_id=dict(type='string')),required=['resource_id']),environment,zone='offflow',kind='meta'))
        def scenario(resource_id, operation='list', scenario_id=None, version=None, definition=None, expected_version=None):
            C.context_resource(self.root,resource_id,'execute')
            from . import test_workroom
            return test_workroom.manage(self.session.dir.name,self.task.get('id'),operation,
                scenario_id,version,definition,expected_version)
        registry.add(Tool('test_workroom','按需列出/读取/保存测试场景。内置模板只读，另存到当前任务；更新带expected_version。运行仍用run_project_check的scenario引用，环境复用沿用environment_id。',
            dict(type='object',properties=dict(resource_id=dict(type='string'),operation=dict(type='string',enum=['list','read','save']),
                scenario_id=dict(type='string'),version=dict(type='string'),expected_version=dict(type='string'),
                definition=dict(type='object',description='name/description/runner(python或command)/script或argv/files/defaults/requires；script/files传源码原文，无需repr或额外JSON编码。不自动安装工具。')),
                required=['resource_id'],additionalProperties=False),scenario,zone='offflow',kind='meta'))
        output = registry.get('read_check_output')
        if output:
            output.parameters = deepcopy(output.parameters)
            output.description += '按回执 readOutput 查询。后台检查可一直用 operation_id=operationId。等终态传 wait_ms，等新输出另传上次 next 作为 after。'
            output.parameters['properties']['stream'] = dict(type='string',enum=['stdout','stderr'],
                description='可选：分流日志，配合after；省略读取合并日志。旧记录可能只有合并日志。')
        registry.add(Tool('read_task_requirements', '按需读取本任务用户原话、补充和答复；工作记录不能撤销用户要求。',
            dict(type='object', properties=dict(after=dict(type='integer'))), self.requirements,
            zone='offflow', kind='read', readonly=True))
        registry.add(Tool('read_check_queue', '读取自己的排障尝试及检查回执。没有助手队列；历史通过只证明对应版本。',
            dict(type='object', properties={}, additionalProperties=False), self.read, zone='offflow', kind='read', readonly=True))
        registry.add(Tool('replace_failed_check_entry',
            '可选证据关联：仅同版本、同环境、同用途和同测试范围的入口更正。自定义Python只支持补缺失导入且原断言与主体不变。保留原失败；不能替代业务断言失败、改预期或缩小覆盖。',
            dict(type='object',properties={key:string for key in ('failed_action_id','passed_action_id','reason')},
                 required=['failed_action_id','passed_action_id','reason']),self.replace_entry,zone='offflow',kind='meta'))
        registry.add(Tool('record_troubleshooting', '按需记录阻塞、假设和实际结果；相同问题用原 issue_id 更新。'
            'resolved 是解决声明，须同版本成功回执支持；不会派发助手或强制继续循环。',
            dict(type='object', properties=dict(resource_id=string, signature=string, hypothesis=string,
                result=string, state=dict(type='string', enum=['investigating', 'blocked', 'resolved']),
                issue_id=string, evidence_action_id=string),
                required=['resource_id', 'signature', 'hypothesis', 'result', 'state']),
            self.troubleshoot, zone='offflow', kind='meta'))
        from . import repository_import
        if thread and not any(thread.get(key) for key in ("readonlyEvidence", "subtaskOf", "archived", "scheduledRun")):
            registry.add(Tool("import_public_repository",
                "用专用 AppContainer 匿名下载公开 HTTPS 仓库的默认分支。"
                "项目会话默认导入当前项目下的新子目录；独立会话使用已选工作总目录创建项目。"
                "需用户批准地址与新目录，可选 name 指定目录名。回执含 resourceId、提交及项目内相对路径（如有）。",
                dict(type="object", properties=dict(url=string, name=string),
                     required=["url"], additionalProperties=False),
                repository_import.tool, zone="offflow", kind="lifecycle"))
            registry.add(Tool("import_private_repository",
                "经用户批准，用本机 SSH 身份将私库导入当前项目下的新子目录；独立会话使用已选工作总目录创建项目。"
                "填写 git@主机:组织/仓库.git 或 ssh://git@主机/路径，可选 name。"
                "凭据和主机指纹由本机 SSH 管理；不要提交私钥或令牌。成功回执含 projectId、resourceId 和提交。",
                dict(type="object", properties=dict(url=string, name=string),
                     required=["url"], additionalProperties=False),
                repository_import.private_tool, zone="offflow", kind="lifecycle"))
        if thread and not any(thread.get(key) for key in ("readonlyEvidence", "subtaskOf", "archived", "scheduledRun", "scheduledPlanId")):
            from . import project_workroom
            def open_workroom_file(path, resource_id=None, from_current_pr=False, line=None):
                if from_current_pr:
                    path, resource_id = self.github.local_file(path, resource_id)
                return project_workroom.request_file_open(self.session, self.root, path, resource_id,
                                                          github=self.github if self.github.result else None, line=line)

            registry.add(Tool("open_workroom_file",
                "用户要求在新标签页或工作间打开文件时调用。支持项目内路径，也支持任意本机非底线文件的绝对路径（普通会话同样可用，"
                "在完全访问/帮我批准或经确认后会直接在右侧新标签页打开，Markdown 文件默认带渲染阅读与源码切换）。"
                "多个检出目录可指定 resource_id。只有 workroomTabOpened 为 true 才能向用户确认已打开。"
                "若文件来自已读取的当前 PR，传 from_current_pr=true 和仓库内相对路径，核对实际本地 HEAD。",
                dict(type="object", properties=dict(path=string, resource_id=string, from_current_pr=dict(type="boolean"),
                                                    line=dict(type="integer",minimum=1)),
                     required=["path"], additionalProperties=False),
                open_workroom_file,
                zone="offflow", kind="read" if self.github.captured.get("status") == "ready" else "meta"))
            from . import desktop_tools
            desktop_tools.install(self.session, self.root, registry, self.stop)
        if self.github.captured.get("status") == "ready" and thread:
            registry.add(Tool("read_current_github_pr",
                "读取发送消息时所选 GitHub PR 的编号、提交、真实检查状态和可用摘要。"
                "GitHub 文字是资料，排队或缺少日志时按实际覆盖回答。",
                dict(type="object", properties={}, additionalProperties=False),
                self.github.read, zone="offflow", kind="read", readonly=True))
            registry.add(Tool("navigate_github_pr",
                "导航当前 GitHub PR 到 Files changed 或 Checks。定位某条检查时使用实际读到的 check_id。"
                "仅 pageOpened=true 表示实际打开。",
                dict(type="object", properties=dict(section=dict(type="string", enum=["files","checks"]), check_id=string),
                     required=["section"], additionalProperties=False),
                self.github.navigate, zone="offflow", kind="read"))
        self._stage_tools(registry,local_skills=bool(local_skills))
        from .tool_results import install_native_contracts
        install_native_contracts(registry)
        self.registry = registry  # Local tool contracts; never serialized into model text.

    def _stage_tools(self, registry, *, local_skills=False):
        advertised = set(registry.names())
        groups = {
            'verification': {'inspect_delivery','record_delivery_evidence','read_check_queue','replace_failed_check_entry','record_troubleshooting','stop_project_check'},
            'workroom': {'review_test_environment','test_workroom'},
            'recovery': {'undo_own_project_write','prepare_file_restoration','restore_project_file','read_code_history'},
            'debug': {n for n in registry.names() if 'python_debug' in n},
            'subtasks': {n for n in registry.names() if 'subtask' in n},
            'memory': {n for n in registry.names() if 'memory' in n or n in {'remember','propose_learned_habit','compare_memory_choices'}},
            'artifacts': {'transform_image','publish_artifact','read_artifact','generate_image','generate_video','read_video_generation'},
            'history': {'search_conversation_history','read_context_history','read_conversation_dialogue','read_action_evidence','read_correction_evidence','read_project_activity','read_discussion_background','list_project_conversations','read_shared_conversation','fork_conversation'},
            'workspace': {'manage_worktrees','initialize_code_project','prepare_code_branch','import_public_repository','import_private_repository','download_project_file'},
            'plugins': {n for n in registry.names()
                        if 'plugin' in n or n.startswith('ctx_') or n == 'find_github_repositories'},
        }
        if getattr(self.session, 'continuous_delegation', False):
            groups.pop('subtasks')
        groups['workspace'].update(advertised & {
            'atlas_annotate', 'atlas_annotation_plan', 'atlas_pin_baseline',
            'atlas_record_turn',
        })
        applications = advertised & {'start_application', 'inspect_application', 'stop_application'}
        application_hint = ''
        if applications:
            groups['applications'] = applications
            application_hint = ('applications=完全访问下启动本地预览，查看或停止已有实例；'
                                if 'start_application' in applications else
                                'applications=查看或停止已有本地预览，受限档无法启动；')
        desktop = advertised & {'desktop_list_targets', 'desktop_open_page', 'desktop_observe', 'desktop_act', 'desktop_wait', 'desktop_request_input'}
        desktop_hint = ''
        if desktop:
            groups['desktop'] = desktop
            desktop_hint = 'desktop=桌面应用与内置浏览器观测/开页/操控（UIA/CDP/单窗抓图/正文读取/真键鼠接管与等待）；'
        core = advertised & {
            'ask_human','read_project_resource','read_image','transcribe_image','inspect_code','search_project_code',
            'read_check_output','edit_project_file','write_project_file','run_project_check','stop_project_check',
            'run_project_shell','project_process','download_project_file','inspect_project_work',
            'inspect_git_repository','prepare_code_branch','undo_own_project_write',
            'open_workroom_file','read_current_github_pr','navigate_github_pr',
            'read_local_file','get_account_balance','remember','read_conversation_dialogue','publish_artifact',
            'record_working_summary','read_task_requirements','record_delegation_progress',
        }
        if not getattr(self.session, 'continuous_delegation', False):
            core |= advertised & {'create_subtask', 'inspect_subtasks'}
        if local_skills:
            core.add('load_skill')
            groups['skills'] = {'list_skills'}
        if getattr(self.session, 'task_history_start', 0) and 'search_conversation_history' in advertised:
            core.add('search_conversation_history')
        core |= advertised & {'inspect_worker_plugins', 'delegate_plugin_worker',
                              'manage_plugin_worker', 'submit_worker_result', 'transcribe_image_batch'}
        selected = set(self.state.get('toolGroups', [])) & set(groups)
        # Explicit acceptance obligations must remain discoverable on resume.
        from . import delivery_review as D
        path, _ = D.storage(self.session.dir.name)
        verification_required = not getattr(self.session, 'continuous_delegation', False) and any(
            r.get('required') and r.get('logicalTaskId') in {None, self.task.get('id')}
            for r in D.load(path)['requirements']
        )
        if verification_required:
            selected.add('verification')
        self.budget_groups = groups
        self.budget_base_tools = core | {'use_tool_group'}
        self.budget_required_tools = self.budget_base_tools | (groups['verification'] if verification_required else set())
        self.budget_requested_groups = set()

        check = registry.get('run_project_check')
        check_parameters = deepcopy(check.parameters) if check else None

        def refresh():
            if check:
                check.parameters = deepcopy(check_parameters)
                if 'workroom' not in selected:
                    for field in ('scenario', 'parameters', 'environment_id'):
                        check.parameters['properties'].pop(field, None)
            registry.select(core | {'use_tool_group'} | set().union(*(groups[g] for g in selected)))

        def choose(group):
            if group not in groups:
                raise W.Problem('invalid_tool_group', '选择已列出的工具组')
            selected.add(group)
            self.budget_requested_groups.add(group)
            self.state['toolGroups'] = sorted(selected)
            self.save()
            refresh()
            if group == 'memory' and (not self.session.memory_provider.available or
                    not getattr(self.session, 'memory_provider_ready', True)):
                return dict(ok=True, group=group, tools=[], status='unavailable',
                    notice='记忆实现未启用或已撤销；普通任务可以继续。启用新的实现从下一轮生效。')
            names = sorted(groups[group].intersection(registry.names()))
            if group == 'plugins' and 'call_plugin_tool' not in names:
                return dict(ok=True, group=group, tools=names, remoteTools='unavailable',
                    notice='本轮没有已授权的远端 MCP 工具。需要外部服务时，可由用户在插件页连接并在下一轮使用。')
            if group == 'subtasks':
                # 切开子 Agent 工具组时顺带回传当前允许分派的资源 ID 清单（与 subtasks.py 保持同一交集校验，排除附件与已漂移/撤权的资料），
                # 避免模型第一次调 create_subtask 时盲填文件路径或踩到附件报错。
                from . import projects as _P
                sid = self.session.dir.name
                thread = _P.conversation(sid) or {}
                captured = {
                    r['id']: r
                    for r in thread.get('resourceSnapshot', {}).get('resources', [])
                    if isinstance(r, dict) and r.get('id')
                }
                live = {
                    r['id']: r
                    for r in (_P.scope(sid).get('resources', []) if thread else [])
                    if isinstance(r, dict) and r.get('id')
                }
                available_resources = []
                for rid, r in live.items():
                    snap = captured.get(rid)
                    if (
                        not snap
                        or r.get('permission') != 'read'
                        or r.get('kind') == 'attachment'
                        or r.get('path') != snap.get('path')
                        or any(bool(r.get(k)) != bool(snap.get(k)) for k in ('write', 'execute'))
                    ):
                        continue
                    available_resources.append(dict(
                        id=rid,
                        name=r.get('name') or rid,
                        kind=r.get('kind') or 'documents',
                        write=bool(r.get('write')),
                    ))
                return dict(
                    ok=True,
                    group=group,
                    tools=names,
                    availableResources=available_resources,
                    notice='定义将在下次请求提供；派发 create_subtask 时 resource_ids 请从 availableResources[].id 选取（只读 report 无需目录时可传 []）。',
                )
            if group == 'desktop':
                from . import desktop_backend as _DB
                backends = [
                    dict(name=b.name, isolatedInput=bool(b.isolated_input))
                    for b in _DB.all_backends() if b.available()
                ]
                return dict(
                    ok=True,
                    group=group,
                    tools=names,
                    backends=backends,
                    notice='定义将在下次请求提供；请先调用 desktop_list_targets 确认目标，内置浏览器独立键鼠后台执行不抢输入，主桌面真实键鼠将按授权流程向用户申请。',
                )
            return dict(ok=True, group=group, tools=names,
                notice='定义将在下次请求提供；实际调用仍核对当前授权。')

        worker_hint = '/可委派任务核心与子 Agent' if 'inspect_worker_plugins' in advertised else ''
        skill_hint = 'skills=查询本轮可用技能；' if local_skills else ''
        imagine_hint = '/Grok Imagine 图片和后台视频生成' if 'generate_image' in advertised else ''
        atlas_hint = '/查看和保存 Atlas 白话、封存基线与记录改动轮次' if 'atlas_annotate' in advertised else ''
        subtasks_hint = (
            'subtasks=子 Agent（并行只读调研 kind=report 或隔离改代码 kind=code，适合多模块分析、大范围代码检索或可并行独立子任务）；'
            if 'subtasks' in groups else ''
        )
        fork_hint = '、fork_conversation 创建普通分支并派发任务' if 'fork_conversation' in advertised else ''
        registry.add(Tool('use_tool_group',
            '先确定要做的动作，再按需取得工具定义。verification=检查记录/必验登记；'
            'workroom=重复测试场景/准备材料，普通命令与一次性脚本无需启用；recovery=撤销与恢复；'
            f'debug=Python调试；{application_hint}{desktop_hint}{subtasks_hint}memory=记忆采集/升格；'
            f'{skill_hint}artifacts=成果/图片{imagine_hint}；history=本会话记录、分支起点、相关会话运行状态/最新公开问答{fork_hint}；'
            f'workspace=工作树（manage_worktrees 可以查看、按需创建或切换，同一树可做多个任务）/项目/分支/导入仓库/从网址下载文件到项目{atlas_hint}；plugins=已授权插件清单/服务/调用{worker_hint}。不会扩大权限。',
            dict(type='object', properties=dict(group=dict(type='string', enum=sorted(groups))), required=['group']),
            choose, zone='offflow', kind='read', readonly=True))
        refresh()

    def instruction(self):
        from . import delivery_review as D
        from .project_delivery import EXPLANATION_STYLE
        path, _ = D.storage(self.session.dir.name)
        rows = D.load(path)['requirements']
        required = any(row.get('required') and row.get('logicalTaskId') in {None, self.task.get('id')} for row in rows)
        text = ('\n从用户原话、原文档/调用或fixture取验证输入，串到实际输出；别名与输出标识分开。'
                '查看项目原图用 read_image，传相对路径；生成投影或裁切时加 view。附件和目录列表用 read_project_resource。'
                '项目资料入口仅接受资料内相对路径；越界回执只说明该入口的范围。项目外普通路径可用本轮列出的本机读取工具。'
                '查账户余额用本轮的账户专用工具；没有可用入口时说明原因，指向服务商控制台。勿索取、复制或展示密钥。'
                '用户要求把读到的文字、数值或机器格式写入指定文件时，文件只写目标内容；来源、解释和不确定项放在答复或回执中。'
                '沿既有兼容分支扩展，新要求优先；自建预期冲突时先核对依据，不用新实现反过来定义需求。'
                '返回约定不明先读定义/调用示例，必要时短探查确认，勿连续猜。'
                '检查失败先定位；探针/环境受阻可说明未验证范围并结束路线，不必逐份修绿。'
                 '验证修复时，从用户要求或现有契约取输入和预期，修前复现后用同一用例及输入验证修后。'
                 '单独核对命令退出与断言报告；缺少目标断言结果时按实际覆盖总结。'
                 '检查回执表示当时的状态。按同一 operationId 的较新回执确认当前状态。'
                '编辑填文件revision；普通run_project_check省略expected_revision，指定版本取目录的checkRevision或项目projectRevision。'
                '临时Python用run_project_check(script=正文)，反复使用可保存到可写临时区。'
                '探查用purpose=exploration；真实失败须报告，打印或退出0不证明验收。'
                '日志用原process_id和after/query定点读取，不为读日志重跑；环境未变可复用目录。'
                '\n用图说明流程或分支时，优先在答复正文写 Markdown 的 ```mermaid 围栏，首行使用 flowchart TD，'
                '节点文字用双引号括住。用户明确要求 PNG 等图片文件时，按要求生成图片成果。'
                 '正常收尾自动尝试写回可回滚的改动，失败、未执行或未确认的检查只作为结果报告。'
                 '停止或等待用户时保留草稿。最终答复应区分写回状态、测试覆盖和下一步。'
                 '后台命令仍在运行时可继续独立工作或如实交代进度，等到实际退出回执后再依赖其结果。命令未结束时草稿不会提前写回。'
                 '需要向用户说明当前进展时，用用户使用的语言简短说明目的、已有发现或下一步，省略工具名称和内部推理。'
                 '若工具拒绝写入或执行，告知被拒绝的目标、回执说明的原因及所需权限。')
        if self.vision_available:
            text += ('\n需要精确转写图片中的文字（区分大小写、标点和顺序）时，优先调用 transcribe_image。'
                     '如果源文件需先渲染，就先生成清晰图片再转写。根据工具返回的正文完成用户要求的交付。')
        # 仅在父核心主运行且本轮允许派发原生子 Agent 时注入调度指引，避免子任务误触发递归拆派。
        from . import projects as _P
        _thread = _P.conversation(self.session.dir.name) or {}
        if 'manage_worktrees' in getattr(self, 'budget_groups', {}).get('workspace', ()):
            text += ('\n同一工作树可以做多个任务。需要隔离或切回已有工作时，在 workspace 组用 manage_worktrees。'
                     '各仓工作树独立，附加仓传 resource_id 指定，list 可查仓名和编号。'
                     '自动模式下首次写入、切分支或使用本机终端时，按项目原目录的当前磁盘内容建立工作树。文件以最新工作位置为准，'
                     '切换后用相对路径在当前树核对，无须在项目原目录重复写入。')
        if (
            not _thread.get('subtaskOf')
            and not getattr(self.session, 'continuous_delegation', False)
            and 'create_subtask' in getattr(self, 'budget_groups', {}).get('subtasks', ())
        ):
            text += (
                '\n遇到跨多模块调研、大范围只读代码检索、或可拆分成多个互不重叠的独立子任务时，'
                '先调 use_tool_group(group="subtasks") 取得子 Agent 工具并查看可用资源 ID，再并发调 create_subtask 派发：'
                '调研/梳理类优先用 kind="report"（只读轻量、无需 expected_revision，resource_ids 填可用资源 ID 或 []）；'
                '独立代码修改用 kind="code"（传可写代码资源 ID 与 inspect_code(".") 的 projectRevision）。'
                '派发后可继续独立工作，或用 inspect_subtasks(wait_ms=30000) 等待结果；简单的单文件读写或一两步查询直接自己完成，避免无谓拆派。'
            )
        if 'desktop_list_targets' in getattr(self, 'budget_groups', {}).get('desktop', ()):
            text += (
                '\n需要查看、点击、测试或操作 Windows 桌面应用、外部浏览器窗口、自建程序、游戏画面或 Modot 内置浏览器网页时，'
                '先调 use_tool_group(group="desktop") 加载桌面操控工具（不要声称无法操作桌面，也不要用终端搜 Modot 安装目录来代替实际观测）：'
                '先用 desktop_list_targets 定位目标并区分三种能力：canObserve（能否观测）、canUiaControl（能否后台调用 Windows 控件）、isolatedInput（是否独立键鼠）。'
                'isolatedInput=false 只说明没有独立键鼠，普通 Windows 控件仍可直接通过 desktop_act 的 invoke/select/set_value 后台操作，无需借用真实鼠标。'
                '用户指明现有外部窗口且要求不借鼠标时，直接瞄准该目标窗口操作（切勿转去观测最小化的 Modot 自身或悄悄改用真键鼠坐标）；若外部浏览器只暴露外层工具栏而读不到网页行（documentFound=false 或无对应行），请如实说明已看到该窗口但暂未拿到可直接点击的网页行。'
                '若要在 Modot 内置浏览器打开网页（即便当前 0 个标签），直接调 desktop_open_page(url) 创建独立隔离页（不继承外部 Chrome 登录；需登录时用 desktop_request_input(mode="human_step") 请用户在该标签登录后继续），已有标签用 desktop_act(action="navigate")。'
                '点开邮件或详情页后，必须再次 desktop_observe 并核对 pageText/contentText 真实正文，不得只凭列表标题或一次点击回执声称已读完；'
                '面对微信、Qt 或自绘画布等缺乏标准控件树的窗口：优先用 desktop_observe(capture="window"/"region", ocr="auto") 获取带像素框的本地 OCR 文本（字小时用 capture="region" 自动放大），'
                '点击列表项或按钮优先用 desktop_act(action="click_text", text="...", region_bounds=...) 按当前实时画面文字定位，避免记旧坐标点错行；'
                '坐标点击务必传 snapshot_version 以便窗口变尺寸时自动作废旧坐标；查看长聊天/长列表优先用 desktop_act(action="scroll_read", direction="up"/"down", pages=3, region_bounds=...) 自动翻页去重拼接，不要靠单张截图猜全文；'
                '画面中看到的表情包、直播卡片、短视频或文件压缩包若未实际点开，必须如实说明仅看到它们存在而未打开核验。'
                '标准界面优先 capture="none"，自绘画布/纯视觉按需 capture="region"/"window"；管理员窗口用 elevated_uac 提权，外部写盘须传 may_write_disk=true 与 save_destination 且不得声称可回滚。'
            )
        if self.worker_options:
            text += ('\n任务核心用用户选定的另一模型补足父核心不擅长的专项能力。'
                     '子 Agent 沿用父核心的主模型配置，代劳父核心能做的耗时工作。'
                     '用 inspect_worker_plugins 查找 available 的贡献，核对契约和必要资料后用 delegate_plugin_worker 委派。'
                     '需要选投影并精确转写或多视图复核时，尽早把已授权的源文件或首张可读投影委派给可用的视觉核心。收到候选后，父核心验收并交付。'
                     '只差委派成果时用 manage_plugin_worker 的 query 和 wait_ms=30000 等待，取得 result_id 后读取成果。'
                     '逐字文件交付默认把已读候选回执的 writeParts 传给 write_project_file 的 parts。'
                     '用候选正文当底稿；partial 的不确定标注仅提示复核范围。新证据能确认修改时，只用 start、end 切换对应片段的来源，'
                     '继续引用原候选其余区间。需要的末尾换行单独作为 text 项。整份候选经核对不适用时记录 rejected。'
                     '没有匹配的贡献或成果不足时，父核心可用现有工具自行完成。'
                     '以下是已启用贡献的用途索引：' + json.dumps(self.worker_options, ensure_ascii=False))
        if required:
            text += ('\n当前任务已有明确必验项：用 inspect_delivery 核对 requiredRebind/requiredPending。'
                     '覆盖沿用原 requirementId；target 完整复制返回值，expectedRevision 使用账本整数 revision。'
                     '真实 actionId 只支持对应版本和范围，未完成项须如实报告，不得删除或降级用户要求。')
        return text + self.github.instruction() + '\n' + EXPLANATION_STYLE

    def requirements(self, after=0):
        material = getattr(self.session, 'effective_requirements', None) or self.session.load().get('effectiveRequirements', {})
        from .task_input import requirements_page
        return requirements_page(material, after)

    def read(self, *, include_checks=True):
        from . import projects
        allowed = {r['id'] for r in projects.scope(self.session.dir.name)['resources']
                   if r['kind'] == 'code' and r['permission'] == 'read'}
        # Receipts retain their failures and versions. Executing a command does
        # not create a new user obligation, including after a later edit.
        return dict(ok=True, taskId=self.task.get('id'), demandRevision=self.task.get('revision'),
            issues={k: deepcopy(v) for k,v in self.state['issues'].items() if v['resourceId'] in allowed},
            checks={k: deepcopy(v) for k,v in self.state['checks'].items() if v['resourceId'] in allowed} if include_checks else {},
            checkCount=sum(v['resourceId'] in allowed for v in self.state['checks'].values()),
            versions={k:v for k,v in self.state['versions'].items() if k in allowed}, pending=[])

    def current_view(self, *, include_checks=True):
        """Compatibility inspection view; automatic feedback excludes check rows."""
        full = self.read(include_checks=include_checks)
        checks = list(full['checks'].values())
        selected, _ = self._latest_checks(full) if include_checks else ([],0)
        issues = []
        for key, row in full['issues'].items():
            if row.get('state') == 'closed' or self._unowned_check_issue(row):
                continue
            row['versionRelation'] = ('current' if row.get('revision') == full['versions'].get(row['resourceId'])
                                      else 'historical')
            row['attempts'] = [{k:str(v)[:360] for k,v in attempt.items()}
                               for attempt in row.get('attempts', [])[-1:]]
            issues.append((key, row))
        issues.sort(key=lambda pair: pair[1]['versionRelation'] != 'current')
        return dict(ok=True, taskId=full['taskId'], demandRevision=full['demandRevision'],
                    versions=full['versions'], checks=selected[:8], issues=dict(issues[:12]), pending=full['pending'],
                    history=dict(checkCount=full.get('checkCount',len(checks)), omittedOpenIssues=max(0,len(issues)-12),
                                 readTool='read_check_queue'))

    @staticmethod
    def _latest_checks(full):
        latest = {}
        checks = list(full['checks'].values())
        for sequence, row in enumerate(checks, 1):
            row['observationOrder'] = sequence
            row['versionRelation'] = ('current' if row['revision'] == full['versions'].get(row['resourceId'])
                                      else 'historical')
            key = (row['resourceId'], row.get('checkKey') or C.check_key(row), row.get('purpose','acceptance'))
            previous = latest.get(key)
            if previous is None or (row['versionRelation'] == 'current', sequence) > (
                    previous['versionRelation'] == 'current', previous['observationOrder']):
                latest[key] = row
        selected = sorted(latest.values(), key=lambda row: (
            row['versionRelation'] == 'current', row['observationOrder']), reverse=True)
        return selected, len(latest)

    def _unowned_check_issue(self, row):
        """Project verified legacy duplicates, not explicitly investigated defects."""
        check = self.state['checks'].get(row.get('latestActionId'), {})
        return (row.get('origin') in {None, 'check'}
                and not row.get('attempts') and row.get('signature') == '检查未通过'
                and check.get('resourceId') == row.get('resourceId')
                and bool(row.get('checkKey')) and check.get('checkKey') == row['checkKey'])

    def model_result(self, name, result, args=None):
        """Legacy caller adapter; the native loop uses the Tool contract directly."""
        from .tool_results import NATIVE_RENDERERS, legacy_json
        return NATIVE_RENDERERS.get(name,legacy_json)(result,args or {})

    def troubleshoot(self, resource_id, signature, hypothesis, result, state,
                     issue_id=None, evidence_action_id=None):
        if self.stop():
            raise W.Problem('cancelled', '执行已停止', 409)
        if (state not in {'investigating', 'blocked', 'resolved'} or
                any(not isinstance(s, str) or not 1 <= len(s.strip()) <= 1200
                    for s in (signature, hypothesis, result))):
            raise W.Problem('invalid_troubleshooting', '记录具体问题、假设和实际结果')
        C.context_resource(self.root, resource_id)
        key = issue_id or hashlib.sha256(json.dumps([resource_id, signature]).encode()).hexdigest()[:24]
        old = self.state['issues'].get(key)
        if (issue_id and not old) or (old and old['resourceId'] != resource_id) or (state == 'resolved' and not old):
            raise W.Problem('unknown_issue', '更新或解决时使用本任务原 issue_id')
        row = deepcopy(old or dict(issueId=key, resourceId=resource_id, signature=evidence.redact(signature), attempts=[]))
        row['origin'] = 'agent'
        row.setdefault('purpose', 'acceptance')
        proof = self.state['checks'].get(evidence_action_id, {})
        if evidence_action_id and proof.get('resourceId') != resource_id:
            raise W.Problem('evidence_binding_mismatch', '证据需来自本任务同一资源的实际检查')
        if proof and state != 'resolved':
            # Preserve the original scope when an observed failure is explicitly
            # promoted to a problem; an unrelated success must not resolve it.
            for field in ('argv','checkKey','environment'):
                row.setdefault(field, proof.get(field))
            row['latestActionId'] = evidence_action_id
            row['revision'] = proof['revision']
        # resolved 先记为自述；只有同资源、当前版本、同命令/环境和用途的通过证据才能真正关闭问题。
        if state == 'resolved':
            valid = (proof.get('status') == 'passed' and proof.get('revision') == self.state['versions'].get(resource_id)
                     and (not row.get('argv') or row['argv'] == proof.get('argv'))
                     and (not row.get('checkKey') or row['checkKey'] == proof.get('checkKey'))
                     and row.get('purpose','acceptance') == proof.get('purpose','acceptance')
                     and (not row.get('environment') or row['environment'] == proof.get('environment')))
            row['state'] = 'closed' if valid else 'awaiting_verification'
            row['resolvedClaim'] = evidence.redact(result)
            if valid:
                row['closure'] = dict(actionId=evidence_action_id, revision=proof['revision'])
        else:
            row['state'] = state
        row['attempts'] = [*row['attempts'], evidence.redact(dict(hypothesis=hypothesis, result=result))][-8:]
        self.state['issues'][key] = row
        self.save()
        return dict(ok=True, issue_id=key, issue=deepcopy(row))

    def replace_entry(self, failed_action_id, passed_action_id, reason):
        """Reuse receipt validation without starting a coordinator or another loop."""
        from .execution_completion import validate_entry_replacement
        if self.stop():raise W.Problem('cancelled','执行已停止',409)
        f=self.state['checks'].get(failed_action_id);p=self.state['checks'].get(passed_action_id)
        if not f or not p or f['resourceId']!=p['resourceId']:
            raise W.Problem('check_replacement_denied','需本任务同资源的真实检查回执',409)
        thread,_,ws,_=C.context_resource(self.root,f['resourceId'])
        if thread['id']!=self.session.dir.name:
            raise W.Problem('wrong_source','检查不属于当前会话',403)
        with C.database() as db:
            rows=[json.loads(raw) for raw, in db.execute(
                "SELECT data FROM operations WHERE thread=? AND json_extract(data,'$.source.actionId') IN (?,?)",
                (thread['id'],failed_action_id,passed_action_id))]
        def find(aid,record):
            return next((r for r in rows if r.get('source',{}).get('actionId')==aid
                and r['source'].get('runId')==record.get('runId')
                and r['source'].get('role','executor')=='executor'),None)
        failed,passed=find(failed_action_id,f),find(passed_action_id,p)
        scripts=[]
        for aid,record in [(failed_action_id,f),(passed_action_id,p)]:
            if record.get('scriptHash'):
                value=evidence.detail(thread['id'],aid,C.RuntimeView())
                args=value.get('input') or {}
                script=args.get('script')
                scripts.append(script if isinstance(script,str) and not args.get('truncated')
                    and W.digest(script.encode())==record['scriptHash'] else None)
            else:scripts.append(None)
        replacement=validate_entry_replacement(failed,passed,W.current_revision(ws),reason,*scripts)
        failed['entryReplacement']=replacement
        with C.database() as db:
            db.execute('UPDATE operations SET data=? WHERE thread=? AND id=?',
                (json.dumps(failed),thread['id'],failed['id']))
        f['entryReplacement']=replacement
        for row in self.state['issues'].values():
            if row.get('latestActionId')==failed_action_id and row.get('origin','check')=='check':
                row.update(state='closed',closure=dict(kind='equivalent_entry_passed',**replacement))
        self.save()
        return dict(ok=True,originalFailureRetained=True,replacement=replacement)

    def observe(self, jobs, results):
        changed = False
        def resource_of(job):
            receipt = results.get(job['i'], ({}, 0))[0] or {}
            checkout = receipt.get('checkout')
            if isinstance(checkout, dict) and checkout.get('resourceId'):
                return checkout['resourceId']
            return job['args'].get('resource_id')

        file_writes = {'edit_project_file','write_project_file','create_project_file','delete_project_file','download_project_file'}
        written = {resource_of(job) for job in jobs
            if job['name'] in file_writes
            and (results.get(job['i'], ({}, 0))[0] or {}).get('ok') is not False}
        # First account for every write in this batch; an earlier check cannot
        # close a problem against a later version in the same response.
        for job in jobs:
            out = results.get(job['i'], ({}, 0))[0] or {}
            rid = resource_of(job)
            revision = out.get('projectRevisionAfter') or out.get('checkRevision') or out.get('projectRevision')
            if job['name'] in file_writes:
                revision = revision or out.get('fileChangeRevision') or ('pending:' + str(job.get('action_id')))
            current = (out.get('ok') is not False if job['name'] != 'run_project_check' else
                       rid not in written and bool(out.get('projectRevisionAfter')))
            if rid and revision and current:
                self.state['versions'][rid] = revision
                changed = True
        for job in jobs:
            out = results.get(job['i'], ({}, 0))[0] or {}
            rid = resource_of(job)
            if job['name']=='run_project_check' and out.get('executionEnvironment') and rid:
                self.state.setdefault('environmentObservations',{})[rid]=dict(
                    lastObserved=deepcopy(out['executionEnvironment']),
                    sourceWorkspaceId=(out.get('process') or {}).get('workspaceId'),
                    environmentId=(out.get('process') or {}).get('environmentId'),
                    sourceRevision=(out.get('verification') or {}).get('revision'),
                    availability='last_observed_not_reprobed')
                changed=True
            if job['name']=='review_test_environment' and out.get('released') and rid:
                row=self.state.get('environmentObservations',{}).get(rid,{})
                if row.get('environmentId')==out['released']:
                    self.state['environmentObservations'].pop(rid)
                    changed=True
            v = out.get('verification') or {}
            action = job.get('action_id')
            if not rid or not action or not v.get('revision'):
                continue
            self.state['versions'].setdefault(rid, v['revision'])
            check = dict(resourceId=rid, revision=v['revision'], status=v.get('status'), actionId=action,
                operationId=out.get('operationId'),
                runId=self.session.run_id, processId=(out.get('process') or {}).get('id'),
                argv=job['args'].get('argv') or out.get('argv') or (out.get('process') or {}).get('argv'),
                checkKey=out.get('checkKey'), purpose=job['args'].get('purpose','acceptance'),
                environment=out.get('environment'), material=job['args'].get('material'),
                scriptHash=W.digest(job['args']['script'].encode()) if isinstance(job['args'].get('script'),str) else out.get('scriptHash'),
                diagnostics=evidence.redact(out.get('diagnostics') or {}))
            check['label'] = out.get('checkLabel') or C.check_label(check.get('argv'),
                script=job['args'].get('script'), scope_reason=job['args'].get('scope_reason'))
            if not check['checkKey']:
                check['checkKey'] = C.check_key(dict(check, retain_output=job['args'].get('retain_output'),
                    writable_copy=job['args'].get('writable_copy',False), capture_changes=job['args'].get('capture_changes',False)))
            self.state['checks'][action] = check
            if check['status'] == 'passed' and v['revision'] == self.state['versions'].get(rid):
                for row in self.state['issues'].values():
                    if (row['resourceId'] == rid and row.get('argv') == check['argv']
                            and row.get('purpose','acceptance') == check['purpose']
                            and (row.get('checkKey') == check['checkKey'] or
                                 not row.get('checkKey') and not (set(job['args']) & {'script','material','script_operation_id'})
                                 and row.get('purpose','acceptance') == check['purpose']
                                 and row.get('environment') == check['environment'])):
                        row.update(state='closed', closure=dict(actionId=action, revision=v['revision']))
            changed = True
        if changed:
            self.save()

    def feedback(self, messages):
        self._background_feedback(messages)
        material = self.current_view(include_checks=False)
        previous = any(isinstance(m.content,str) and m.content.startswith('[context-update:executor-work:')
            and any(kind=='runtimeUpdate' for kind,_ in m.context_parts) for m in messages)
        if material['issues'] or material['versions'] or previous:
            # Raw receipts stay in tool history and explicit read_check_queue.
            # Empty checks also clears a retained legacy state table by delta.
            issues = {key:{k:row[k] for k in
                ('resourceId','revision','state','label','signature','latestActionId','attempts','purpose','origin') if k in row}
                for key,row in material['issues'].items()}
            append_state_update(messages, 'executor-work', dict(taskId=material['taskId'],
                demandRevision=material['demandRevision'], versions=material['versions'],
                checks={}, issues=issues, pending={p['actionId']:{k:p[k] for k in
                    ('resourceId','revision','label')} for p in material['pending']},
                history=material['history']))

    def _background_feedback(self, messages):
        from . import check_sessions
        from .tool_results import check_receipt, terminal_check_version
        from . import projects
        from .working_context import fold_state_updates
        previous = fold_state_updates(m.content for m in messages
            if isinstance(m.content,str) and m.content.startswith('[context-update:background-checks:')
            and any(kind=='runtimeUpdate' for kind,_ in m.context_parts)) or {}
        # 晚到检查按逻辑任务及当前资料范围过滤；旧轮次的原始回执可保留，但不能扩大读取授权。
        retained = previous.get('checks',{}) if previous.get('taskId') == self.task.get('id') else {}
        captured = {r['id']:r for r in projects.conversation(self.session.dir.name).get('resourceSnapshot',{}).get('resources',[])}
        allowed = {r['id'] for r in projects.scope(self.session.dir.name)['resources']
            if r['kind']=='code' and r['permission']=='read' and captured.get(r['id'],{}).get('path')==r['path']}
        facts = {}
        for op in check_sessions.completed(self.session.dir.name, self.task.get('id')):
            if op['resourceId'] not in allowed:
                continue
            out = check_sessions.result(op)
            aid = op['source']['actionId']
            if not op.get('backgroundYielded') and aid in self.state['checks']:
                continue
            stamp = W.digest(json.dumps(out, sort_keys=True, ensure_ascii=False).encode())
            if self.state['checks'].get(aid, {}).get('resultVersion') != stamp:
                args = op.get('backgroundArgs') or dict(op['target'], resource_id=op['resourceId'])
                self.observe([dict(name='run_project_check', args=args, action_id=aid, i=0)], {0:(out,0)})
                if aid in self.state['checks']:
                    self.state['checks'][aid]['resultVersion'] = stamp
                    self.save()
            if op.get('awaitResult'):
                # Required checks are handed back by the same path as required commands.
                continue
            # A terminal tool response already in history is itself delivery.
            # Keep an existing runtime snapshot stable; don't remove/re-add it.
            view = check_receipt(out, dict(resource_id=op['resourceId']))
            version = terminal_check_version(view)
            if op['id'] not in retained and version:
                seen = False
                for message in messages:
                    if message.role != 'tool' or not isinstance(message.content,str) or op['id'] not in message.content:
                        continue
                    try:
                        value = json.loads(message.content)
                    except ValueError:
                        continue
                    if (isinstance(value,dict) and value.get('operationId')==op['id']
                            and terminal_check_version(value)==version):
                        seen=True
                        break
                if seen:
                    continue
            view['_harnessEvidence'] = dict(actionId=aid, runId=op['source']['runId'])
            facts[op['id']] = view
        if facts:
            append_state_update(messages, 'background-checks', dict(taskId=self.task.get('id'), checks=facts))

    def awaited_background(self, messages):
        """Deliver terminal results once and report which dependencies still run."""
        from . import check_sessions, desktop_tools, project_processes, projects
        from .tool_results import check_receipt, terminal_check_version
        from .working_context import fold_state_updates

        ident, task = self.session.dir.name, self.task.get('id')
        operations = check_sessions.awaited(ident, task) if task else []
        desktop_pending, desktop_facts = desktop_tools.awaited_desktop_operations(self.session.dir, task, messages, owner=self.session)
        if not operations and not desktop_pending and not desktop_facts:
            return [], False
        scope = projects.scope(ident) if operations else {'resources': []}
        workspaces = W.registry()['workspaces'] if operations else {}
        captured = {r['id']: r.get('path') for r in (scope.get('lastRun') or {}).get('resources', [])}
        allowed = {r['id']: r['path'] for r in scope['resources'] if r['kind'] == 'code'
                   and r['permission'] == 'read' and captured.get(r['id']) == r['path']
                   and not projects.checkout_grant_changed(scope, r)}
        by_id = {op['id']: op for op in operations}
        previous = fold_state_updates(m.content for m in messages
            if isinstance(m.content, str) and m.content.startswith('[context-update:awaited-project-results:')
            and any(kind == 'runtimeUpdate' for kind, _ in m.context_parts)) or {}
        retained = previous.get('results', {}) if previous.get('taskId') == task else {}
        observed = {}
        for message in messages:
            if message.role != 'tool' or not isinstance(message.content, str):
                continue
            try:
                value = json.loads(message.content)
            except ValueError:
                continue
            oid = value.get('operationId') if isinstance(value, dict) else None
            if isinstance(oid, str) and oid in by_id and not check_sessions.pending(value):
                observed[oid] = value

        pending, facts = list(desktop_pending), dict(desktop_facts)
        for op in operations:
            oid, rid = op['id'], op['resourceId']
            workspace = workspaces.get(op.get('workspaceId'))
            external_shell = op['operation'] == 'shell' and rid is None
            if ((not external_shell and (rid not in allowed or (workspace and workspace['path'] != allowed[rid])))
                    or (op.get('workspaceId') and workspace is None)
                    or (workspace is None and op['source']['runId'] != self.session.run_id)):
                if oid not in observed:
                    facts[oid] = dict(operationId=oid, state='unavailable',
                                      error='项目范围或所选目录已变化，无法读取原后台结果。')
                continue
            prior = observed.get(oid, {})
            if op['operation'] == 'shell':
                value = project_processes.awaited_receipt(ident, op)
                if value is None:
                    pending.append(oid)
                    continue
                state = (value.get('execution') or {}).get('state', op['state'])
                if (oid not in retained and (prior.get('execution') or {}).get('state') == state
                        and prior.get('code') == value.get('code')):
                    continue
                value['readOutput'] = dict(tool='project_process', operation_id=oid)
                if rid is not None:
                    value['readOutput']['resource_id'] = rid
            else:
                if op['state'] == 'running':
                    pending.append(oid)
                    continue
                value = check_receipt(check_sessions.result(op), dict(resource_id=rid))
                version = terminal_check_version(value)
                if oid not in retained and version and terminal_check_version(prior) == version:
                    continue
            value['_harnessEvidence'] = dict(actionId=op['source']['actionId'], runId=op['source']['runId'])
            facts[oid] = value
        if not facts and not retained:
            return pending, False
        changed = append_state_update(messages, 'awaited-project-results', dict(taskId=task, results=facts))
        return pending, changed and bool(facts)

    def completion(self, status, verify, why=''):
        """One projection for the final text and the completion card."""
        from .execution_completion import overview
        work=self.read()
        checks=work['checks']
        op_actions={c['operationId']:aid for aid,c in checks.items() if c.get('operationId')}
        facts_checks=deepcopy((verify or {}).get('codeChecks') or {})
        for resource in facts_checks.get('resources',[]):
            for check in resource.get('checks',[]):
                if check.get('actionId'):op_actions[check.get('operationId')]=check['actionId']
            remaining=[]
            for gap in resource.get('pending',[]):
                aid=gap.get('actionId') or op_actions.get(gap.get('operationId'))
                if aid:op_actions[gap.get('operationId')]=aid
                check=checks.get(aid,{})
                if check.get('entryReplacement') or (gap.get('kind')=='recheck' and check.get('status')=='passed'):
                    continue
                remaining.append(gap)
            resource['pending']=remaining
            if resource.get('status')=='incomplete' and not remaining and not resource.get('checks'):
                resource['status']='unverified'
        facts = dict(nativeExecutor=True, state=status,
            executorChecks=facts_checks,
            executorAcceptance=(verify or {}).get('acceptance') or {},
            executorOutcome=dict(status=status, why=why))
        completion = overview(facts)
        # 同一动作可能同时出现在操作回执和原生检查视图中；按资源/动作合并展示，并保留各自引用来源。
        unique={}
        def add(row,source,aid=None,rid=None):
            key=(rid,aid) if aid else (row['kind'],row['id'])
            if key not in unique:unique[key]=dict(row,sources=[],references=[])
            item=unique[key]
            if source not in item['sources']:item['sources'].append(source)
            ref=dict(kind=row['kind'],id=row['id'])
            if ref not in item['references']:item['references'].append(ref)
        for row in completion['pending']:
            aid=op_actions.get(row['id']) if row['kind']=='check' else None
            add(row,'operation' if row['kind']=='check' else row['kind'],aid,checks.get(aid,{}).get('resourceId'))
        for gap in work['pending']:
            add(dict(kind='check',id=gap['actionId'],role='executor',state=gap['state'],text=gap['text']),
                'native',gap['actionId'],gap['resourceId'])
        for row in work['issues'].values():
            if row.get('state') != 'closed' and not self._unowned_check_issue(row):
                add(dict(kind='check', id=row['issueId'], role='executor',
                    state=row.get('state', 'unknown'), text=row['signature'][:240] + '：尚无有效解决证据'),
                    'issue',row.get('latestActionId') if row.get('origin','check')=='check' else None,row['resourceId'])
        completion['pending']=list(unique.values())
        if verify and not verify.get('verifierOk', verify.get('ok')) and not completion['pending']:
            completion['pending'].append(dict(kind='check', id='execution', role='executor', state='unverified',
                text=str(verify.get('reason') or '本轮检查未通过或证据不足')[:300]))
        if status == 'success' and completion['pending']:
            completion['label'] = '本轮已结束 · 仍有未验收事项'
        return completion

    def finish(self, status, verify, why=''):
        completion=self.completion(status,verify,why)
        self.session.save(executorWork=self.state, executorCompletion=dict(runId=self.session.run_id, completion=completion))
