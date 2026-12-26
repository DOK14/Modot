"""commands.py —— 斜杠命令：把一个短名字展开成一段预设的提示词。

★ 它解决什么
    每次开新会话都要重打一遍"先跑验收、全绿再提交、提交信息写清为什么" ——
    这些话是固定的，但人不愿意每次抄。而且抄的时候会漏一两句，
    漏掉的那句就是下次事故的入口。
    ⇒ 命令 = 一段**写下来、可复用、可见**的提示词，输入 `/commit fix typo` 就展开。

★ 格式（照 Claude Code 的 `.claude/commands/*.md`，不自创）
    文件名就是命令名：`commit.md` → `/commit`
    开头可以有 frontmatter（可选）：

        ---
        description: 一句话说明它做什么（补全列表里显示这句）
        args: 提交信息
        ---

    正文里 `$ARGUMENTS` 会被替换成参数；没有这个占位符时，参数**另起一行追加**。

★ 存哪
    项目级 `<repo>/.harness/commands/`  —— 跟这个项目绑的（比如"跑本仓库验收"）
    用户级 `~/.harness/commands/`       —— 跨项目（比如"写周报"）
    同名时**项目级优先**：项目里那份是针对这个项目改过的。

★ 为什么展开放在**前端**（发送前替换）
    这样输入框里/事件流里存的是**展开后的完整文本**。
    回看历史时能看懂当时到底发出去什么；如果存 `/commit`，三天后没人知道它展开了什么。
"""
# 主要引用方包括 `bin/server.py` 和 `bin/accept.py`。
from __future__ import annotations

import os
import re
from pathlib import Path

# ★ 用 HOME 环境变量的方式拿用户目录 —— 和 skills.py / policy.py 保持一致，
#   三处各算一种"用户目录"就是三个真源。
HOME = Path.home()

# 正文里的参数占位符：两种写法都认（不同厂商用不同写法，两边都收不花钱）
ARG_KEYS = ("$ARGUMENTS", "{{args}}", "{{ARGS}}")


def _norm_meta(text: str) -> tuple[dict, str]:
    """拆 frontmatter。**统一换行**再判 —— Windows 上编辑出来的是 CRLF，
    不统一的话 `startswith('---')` 直接失效，而且不报错（技能那边踩过同一个坑）。"""
    t = text.replace("\r\n", "\n").replace("\r", "\n")
    if not t.startswith("---"):
        return {}, t
    end = t.find("\n---", 3)
    if end < 0:
        return {}, t
    head = t[3:end].strip("\n")
    body = t[end + 4:].lstrip("\n")
    meta: dict = {}
    for line in head.splitlines():
        if ":" not in line:
            continue
        k, _, v = line.partition(":")
        k = k.strip().lower()
        v = v.strip().strip('"').strip("'")
        if k:
            meta[k] = v
    return meta, body


def _normalize_repo_roots(repo_root=None) -> list[Path]:
    """把单个路径或目录迭代归一化为去重后的项目根目录列表。"""
    if repo_root is None:
        return []
    if isinstance(repo_root, (str, os.PathLike)):
        raw_items = [repo_root]
    else:
        raw_items = list(repo_root)
    out: list[Path] = []
    seen: set[str] = set()
    for item in raw_items:
        if item is None:
            continue
        if isinstance(item, str) and not item.strip():
            continue
        p = Path(item)
        try:
            key = os.path.normcase(str(p.resolve()))
        except OSError:
            key = os.path.normcase(str(p))
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
    return out


def _root_entries(repo_root=None) -> list[tuple[str, str, Path]]:
    """[(层级, 来源类型, 目录)]，优先级由低到高（后者覆盖前者）：
    ~/.claude/commands -> ~/.harness/commands -> <project>/.claude/commands -> <project>/.harness/commands
    """
    home = Path(HOME)
    out: list[tuple[str, str, Path]] = [
        ("用户", "claude", home / ".claude" / "commands"),
        ("用户", "harness", home / ".harness" / "commands"),
    ]
    project_roots = _normalize_repo_roots(repo_root)
    for p in project_roots:
        out.append(("项目", "claude", p / ".claude" / "commands"))
    for p in project_roots:
        out.append(("项目", "harness", p / ".harness" / "commands"))
    return out


def _validate_name(name: str) -> tuple[str | None, str | None]:
    """校验命令名，拒绝空名、路径分隔符、`..`、前导 `.`、空字节与非法冒号。"""
    raw = "" if name is None else str(name).strip()
    nm = raw[1:] if raw.startswith("/") else raw
    if not nm:
        return None, "没说要哪个命令"
    # ★ 名字里不许有路径分隔符或穿越片段：`../../etc` 这种顺着 `load` 就能读到仓库外
    if (
        "/" in nm
        or "\\" in nm
        or ".." in nm
        or nm.startswith(".")
        or "\x00" in nm
        or ":" in nm
        or nm.endswith((" ", "."))
    ):
        return None, "命令名不合法：%r" % name
    return nm, None


def _safe_command_file(root_dir: Path, candidate: Path) -> Path | None:
    """确认命令文件存在且真实路径未通过符号链接逃逸命令根目录。"""
    try:
        base = root_dir.resolve(strict=True)
        if not base.is_dir():
            return None
        resolved = candidate.resolve(strict=True)
        if not resolved.is_file():
            return None
        if not resolved.is_relative_to(base):
            return None
        return resolved
    except OSError:
        return None


def _is_escaping_symlink(root_dir: Path, candidate: Path) -> bool:
    """判断候选项是否为指向命令根目录之外（或失效）的符号链接。"""
    try:
        if not candidate.is_symlink():
            return False
        base = root_dir.resolve(strict=True)
        resolved = candidate.resolve(strict=True)
        return not resolved.is_relative_to(base)
    except OSError:
        return True


def roots(repo_root=None) -> list[tuple[str, Path]]:
    """[(层级, 目录)]，用户级在前、项目级在后，`.claude` 在前、`.harness` 在后（后面的覆盖前面的）。"""
    return [(level, d) for level, _source, d in _root_entries(repo_root)]


def scan(repo_root=None) -> list[dict]:
    """列出所有命令（名字 / 一句说明 / 从哪来）。按名字排序。"""
    found: dict[str, dict] = {}
    for level, source, d in _root_entries(repo_root):
        if not d.is_dir():
            continue
        try:
            files = sorted(d.glob("*.md"))
        except OSError:
            continue
        for f in files:
            name = f.stem.strip()
            if not name or name.startswith("_"):
                continue        # 下划线开头 = 草稿，不列出来
            nm, err = _validate_name(name)
            if err is not None or nm is None:
                continue
            safe_f = _safe_command_file(d, f)
            if safe_f is None:
                continue
            try:
                meta, body = _norm_meta(
                    safe_f.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                continue
            found[nm] = {
                "name": nm,
                "desc": str(meta.get("description") or "").strip(),
                "args": str(meta.get("args") or meta.get("argument-hint") or "").strip(),
                "level": level,
                "source": source,
                "file": str(f),
                # 列表里带正文长度：人一眼知道"这是个短指令还是长流程"
                "chars": len(body.strip()),
            }
    return [found[k] for k in sorted(found)]


def public_scan(repo_roots=None) -> list[dict]:
    """面向 v2 API 的脱敏命令清单：不暴露本机绝对 `file` 路径。"""
    return [
        {
            "name": item["name"],
            "desc": item["desc"],
            "args": item["args"],
            "level": item["level"],
            "chars": item["chars"],
            "source": item["source"],
        }
        for item in scan(repo_roots)
    ]


def load(name: str, repo_root=None) -> dict:
    """取一个命令的正文。项目级优先，`.harness` 优先于 `.claude`。"""
    nm, err = _validate_name(name)
    if err is not None or nm is None:
        return {"ok": False, "code": "invalid_name", "error": err}
    hit: Path | None = None
    symlink_blocked = False
    for _level, _source, d in _root_entries(repo_root):
        if not d.is_dir():
            continue
        p = d / (nm + ".md")
        if _is_escaping_symlink(d, p):
            symlink_blocked = True
            hit = None
            continue
        safe_p = _safe_command_file(d, p)
        if safe_p is not None:
            symlink_blocked = False
            hit = safe_p        # 后面的覆盖前面的 ⇒ 项目级 / .harness 胜出
    if hit is None:
        if symlink_blocked:
            return {"ok": False, "code": "invalid_name",
                    "error": "命令路径不合法（禁止跨目录符号链接）：%r" % name}
        have = [c["name"] for c in scan(repo_root)]
        return {"ok": False, "code": "command_not_found",
                "error": "没有这个命令：%s" % nm,
                "hint": ("有的是：%s" % "、".join(have)) if have
                        else "这个项目还没建过命令（.harness/commands/*.md）"}
    try:
        meta, body = _norm_meta(hit.read_text(encoding="utf-8", errors="replace"))
    except OSError as exc:
        return {"ok": False, "code": "command_unreadable",
                "error": "读取命令失败：%s" % exc}
    return {"ok": True, "name": nm, "desc": str(meta.get("description") or ""),
            "args_hint": str(meta.get("args") or meta.get("argument-hint") or ""),
            "body": body.strip(),
            "file": str(hit)}


def render(name: str, args_text: str = "", repo_root=None) -> dict:
    """把 `/name 参数` 展开成最终要发出去的文本。

    ★ 没有占位符就把参数**另起一行追加**，而不是丢掉 ——
      丢了参数是最糟的一种：命令照跑，但跑的是"没带参数"的版本，
      而人以为带上了。
    """
    r = load(name, repo_root)
    if not r.get("ok"):
        return r
    body = r["body"]
    a = str(args_text or "").strip()
    hit = ""
    for k in ARG_KEYS:
        if k in body:
            hit = k
            break
    if hit:
        text = body.replace(hit, a)
    elif a:
        text = body + "\n\n" + a
    else:
        text = body
    return {"ok": True, "name": r["name"], "text": text.strip(),
            "used_args": bool(a), "had_placeholder": bool(hit)}
