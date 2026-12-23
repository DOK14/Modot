"""Write an evidence-linked report without altering any scoring or run records."""
from collections import defaultdict
import json
from pathlib import Path
import statistics
import sys
import difflib

from tools.attribute_fixed_patch_runs import lines, observed_checks


def main():
    out=Path(sys.argv[1]).resolve()
    rows=json.loads((out/'selected-results.json').read_text(encoding='utf8'))
    baseline=json.loads((out/'baseline-final-results.json').read_text(encoding='utf8')) if (out/'baseline-final-results.json').exists() else []
    if baseline:rows=[r for r in rows if not (r.get('result',{}).get('version')=='before' and r.get('result',{}).get('scenario')=='fixed-success')]+baseline
    mechanical=json.loads((out/'mechanical-final-results.json').read_text(encoding='utf8')) if (out/'mechanical-final-results.json').exists() else []
    if mechanical:rows=[r for r in rows if r.get('result',{}).get('version')!='performance']+mechanical
    final=json.loads((out/'p2-final-results.json').read_text(encoding='utf8')) if (out/'p2-final-results.json').exists() else []
    if final:
        rows=[r for r in rows if not (r.get('result',{}).get('version')=='full' and r.get('result',{}).get('scenario')=='fixed-success')]+final
    groups=defaultdict(list);details=[]
    for row in rows:
        if row['exit']!=0:continue
        value=row['result'];folder=out/row.get('attempt',row['label']);directory=Path(value['directory'])
        events=lines(directory/'events.jsonl');checks=[c for c in observed_checks(directory,events) if c['started']]
        trace=lines(folder/'trace.jsonl');ends=[e for e in trace if e.get('edge')=='end']
        record=dict(label=row['label'],version=value['version'],scenario=value['scenario'],seconds=value['seconds'],
                    state=value['runtime']['state'],patchMatch=value['patchMatch'],checks=checks,
                    git=sum(t['label']=='git' for t in ends),
                    writes=sum(t['seconds'] for t in ends if t['label']=='invoke' and t.get('operation')=='write'),
                    source=sum(t['seconds'] for t in ends if t['label']=='_prepared_source'),
                    runtime=sum(c['runtimeMs'] for c in checks)/1000,workspace=sum(c['workspaceMs'] for c in checks)/1000,
                    wait=sum(e.get('elapsedMs',0) for e in events if e.get('act')=='assistant_wait' and e.get('phase')=='delivery')/1000)
        details.append(record)
        if value['scenario']=='fixed-success':groups[value['version']].append(record)
    (out/'selected-attribution.json').write_text(json.dumps(details,ensure_ascii=False,indent=2),encoding='utf8')
    target=Path(__file__).resolve().parents[1]/'.scratch/executor-led-assistance/selected-baseline-implementation-2026-11-11.md'
    text=['# 较好结果基底的 P0/P1/P2 收敛记录','',
          '以 run-0b33jcj_ 的保留后端源码构建 B0/B1/B2 隔离候选。当前产品后端未被整文件回退。本文早期 B2 误移入强制 ready 声明，属于暂缓 P3；后续已另建源纠正，最终范围以 selected-baseline-acceptance-2026-11-12.md 为准。旧案例不动，无打包、无 Kimi。', '',
          '## 移入边界','',
          '- B0：选择的旧基底，现有 Electron/renderer/IPC；共用已存在的完整 Bundled Python，环境并非旧运行环境的精确复刻。',
          '- B1：同操作 Git 元数据复用、环境依赖指纹、运行时完整性/公开证书/坏缓存修复。保留旧编辑 API、候选复制、调度及完成逻辑。',
          '- B2：B1 加稳定排障身份与回执校验、实际命令入口交接、未完成摘要续接及有界复核窗口。原缺陷新候选定点复验沿用基底，未新增一套队列。',
          '- 未移入多片段工具接口、额外探路证据协议、新自动派发、直接增量验证区或无新证据的同候选不足证据重启。', '',
          '基底原协议没有完整历史源码哈希清单。本轮使用其保留快照，并从现在起冻结全量源码；不能证明快照每个文件都与原运行瞬间逐字一致，也不承诺复现当次分数。快照含评测专用额度改写，正式迁移前必须恢复产品额度策略，当前日常版本未被覆盖。', '',
          '## 固定正确补丁与真实 Electron','',
          '| 版本 | 有效重复 | 总用时均值秒 | 两文件写入秒 | 中间准备源秒 | 验证区秒 | 运行时秒 | 最终等待秒 | Git 次数均值 |',
          '| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |']
    for version in ['before','performance','full']:
        rr=groups[version]
        if rr:text.append('| '+version+' | '+str(len(rr))+' | '+' | '.join(f'{statistics.mean(r[key] for r in rr):.2f}' for key in ['seconds','writes','source','workspace','runtime','wait','git'])+' |')
    text += ['', '阶段可能并行或嵌套，不能相加当作墙钟；每次请求冷启动，候选内有复用。固定响应仅用于证明系统路径及成本，不作为模型解题成绩。', '',
             '## 专项与边界','',
             '稳定问题身份测试在原基底可复现失败；B2 拒绝另建已解决影子记录，纯文字解决声明保持待验证，旧版本/无关命令的通过不关闭原问题。', '',
             '21 项定向回归通过，另有实际编辑接口检查：无效编辑不封存、有效编辑封存一次、并发用户保存得到保护。定向项覆盖长命令结构化保存、正确入口替代、旧环境及无关/缩窄检查拒绝、关闭问题不再注入、恢复及原缺陷新版本复验。较宽的 46 项有 45 项通过；剩余共享额度断言在原基底同样失败，快照的 benchmark-only 百万调用预算与该限额断言冲突，未冒充产品新回归或悄悄改成通过。', '',
             'repair-closure-attempt4 为真实 Electron 同轮返修专项：无关工作继续、两缺陷合并一次执行者检查、新候选逐条复验后完成。旧版提示及 coverage 接口的夹具差异通过显式兼容参数处理；对错版本、未复验和无关证据的拒绝仍保留。', '',
             '首个 P1 移植尝试漏导入导致失败，已修正并保留失败轨迹。首个返修启动夹具未正确传入 Git，另两次夹具使用了新版提示/工具元数据；均保留，不混入有效结果。', '',
             'P2 初次重复之后补齐关闭问题仍注入上下文等缺口，原各次记录均作为诊断保留。最终三版各取无专项并发的三次控制结果，汇总使用最终记录；顺序不是完整交错，不据此宣称稳定百分比收益。源码变化门槛阻止旧冻结结果直接进入正式对照。', '',
             '随后补齐正确入口的证明与收尾：完整 argv 单独存储，避免 1200 字假设截断；验证当前环境、资源/工作区/版本和相同测试选择。原失败保持失败，只追加真实成功入口替代的引用，交付判据识别该引用。未知入口、缩小范围、业务断言失败、旧环境不允许替代。没有新增模型可见的替代入口工具。entry-repair-complete 为真实 Electron 五条检查的闭环专项。后续前置编辑检查只作用于局部编辑参数；冻结版另测编辑/CAS、双缺陷返修与三次固定补丁。', '',
             '初次真实基底样本 run-ui7ql8i5 与专项并发，完整保存在 pilot-real-results.json 并单列；不与无专项并发的正式计时混算。早期入口专项曾共用计时工作目录，相关测量保留为诊断记录，不作为最终性能结果。最终门槛在顺序执行、源码冻结后重新测量。', '',
             '## 真实模型对照','',
             '仅在 gate.json 全通过后启动。基底与 B2 各做原 Django/Sphinx 两轮任务，三次初筛、交错版本顺序、逐题运行。使用原 DeepSeek Flash、131072 上下文、每次请求 600 秒、不限制调用总数。Django 明确公开 API 参数名 violation_error_code，双组一致；因题面澄清，不能同旧原分数直接作前后提升计算。', '',
             '真实模型的交付率和成本以 real-results.json 指向的原始比较结果为准；没有结果前不宣称已经提效。', '',
             '## 证据','',f'实验目录：`{out.as_posix()}`。',
             'selected-audit.json / execution-freeze.json 记录源码；selected-results.json 记录全部尝试；selected-attribution.json 逐命令归因；各目录保留 screenshot、事件、回执与候选。gate.json、retained/result.json、edit-profile-*.json 与 real-results.json 在对应阶段完成后产生。', '']
    target.write_text('\n'.join(text),encoding='utf8')
    audit=json.loads((out/'selected-audit.json').read_text(encoding='utf8'))
    base=Path(audit['base']);core=out/'versions/full';patch=[]
    for name in ['workbench.py','git_observation.py','safe_executor.py','code_service.py','executor_workflow.py','role_coordination.py','loop.py','execution_completion.py']:
        old=(base/'loop'/name).read_text(encoding='utf8') if (base/'loop'/name).exists() else ''
        new=(core/'loop'/name).read_text(encoding='utf8')
        patch.extend(difflib.unified_diff(old.splitlines(True),new.splitlines(True),fromfile='base/loop/'+name,tofile='selected/loop/'+name))
    target.with_name('selected-baseline-final.diff').write_text(''.join(patch),encoding='utf8')
    print(target,flush=True)


if __name__=='__main__':main()
