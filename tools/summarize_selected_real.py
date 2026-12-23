"""Read-only aggregate of all selected-baseline real-task attempts."""
import json
from collections import Counter, defaultdict
from pathlib import Path
import re
from statistics import median
import sys
from tools.analyze_receipt_comparison import harness_turn
from tools.report_receipt_comparison import total


def submission_errors(folder, turn):
    """Count retained tool rejections, without exposing prompts or model reasoning."""
    events = json.loads((turn/'events.json').read_text(encoding='utf8'))
    directories = list((folder/'data/runs').glob('app-*'))
    errors = Counter()
    for event in events:
        if (event.get('act') != 'action' or event.get('tool') != 'submit_candidate_review'
                or event.get('state') == 'running'):
            continue
        for directory in directories:
            evidence_path = directory/'evidence-output'/(event['action_id']+'.json')
            if not evidence_path.exists():
                continue
            value = json.loads(evidence_path.read_text(encoding='utf8'))
            if value.get('ok') is False:
                errors[value.get('code', 'unknown_rejection')] += 1
            break
    return dict(errors)


def main():
    out=Path(sys.argv[1]);attempts=json.loads((out/'real-results.json').read_text(encoding='utf8'))
    rows=[];failures=[];requests=[]
    for attempt in attempts:
        text=Path(attempt['log']).read_text(encoding='utf8',errors='replace')
        found=re.search(r'^RUN (.+?) WORK ',text,re.M)
        if not found:continue
        root=Path(found[1]);comparison=root/'comparison.json'
        if attempt['exit'] or not comparison.exists():
            failures.append(dict(**attempt,root=str(root)));continue
        for result in json.loads(comparison.read_text(encoding='utf8'))['runs']:
            if result.get('group')!='l3':continue
            folder=root/'results'/f"l3--{result['case']}--{result['repeat']}"
            phases=[harness_turn(folder,turn) for turn in sorted(folder.glob('turn-*')) if (turn/'execution.json').exists()]
            if not result.get('turns'):
                failures.append(dict(**attempt,case=result['case'],error=result.get('error')));continue
            item=dict(group='l3',case=result['case'],result=result,turns=phases)
            metrics=total(item)
            questions=[q for t in result.get('turns',[]) for q in t.get('replies',[])]
            metrics.update(reasonableQuestions=sum(q.get('classification') in {'necessary','reasonable_optional'} for q in questions),
                           avoidablePauses=sum(bool(q.get('avoidablePause')) for q in questions))
            provider_affected=[]
            for turn in sorted(folder.glob('turn-*')):
                events_path=turn/'events.json'
                if not events_path.exists():continue
                kinds=set()
                for event in json.loads(events_path.read_text(encoding='utf8')):
                    if event.get('act') not in {'error','role_phase'}:continue
                    detail=str(event.get('error') or event.get('reason') or '')
                    if 'ProviderError' not in detail and 'read operation timed out' not in detail:continue
                    kinds.add('context_overflow' if 'context' in detail.lower() and ('length' in detail.lower() or 'limit' in detail.lower())
                              else 'provider_read_timeout' if 'read operation timed out' in detail else 'provider_error')
                if kinds:provider_affected.append(dict(turn=turn.name,kinds=sorted(kinds)))
            metrics.update(label=attempt['label'],case=result['case'],sourceRun=str(root),
                complete=len(result['turns'])==2 and all(t.get('state')=='completed' for t in result['turns'])
                    and metrics['targets']==metrics['targetN'] and metrics['regressions']==metrics['regressionN']
                    and metrics['hiddenN']>0 and metrics['hidden']==metrics['hiddenN'],phaseDetails=phases,
                    providerAffectedTurns=provider_affected)
            for request, phase in zip(result['turns'], phases):
                name = 'turn-'+str(request['turn'])
                execution = json.loads((folder/name/'execution.json').read_text(encoding='utf8'))
                measured = total(dict(group='l3', result=dict(turns=[request]), turns=[phase]))
                event_rows = json.loads((folder/name/'events.json').read_text(encoding='utf8'))
                terminal = next((e for e in reversed(event_rows) if e.get('act') == 'end'), {})
                stuck = next((e for e in reversed(event_rows) if e.get('act') == 'stuck'), {})
                measured.update(label=attempt['label'], case=result['case'], turn=request['turn'],
                    state=request.get('state'), stopConfirmed=execution.get('stopConfirmed'),
                    lateActions=execution.get('lateActions'), unsettled=execution.get('unsettled'),
                    reviewSubmissionRejections=submission_errors(folder, folder/name),
                    terminalStatus=terminal.get('status'), stuckTool=stuck.get('tool'),
                    sourceFolder=str(folder/name))
                requests.append(measured)
            rows.append(metrics)
    (out/'real-attribution.json').write_text(json.dumps(dict(runs=rows,requests=requests,attemptErrors=failures),ensure_ascii=False,indent=2),encoding='utf8')
    text=['# 选择基底与 P2 真实任务结果','',
          '> 范围勘误：此批 B2/full 含误带入的强制 ready 声明，越过了暂缓 P3 的边界。数据完整保留，但不代表后续移除该声明的最终候选。最终范围与未完成验收见 selected-baseline-acceptance-2026-11-12.md。', '',
          f"预定 6 个比较 worker，已记录 {len(attempts)} 个；{'批次完成' if len(attempts)==6 and not failures else '进行中或存在失败尝试'}。", '',
          '原 DeepSeek Flash、长上下文、600 秒/请求、不限调用；先完成固定补丁和 Electron 门槛，再实际求解。两组题面相同地明确 Django API 参数名，因此不与旧歧义题面分数直接比较。', '',
          '| 重复/版本 | 题目 | 目标 | 原回归 | 隐藏 | 两轮状态 | 完整交付 | 接口异常轮数 | 输入/输出 token | 两轮总秒数 |',
          '| --- | --- | --- | --- | --- | --- | --- | ---: | ---: | ---: |']
    for r in rows:
        mark='≈' if r['estimated'] else ''
        text.append(f"| {r['label']} | {'Django' if 'django' in r['case'] else 'Sphinx'} | {r['targets']}/{r['targetN']} | {r['regressions']}/{r['regressionN']} | {r['hidden']}/{r['hiddenN']} | {r['states']} | {'是' if r['complete'] else '否'} | {len(r['providerAffectedTurns'])} | {mark}{r['input']:,}/{mark}{r['output']:,} | {r['seconds']:.2f} |")
    text += ['', '| 版本 | 题目 | 有效任务数 | 完整交付 | 两轮用时中位数秒 | 最小–最大秒 |',
             '| --- | --- | ---: | ---: | ---: | ---: |']
    groups=defaultdict(list)
    for row in rows:
        groups[(row['label'].rsplit('-',1)[-1],row['case'])].append(row)
    for (version,case), values in sorted(groups.items()):
        times=[v['seconds'] for v in values]
        text.append(f"| {version} | {'Django' if 'django' in case else 'Sphinx'} | {len(values)} | {sum(v['complete'] for v in values)}/{len(values)} | {median(times):.2f} | {min(times):.2f}–{max(times):.2f} |")
    text += ['', '≈ 包含上下文/输出估算或缺失用量，不是全部来自服务商账单；细分来源与 unknownCalls 保留在 real-attribution.json。失败、暂停、超时样本均保留，不能把提前暂停当提效。', '',
             '| 重复/版本 | 题目 | 执行者读码 | 排障 | 交接 | 准备源 | 检查副本/运行时 | 实际命令 | 复核在途并集 | 最终等待 |',
             '| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |']
    for r in rows:
        text.append('| '+r['label']+' | '+('Django' if 'django' in r['case'] else 'Sphinx')+' | '+
            ' | '.join(f'{v:.2f}' for v in [r['tools']['reading'],r['tools']['diagnosis'],r['tools']['handoff'],r['source'],r['copy'],r['command'],r['reviewer'],r['wait']])+' |')
    text += ['', '| 重复/版本 | 题目/请求 | 状态 | 目标 | 回归 | 秒数 | 复核提交拒绝 | 停止确认/晚启动/未结进程 |',
             '| --- | --- | --- | --- | --- | ---: | --- | --- |']
    for r in requests:
        errors=', '.join(f'{code} × {count}' for code,count in r['reviewSubmissionRejections'].items()) or '0'
        text.append(f"| {r['label']} | {'Django' if 'django' in r['case'] else 'Sphinx'} / {r['turn']} | {r['state']} | {r['targets']}/{r['targetN']} | {r['regressions']}/{r['regressionN']} | {r['seconds']:.2f} | {errors} | {r['stopConfirmed']} / {r['lateActions']} / {len(r['unsettled'] or [])} |")
    text += ['', '以上阶段可嵌套和重叠，不相加当总用时。最初准备失败尝试保留在 attemptErrors，不当作有效求解重复。模型任务失败本身仍计入完整交付的失败样本。', '',f'原始证据：`{out.as_posix()}` 的 real-results.json 及其各日志指向的原比较目录。', '']
    target=Path(__file__).resolve().parents[1]/'.scratch/executor-led-assistance/selected-baseline-real-results-2026-11-11.md'
    target.write_text('\n'.join(text),encoding='utf8');print(target)


if __name__=='__main__':main()
