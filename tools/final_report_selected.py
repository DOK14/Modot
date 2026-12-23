"""Final evidence and promotion decision; no product or scoring mutations."""
from collections import defaultdict
import difflib
import hashlib
import json
from pathlib import Path
from statistics import mean
import sys


def read(path):
    return json.loads(path.read_text(encoding='utf8'))


def main():
    out=Path(sys.argv[1]).resolve();repo=Path(__file__).resolve().parents[1]
    controls=read(out/'final-interleaved-results.json')
    assert len(controls)==9 and all(r['exit']==0 and r['result']['patchMatch'] and r['result']['runtime']['state']=='completed' for r in controls)
    groups=defaultdict(list)
    for row in controls:
        trace=out/row['attempt']/'trace.jsonl'
        events=[json.loads(line) for line in trace.read_text(encoding='utf8').splitlines() if line.strip()]
        groups[row['result']['version']].append(dict(seconds=row['result']['seconds'],git=sum(e.get('edge')=='end' and e.get('label')=='git' for e in events)))
    original=read(out/'source-audit.json');audit=read(out/'selected-audit.json')
    frozen=read(out/'final-candidate-freeze.json');frozen['p2-complete']=read(out/'p2-complete-freeze.json')
    frozen['p2-evidence-only']=read(out/'p2-evidence-only-freeze.json')
    scope_gates=read(out/'p2-evidence-only-gates.json')
    assert len(scope_gates)==6 and all(row['exit']==0 for row in scope_gates)
    changed=[[version,name] for version,files in frozen.items() for name,digest in files.items()
             if hashlib.sha256((out/'versions'/version/name).read_bytes()).hexdigest()!=digest]
    product=[name for name,digest in original['workspaceBefore'].items() if hashlib.sha256((repo/name).read_bytes()).hexdigest()!=digest]
    baseline=[name for name,digest in audit['baseHashes'].items() if hashlib.sha256((Path(audit['base'])/name).read_bytes()).hexdigest()!=digest]
    initial=read(out/'real-attribution.json');followup=read(out/'p2-complete-real-attribution.json')
    requests=initial['requests']+[q for r in followup['runs'] for q in r['requests']]
    stop_errors=[q.get('sourceFolder',q.get('turn')) for q in requests if not q['stopConfirmed'] or q['lateActions'] or q['unsettled']]
    result=dict(frozenSourceChanges=changed,productSourceChanges=product,retainedBaselineChanges=baseline,
                requests=len(requests),stopErrors=stop_errors,controls=groups,P3=False,package=False,Kimi=False,
                promotedToDaily=False,P3DriftInEarlierRuns=True,
                remaining=['same-version insufficient retry with new evidence','existing database/UI migration acceptance','holdout engineering tasks','workspace writer-lock contention','real tasks on the scope-corrected candidate'])
    (out/'final-acceptance.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf8')
    assert not (changed or product or baseline or stop_errors)
    docs=repo/'.scratch/executor-led-assistance'
    patch_path=docs/'selected-baseline-final.diff'
    archive=docs/'selected-baseline-initial-p2.diff'
    if patch_path.exists() and not archive.exists():archive.write_bytes(patch_path.read_bytes())
    patch=[];base=Path(audit['base']);core=out/'versions/p2-evidence-only'
    for name in ['workbench.py','git_observation.py','safe_executor.py','code_service.py','executor_workflow.py','role_coordination.py','loop.py','execution_completion.py']:
        before=(base/'loop'/name).read_text(encoding='utf8') if (base/'loop'/name).exists() else ''
        after=(core/'loop'/name).read_text(encoding='utf8')
        patch.extend(difflib.unified_diff(before.splitlines(True),after.splitlines(True),fromfile='base/loop/'+name,tofile='selected/loop/'+name))
    patch_path.write_text(''.join(patch),encoding='utf8')
    text=['# P0/P1/P2 隔离收敛验收','',
        '2026-11-11 开始、2026-11-12 完成此批实验。已形成可复现的隔离候选；P2 尚未全部验收，当前日常产品未被替换。最终候选没有启用 P3；未打包、未使用 Kimi，旧案例及失败样本保留。', '',
        '必须披露一项实施偏差：前面的 B2 与 p2-complete 错误加入了强制 ready 声明，违反清单将该项留在 P3 的边界。原三次真实对照、补项 smoke 和下表 B2 诊断计时均含该偏差，不能当作符合清单的最终版成绩。最后另建 p2-evidence-only 源，移除该工具和强制声明，按真实当前版本回执决定是否继续；最终只做专项，不再追加模型试跑。因此，本轮尚未完成合规最终候选的真实对照，任务仍保持未完全验收。', '',
        '## 已移入','',
        '| 层次 | 实际改动 | 验证边界 |','| --- | --- | --- |',
        '| P0 | 保留 run-0b33jcj_，独立 B0/B1/B2 与补项源，冻结源码、任务与模型协议 | 原协议缺完整历史哈希；从保留快照起冻结，不能承诺精确复现旧运行瞬间 |',
        '| P1 | 单次操作 Git 元数据复用；无效局部编辑前置拒绝；环境依赖指纹、完整运行时和长路径/坏缓存修复 | 保留旧编辑 API、CAS、用户写入保护和旧复制路径；不加入持久验证池 |',
        '| P2 已验证部分 | 稳定排障身份、实际当前版本回执、正确入口替代、已关闭问题不再注入、按实际检查事实续接、独立复核时间、原缺陷新版本定点复验 | 未放宽业务失败、旧版本或无关通过的验收门槛 |',
        '| P2 后续补项 | 命令同时交接固定版本材料与输出引用；身份不符时返回真实必验项 | 两项修前红测试、23 项修后测试、真实 Electron 独立执行与错误纠正后交付通过 |', '',
        '## 最终固定补丁控制','',
        '三版各三次，顺序为 B0→B1→B2、B2→B0→B1、B1→B2→B0。每次启动独立隐藏 Electron；同一正确生产补丁、同一四条检查，全部正常交付且字节一致。模型回答使用固定夹具，不代表模型解题能力。', '',
        '| 版本 | 正常完成 | 任务秒数均值 | 最小–最大秒 | Git 次数均值 |',
        '| --- | ---: | ---: | ---: | ---: |']
    labels={'before':'B0 保留基底','performance':'B1 内部优化','p2-complete':'B2 诊断版（含越界声明）'}
    for version in labels:
        rows=groups[version];times=[r['seconds'] for r in rows]
        text.append(f"| {labels[version]} | {len(rows)}/3 | {mean(times):.2f} | {min(times):.2f}–{max(times):.2f} | {mean(r['git'] for r in rows):.2f} |")
    text += ['', '材料专项为不同轨迹：初始坏补丁检查失败，交接脚本，独立复验正确候选，再纠正错误必验项编号后完成；不与上表直比。最后移除强制声明后的 p2-evidence-only 通过 26 项测试和成功/中间进展/材料交接三项 Electron 专项；不依赖 report_execution_status，缺当前版本有效检查仍会继续或如实暂停。原保留正确/坏补丁正负对照通过。局部编辑先前冷测 3.663→1.121 秒、热测均值 2.900→0.799 秒；Git 冷 50→11、热 40→8。单机小样本仅证明这条路径减少开销。', '',
        '## 真实模型结果','',
        '同 DeepSeek Flash、131072 上下文、不限调用、每请求 600 秒。三次冻结对照共 24 次请求；基底和初版精选候选在 Django、Sphinx 均为 0/3 完整交付。两次 Provider 读取超时分别影响一个基底和一个精选请求；另一精选请求为写锁忙后重复编辑触发停滞，不归为接口失败。全部失败、暂停与超时保留，提前停止不能算提速。', '',
        '复核必验项身份/数量拒绝 110 次，基底 15、精选 95。延长窗口没有自动解决协议可用性，不能把这段耗时当成有效独立检查。材料引用与错误定位补齐后另做一次真实 smoke；该次并未改善完整交付：Django 目标 8/11、回归 15/16、隐藏 0/2；Sphinx 目标 0/2、回归 16/16、隐藏 1/3。样本不与原三次混算，也不据此宣布任何稳定胜率。', '',
        '- [原三次逐项质量、阶段、token 与请求明细](selected-baseline-real-results-2026-11-11.md)。',
        '- [补项后单次两题与完整日志](selected-baseline-p2-followup-2026-11-12.md)。',
        '- [完整可审阅源差异](selected-baseline-final.diff)；[补项前差异](selected-baseline-initial-p2.diff)。', '',
        '## 剩余边界与决定','',
        'P2 未全部完成：不足证据结论结束后，同代码版本但入口/材料更新的合理复核重开仍缺闭环；保留基底不会无条件重复重开。原缺陷同版本/新版本的实际模型收尾仍不稳定。工作区写锁竞争、检查重复与覆盖充分性也仍会影响交付，不把这些剩余问题归为单纯 LLM 浮动。', '',
        '未将旧后端交给当前用户数据库；完整数据库/旧 UI 迁移验收、额外保留任务集及纠正范围后的真实对照尚未完成。原快照含评测专用百万调用额度，正式产品迁移不能沿用这个配置。当前决定是保留可审阅的隔离成果和已经证明的局部优化，不切换日常默认，不继续暗中增加自动触发或 P3 工具。', '',
        f'最终审计：28 次真实请求均停止确认，晚启动工具 0、未结进程 0；原基底、各冻结变体和当前产品 loop 源码均无变化。证据为 `{out.as_posix()}/final-acceptance.json`。','']
    (docs/'selected-baseline-acceptance-2026-11-12.md').write_text('\n'.join(text),encoding='utf8')
    print(docs/'selected-baseline-acceptance-2026-11-12.md')


if __name__=='__main__':
    main()
