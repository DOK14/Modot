"""一次性量测：同一个记忆根里，混着几种作用域？

判断方式很简单：一行文字里如果出现**具体业务名词**（某个产品、某个账户字段、
某个推送通道），那这行换一个项目就不成立 ⇒ 它是项目级。
如果只有「必须/不许/判据/一律」这类规范词而没有任何业务名词 ⇒ 才可能是用户级守则。

不是精确分类，只是给一个比例，用来看「是不是大部分都堆在同一层」。
"""
import pathlib
import re
import sys

ROOT = pathlib.Path(r"C:/Users/Administrator/WorkBuddy/2026-10-08-21-07-47/.workbuddy/memory")

# 这家业务的专有名词 —— 出现就说明这行绑在某个具体项目上
BIZ = re.compile(r"爆炸盐|免搓粉|清洁凝珠|巡检|日报|素材|账户|企微|k6|ROI|推送|广告|投放|"
                 r"余额|消耗|精选评论|复审|创意|报表|atlas|cm\b|开户")
# 规范词 —— 守则/经验的形状
NORM = re.compile(r"必须|不许|一律|永远|判据|禁止|不得|只在|才允许|不要|应该|须")


def scan(f: pathlib.Path):
    lines = [x.strip() for x in f.read_text(encoding="utf-8", errors="replace").splitlines()]
    lines = [x for x in lines if x and not x.startswith("#") and not x.startswith("|")
             and not x.startswith("---") and not x.startswith("<!--")]
    tot = len(lines)
    biz = sum(1 for x in lines if BIZ.search(x))
    norm = sum(1 for x in lines if NORM.search(x))
    pure = sum(1 for x in lines if NORM.search(x) and not BIZ.search(x))
    return tot, biz, norm, pure


def main() -> int:
    print("根：%s" % ROOT)
    print("根标题：" + ROOT.joinpath("MEMORY.md").read_text(encoding="utf-8").splitlines()[0])
    print()
    print("%-34s %6s %6s %6s %6s  %s" % ("文件", "行", "含业务", "含规范", "纯规范", "读法"))
    tp = tb = tn = 0
    for f in sorted(ROOT.glob("tree/**/*.md")):
        rel = str(f.relative_to(ROOT / "tree")).replace("\\", "/")
        tot, biz, norm, pure = scan(f)
        if tot == 0:
            continue
        tp += tot
        tb += biz
        tn += pure
        ratio = biz / tot if tot else 0
        tag = "项目级为主" if ratio >= 0.5 else ("通用为主" if pure / tot >= 0.5 else "混合")
        print("%-34s %6d %6d %6d %6d  %s" % (rel, tot, biz, norm, pure, tag))
    print()
    print("合计 %d 行｜含业务名词 %d 行（%.0f%%）｜纯规范（无业务名词）%d 行（%.0f%%）"
          % (tp, tb, 100.0 * tb / tp, tn, 100.0 * tn / tp))
    return 0


if __name__ == "__main__":
    sys.exit(main())
