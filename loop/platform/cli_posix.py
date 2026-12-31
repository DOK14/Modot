#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""POSIX / macOS CLI 可执行文件探测、用户 Shell PATH 管理与官方认证终端启动。

跨平台安全：仅依赖标准库，零顶层 POSIX 专属 C/OS 模块导入，
可在 Windows 与 macOS 的 `python -I -B` 隔离环境下安全导入。
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from typing import Any, Callable

_POSIX_LOGIN_PATH_LOCK = threading.Lock()
_POSIX_LOGIN_PATH_CACHE: tuple[float, str] = (0.0, "")
_POSIX_LOGIN_PATH_TTL_SEC = 60.0
_MODOT_RC_BEGIN = "# >>> Modot CLI Hub PATH >>>"
_MODOT_RC_END = "# <<< Modot CLI Hub PATH <<<"

_POSIX_CANDIDATE_SPECS: dict[
    str,
    tuple[tuple[str, ...], tuple[str, ...], tuple[tuple[str, tuple[str, ...]], ...]],
] = {
    "codex": (
        ("codex",),
        ("codex",),
        (
            ("home", (".codex", "plugins", ".plugin-appserver", "codex")),
            ("abs", ("/Applications/Codex.app/Contents/Resources/codex",)),
            ("abs", ("/Applications/Codex.app/Contents/Resources/bin/codex",)),
            ("home", ("Applications", "Codex.app", "Contents", "Resources", "codex")),
            ("home", ("Applications", "Codex.app", "Contents", "Resources", "bin", "codex")),
        ),
    ),
    "workbuddy": (
        ("codebuddy", "cbc", "codebuddy-code", "workbuddy"),
        ("codebuddy", "cbc", "codebuddy-code"),
        (
            ("home", (".codebuddy", "bin", "codebuddy")),
            ("abs", ("/Applications/WorkBuddy.app/Contents/Resources/app.asar.unpacked/bin/codebuddy",)),
            ("abs", ("/Applications/WorkBuddy.app/Contents/Resources/bin/codebuddy",)),
            ("home", ("Applications", "WorkBuddy.app", "Contents", "Resources", "bin", "codebuddy")),
            ("abs", ("/Applications/CodeBuddy.app/Contents/Resources/bin/codebuddy",)),
            ("abs", ("/Applications/CodeBuddy IDE.app/Contents/Resources/bin/codebuddy",)),
        ),
    ),
    "agy": (
        ("agy",),
        ("agy",),
        (
            ("home", (".gemini", "antigravity", "bin", "agy")),
            ("abs", ("/Applications/Antigravity.app/Contents/Resources/app/bin/agy",)),
            ("home", ("Applications", "Antigravity.app", "Contents", "Resources", "app", "bin", "agy")),
        ),
    ),
    "grok": (
        ("grok",),
        ("grok",),
        (("home", (".grok", "bin", "grok")), ("home", (".local", "bin", "grok"))),
    ),
    "claude": (
        ("claude",),
        ("claude",),
        (("home", (".claude", "local", "claude")), ("home", (".local", "bin", "claude"))),
    ),
    "cursor": (
        ("cursor-agent",),
        ("cursor-agent",),
        (
            ("home", (".cursor", "bin", "agent")),
            ("home", (".local", "bin", "cursor-agent")),
            ("home", (".local", "bin", "agent")),
            ("abs", ("/Applications/Cursor.app/Contents/Resources/app/bin/agent",)),
        ),
    ),
    "gemini": (("gemini",), ("gemini",), ()),
    "copilot": (("copilot",), ("copilot",), ()),
    "kimi": (
        ("kimi", "kimi-code"),
        ("kimi",),
        (("home", (".kimi-code", "bin", "kimi")), ("home", (".local", "bin", "kimi"))),
    ),
    "qwen": (("qwen",), ("qwen",), ()),
    "opencode": (
        ("opencode",),
        ("opencode",),
        (("home", (".opencode", "bin", "opencode")), ("home", (".local", "bin", "opencode"))),
    ),
    "qoder": (
        ("qodercli", "qoder"),
        ("qodercli",),
        (("home", (".qoder", "bin", "qodercli")), ("home", (".local", "bin", "qodercli"))),
    ),
}


def _default_norm_dir(path_str: str) -> str:
    return os.path.normcase(os.path.normpath(path_str.strip().strip('"')))


def _default_dir_in_path(
    directory: str,
    path_value: str,
    norm_dir: Callable[[str], str] | None = None,
) -> bool:
    if not directory or not path_value:
        return False
    norm = norm_dir or _default_norm_dir
    want = norm(directory)
    for part in path_value.split(os.pathsep):
        if part.strip() and norm(part) == want:
            return True
    return False


def posix_shell_rc_path(*, is_macos: bool | None = None) -> Path:
    explicit = os.environ.get("MODOT_POSIX_SHELL_RC", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    mac = (sys.platform == "darwin") if is_macos is None else bool(is_macos)
    shell_name = Path(os.environ.get("SHELL") or ("/bin/zsh" if mac else "/bin/bash")).name.lower()
    home = Path.home()
    if mac or "zsh" in shell_name:
        return home / ".zshrc"
    if "bash" in shell_name:
        return home / ".bashrc"
    return home / ".profile"


def read_managed_posix_rc_dirs(
    rc_path: Path | None = None,
    *,
    is_macos: bool | None = None,
) -> list[str]:
    p = rc_path or posix_shell_rc_path(is_macos=is_macos)
    if not p.is_file():
        return []
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    inside = False
    dirs: list[str] = []
    for raw in lines:
        s = raw.strip()
        if s == _MODOT_RC_BEGIN:
            inside = True
            continue
        if s == _MODOT_RC_END:
            inside = False
            continue
        if not inside or not s or s.startswith("#"):
            continue
        m = re.match(r"^export\s+PATH=(.+):\$PATH$", s)
        if not m:
            continue
        val_raw = m.group(1).strip()
        try:
            tokens = shlex.split(val_raw)
            val = tokens[0] if tokens else val_raw.strip("'\"")
        except ValueError:
            val = val_raw.strip("'\"")
        if val:
            dirs.append(val)
    return dirs


def posix_extra_bin_dirs(norm_dir: Callable[[str], str] | None = None) -> list[str]:
    """macOS / POSIX 常见工具链与 CLI 安装目录（解决 Finder 启动 .app 时 PATH 极简找不到 node / codex / codebuddy）。"""
    norm = norm_dir or _default_norm_dir
    home = Path.home()
    candidates: list[Path] = [
        Path("/opt/homebrew/bin"),
        Path("/opt/homebrew/sbin"),
        Path("/usr/local/bin"),
        home / ".local" / "bin",
        home / ".npm-global" / "bin",
        home / ".volta" / "bin",
        home / ".bun" / "bin",
        home / ".cargo" / "bin",
        home / ".asdf" / "shims",
        home / ".mise" / "shims",
        home / ".codebuddy" / "bin",
        home / ".antigravity" / "bin",
        home / ".grok" / "bin",
        home / ".xai" / "bin",
    ]
    for root_glob_base, sub in (
        (home / ".nvm" / "versions" / "node", "bin"),
        (home / ".fnm" / "node-versions", "installation/bin"),
    ):
        if root_glob_base.is_dir():
            try:
                for child in sorted(root_glob_base.iterdir(), reverse=True)[:8]:
                    candidates.append(child / sub)
            except OSError:
                pass
    wb_node = home / ".workbuddy" / "binaries" / "node" / "versions"
    if wb_node.is_dir():
        try:
            for child in sorted(wb_node.iterdir(), reverse=True)[:6]:
                candidates.append(child / "bin")
                candidates.append(child)
        except OSError:
            pass
    out: list[str] = []
    seen: set[str] = set()
    for p in candidates:
        try:
            if p.is_dir():
                s = str(p)
                k = norm(s)
                if k not in seen:
                    seen.add(k)
                    out.append(s)
        except OSError:
            continue
    return out


def posix_login_shell_path(
    *,
    force: bool = False,
    is_windows: bool | None = None,
    is_macos: bool | None = None,
) -> str:
    """按需读取用户登录 shell 的 PATH（缓存 60s），补齐 GUI 启动 .app 缺失的 Homebrew / nvm / npm 全局路径。"""
    win = (sys.platform == "win32") if is_windows is None else bool(is_windows)
    if win or os.environ.get("MODOT_SKIP_SHELL_PATH_PROBE") == "1":
        return ""
    now = time.monotonic()
    with _POSIX_LOGIN_PATH_LOCK:
        ts, cached = _POSIX_LOGIN_PATH_CACHE
        if not force and ts > 0 and (now - ts) < _POSIX_LOGIN_PATH_TTL_SEC:
            return cached
    mac = (sys.platform == "darwin") if is_macos is None else bool(is_macos)
    shell_bin = os.environ.get("SHELL") or ("/bin/zsh" if mac else "/bin/sh")
    if not Path(shell_bin).is_file():
        shell_bin = "/bin/zsh" if Path("/bin/zsh").is_file() else "/bin/sh"
    probed = ""
    try:
        res = subprocess.run(
            [shell_bin, "-lc", 'printf "%s" "$PATH"'],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2.5,
            env={k: v for k, v in os.environ.items() if k != "ELECTRON_RUN_AS_NODE"},
        )
        if res.returncode == 0 and res.stdout:
            # 过滤登录脚本可能混入的多行 banner，只取最后一段有效 PATH 行
            lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
            if lines:
                cand = lines[-1]
                if os.pathsep in cand or cand.startswith("/"):
                    probed = cand
    except Exception:
        probed = ""
    with _POSIX_LOGIN_PATH_LOCK:
        globals()["_POSIX_LOGIN_PATH_CACHE"] = (now, probed)
    return probed


def merge_path_strings(
    *values: str,
    norm_dir: Callable[[str], str] | None = None,
) -> str:
    norm = norm_dir or _default_norm_dir
    merged: list[str] = []
    seen: set[str] = set()
    for val in values:
        if not val:
            continue
        for part in val.split(os.pathsep):
            s = part.strip()
            if not s:
                continue
            k = norm(s)
            if k not in seen:
                seen.add(k)
                merged.append(s)
    return os.pathsep.join(merged)


def posix_effective_path(
    norm_dir: Callable[[str], str] | None = None,
    *,
    is_windows: bool | None = None,
    is_macos: bool | None = None,
    extra_bin_dirs_fn: Callable[[], list[str]] | None = None,
) -> str:
    win = (sys.platform == "win32") if is_windows is None else bool(is_windows)
    if win:
        return os.environ.get("PATH", "")
    rc_dirs = os.pathsep.join(read_managed_posix_rc_dirs(is_macos=is_macos))
    extra_dirs = os.pathsep.join(
        extra_bin_dirs_fn() if extra_bin_dirs_fn is not None else posix_extra_bin_dirs(norm_dir)
    )
    return merge_path_strings(
        os.environ.get("PATH", ""),
        rc_dirs,
        posix_login_shell_path(is_windows=False, is_macos=is_macos),
        extra_dirs,
        norm_dir=norm_dir,
    )


def which_posix(name: str, search_path: str) -> str | None:
    found = shutil.which(name)
    if found:
        return found
    if search_path:
        try:
            return shutil.which(name, path=search_path)
        except TypeError:
            return None
    return None


def posix_candidate_executables(
    engine_id: str,
    home: Path,
    norm_dir: Callable[[str], str] | None = None,
    *,
    is_windows: bool | None = None,
    is_macos: bool | None = None,
    effective_path_fn: Callable[[], str] | None = None,
    extra_bin_dirs_fn: Callable[[], list[str]] | None = None,
    which_fn: Callable[[str, str], str | None] | None = None,
) -> list[Path]:
    cands: list[Path] = []
    search_path = (
        effective_path_fn()
        if effective_path_fn is not None
        else posix_effective_path(
            norm_dir,
            is_windows=is_windows,
            is_macos=is_macos,
            extra_bin_dirs_fn=extra_bin_dirs_fn,
        )
    )
    extra_dirs = [
        Path(d)
        for d in (
            extra_bin_dirs_fn()
            if extra_bin_dirs_fn is not None
            else posix_extra_bin_dirs(norm_dir)
        )
    ]
    which = which_fn or which_posix
    pspec = _POSIX_CANDIDATE_SPECS.get(engine_id)
    if pspec is None:
        return cands
    which_names, extra_names, rel_specs = pspec
    for name in which_names:
        found = which(name, search_path)
        if found:
            cands.append(Path(found))
    for d in extra_dirs:
        for ename in extra_names:
            cands.append(d / ename)
    if engine_id == "workbuddy":
        wb_node = home / ".workbuddy" / "binaries" / "node" / "versions"
        if wb_node.is_dir():
            try:
                for child in sorted(wb_node.iterdir(), reverse=True):
                    cands.extend([
                        child / "bin" / "codebuddy",
                        child / "codebuddy",
                        child / "bin" / "cbc",
                        child / "cbc",
                    ])
            except OSError:
                pass
    for root_key, parts in rel_specs:
        cands.append(Path(parts[0]) if root_key == "abs" else home.joinpath(*parts))
    return cands


def configure_posix_user_path(
    d_resolved: str,
    *,
    action: str,
    norm_dir: Callable[[str], str] | None = None,
    dir_in_path: Callable[[str, str], bool] | None = None,
    is_macos: bool | None = None,
) -> dict[str, Any]:
    norm = norm_dir or _default_norm_dir
    in_path = dir_in_path or (lambda d, pv: _default_dir_in_path(d, pv, norm))
    rc_path = posix_shell_rc_path(is_macos=is_macos)
    existing_text = ""
    if rc_path.is_file():
        try:
            existing_text = rc_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return {"ok": False, "code": "rc_read_failed", "error": f"读取 {rc_path} 失败：{exc}"}
    managed_dirs = read_managed_posix_rc_dirs(rc_path, is_macos=is_macos)
    want_norm = norm(d_resolved)
    already = any(norm(p) == want_norm for p in managed_dirs)
    if action == "add":
        if not already:
            managed_dirs.append(d_resolved)
    else:
        managed_dirs = [p for p in managed_dirs if norm(p) != want_norm]

    # 移除旧的受管区块，再按需回写新区块（绝不改动用户其他 shell 配置行）
    pattern = re.compile(
        r"\n?" + re.escape(_MODOT_RC_BEGIN) + r"[\s\S]*?" + re.escape(_MODOT_RC_END) + r"\n?",
        re.M,
    )
    stripped = pattern.sub("\n", existing_text).rstrip("\n")
    if managed_dirs:
        block_lines = [_MODOT_RC_BEGIN]
        for entry_dir in managed_dirs:
            block_lines.append(f"export PATH={shlex.quote(entry_dir)}:$PATH")
        block_lines.append(_MODOT_RC_END)
        new_text = (stripped + "\n\n" if stripped else "") + "\n".join(block_lines) + "\n"
    else:
        new_text = (stripped + "\n") if stripped else ""
    try:
        rc_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_rc = rc_path.with_name(f".{rc_path.name}.modot.{os.getpid()}.tmp")
        tmp_rc.write_text(new_text, encoding="utf-8", newline="\n")
        os.replace(tmp_rc, rc_path)
    except OSError as exc:
        return {"ok": False, "code": "rc_write_failed", "error": f"写入 {rc_path} 失败：{exc}"}

    cur_proc_path = os.environ.get("PATH", "")
    if action == "add" and not in_path(d_resolved, cur_proc_path):
        os.environ["PATH"] = d_resolved + (os.pathsep + cur_proc_path if cur_proc_path else "")
    return {
        "ok": True,
        "action": action,
        "directory": d_resolved,
        "rcFile": str(rc_path),
        "inUserPath": action == "add",
        "alreadyPresent": already,
        "notice": (
            f"已将「{d_resolved}」写入 {rc_path.name} 受管 PATH 区块；Modot 立即可用，新开的终端窗口也可直接调用。"
            if action == "add"
            else f"已从 {rc_path.name} 受管 PATH 区块移除「{d_resolved}」。"
        ),
    }


def build_macos_auth_command_script(
    argv: list[str],
    env_path: str = "",
    banner_lines: list[str] | None = None,
) -> str:
    """生成 macOS Terminal.app 可直接双击/open 启动的一次性官方认证 `.command` 脚本。"""
    quoted_cmd = " ".join(shlex.quote(str(a)) for a in argv)
    lines = [
        "#!/bin/bash",
        'SELF="$0"',
        'trap \'rm -f "$SELF" 2>/dev/null || true\' EXIT',
        "unset ELECTRON_RUN_AS_NODE",
    ]
    if env_path:
        lines.append(f"export PATH={shlex.quote(env_path)}")
    lines.append('echo "Modot CLI Hub — 正在启动官方认证命令…"')
    for bl in (banner_lines or ()):
        lines.append(f"echo {shlex.quote(str(bl))}")
    if banner_lines:
        lines.append('echo ""')
    lines.extend([
        f"{quoted_cmd}",
        "RC=$?",
        'echo ""',
        'echo "官方认证命令已结束（退出码 $RC），可关闭此窗口回到 Modot。"',
        'if [ -t 0 ]; then read -r -p "按回车键关闭窗口… " _ || true; fi',
    ])
    return "\n".join(lines) + "\n"


def launch_posix_official_auth(
    eid: str,
    action: str,
    argv: list[str],
    auth_env: dict[str, str],
    banner_lines: list[str] | None = None,
    *,
    is_macos: bool | None = None,
    script_builder: Callable[..., str] | None = None,
) -> None:
    """在 macOS Terminal.app 或 Linux 桌面终端中拉起官方认证命令。"""
    mac = (sys.platform == "darwin") if is_macos is None else bool(is_macos)
    if mac:
        builder = script_builder or build_macos_auth_command_script
        script_path = Path(tempfile.gettempdir()) / f"modot-auth-{eid}-{action}-{uuid.uuid4().hex[:8]}.command"
        script_path.write_text(
            builder(
                argv,
                env_path=str(auth_env.get("PATH") or ""),
                banner_lines=banner_lines,
            ),
            encoding="utf-8",
            newline="\n",
        )
        os.chmod(script_path, 0o700)
        subprocess.Popen(["/usr/bin/open", "-a", "Terminal", str(script_path)], env=auth_env)
        return
    quoted_cmd = " ".join(shlex.quote(str(a)) for a in argv)
    prefix_sh = "".join(f"echo {shlex.quote(ln)}; " for ln in (banner_lines or ()))
    shell_cmd = f'{prefix_sh}{quoted_cmd}; echo ""; echo "官方认证命令已结束，按回车关闭此窗口。"; read _'
    launched = False
    for term, term_args in (
        ("x-terminal-emulator", ["-e", "sh", "-lc", shell_cmd]),
        ("gnome-terminal", ["--", "sh", "-lc", shell_cmd]),
        ("konsole", ["-e", "sh", "-lc", shell_cmd]),
        ("xfce4-terminal", ["-e", f"sh -lc {shlex.quote(shell_cmd)}"]),
        ("xterm", ["-e", "sh", "-lc", shell_cmd]),
    ):
        term_exe = shutil.which(term)
        if term_exe:
            subprocess.Popen([term_exe, *term_args], env=auth_env, start_new_session=True)
            launched = True
            break
    if not launched:
        subprocess.Popen(argv, env=auth_env, start_new_session=True)


def collect_exe_bin_dirs(
    exe_path: str,
    cur_path: str,
    dir_in_path: Callable[[str, str], bool] | None = None,
) -> list[str]:
    """收集可执行文件词法目录、解引用目录与同级 `bin/`（如 WorkBuddy 私有 Node）。"""
    in_path = dir_in_path or _default_dir_in_path
    dirs: list[str] = []
    if not exe_path:
        return dirs
    exe_p = Path(exe_path)
    lexical_parent = os.path.dirname(os.path.abspath(exe_path))
    if lexical_parent and not in_path(lexical_parent, cur_path):
        dirs.append(lexical_parent)
    try:
        resolved_parent = str(exe_p.resolve().parent)
        if resolved_parent and resolved_parent != lexical_parent and not in_path(resolved_parent, cur_path):
            dirs.append(resolved_parent)
    except OSError:
        pass
    try:
        sib_bin = Path(lexical_parent) / "bin"
        if sib_bin.is_dir() and str(sib_bin) not in dirs:
            dirs.append(str(sib_bin))
    except OSError:
        pass
    return dirs


__all__ = [
    "_MODOT_RC_BEGIN",
    "_MODOT_RC_END",
    "_POSIX_CANDIDATE_SPECS",
    "build_macos_auth_command_script",
    "collect_exe_bin_dirs",
    "configure_posix_user_path",
    "launch_posix_official_auth",
    "merge_path_strings",
    "posix_candidate_executables",
    "posix_effective_path",
    "posix_extra_bin_dirs",
    "posix_login_shell_path",
    "posix_shell_rc_path",
    "read_managed_posix_rc_dirs",
    "which_posix",
]
