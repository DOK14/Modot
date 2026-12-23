"""Atlas project and annotation sharing across local host processes."""

from pathlib import Path
from hashlib import sha256
import json
import os
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory, gettempdir
from time import monotonic, sleep
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "atlas-core"))

from atlas_core.annotations import AnnotationStore
from atlas_core.boundaries import BoundaryError
from atlas_core.engine import ATLAS_GRAPH_VERSION, AtlasEngine, ScanLimits, cache_io_path
from atlas_core.graph import build_graph
from atlas_core.shared_projects import SharedProjects, read_lock, shared_cache_root


class SharedProjectsTests(unittest.TestCase):
    def setUp(self):
        # 清理器需要能删除超长文件，被测接口仍传入普通路径。
        parent = Path(gettempdir())
        scratch = self.enterContext(TemporaryDirectory(prefix="atlas-shared-projects-", dir=cache_io_path(parent)))
        self.temp = parent / Path(scratch).name
        self.root = self.temp / "项目"
        self.root.mkdir()
        (self.root / ".git").mkdir()
        self.cache = self.temp / "shared"
        self.store = SharedProjects(self.cache)

    def graph(self, root, source, *, white=""):
        engine = AtlasEngine(root, self.cache, ScanLimits(8192, 30))
        before = engine.snapshot_sources({})
        after = engine.snapshot_sources({"main.py": source.encode()})
        annotations = AnnotationStore(root, self.cache)
        if white:
            annotations.apply(
                [{"targetType": "file", "target": "main.py", "summary": white}],
                live_files=after.files, live_modules={},
            )
        return build_graph(before, after, annotations=annotations.load(), run_id="native-session")

    def test_batched_symbols_keep_v1_bytes_revision_and_windows_newlines(self):
        graph = self.graph(self.root, "def run(): pass")
        graph["symbols"]["nodes"] = [dict(path="源码/样例.py", id=str(i), text="📍" if i == 512 else "")
                                      for i in range(1025)]
        branch = "试验/主线"
        project = self.store.publish(self.root, graph, host="Modot", branch=branch)
        path = self.cache / project["id"] / "shared-graph-v1.jsonl"
        header, content = path.read_bytes().splitlines()
        saved = self.store.read(project["id"])["graph"]
        self.assertEqual(saved["symbols"], graph["symbols"])
        canonical = json.dumps(saved, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()
        self.assertEqual(content, canonical)
        self.assertEqual(project["revision"], sha256(canonical + b"\n" + branch.encode()).hexdigest())
        path.write_bytes(header + b"\r\n" + content + b"\r\n")
        self.assertEqual(self.store.read(project["id"])["graph"], saved)

    def test_shared_index_locations_survive_multibyte_chunks_and_historical_crlf(self):
        graph = self.graph(self.root, "def run(): pass")
        nodes = graph["symbols"]["nodes"] = [
            {"id": str(i), "path": "源码/入口.py", "doc": '表情📍\n},{"' * 32,
             "effects": [{"name": "嵌套字段", "tags": ["标注", "📍"]}]}
            for i in range(1025)
        ]
        project = self.store.publish(self.root, graph, host="Codex", branch="功能/分支")
        path = self.cache / project["id"] / "shared-graph-v1.jsonl"
        header, content = path.read_bytes().splitlines()
        path.write_bytes(header + b"\r\n" + content + b"\r\n")
        rows = [(item, span) for key, item, span in self.store.indexed_rows(project) if key == "nodes"]
        self.assertEqual([item for item, _ in rows], nodes)
        with self.store.open_revision(project["id"], project["revision"]) as handle:
            start = handle.tell()
            for row, (position, size) in rows:
                handle.seek(start + position)
                self.assertEqual(json.loads(handle.read(size)), row)
        path.write_bytes(header + b"\n" + content.replace(b"1024", b"2048") + b"\n")
        self.assertIsNone(self.store.indexed_rows(project))

    def test_default_cache_roots_and_overrides(self):
        local, configured = self.temp / "local", self.temp / "custom"
        with patch.dict(os.environ, {"LOCALAPPDATA": str(local), "MODOT_ATLAS_SHARED_CACHE": ""}):
            self.assertEqual(shared_cache_root(), local / "Modot-Atlas" / "shared-cache")
            with patch.dict(os.environ, {"MODOT_ATLAS_SHARED_CACHE": str(configured)}):
                self.assertEqual(shared_cache_root(), configured)
                self.assertEqual(shared_cache_root(self.cache), self.cache)
        self.assertEqual(self.store.list_projects(), [])
        self.assertFalse(self.cache.exists())

    def _long_cache(self, depth):
        path = self.temp / "长目录"
        while len(str(path)) < depth:
            path /= "深" * min(80, depth - len(str(path)))
        return path

    def test_long_cache_reopens_snapshot_archive_and_only_reads_edits(self):
        # 缓存根和项目目录都能建好，只有正式的 JSON 和 ZIP 文件名超长。
        cache = self._long_cache(150)
        for name in ("first.py", "second.py"):
            (self.root / name).write_bytes(b"def before(): pass\n")

        def open_engine():
            return AtlasEngine(self.root, cache, ScanLimits(8192, 30))

        first = open_engine().scan_worktree()
        reader = open_engine()
        self.assertEqual(reader.load_snapshot(first.revision), first)
        self.assertEqual(reader.load_worktree_snapshot(), first)
        self.assertEqual(reader.scan_worktree(first), first)
        self.assertEqual(reader.files_read, ())
        (self.root / "second.py").write_bytes(b"def after_edit(): pass\n")
        edited = reader.scan_worktree(first)
        self.assertEqual(reader.files_read, ("second.py",))
        self.assertNotEqual(first.revision, edited.revision)
        self.assertEqual(open_engine().load_worktree_snapshot(), edited)

    def test_long_shared_cache_lists_and_opens_existing_project_without_changing_identity(self):
        graph = self.graph(self.root, "def first(): pass\n", white="已有白话")
        entry = self.store.publish(self.root, graph, host="Codex")
        cache = self._long_cache(210)
        # 根本身还很短。把已发布的原始文件搬到这里，以独立验证读取与枚举。
        cache.parent.mkdir(parents=True, exist_ok=True)
        self.cache.rename(cache)
        reopened = SharedProjects(cache)
        self.assertEqual(reopened.cache_root, cache)
        self.assertEqual(reopened.list_projects(), [entry])
        self.assertEqual(reopened.prune_unavailable(), {"removed": 0, "remaining": 1})
        self.assertEqual(reopened.read(entry["id"])["graph"]["symbols"], graph["symbols"])
        self.assertEqual(reopened.read_overview(entry["id"])["graph"]["overview"]["files"][0]["summary"], "已有白话")
        self.assertEqual(AnnotationStore(self.root, cache).load()["files"]["main.py"]["summary"], "已有白话")

    def test_long_cache_publishes_shared_graph_and_inherits_repository_annotations(self):
        root, sibling = self._init_git_worktrees(("other",))
        self.cache = self._long_cache(292)
        graph = self.graph(root, "def live(): pass\n", white="主目录说明")
        entry = SharedProjects(self.cache).publish(root, graph, host="Modot")
        self.assertEqual(entry["id"], self.store.project_id(root))
        self.assertEqual(entry["path"], str(root))
        self.assertEqual(AnnotationStore(sibling, self.cache).load()["files"]["main.py"]["summary"], "主目录说明")
        self.graph(sibling, "def live(): pass\n", white="工作树说明")
        self.assertEqual(AnnotationStore(root, self.cache).load()["files"]["main.py"]["summary"], "主目录说明")
        reopened = SharedProjects(self.cache)
        self.assertEqual(reopened.list_projects(), [entry])
        self.assertEqual(reopened.read_overview(entry["id"])["project"], entry)
        self.assertEqual(reopened.read(entry["id"])["graph"]["symbols"], graph["symbols"])
        self.assertTrue(list(reopened.indexed_rows(entry)))

    def test_long_checkout_keeps_logical_identity_and_is_not_pruned(self):
        root = self._long_cache(309)
        native = cache_io_path(root)
        (native / ".git").mkdir(parents=True)
        (native / "src").mkdir(parents=True)
        (native / "src" / "main.py").write_bytes(b"def live(): pass\n")
        (native / "nested" / ".git").mkdir(parents=True)
        (native / "nested" / "other.py").write_bytes(b"def other(): pass\n")
        engine = AtlasEngine(root, self.cache, ScanLimits(8192, 30))
        snapshot = engine.scan_worktree()
        self.assertEqual(list(snapshot.files), ["src/main.py"])
        self.assertEqual(snapshot.project_root, str(root))
        graph = build_graph(engine.snapshot_sources({}), snapshot, run_id="long-checkout")
        entry = self.store.publish(root, graph, host="Codex")
        expected = sha256(os.path.normcase(str(root)).encode("utf-8")).hexdigest()
        self.assertEqual((entry["id"], entry["path"]), (expected, str(root)))
        self.assertEqual(self.store.project_id(native), expected)
        self.assertEqual(self.store.prune_unavailable(), {"removed": 0, "remaining": 1})
        self.assertEqual(self.store.list_projects(), [entry])
        self.assertEqual(self.store.read_overview(expected)["graph"]["scope"]["projectRoot"], str(root))
        with self.assertRaises(BoundaryError):
            AtlasEngine(root, native / "cache", ScanLimits(8192, 30))

    def test_long_checkout_uses_the_real_git_common_dir_for_white_notes(self):
        # 先在短目录创建真实工作树，再将检出目录移到深层，避免依赖 Git 的进程工作目录上限。
        root, sibling = self._init_git_worktrees(("sibling",))
        deep = self._long_cache(309)
        cache_io_path(deep.parent).mkdir(parents=True, exist_ok=True)
        sibling.rename(cache_io_path(deep))
        self.graph(root, "def live(): pass\n", white="仓库说明")
        notes = AnnotationStore(deep, self.cache)
        self.assertEqual(notes.repo_common_dir, root / ".git")
        self.assertEqual(notes.load()["files"]["main.py"]["summary"], "仓库说明")

    def test_multi_host_publish_current_graph_and_keep_annotation(self):
        first = self.graph(self.root, "def first(): return 1\n", white="Codex 写的文件说明")
        first["runId"] = "one-host-only"
        first["timeline"] = {"batches": [{"id": "one-host-only"}]}
        entry = self.store.publish(self.root, first, host="codex", branch="main")
        self.assertEqual(self.store.metadata(entry["id"]), entry)
        self.assertEqual(self.store.list_projects(), [entry])
        preview = SharedProjects(self.cache).read(entry["id"])
        self.assertEqual(preview["project"], entry)
        self.assertNotIn("runId", preview["graph"])
        self.assertNotIn("runId", preview["graph"]["scope"])
        self.assertNotIn("timeline", preview["graph"])
        self.assertEqual(preview["graph"]["overview"]["files"][0]["summary"], "Codex 写的文件说明")
        self.assertEqual(
            SharedProjects(self.cache).publish(self.root, first, host="antigravity", branch="main"),
            entry,
        )

        next_graph = self.graph(self.root, "def changed(): return 2\n")
        second_entry = SharedProjects(self.cache).publish(self.root, next_graph, host="modot", branch="main")
        self.assertNotEqual(entry["revision"], second_entry["revision"])
        self.assertEqual(second_entry["host"], "modot")
        self.assertEqual(self.store.metadata(entry["id"]), second_entry)
        second = self.store.read(entry["id"])["graph"]
        self.assertTrue(any(node.get("name") == "changed" for node in second["symbols"]["nodes"]))
        self.assertEqual(AnnotationStore(self.root, self.cache).load()["files"]["main.py"]["summary"],
                         "Codex 写的文件说明")

    def test_catalog_still_previews_a_moved_directory(self):
        graph = self.graph(self.root, "def original(): return 1\n")
        entry = self.store.publish(self.root, graph, host="modot")
        self.root.rename(self.temp / "elsewhere")
        changed = self.store.metadata(entry["id"])
        self.assertFalse(changed["available"])
        self.assertEqual(self.store.read(entry["id"])["graph"]["overview"], graph["overview"])
        self.assertIsNone(self.store.read("../shared"))

    def test_pruning_preserves_lock_for_a_preview_already_opening(self):
        source = "def original(): return 1\n"
        (self.root / "main.py").write_text(source, encoding="utf-8")
        graph = {"version": ATLAS_GRAPH_VERSION, "overview": {}, "symbols": {}}
        entry = self.store.publish(self.root, graph, host="modot")
        moved = self.root.rename(self.temp / "elsewhere")
        lock = self.cache / entry["id"] / "shared-graph.lock"
        lock_inode = lock.stat().st_ino

        def prune_before_read_lock(path):
            # Another host prunes after the reader has located the package.
            self.assertEqual(SharedProjects(self.cache).prune_unavailable(), {"removed": 1, "remaining": 0})
            return read_lock(path)

        with patch("atlas_core.shared_projects.read_lock", side_effect=prune_before_read_lock):
            self.assertIsNone(self.store.read(entry["id"]))
        self.assertEqual(lock.stat().st_ino, lock_inode)
        self.assertIsNone(self.store.read(entry["id"]))
        self.assertEqual((moved / "main.py").read_text(encoding="utf-8"), source)

    def test_index_read_releases_a_pruned_snapshot_between_lookup_and_open(self):
        graph = self.graph(self.root, "def run(): pass")
        entry = self.store.publish(self.root, graph, host="Modot")
        self.root.rename(self.temp / "moved")

        def prune_before_read(path):
            self.assertEqual(self.store.prune_unavailable()["removed"], 1)
            return read_lock(path)

        with patch("atlas_core.shared_projects.read_lock", side_effect=prune_before_read):
            self.assertIsNone(self.store.indexed_rows(entry))

    def test_stale_annotation_projection_cannot_replace_a_newer_graph(self):
        source = "def first(): return 1\n"
        notes = AnnotationStore(self.root, self.cache)
        previous_graph = self.graph(self.root, source, white="先前的白话")
        previous_notes, previous_signature = notes.snapshot()
        self.assertEqual(previous_notes["files"]["main.py"]["summary"], "先前的白话")
        old_entry = self.store.publish(
            self.root, previous_graph, host="codex", annotation_signature=previous_signature,
        )
        latest_graph = self.graph(self.root, source, white="另一宿主保存的新白话，应该保留")
        latest_notes, latest_signature = notes.snapshot()
        self.assertNotEqual(previous_signature, latest_signature)
        self.assertEqual(latest_notes["files"]["main.py"]["summary"], "另一宿主保存的新白话，应该保留")
        latest_entry = self.store.publish(
            self.root, latest_graph, host="modot", annotation_signature=latest_signature,
        )
        self.assertNotEqual(old_entry["revision"], latest_entry["revision"])

        self.assertIsNone(self.store.publish(
            self.root, previous_graph, host="codex", annotation_signature=previous_signature,
        ))
        saved = self.store.read(latest_entry["id"])
        self.assertEqual(saved["project"], latest_entry)
        self.assertEqual(saved["graph"]["overview"]["files"][0]["summary"], "另一宿主保存的新白话，应该保留")

    def test_same_repository_two_worktrees_remain_separate(self):
        executable = os.environ.get("HARNESS_GIT") or shutil.which("git")
        if not executable:
            self.skipTest("Git binary unavailable")
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_CONFIG_")}

        def git(*args):
            subprocess.run(
                [executable, "-C", str(self.root), "-c", "user.name=Atlas Tests",
                 "-c", "user.email=atlas-test@example.invalid", "-c", "commit.gpgsign=false",
                 "-c", "core.hooksPath=" + str(self.temp / "empty-hooks"), *args],
                env=env, capture_output=True, check=True,
            )

        git("init", "-q")
        git("commit", "--allow-empty", "-qm", "Test base")
        another = self.temp / "worktrees" / self.root.name
        git("worktree", "add", "--detach", str(another), "HEAD")
        graph_a = self.graph(self.root, "def in_first_worktree(): return 1\n", white="第一棵")
        graph_b = self.graph(another, "def in_second_worktree(): return 2\n", white="第二棵")
        entry_a = self.store.publish(self.root, graph_a, host="codex")
        entry_b = self.store.publish(another, graph_b, host="antigravity")
        self.assertEqual(entry_a["name"], entry_b["name"])
        self.assertNotEqual(entry_a["id"], entry_b["id"])
        self.assertEqual({entry["id"] for entry in self.store.list_projects()}, {entry_a["id"], entry_b["id"]})
        self.assertEqual(self.store.read(entry_a["id"])["graph"]["overview"]["files"][0]["summary"], "第一棵")
        self.assertEqual(self.store.read(entry_b["id"])["graph"]["overview"]["files"][0]["summary"], "第二棵")

    def test_two_processes_merge_annotation_updates(self):
        # Hold the first process after loading the old generation to put the second
        # update precisely in the read/modify/write window that lost notes before.
        worker = r"""
from pathlib import Path
from time import monotonic, sleep
import sys
from atlas_core.annotations import AnnotationStore

root, cache, markers, name = sys.argv[1:]
markers = Path(markers)
class ObservedStore(AnnotationStore):
    def _load_locked(self):
        current = super()._load_locked()
        if name == 'first':
            (markers / 'loaded-first').touch()
            deadline = monotonic() + 12
            while not (markers / 'release').exists():
                if monotonic() >= deadline:
                    raise TimeoutError('First writer was not released.')
                sleep(.02)
        return current

(markers / ('started-' + name)).touch()
file = name + '.py'
ObservedStore(root, cache).apply(
    [{'targetType': 'file', 'target': file, 'summary': name + ' summary'}],
    live_files={file: 'a' * 64},
    live_modules={},
)
"""
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "atlas-core")}

        def start(name):
            return subprocess.Popen(
                [sys.executable, "-B", "-c", worker, str(self.root), str(self.cache), str(self.temp), name],
                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )

        def wait_marker(filename, child):
            stop = monotonic() + 8
            while not (self.temp / filename).exists():
                if child.poll() is not None:
                    self.fail(child.communicate()[1].decode("utf-8", "replace"))
                if monotonic() >= stop:
                    self.fail(f"Could not observe {filename}")
                sleep(.02)

        children = []
        try:
            first = start("first")
            children.append(first)
            wait_marker("loaded-first", first)
            second = start("second")
            children.append(second)
            wait_marker("started-second", second)
            with self.assertRaises(subprocess.TimeoutExpired):
                second.wait(timeout=.25)
            (self.temp / "release").touch()
            for child in children:
                _, stderr = child.communicate(timeout=12)
                self.assertEqual(child.returncode, 0, stderr.decode("utf-8", "replace"))
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                child.communicate()
        self.assertEqual(
            {key: record["summary"] for key, record in AnnotationStore(self.root, self.cache).load()["files"].items()},
            {"first.py": "first summary", "second.py": "second summary"},
        )

    def test_read_overview_fast_path_and_invalidation(self):
        first = self.graph(self.root, "def alpha(): return 1\n", white="初版说明")
        entry = self.store.publish(self.root, first, host="modot", branch="main")
        overview = self.store.read_overview(entry["id"])
        self.assertEqual(overview["project"], entry)
        self.assertNotIn("symbols", overview["graph"])
        self.assertEqual(overview["graph"]["overview"]["files"][0]["summary"], "初版说明")

        # 旧版缓存若还没有 shared-overview-v1.json，会自动回退主包读取并顺手补建侧文件。
        overview_file = self.cache / entry["id"] / "shared-overview-v1.json"
        self.assertTrue(overview_file.exists())
        overview_file.unlink()
        rebuilt = self.store.read_overview(entry["id"])
        self.assertEqual(rebuilt["graph"]["overview"]["files"][0]["summary"], "初版说明")
        self.assertTrue(overview_file.exists())

        # 主包更新后，read_overview 必须返回新 revision，绝不返回旧侧文件。
        second = self.graph(self.root, "def beta(): return 2\n", white="新版说明")
        entry2 = self.store.publish(self.root, second, host="modot", branch="main")
        self.assertNotEqual(entry["revision"], entry2["revision"])
        latest = self.store.read_overview(entry2["id"])
        self.assertEqual(latest["project"]["revision"], entry2["revision"])
        self.assertEqual(latest["graph"]["overview"]["files"][0]["summary"], "新版说明")

    def test_same_repository_worktrees_inherit_annotations_with_local_override(self):
        executable = os.environ.get("HARNESS_GIT") or shutil.which("git")
        if not executable:
            self.skipTest("Git binary unavailable")
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_CONFIG_")}

        def git(*args):
            subprocess.run(
                [executable, "-C", str(self.root), "-c", "user.name=Atlas Tests",
                 "-c", "user.email=atlas-test@example.invalid", "-c", "commit.gpgsign=false",
                 "-c", "core.hooksPath=" + str(self.temp / "empty-hooks"), *args],
                env=env, capture_output=True, check=True,
            )

        (self.root / "main.py").write_text("def shared_fn(): return 1\n", encoding="utf-8")
        git("init", "-q")
        git("add", "main.py")
        git("commit", "-qm", "Init")
        wt_b = self.temp / "wt-b"
        wt_c = self.temp / "wt-c"
        git("worktree", "add", "--detach", str(wt_b), "HEAD")
        git("worktree", "add", "--detach", str(wt_c), "HEAD")

        # 主目录写入白话，新开的 wt-b 无需重新消耗 token 即可直接继承。
        self.graph(self.root, "def shared_fn(): return 1\n", white="主目录白话")
        self.assertEqual(AnnotationStore(wt_b, self.cache).load()["files"]["main.py"]["summary"], "主目录白话")
        # wt-c 局部覆盖为自己的白话时，主目录和 wt-c 各自保留自身覆盖值。
        self.graph(wt_c, "def shared_fn(): return 9\n", white="工作树 C 独立白话")
        self.assertEqual(AnnotationStore(self.root, self.cache).load()["files"]["main.py"]["summary"], "主目录白话")
        self.assertEqual(AnnotationStore(wt_c, self.cache).load()["files"]["main.py"]["summary"], "工作树 C 独立白话")

    def test_first_repo_base_seed_preserves_prior_local_history_and_sibling_overrides(self):
        """A1 回归：从老版本升级后在原工作树新存 1 条白话，共享底座必须带上原检出全部历史白话，同时保留兄弟工作树已有覆盖。"""
        executable = os.environ.get("HARNESS_GIT") or shutil.which("git")
        if not executable:
            self.skipTest("Git binary unavailable")
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_CONFIG_")}

        def git(*args):
            subprocess.run(
                [executable, "-C", str(self.root), "-c", "user.name=Atlas Tests",
                 "-c", "user.email=atlas-test@example.invalid", "-c", "commit.gpgsign=false",
                 "-c", "core.hooksPath=" + str(self.temp / "empty-hooks"), *args],
                env=env, capture_output=True, check=True,
            )

        (self.root / "old.py").write_text("def legacy(): return 1\n", encoding="utf-8")
        (self.root / "new.py").write_text("def fresh(): return 2\n", encoding="utf-8")
        git("init", "-q")
        git("add", "old.py", "new.py")
        git("commit", "-qm", "Init")
        wt_b = self.temp / "wt-legacy-b"
        git("worktree", "add", "--detach", str(wt_b), "HEAD")

        # 模拟老版本状态：原工作树与兄弟工作树各自只有本地 annotations.json，尚未生成共享 repo 底座文件。
        root_store = AnnotationStore(self.root, self.cache)
        wt_b_store = AnnotationStore(wt_b, self.cache)
        self.assertIsNotNone(root_store.repo_path)
        root_store.apply(
            [{"targetType": "file", "target": "old.py", "summary": "原工作树历史白话"}],
            live_files={"old.py": "a" * 64, "new.py": "b" * 64},
            live_modules={},
        )
        wt_b_store.apply(
            [{"targetType": "file", "target": "old.py", "summary": "兄弟工作树自有覆盖"}],
            live_files={"old.py": "a" * 64, "new.py": "b" * 64},
            live_modules={},
        )
        # 删除共享底座以精准还原升级前只有各目录本地文件的状态。
        root_store.repo_path.unlink()
        self.assertFalse(root_store.repo_path.exists())

        # 在原工作树仅新增 1 条 new.py 白话，首次落共享底座。
        root_store.apply(
            [{"targetType": "file", "target": "new.py", "summary": "新写的一条白话"}],
            live_files={"old.py": "a" * 64, "new.py": "b" * 64},
            live_modules={},
        )
        self.assertTrue(root_store.repo_path.exists())

        # 兄弟工作树 wt-b 必须保留自己对 old.py 的覆盖，同时立刻继承 new.py。
        wt_b_loaded = wt_b_store.load()["files"]
        self.assertEqual(wt_b_loaded["old.py"]["summary"], "兄弟工作树自有覆盖")
        self.assertEqual(wt_b_loaded["new.py"]["summary"], "新写的一条白话")

        # 再开一棵全新兄弟工作树 wt-c，必须同时继承原工作树的历史 old.py 和新增 new.py！
        wt_c = self.temp / "wt-legacy-c"
        git("worktree", "add", "--detach", str(wt_c), "HEAD")
        wt_c_loaded = AnnotationStore(wt_c, self.cache).load()["files"]
        self.assertEqual(wt_c_loaded["old.py"]["summary"], "原工作树历史白话")
        self.assertEqual(wt_c_loaded["new.py"]["summary"], "新写的一条白话")

    def test_snapshot_and_publish_reject_stale_annotations_under_interleaving_write(self):
        """A2 回归：受控时序下在读取白话与发布校验之间插入并发保存，旧白话绝不能配上新版本通过发布校验。"""
        import threading

        store = AnnotationStore(self.root, self.cache)
        store.apply(
            [{"targetType": "file", "target": "main.py", "summary": "版本一白话"}],
            live_files={"main.py": "a" * 64},
            live_modules={},
        )
        # 1. 受控时序：让 snapshot 在读完白话并持锁期间阻塞，同时另一线程尝试并发写入版本二白话。
        # 因为 snapshot 与 apply 共享同一把读写锁，并发写入必须等 snapshot 拿到“与旧白话严格对应的旧签名”后才能落盘。
        entered = threading.Event()
        release = threading.Event()
        writer_done = threading.Event()
        orig_read = AnnotationStore._read_file_with_sig_unlocked

        class ControlledStore(AnnotationStore):
            @classmethod
            def _read_file_with_sig_unlocked(cls, path):
                data, sig = orig_read(path)
                if path == store.path and not entered.is_set():
                    entered.set()
                    release.wait(timeout=5)
                return data, sig

        result_holder = {}

        def reader():
            result_holder["snap"] = ControlledStore(self.root, self.cache).snapshot()

        def writer():
            entered.wait(timeout=5)
            AnnotationStore(self.root, self.cache).apply(
                [{"targetType": "file", "target": "main.py", "summary": "版本二白话"}],
                live_files={"main.py": "a" * 64},
                live_modules={},
            )
            writer_done.set()

        t_read = threading.Thread(target=reader)
        t_write = threading.Thread(target=writer)
        t_read.start()
        t_write.start()
        self.assertTrue(entered.wait(timeout=5))
        # writer 此时在等待写锁，不能在 reader 读取与取签名之间插队覆盖。
        self.assertFalse(writer_done.wait(timeout=0.15))
        release.set()
        t_read.join(timeout=5)
        t_write.join(timeout=5)
        self.assertTrue(writer_done.is_set())

        snap_notes, snap_sig = result_holder["snap"]
        self.assertEqual(snap_notes["files"]["main.py"]["summary"], "版本一白话")
        # 此时磁盘已是“版本二白话”，拿旧 snapshot 构造的图谱尝试发布必须被 annotation_signature 校验拒绝（返回 None）。
        stale_graph = self.graph(self.root, "def alpha(): return 1\n")
        stale_graph["overview"]["files"][0]["summary"] = snap_notes["files"]["main.py"]["summary"]
        self.assertNotEqual(snap_sig, store.disk_signature())
        self.assertIsNone(
            self.store.publish(self.root, stale_graph, host="modot", branch="main", annotation_signature=snap_sig)
        )

    def _init_git_worktrees(self, names: tuple[str, ...]):
        executable = os.environ.get("HARNESS_GIT") or shutil.which("git")
        if not executable:
            self.skipTest("Git binary unavailable")
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_CONFIG_")}

        def git(*args):
            subprocess.run(
                [executable, "-C", str(self.root), "-c", "user.name=Atlas Tests",
                 "-c", "user.email=atlas-test@example.invalid", "-c", "commit.gpgsign=false",
                 "-c", "core.hooksPath=" + str(self.temp / "empty-hooks"), *args],
                env=env, capture_output=True, check=True,
            )

        (self.root / "a.py").write_text("def fa(): return 1\n", encoding="utf-8")
        (self.root / "b.py").write_text("def fb(): return 2\n", encoding="utf-8")
        (self.root / "shared.py").write_text("def fs(): return 3\n", encoding="utf-8")
        (self.root / "a_new.py").write_text("def fan(): return 4\n", encoding="utf-8")
        git("init", "-q")
        git("add", ".")
        git("commit", "-qm", "Init")
        out = [self.root]
        for name in names:
            wt = self.temp / name
            git("worktree", "add", "--detach", str(wt), "HEAD")
            out.append(wt)
        return out

    def test_first_repo_base_concurrent_save_and_open_across_two_processes_both_orders(self):
        """A1/A2 二次复核回归：同仓三棵工作树在首次建共享底座时，双宿主进程并发保存与打开（两种先后顺序）绝不死锁且不丢任何历史白话。"""
        import json
        from time import monotonic

        wt_a, wt_b, wt_c = self._init_git_worktrees(("wt-conc-b", "wt-conc-c"))
        live_files = {"a.py": "a" * 64, "b.py": "b" * 64, "shared.py": "s" * 64, "a_new.py": "n" * 64}
        env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "atlas-core")}

        writer_code = """
import json, sys
from pathlib import Path
from time import monotonic, sleep
from atlas_core.annotations import AnnotationStore
root, cache, markers, order = sys.argv[1:]
markers = Path(markers)
if order == 'reader_first':
    deadline = monotonic() + 8
    while not (markers / 'reader-started').exists():
        if monotonic() >= deadline: raise TimeoutError('reader-started timeout')
        sleep(0.01)
t0 = monotonic()
(markers / 'writer-started').touch()
res = AnnotationStore(root, cache).apply(
    [
        {'targetType': 'file', 'target': 'a_new.py', 'summary': 'A新白话'},
        {'targetType': 'file', 'target': 'shared.py', 'summary': 'A写入的共享覆盖'},
    ],
    live_files={'a.py': 'a'*64, 'b.py': 'b'*64, 'shared.py': 's'*64, 'a_new.py': 'n'*64},
    live_modules={},
)
print(json.dumps({'ok': True, 'elapsed': round(monotonic() - t0, 4), 'updated': res['updated']}, ensure_ascii=False))
"""
        reader_code = """
import json, sys
from pathlib import Path
from time import monotonic, sleep
from atlas_core.annotations import AnnotationStore
root, cache, markers, order = sys.argv[1:]
markers = Path(markers)
if order == 'writer_first':
    deadline = monotonic() + 8
    while not (markers / 'writer-started').exists():
        if monotonic() >= deadline: raise TimeoutError('writer-started timeout')
        sleep(0.01)
t0 = monotonic()
(markers / 'reader-started').touch()
notes, sig = AnnotationStore(root, cache).snapshot()
print(json.dumps({'ok': True, 'elapsed': round(monotonic() - t0, 4), 'files': {k: v['summary'] for k, v in notes['files'].items()}, 'hasSig': sig is not None}, ensure_ascii=False))
"""
        for order in ("writer_first", "reader_first"):
            with self.subTest(order=order):
                run_cache = self.temp / f"cache-{order}"
                markers = self.temp / f"markers-{order}"
                run_cache.mkdir(parents=True, exist_ok=True)
                markers.mkdir(parents=True, exist_ok=True)
                shared = SharedProjects(run_cache)
                # 在 A、B 各自用正常入口保存不同的旧白话并发布共享包，使 C 在无底座时可见两份旧白话。
                store_a = AnnotationStore(wt_a, run_cache)
                store_b = AnnotationStore(wt_b, run_cache)
                store_c = AnnotationStore(wt_c, run_cache)
                store_a.apply(
                    [{"targetType": "file", "target": "a.py", "summary": "A旧白话"}],
                    live_files=live_files, live_modules={},
                )
                store_b.apply(
                    [
                        {"targetType": "file", "target": "b.py", "summary": "B旧白话"},
                        {"targetType": "file", "target": "shared.py", "summary": "B本地优先覆盖"},
                    ],
                    live_files=live_files, live_modules={},
                )
                for wt in (wt_a, wt_b):
                    engine = AtlasEngine(wt, run_cache, ScanLimits(8192, 30))
                    snap = engine.scan()
                    shared.publish(wt, build_graph(snap, snap, annotations=AnnotationStore(wt, run_cache).load()), host="modot", branch="main")
                # 移除共享底座以精准复现首次升级建底座的并发窗口。
                if store_a.repo_path and store_a.repo_path.exists():
                    store_a.repo_path.unlink()
                c_before = store_c.load()["files"]
                self.assertEqual(c_before["a.py"]["summary"], "A旧白话")
                self.assertEqual(c_before["b.py"]["summary"], "B旧白话")

                p_writer = subprocess.Popen(
                    [sys.executable, "-B", "-c", writer_code, str(wt_a), str(run_cache), str(markers), order],
                    env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )
                p_reader = subprocess.Popen(
                    [sys.executable, "-B", "-c", reader_code, str(wt_b), str(run_cache), str(markers), order],
                    env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )
                try:
                    w_out, w_err = p_writer.communicate(timeout=15)
                    r_out, r_err = p_reader.communicate(timeout=15)
                finally:
                    for proc in (p_writer, p_reader):
                        if proc.poll() is None:
                            proc.kill()
                            proc.communicate()
                self.assertEqual(p_writer.returncode, 0, w_err.decode("utf-8", "replace"))
                self.assertEqual(p_reader.returncode, 0, r_err.decode("utf-8", "replace"))
                w_res = json.loads(w_out.decode("utf-8"))
                r_res = json.loads(r_out.decode("utf-8"))
                self.assertLess(w_res["elapsed"], 5.0, f"写入耗时过长疑似锁争用: {w_res}")
                self.assertLess(r_res["elapsed"], 5.0, f"读取耗时过长疑似锁争用: {r_res}")
                self.assertTrue(r_res["hasSig"])

                # C 重开必须同时看到 A旧、B旧、A新，且 B 仍读自己的本地覆盖。
                c_after = store_c.load()["files"]
                self.assertEqual(c_after["a.py"]["summary"], "A旧白话")
                self.assertEqual(c_after["b.py"]["summary"], "B旧白话")
                self.assertEqual(c_after["a_new.py"]["summary"], "A新白话")
                b_after = store_b.load()["files"]
                self.assertEqual(b_after["shared.py"]["summary"], "B本地优先覆盖")
                self.assertEqual(b_after["a_new.py"]["summary"], "A新白话")

    def test_cross_version_old_host_sibling_update_rejects_stale_publish_before_first_base(self):
        """A2 二次复核回归：共享底座尚未建立时，真实 9bb5d976 旧宿主更新兄弟本地白话，新宿主旧快照必须被 publish 拒绝且换新图后成功。"""
        executable = os.environ.get("HARNESS_GIT") or shutil.which("git")
        if not executable:
            self.skipTest("Git binary unavailable")
        repo_root = Path(__file__).resolve().parents[1]
        show = subprocess.run(
            [executable, "-C", str(repo_root), "show", "9bb5d976:atlas-core/atlas_core/annotations.py"],
            capture_output=True, text=True, encoding="utf-8",
        )
        if show.returncode != 0:
            self.skipTest("9bb5d976 commit unavailable in current git checkout")
        import types
        old_mod = types.ModuleType("atlas_core._legacy_9bb5d976_annotations")
        old_mod.__package__ = "atlas_core"
        exec(compile(show.stdout, "9bb5d976:atlas_core/annotations.py", "exec"), old_mod.__dict__)
        LegacyAnnotationStore = old_mod.AnnotationStore

        wt_a, wt_b = self._init_git_worktrees(("wt-old-b",))
        (wt_b / "main.py").write_text("def alpha(): return 1\n", encoding="utf-8")
        (wt_a / "main.py").write_text("def alpha(): return 1\n", encoding="utf-8")
        engine_b = AtlasEngine(wt_b, self.cache, ScanLimits(8192, 30))
        snap_b = engine_b.scan()
        # 1. 旧宿主 9bb5d976 写入 B 本地白话并发布 B（此时尚无仓库级共享底座）。
        LegacyAnnotationStore(wt_b, self.cache).apply(
            [{"targetType": "file", "target": "main.py", "summary": "旧宿主初版白话"}],
            live_files=snap_b.files, live_modules={},
        )
        self.store.publish(wt_b, build_graph(snap_b, snap_b, annotations=LegacyAnnotationStore(wt_b, self.cache).load()), host="old-host", branch="main")
        store_a = AnnotationStore(wt_a, self.cache)
        self.assertFalse(store_a.repo_path.exists())

        # 2. 新宿主 A 读取继承白话并记录签名（绝不可为 None）。
        notes_v1, sig_v1 = store_a.snapshot()
        self.assertEqual(notes_v1["files"]["main.py"]["summary"], "旧宿主初版白话")
        self.assertIsNotNone(sig_v1)
        engine_a = AtlasEngine(wt_a, self.cache, ScanLimits(8192, 30))
        snap_a = engine_a.scan()
        stale_graph = build_graph(snap_a, snap_a, annotations=notes_v1)

        # 3. 旧宿主 9bb5d976 更新 B 本地白话；新宿主尝试发布旧快照必须被拒绝。
        LegacyAnnotationStore(wt_b, self.cache).apply(
            [{"targetType": "file", "target": "main.py", "summary": "旧宿主更新后白话"}],
            live_files=snap_b.files, live_modules={},
        )
        self.assertNotEqual(sig_v1, store_a.disk_signature())
        self.assertIsNone(
            self.store.publish(wt_a, stale_graph, host="new-host", branch="main", annotation_signature=sig_v1)
        )

        # 4. 新宿主重新快照并发布新图成功，且读到更新后的白话。
        notes_v2, sig_v2 = store_a.snapshot()
        self.assertEqual(notes_v2["files"]["main.py"]["summary"], "旧宿主更新后白话")
        fresh_graph = build_graph(snap_a, snap_a, annotations=notes_v2)
        published = self.store.publish(wt_a, fresh_graph, host="new-host", branch="main", annotation_signature=sig_v2)
        self.assertIsNotNone(published)
        overview = self.store.read_overview(published["id"])
        main_row = next(f for f in overview["graph"]["overview"]["files"] if f["path"] == "main.py")
        self.assertEqual(main_row["summary"], "旧宿主更新后白话")


    def test_non_git_conversation_directory_is_rejected_and_pruned(self):
        plain_dir = self.temp / "会话-20261220-011947"
        plain_dir.mkdir()
        graph = self.graph(plain_dir, "def scratch(): pass\n")
        self.assertIsNone(self.store.publish(plain_dir, graph, host="Modot", branch=""))
        self.assertEqual(self.store.list_projects(), [])
        # 即使磁盘上存在旧版遗留的非 Git 共享缓存，也会被列表过滤并在 prune 时清理
        legacy = self.store.publish(plain_dir, graph, host="Modot", branch="", require_git=False)
        self.assertIsNotNone(legacy)
        self.assertEqual(self.store.list_projects(), [])
        self.assertEqual(self.store.prune_unavailable(), {"removed": 1, "remaining": 0})

    def test_shared_repository_uses_canonical_git_remote_name_over_folder_name(self):
        repo_dir = self.temp / "应用"
        (repo_dir / ".git").mkdir(parents=True)
        (repo_dir / ".git" / "config").write_text(
            '[core]\n\trepositoryformatversion = 0\n'
            '[remote "origin"]\n\turl = git@git.code.tencent.com:yituanwuxiaoxiao/yituanGZT.git\n',
            encoding="utf-8",
        )
        graph = self.graph(repo_dir, "def app(): pass\n")
        entry = self.store.publish(repo_dir, graph, host="Modot", branch="master")
        self.assertIsNotNone(entry)
        self.assertEqual(entry["name"], "yituanGZT")
        listed = self.store.list_projects()
        self.assertEqual([item["name"] for item in listed], ["yituanGZT"])

    def test_worktree_uses_main_repository_name_not_worktree_folder_name(self):
        root, sibling = self._init_git_worktrees(("provider-wait-recovery-worktree",))
        (root / ".git" / "config").write_text(
            (root / ".git" / "config").read_text(encoding="utf-8")
            + '\n[remote "origin"]\n\turl = https://github.com/DOK14/Modot.git\n',
            encoding="utf-8",
        )
        graph = self.graph(sibling, "def wt(): pass\n")
        entry = self.store.publish(sibling, graph, host="Modot", branch="fix-wait")
        self.assertIsNotNone(entry)
        self.assertEqual(entry["name"], "Modot")


if __name__ == "__main__":
    unittest.main()
