"""Keep the post-audit one-pair smoke separate from the three frozen repeats."""
import json
from pathlib import Path
import re
import sys

from tools.analyze_receipt_comparison import harness_turn
from tools.report_receipt_comparison import total
from tools.summarize_selected_real import submission_errors


def main():
    out = Path(sys.argv[1]).resolve()
    log = (out/'p2-complete-real.log').read_text(encoding='utf8')
    root = Path(re.search(r'^RUN (.+?) WORK ',log,re.M)[1])
    comparison = json.loads((root/'comparison.json').read_text(encoding='utf8'))
    rows = []
    for run in comparison['runs']:
        folder = root/'results'/f"l3--{run['case']}--{run['repeat']}"
        turns = sorted(folder.glob('turn-*'))
        phase = [harness_turn(folder,turn) for turn in turns]
        metrics = total(dict(group='l3',result=run,turns=phase))
        requests = []
        for turn in turns:
            execution = json.loads((turn/'execution.json').read_text(encoding='utf8'))
            events = json.loads((turn/'events.json').read_text(encoding='utf8'))
            requests.append(dict(turn=turn.name,state=execution['state'],
                stopConfirmed=execution['stopConfirmed'],lateActions=execution['lateActions'],unsettled=execution['unsettled'],
                reviewSubmissionRejections=submission_errors(folder,turn),
                terminalStatus=next((e.get('status') for e in reversed(events) if e.get('act')=='end'),None)))
        complete = (len(run['turns'])==2 and all(t.get('state')=='completed' for t in run['turns'])
            and metrics['targets']==metrics['targetN'] and metrics['regressions']==metrics['regressionN']
            and metrics['hiddenN']>0 and metrics['hidden']==metrics['hiddenN'])
        rows.append(dict(case=run['case'],complete=complete,requests=requests,phases=phase,**metrics))
    (out/'p2-complete-real-attribution.json').write_text(json.dumps(dict(root=str(root),runs=rows),ensure_ascii=False,indent=2),encoding='utf8')
    text=['# P2 材料交接与错误定位补项验证','',
          '> 范围勘误：p2-complete 仍含误带入的强制 ready 声明，此次 smoke 作为诊断保留，不代表移除该声明后的最终候选。见最终验收记录。', '',
          '此轮在原三次冻结对照全部结束后单独运行，每题一次、两轮请求。原 DeepSeek Flash、131072 上下文、600 秒/请求、不限调用，未使用 Kimi。样本量不同，不混入原对照分布，也不据此宣称稳定提效。', '',
          '| 题目 | 目标 | 回归 | 隐藏 | 两轮状态 | 完整交付 | 输入/输出 token | 总秒数 |',
          '| --- | --- | --- | --- | --- | --- | ---: | ---: |']
    for r in rows:
        mark='≈' if r['estimated'] else ''
        text.append(f"| {'Django' if 'django' in r['case'] else 'Sphinx'} | {r['targets']}/{r['targetN']} | {r['regressions']}/{r['regressionN']} | {r['hidden']}/{r['hiddenN']} | {r['states']} | {'是' if r['complete'] else '否'} | {mark}{r['input']:,}/{mark}{r['output']:,} | {r['seconds']:.2f} |")
    text += ['', '≈ 包含缺失的服务商用量估算；不是完整账单。详细复核拒绝次数、各阶段、停止审计及用量来源见实验目录 p2-complete-real-attribution.json。', '',
             f'源码冻结：`{out.as_posix()}/p2-complete-freeze.json`。',
             f'原始模型与外部评分记录：`{root.as_posix()}`。','']
    target=Path(__file__).resolve().parents[1]/'.scratch/executor-led-assistance/selected-baseline-p2-followup-2026-11-12.md'
    target.write_text('\n'.join(text),encoding='utf8');print(target)


if __name__=='__main__':
    main()
