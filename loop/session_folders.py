"""Unified nested ASCII session folders, worktree binding, asset/transcript sync, and safe location resolution."""

# 主要引用方包括 `managed_checkouts.py`、`conversation_worktrees.py`、`checkout_reclaim.py`、
# `project_workroom.py`、`archived_conversations.py` 和 `local_storage.py`。

from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import time
from uuid import uuid4

from . import projects, work_folders, workbench as W
from .local_storage import is_link
from .windows_paths import io_path, resolve_path


ORDINARY_DIR = "_ordinary"
_WIN_RESERVED = frozenset({
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
})
_ASCII_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,47}$")
_WT_DIR_RE = re.compile(r"^wt-[a-f0-9]{8,24}$")
_LEGACY_WT_RE = re.compile(r"^chat-[a-f0-9]{24}$")
_SAFE_FILENAME_BAD = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


def sessions_root():
    """Return `<work-root>/sessions` lazily without creating it on disk."""
    base = Path(work_folders.settings()["path"]).resolve()
    root = (base / "sessions").resolve()
    if root != base / "sessions":
        raise W.Problem("workspace_moved", "会话总目录已重定向", 409)
    return root


def legacy_checkout_root():
    """Return the pre-nested legacy worktree directory for backward compatibility."""
    data = W.P.data_root().resolve()
    return data.with_name(data.name + "-conversation-worktrees")


def _slug_from_text(value):
    if not isinstance(value, str):
        return ""
    # Retain only pure ASCII letters/digits/._- so toolchains (CMake/MSVC/Python/Node) never hit locale path bugs.
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("._-")
    cleaned = re.sub(r"-{2,}", "-", cleaned)[:32].rstrip("._-")
    if not cleaned:
        return ""
    stem = cleaned.split(".", 1)[0].casefold()
    if stem in _WIN_RESERVED or cleaned.casefold() in (ORDINARY_DIR, ".", ".."):
        return ""
    return cleaned


def _project_source_path(project):
    if not isinstance(project, dict):
        return ""
    resources = project.get("resources") or {}
    folder_id = project.get("folderResourceId")
    if folder_id and isinstance(resources.get(folder_id), dict):
        path = resources[folder_id].get("path")
        if isinstance(path, str) and path:
            return path
    for res in resources.values():
        if isinstance(res, dict) and res.get("kind") == "code" and res.get("path"):
            return str(res["path"])
    return ""


def project_slug(project, existing_projects=None):
    """Derive a stable, pure-ASCII, collision-free folder name for a project under `sessions/`."""
    saved = project.get("sessionDirName") if isinstance(project, dict) else None
    if isinstance(saved, str) and _ASCII_SEGMENT.fullmatch(saved) and saved.casefold() != ORDINARY_DIR:
        return saved
    pid = str((project or {}).get("id") or "")
    short = re.sub(r"[^a-f0-9]", "", pid.casefold())[:8] or uuid4().hex[:8]
    candidate = _slug_from_text((project or {}).get("name", ""))
    if not candidate:
        source = _project_source_path(project)
        if source:
            candidate = _slug_from_text(Path(source).name)
    if not candidate:
        candidate = f"proj-{short}"
    taken = set()
    if isinstance(existing_projects, dict):
        for other_id, other in existing_projects.items():
            if other_id == pid or not isinstance(other, dict):
                continue
            other_slug = other.get("sessionDirName")
            if isinstance(other_slug, str) and other_slug:
                taken.add(other_slug.casefold())
    if candidate.casefold() in taken:
        candidate = f"{candidate[:25].rstrip('._-')}-{short[:6]}"
    return candidate


def ensure_project_slug(project_id):
    """Persist and return the project's pure-ASCII folder slug."""
    data = W.registry()
    proj = (data.get("projects") or {}).get(project_id)
    if not isinstance(proj, dict):
        return f"proj-{re.sub(r'[^a-f0-9]', '', str(project_id).casefold())[:8] or 'unknown'}"
    existing = proj.get("sessionDirName")
    if isinstance(existing, str) and _ASCII_SEGMENT.fullmatch(existing) and existing.casefold() != ORDINARY_DIR:
        return existing
    slug = project_slug(proj, data.get("projects"))

    def save(reg):
        target = (reg.get("projects") or {}).get(project_id)
        if not isinstance(target, dict):
            return slug
        current = target.get("sessionDirName")
        if isinstance(current, str) and _ASCII_SEGMENT.fullmatch(current) and current.casefold() != ORDINARY_DIR:
            return current
        chosen = project_slug(target, reg.get("projects"))
        target["sessionDirName"] = chosen
        return chosen

    return W.change_registry(save)


def conversation_dir_name(thread_id):
    """Pure-ASCII, chronologically sortable folder name for a conversation."""
    raw = str(thread_id or "").strip()
    if raw.startswith("app-"):
        raw = "chat-" + raw[4:]
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", raw).strip("._-")[:36].rstrip("._-")
    if not cleaned:
        cleaned = "chat-" + W.digest(str(thread_id).encode())[:12]
    elif not cleaned.startswith("chat-"):
        cleaned = "chat-" + cleaned[:30]
    stem = cleaned.split(".", 1)[0].casefold()
    if stem in _WIN_RESERVED:
        cleaned = "chat-" + W.digest(str(thread_id).encode())[:12]
    return cleaned


def _valid_persisted_dir(raw):
    if not isinstance(raw, str) or not raw:
        return None
    path = Path(raw)
    if not path.is_absolute():
        return None
    try:
        resolved = resolve_path(path)
        if resolved != path:
            return None
        if io_path(path).exists():
            info = io_path(path).lstat()
            if is_link(info) or not stat.S_ISDIR(info.st_mode):
                return None
    except OSError:
        return None
    return path


def project_sessions_dir(project_id, *, base=None, create=False):
    root = Path(base) if base is not None else sessions_root()
    slug = ensure_project_slug(project_id) if project_id else ORDINARY_DIR
    target = root / slug
    if create:
        target.mkdir(parents=True, exist_ok=True)
    return target


def conversation_dir(thread_id, *, project_id=None, base=None, create=False, folder_name=None):
    """Resolve (and optionally create + persist) a conversation's nested folder."""
    data = W.registry()
    thread = (data.get("threads") or {}).get(thread_id) if thread_id else None
    if base is None and isinstance(thread, dict):
        saved = _valid_persisted_dir(thread.get("sessionDir"))
        if saved is not None:
            if create:
                saved.mkdir(parents=True, exist_ok=True)
            return saved
        if project_id is None:
            project_id = thread.get("projectId")
    parent = project_sessions_dir(project_id, base=base, create=create)
    leaf = folder_name or (conversation_dir_name(thread_id) if thread_id else f"chat-{uuid4().hex[:12]}")
    target = parent / leaf
    if create:
        target.mkdir(parents=True, exist_ok=True)
        if base is None and thread_id and isinstance(thread, dict):
            def persist(reg):
                row = (reg.get("threads") or {}).get(thread_id)
                if isinstance(row, dict) and not row.get("sessionDir"):
                    row["sessionDir"] = str(target)
            W.change_registry(persist)
    return target


def worktrees_dir(thread_id, project_id, *, base=None, create=False, session_dir=None):
    if session_dir is not None:
        root = Path(session_dir)
    else:
        root = conversation_dir(thread_id, project_id=project_id, base=base, create=create)
    target = root / "worktrees"
    if create:
        target.mkdir(parents=True, exist_ok=True)
    return target


def allocate_worktree_path(thread_id, project_id, *, base=None, session_dir=None):
    """Allocate `<session_dir>/worktrees/wt-<8hex>` and matching branch name."""
    key = uuid4().hex[:24]
    if session_dir is not None:
        sdir = Path(session_dir)
        wdir = sdir / "worktrees"
        wdir.mkdir(parents=True, exist_ok=True)
    elif thread_id:
        sdir = conversation_dir(thread_id, project_id=project_id, base=base, create=True)
        wdir = sdir / "worktrees"
        wdir.mkdir(parents=True, exist_ok=True)
    else:
        # Pre-allocated child session folder (e.g. during fork before child thread id exists).
        parent = project_sessions_dir(project_id, base=base, create=True)
        sdir = parent / f"chat-{time.strftime('%Y%m%d-%H%M%S')}-{key[:6]}"
        wdir = sdir / "worktrees"
        wdir.mkdir(parents=True, exist_ok=True)
    destination = wdir / f"wt-{key[:8]}"
    branch = f"agent/chat-{key}"
    return destination, branch, sdir


def is_managed_worktree_path(path, *, checkout_base=None, thread=None):
    """Accept both legacy flat worktrees and new nested `<session>/worktrees/wt-*` paths."""
    p = Path(path)
    try:
        if resolve_path(p) != p:
            return False
    except OSError:
        return False
    # 1. Legacy `<data>-conversation-worktrees/chat-<24hex>`
    legacy = legacy_checkout_root()
    if p.parent == legacy and _LEGACY_WT_RE.fullmatch(p.name):
        return True
    # 2. Legacy patched checkout_base flat path (defensive compatibility)
    if checkout_base is not None and p.parent == Path(checkout_base) and _LEGACY_WT_RE.fullmatch(p.name):
        return True
    # 3. New nested `<sessions>/<project>/<chat>/worktrees/wt-<8..24hex>`
    if p.parent.name != "worktrees" or not _WT_DIR_RE.fullmatch(p.name):
        return False
    session_parent = p.parent.parent
    if isinstance(thread, dict) and thread.get("sessionDir"):
        saved = _valid_persisted_dir(thread.get("sessionDir"))
        if saved is not None and session_parent == saved:
            return True
    candidates = []
    if checkout_base is not None:
        candidates.append(Path(checkout_base))
    try:
        candidates.append(sessions_root())
    except W.Problem:
        pass
    for root in candidates:
        try:
            rel = p.relative_to(root)
        except ValueError:
            continue
        # Expected: <project-slug>/<chat-dir>/worktrees/wt-xxxx
        if len(rel.parts) == 4 and rel.parts[2] == "worktrees":
            return True
    return False


def prune_empty_worktree_ancestors(worktree_path, stop_at=None):
    """Remove empty `worktrees/` (and empty uncommitted session/project dirs) stopping before `stop_at`."""
    p = Path(worktree_path)
    stop = Path(stop_at).resolve() if stop_at is not None else None
    cur = p.parent
    for _ in range(3):
        if stop is not None and cur.resolve() == stop:
            break
        try:
            if cur.is_dir() and not any(cur.iterdir()):
                cur.rmdir()
                cur = cur.parent
            else:
                break
        except OSError:
            break


def _safe_file_name(name, fallback="file"):
    cleaned = _SAFE_FILENAME_BAD.sub("_", str(name or "").strip()).strip(". ")
    if not cleaned:
        cleaned = fallback
    stem = cleaned.split(".", 1)[0].casefold()
    if stem in _WIN_RESERVED:
        cleaned = "_" + cleaned
    return cleaned[:100]


def _format_ts(ts):
    if not isinstance(ts, (int, float)) or ts <= 0:
        return "-"
    try:
        return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
    except (OSError, ValueError, OverflowError):
        return "-"


def _atomic_write_text(path, text):
    """Write UTF-8 text atomically only when content actually changed."""
    data = text.encode("utf-8")
    try:
        if path.is_file() and path.read_bytes() == data:
            return False
    except OSError:
        pass
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid4().hex[:8]}.tmp")
    try:
        tmp.write_bytes(data)
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
    return True


def refresh_indexes(base=None, *, project_id=None):
    """Write human-readable `_INDEX.md` manifests inside `sessions/` and project folders."""
    try:
        root = Path(base) if base is not None else sessions_root()
        if not root.exists():
            return
        reg = W.registry()
        all_projects = {
            pid: p for pid, p in (reg.get("projects") or {}).items()
            if isinstance(p, dict) and p.get("kind") != "subtask"
        }
        all_threads = {
            tid: t for tid, t in (reg.get("threads") or {}).items()
            if isinstance(t, dict) and not t.get("subtaskOf")
        }

        # 1. Top-level `<sessions>/_INDEX.md` mapping every ASCII folder to project display name & source path.
        lines = [
            "# Modot 会话与工作树目录索引",
            "",
            "本目录采用纯 ASCII 路径以保证 Git / 编译工具链稳定运行；下表对应每个文件夹的实际项目名与源码路径。",
            "",
            "| 目录名 | 项目名称 | 项目源码路径 | 状态 |",
            "| --- | --- | --- | --- |",
        ]
        proj_entries = []
        for pid, proj in sorted(all_projects.items(), key=lambda kv: (kv[1].get("name") or "").casefold()):
            slug = project_slug(proj, all_projects)
            pdir = root / slug
            has_dir = pdir.is_dir()
            if has_dir or proj.get("sessionDirName"):
                src = _project_source_path(proj) or "-"
                status = "已移除" if proj.get("removed") else "活跃"
                name = str(proj.get("name") or slug).replace("|", "\\|")
                src_esc = src.replace("|", "\\|")
                lines.append(f"| `{slug}` | {name} | `{src_esc}` | {status} |")
                proj_entries.append((pid, proj, slug, pdir))
        ordinary_dir = root / ORDINARY_DIR
        if ordinary_dir.is_dir():
            lines.append(f"| `{ORDINARY_DIR}` | 普通会话（无归属项目） | - | 活跃 |")
        lines.append("")
        _atomic_write_text(root / "_INDEX.md", "\n".join(lines))

        # 2. Per-project `_INDEX.md` mapping every `chat-*` folder to its Chinese title, worktrees & assets.
        targets = [e for e in proj_entries if project_id is None or e[0] == project_id]
        for pid, proj, slug, pdir in targets:
            if not pdir.is_dir():
                continue
            src = _project_source_path(proj) or "-"
            plines = [
                f"# 项目：{proj.get('name') or slug}",
                "",
                f"- **目录名**：`{slug}`",
                f"- **源码路径**：`{src}`",
                f"- **项目编号**：`{pid}`",
                "",
                "| 会话文件夹 | 会话标题 | 创建时间 | 工作树 | 产物 | 状态 |",
                "| --- | --- | --- | --- | --- | --- |",
            ]
            rows = [t for t in all_threads.values() if t.get("projectId") == pid]
            rows.sort(key=lambda t: t.get("created") or 0, reverse=True)
            for t in rows:
                tdir_raw = t.get("sessionDir")
                tdir = Path(tdir_raw) if isinstance(tdir_raw, str) and tdir_raw else (pdir / conversation_dir_name(t["id"]))
                if not tdir.is_dir() and not tdir_raw:
                    continue
                rel_name = tdir.name if tdir.parent == pdir else str(tdir)
                title = str(t.get("title") or "新对话").replace("|", "\\|").replace("\n", " ")[:80]
                wts = list(projects.checkout_bindings(t))
                wt_label = f"{len(wts)} 个" if wts else "-"
                art_count = len(t.get("artifacts") or {})
                art_label = f"{art_count} 项" if art_count else "-"
                st = "已归档" if t.get("archived") else "活跃"
                plines.append(f"| `{rel_name}` | {title} | {_format_ts(t.get('created'))} | {wt_label} | {art_label} | {st} |")
            plines.append("")
            _atomic_write_text(pdir / "_INDEX.md", "\n".join(plines))

        # 3. Ordinary sessions index if directory exists.
        if project_id is None and ordinary_dir.is_dir():
            olines = [
                "# 普通会话目录索引",
                "",
                "| 会话文件夹 | 会话标题 | 创建时间 | 产物 | 状态 |",
                "| --- | --- | --- | --- | --- |",
            ]
            orows = [t for t in all_threads.values() if not t.get("projectId")]
            orows.sort(key=lambda t: t.get("created") or 0, reverse=True)
            for t in orows:
                tdir_raw = t.get("sessionDir")
                tdir = Path(tdir_raw) if isinstance(tdir_raw, str) and tdir_raw else (ordinary_dir / conversation_dir_name(t["id"]))
                if not tdir.is_dir() and not tdir_raw:
                    continue
                rel_name = tdir.name if tdir.parent == ordinary_dir else str(tdir)
                title = str(t.get("title") or "新对话").replace("|", "\\|").replace("\n", " ")[:80]
                art_count = len(t.get("artifacts") or {})
                art_label = f"{art_count} 项" if art_count else "-"
                st = "已归档" if t.get("archived") else "活跃"
                olines.append(f"| `{rel_name}` | {title} | {_format_ts(t.get('created'))} | {art_label} | {st} |")
            olines.append("")
            _atomic_write_text(ordinary_dir / "_INDEX.md", "\n".join(olines))
    except Exception:
        pass


def _copy_if_different(src, dest):
    try:
        sstat = io_path(src).stat()
        if io_path(dest).is_file():
            dstat = io_path(dest).stat()
            if dstat.st_size == sstat.st_size and int(dstat.st_mtime) >= int(sstat.st_mtime):
                return
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(f".{dest.name}.{uuid4().hex[:8]}.tmp")
        try:
            shutil.copy2(io_path(src), io_path(tmp))
            os.replace(io_path(tmp), io_path(dest))
        finally:
            try:
                io_path(tmp).unlink(missing_ok=True)
            except OSError:
                pass
    except OSError:
        pass


def _sync_artifact_files(thread_id, thread, assets_dir, *, write=True):
    """Mirror the latest ready version of each readable artifact and return `{artifact_id: dest_path}`."""
    artifacts_map = thread.get("artifacts") or {}
    used_names = set()
    mirrored = {}
    for aid, item in artifacts_map.items():
        if not isinstance(item, dict) or item.get("permission") != "read":
            continue
        versions = [v for v in (item.get("versions") or []) if isinstance(v, dict) and v.get("state") == "ready"]
        if not versions:
            continue
        latest = versions[-1]
        ext = str(latest.get("extension") or "")
        vid = str(latest.get("id") or "")
        if not vid or len(aid) != 32 or len(vid) != 32:
            continue
        src = W.home() / "artifacts" / thread_id / aid / (vid + ext)
        if not io_path(src).is_file():
            continue
        base_name = _safe_file_name(latest.get("title") or item.get("title") or "artifact", fallback="artifact")
        fname = base_name if (ext and base_name.lower().endswith(ext.lower())) else (base_name + ext)
        if fname.casefold() in used_names:
            stem = fname[:-len(ext)] if ext and fname.lower().endswith(ext.lower()) else fname
            fname = f"{stem}-{aid[:6]}{ext}"
        used_names.add(fname.casefold())
        dest = assets_dir / fname
        if write:
            assets_dir.mkdir(parents=True, exist_ok=True)
            _copy_if_different(src, dest)
        mirrored[aid] = dest
    return mirrored


def sync_conversation_assets(thread_id, session_dir=None):
    """Mirror ready artifacts and uploaded attachment copies into `<session_dir>/assets/`."""
    reg = W.registry()
    thread = (reg.get("threads") or {}).get(thread_id)
    if not isinstance(thread, dict):
        return None
    sdir = Path(session_dir) if session_dir is not None else conversation_dir(thread_id, create=True)
    assets_dir = sdir / "assets"

    # 1. Mirror latest ready version of each conversation artifact.
    _sync_artifact_files(thread_id, thread, assets_dir)

    # 2. Mirror uploaded attachment copies (stored under `workbench/attachments/<thread_id>/`).
    attachments_src = W.home() / "attachments" / thread_id
    if io_path(attachments_src).is_dir():
        att_meta = thread.get("attachments") or {}
        att_out = assets_dir / "attachments"
        used_att = set()
        for rid, item in att_meta.items():
            if not isinstance(item, dict):
                continue
            stored = item.get("stored") or item.get("path")
            if not isinstance(stored, str) or not stored:
                continue
            src = Path(stored)
            if not src.is_absolute():
                src = attachments_src / stored
            try:
                if not resolve_path(src).is_relative_to(resolve_path(attachments_src)) or not io_path(src).is_file():
                    continue
            except OSError:
                continue
            orig_name = _safe_file_name(item.get("name") or src.name, fallback=src.name)
            if orig_name.casefold() in used_att:
                orig_name = f"{Path(orig_name).stem}-{str(rid)[:6]}{Path(orig_name).suffix}"
            used_att.add(orig_name.casefold())
            att_out.mkdir(parents=True, exist_ok=True)
            _copy_if_different(src, att_out / orig_name)

    return assets_dir


def sync_conversation_transcript(thread_id, session_dir=None):
    """Render a clean redacted `transcript.md` inside `<session_dir>/` using `conversation_record.Dialogue`."""
    from . import conversation_record

    reg = W.registry()
    thread = (reg.get("threads") or {}).get(thread_id)
    if not isinstance(thread, dict):
        return None
    sdir = Path(session_dir) if session_dir is not None else conversation_dir(thread_id, create=True)
    proj = (reg.get("projects") or {}).get(thread.get("projectId")) if thread.get("projectId") else None
    title = str(thread.get("title") or "新对话").strip()
    proj_name = str(proj.get("name")) if isinstance(proj, dict) and proj.get("name") else "普通会话（无归属项目）"
    proj_src = _project_source_path(proj) if isinstance(proj, dict) else ""

    header = [
        f"# {title}",
        "",
        f"- **项目**：{proj_name}" + (f" (`{proj_src}`)" if proj_src else ""),
        f"- **会话编号**：`{thread_id}`",
        f"- **创建时间**：{_format_ts(thread.get('created'))}",
        f"- **同步时间**：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "",
        "---",
        "",
    ]

    run_dir = resolve_path(W.P.data_root()) / "runs" / thread_id
    events_path = run_dir / "events.jsonl"
    body = "（暂无对话正文）\n"
    if io_path(events_path).is_file():
        dialogue = conversation_record.Dialogue()
        try:
            with io_path(events_path).open("r", encoding="utf-8", errors="replace") as stream:
                for line in stream:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(row, dict):
                        dialogue.add(row)
            for scope in list(dialogue.streams):
                dialogue.close(scope)
            raw, _ = dialogue.markdown(thread_id)
            if raw:
                rendered = raw.decode("utf-8", errors="replace")
                # Strip the generic top heading from Dialogue.markdown since our header already provides the title.
                rendered = re.sub(r"^# 会话记录\s*\n+(?:<!-- Modot record [^>]+ -->\s*\n+)?", "", rendered)
                if rendered.strip():
                    body = rendered.strip() + "\n"
        except OSError:
            pass

    target = sdir / "transcript.md"
    _atomic_write_text(target, "\n".join(header) + body)
    return target


def _thread_worktrees(thread):
    items = []
    seen = set()
    for origin, binding in projects.checkout_bindings(thread):
        path = binding.get("path")
        if not path or path in seen:
            continue
        seen.add(path)
        items.append({
            "id": binding.get("id") or "",
            "origin": origin,
            "name": binding.get("name") or "独立工作树",
            "branch": binding.get("branch") or "",
            "path": path,
            "active": bool(binding.get("active")),
            "exists": io_path(Path(path)).is_dir(),
        })
    items.sort(key=lambda item: (not item["active"], item["name"]))
    return items


def project_locations(project_id):
    data = W.registry()
    proj = (data.get("projects") or {}).get(project_id)
    if not isinstance(proj, dict) or proj.get("kind") == "subtask":
        raise W.Problem("not_found", "项目不存在", 404)
    src = _project_source_path(proj)
    sess = project_sessions_dir(project_id, create=False)
    return {
        "projectId": project_id,
        "name": proj.get("name") or "",
        "sourcePath": src or None,
        "sourceExists": bool(src and io_path(Path(src)).is_dir()),
        "sessionsPath": str(sess),
        "sessionsExists": io_path(sess).is_dir(),
    }


def conversation_locations(thread_id):
    data = W.registry()
    thread = (data.get("threads") or {}).get(thread_id)
    if not isinstance(thread, dict):
        raise W.Problem("not_found", "对话不存在", 404)
    sdir = conversation_dir(thread_id, project_id=thread.get("projectId"), create=False)
    work_res = thread.get("workResource") or {}
    work_path = work_res.get("path") if isinstance(work_res, dict) else None
    worktrees = _thread_worktrees(thread)
    run_dir = resolve_path(W.P.data_root()) / "runs" / thread_id
    artifacts_count = sum(
        1 for a in (thread.get("artifacts") or {}).values()
        if isinstance(a, dict) and a.get("permission") == "read"
        and any(v.get("state") == "ready" for v in (a.get("versions") or []) if isinstance(v, dict))
    )
    attachments_count = len(thread.get("attachments") or {})
    assets_dir = sdir / "assets"
    return {
        "conversationId": thread_id,
        "projectId": thread.get("projectId"),
        "sessionFolder": str(sdir),
        "sessionFolderExists": io_path(sdir).is_dir(),
        "workFolder": work_path,
        "workFolderExists": bool(work_path and io_path(Path(work_path)).is_dir()),
        "assetsPath": str(assets_dir),
        "assetsExists": io_path(assets_dir).is_dir(),
        "artifactCount": artifacts_count,
        "attachmentCount": attachments_count,
        "hasAssets": bool(artifacts_count or attachments_count or io_path(assets_dir).is_dir()),
        "transcriptPath": str(sdir / "transcript.md"),
        "worktrees": worktrees,
        "diagnosticsPath": str(run_dir),
        "diagnosticsExists": io_path(run_dir).is_dir(),
    }


_GLOBAL_TARGETS = {"work-root", "projects-root", "sessions-root", "conversations-root", "data-root"}
_PROJECT_TARGETS = {"project-source", "project-sessions"}
_CONVERSATION_TARGETS = {
    "conversation-folder",
    "conversation-work-folder",
    "conversation-worktree",
    "conversation-assets",
    "conversation-artifact",
    "conversation-transcript",
    "conversation-diagnostics",
}


def resolve_location(body):
    """Validate ownership and return a canonical local path for Electron to reveal/open."""
    if not isinstance(body, dict):
        raise W.Problem("invalid_location", "请指定要定位的目录类型")
    target = body.get("target")
    allowed = _GLOBAL_TARGETS | _PROJECT_TARGETS | _CONVERSATION_TARGETS
    if target not in allowed:
        raise W.Problem("invalid_location", "未知目录定位类型")
    extra = set(body) - {"target", "projectId", "conversationId", "worktreeId", "artifactId", "prepare", "_request_id"}
    if extra:
        raise W.Problem("invalid_location", "目录定位参数无效")
    prepare = body.get("prepare", True) is not False

    if target in _GLOBAL_TARGETS:
        cfg = work_folders.settings()
        mapping = {
            "work-root": (Path(cfg["path"]), "工作总目录", True),
            "projects-root": (Path(cfg["projects"]), "项目源码目录", True),
            "sessions-root": (Path(cfg["sessions"]), "会话与工作树目录", True),
            "conversations-root": (Path(cfg["conversations"]), "独立会话工作目录", True),
            "data-root": (Path(cfg["dataPath"]), "应用数据与诊断目录", False),
        }
        path, label, can_create = mapping[target]
        if can_create and prepare:
            path.mkdir(parents=True, exist_ok=True)
            if target == "sessions-root":
                refresh_indexes()
        if not io_path(path).is_dir():
            raise W.Problem("location_missing", f"{label}尚未创建或已不存在", 404)
        resolved = resolve_path(path)
        return {"ok": True, "path": str(resolved), "mode": "open", "label": label}

    if target in _PROJECT_TARGETS:
        pid = body.get("projectId")
        if not isinstance(pid, str) or not pid:
            raise W.Problem("invalid_location", "缺少项目编号")
        info = project_locations(pid)
        if target == "project-source":
            if not info["sourcePath"] or not info["sourceExists"]:
                raise W.Problem("location_missing", "该项目未绑定本地文件夹或文件夹已移动", 404)
            resolved = resolve_path(Path(info["sourcePath"]))
            return {"ok": True, "path": str(resolved), "mode": "open", "label": "项目文件夹"}
        pdir = project_sessions_dir(pid, create=prepare)
        if prepare:
            refresh_indexes(project_id=pid)
        if not io_path(pdir).is_dir():
            raise W.Problem("location_missing", "项目会话目录尚未创建", 404)
        return {"ok": True, "path": str(resolve_path(pdir)), "mode": "open", "label": "项目会话目录"}

    cid = body.get("conversationId")
    if not isinstance(cid, str) or not cid:
        raise W.Problem("invalid_location", "缺少会话编号")
    info = conversation_locations(cid)

    if target == "conversation-work-folder":
        if not info["workFolder"] or not info["workFolderExists"]:
            raise W.Problem("location_missing", "该会话尚未创建独立工作文件夹", 404)
        return {"ok": True, "path": str(resolve_path(Path(info["workFolder"]))), "mode": "open", "label": "会话工作文件夹"}

    if target == "conversation-worktree":
        wt_id = body.get("worktreeId")
        chosen = None
        if isinstance(wt_id, str) and wt_id:
            chosen = next((w for w in info["worktrees"] if w["id"] == wt_id), None)
        else:
            chosen = next((w for w in info["worktrees"] if w["exists"]), None)
        if not chosen or not chosen["exists"]:
            raise W.Problem("location_missing", "该会话当前没有可用的 Git 工作树", 404)
        return {"ok": True, "path": str(resolve_path(Path(chosen["path"]))), "mode": "open", "label": "会话工作树"}

    if target == "conversation-diagnostics":
        rdir = Path(info["diagnosticsPath"])
        if not io_path(rdir).is_dir():
            raise W.Problem("location_missing", "该会话尚未产生运行日志目录", 404)
        return {"ok": True, "path": str(resolve_path(rdir)), "mode": "open", "label": "底层运行日志目录"}

    # `conversation-folder`, `conversation-assets`, `conversation-transcript`:
    # Lazily prepare the nested folder and sync readable transcript + mirrored assets!
    sdir = conversation_dir(cid, project_id=info["projectId"], create=prepare)
    if prepare:
        sync_conversation_assets(cid, sdir)
        sync_conversation_transcript(cid, sdir)
        refresh_indexes(project_id=info["projectId"])
    if target == "conversation-folder":
        if not io_path(sdir).is_dir():
            raise W.Problem("location_missing", "会话文件夹尚未创建", 404)
        return {"ok": True, "path": str(resolve_path(sdir)), "mode": "open", "label": "会话文件夹"}
    if target == "conversation-artifact":
        aid = body.get("artifactId")
        if not isinstance(aid, str) or not aid:
            raise W.Problem("invalid_location", "缺少产物编号")
        reg = W.registry()
        thread = (reg.get("threads") or {}).get(cid)
        mirrored = _sync_artifact_files(cid, thread, sdir / "assets", write=False) if isinstance(thread, dict) else {}
        dest = mirrored.get(aid)
        if dest is None or not io_path(dest).is_file():
            raise W.Problem("location_missing", "该产物不存在或已不可读取", 404)
        return {"ok": True, "path": str(resolve_path(dest)), "mode": "reveal", "label": "会话产物"}
    if target == "conversation-assets":
        adir = sdir / "assets"
        if prepare:
            adir.mkdir(parents=True, exist_ok=True)
        if not io_path(adir).is_dir():
            raise W.Problem("location_missing", "该会话暂无产物或附件目录", 404)
        return {"ok": True, "path": str(resolve_path(adir)), "mode": "open", "label": "会话产物与附件"}
    tfile = sdir / "transcript.md"
    if not io_path(tfile).is_file():
        raise W.Problem("location_missing", "会话记录尚未生成", 404)
    return {"ok": True, "path": str(resolve_path(tfile)), "mode": "reveal", "label": "会话记录"}


def owned_session_dir_for_cleanup(thread):
    """Return a conversation's persisted `sessionDir` only when strictly owned under `sessions/`."""
    if not isinstance(thread, dict):
        return None
    raw = thread.get("sessionDir")
    path = _valid_persisted_dir(raw)
    if path is None:
        return None
    try:
        root = sessions_root()
        rel = path.relative_to(root)
    except (ValueError, W.Problem):
        return None
    # Strictly `<sessions>/<project-slug>/<chat-dir>` (never delete sessions root or project dir here!).
    if len(rel.parts) != 2:
        return None
    return path
