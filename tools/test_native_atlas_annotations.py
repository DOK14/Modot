"""Use the native Atlas registry and its shared annotation file."""

import json
import unittest
from unittest.mock import patch

from loop import atlas_annotations as annotations, atlas_sidecar, native_atlas, native_atlas_preview, projects
from loop import workbench as W
from loop.tools import Registry, reset_call, set_call
from loop.windows_paths import io_path
from tools import test_agent_code as fixtures
from tools.test_conversations import ConversationFixture

from atlas_core.annotations import AnnotationStore
from atlas_core.boundaries import BoundaryError
from atlas_core.engine import AtlasEngine, ScanLimits
from atlas_core.graph import build_graph
from atlas_core.shared_projects import SharedProjects
from atlas_core.turns import TurnLedger


class SharedCheckoutTests(ConversationFixture, unittest.TestCase):
    def test_open_shared_long_checkout_and_read_current_source(self):
        self.enterContext(patch.dict("os.environ", {"MODOT_ATLAS_SHARED_CACHE": str(self.root / "shared")}))
        root = self.root
        while len(str(root)) < 230:
            root /= "深" * 79
        root /= "深" * (309 - len(str(root)))
        native = io_path(root, tree=True)
        (native / "src").mkdir(parents=True)
        (native / "atlas.boundaries.json").write_text('{"modules":{"业务入口":["src"]}}', encoding="utf-8")
        source = native / "src" / "calc.py"
        source.write_bytes(b"def add(x):\n    return x + 2\n")
        store = SharedProjects()
        engine = AtlasEngine(root, store.cache_root, ScanLimits(8192, 30))
        graph = build_graph(engine.snapshot_sources({}), engine.scan(), run_id="shared")
        # Non-Git >260-char checkouts are excluded from the default Git-only shared catalog,
        # but explicit require_git=False snapshots remain directly openable by ID via io_path.
        self.assertIsNone(store.publish(root, graph, host="Codex"))
        entry = store.publish(root, graph, host="Codex", require_git=False)
        self.assertIsNotNone(entry)
        self.assertEqual(store.list_projects(git_only=False), [entry])
        api = "/api/v2/atlas/shared-projects"
        status, catalog = W.handle("GET", api, {}, {}, self.sv)
        self.assertEqual((status, catalog["projects"]), (200, []))
        status, opened = W.handle("POST", api + "/" + entry["id"] + "/open", {}, {"confirm": True}, self.sv)
        self.assertEqual(status, 200, opened)
        self.assertEqual(opened["path"], str(root))
        # 用更新后的原件检查会话实际读取的目录，避免只从共享首图中得到旧结果。
        source.write_bytes(b"def add(x):\n    return x + 3\n")
        route = "/api/v2/conversations/threads/" + opened["conversationId"] + "/atlas-preview"

        def read(section, **params):
            query = {key: opened[key] for key in ("resourceId", "scopeRevision")}
            query.update(section=section, **params)
            status, data = W.handle("GET", route, {key: [value] for key, value in query.items()}, {}, self.sv)
            self.assertEqual(status, 200, data)
            return json.loads(data["chunk"]) if "chunk" in data else data

        live = read("overview")
        self.assertEqual(live["scope"]["projectRoot"], str(root))
        self.assertEqual(live["overview"]["files"][0]["moduleId"], "业务入口")
        symbols = read("fileSymbols", revision=live["revision"], path="src/calc.py")
        text = read("source", revision=live["revision"], symbolId=symbols["nodes"][0]["id"])
        self.assertEqual((text["path"], text["startLine"], text["text"]),
                         ("src/calc.py", 1, "def add(x):\n    return x + 3"))


class NativeAtlasAnnotationTests(ConversationFixture, unittest.TestCase):
    setup_code = fixtures.AgentCodeTests.setup_code
    grant = fixtures.AgentCodeTests.grant

    def setUp(self):
        super().setUp()
        self.code = self.setup_code()
        cache = self.root / "shared-atlas"
        self.enterContext(patch.dict("os.environ", {"MODOT_ATLAS_SHARED_CACHE": str(cache)}))
        self.store = AnnotationStore(self.code, cache)
        self.session.run_id = "e" * 32
        self.session.task_input = {"id": "atlas-test-task", "revision": 2}
        self.resource = self.r["id"]
        self.auth = native_atlas.authority(self.t["id"], self.resource, projects.scope(self.t["id"])["revision"])
        self.owner = {"sessionId": self.t["id"], "runId": self.session.run_id, "actionId": "a" * 32,
                      "role": "executor", "nativeExecutor": True, "logicalTaskId": "atlas-test-task",
                      "demandRevision": 2}
        self.note = {"targetType": "file", "target": "calc.py", "summary": "读取并计算两项输入的和"}

    def atlas_tool(self, name, **args):
        registry = Registry()
        annotations.install(self.session, self.execution_root, registry)
        token = set_call(self.owner)
        try:
            return registry.get(name)({"resource_id": self.resource, **args})
        finally:
            reset_call(token)

    def test_registry_plan_and_written_note_use_shared_store(self):
        self.assertTrue(self.atlas_tool("atlas_annotation_plan")["ok"])
        with patch.object(native_atlas_preview, "_queue_publication") as update:
            result = self.atlas_tool("atlas_annotate", annotations=[self.note])
        self.assertEqual(result["fileAnnotations"], 1)
        update.assert_called_once_with(self.auth)
        self.assertEqual(self.store.load()["files"]["calc.py"]["summary"], self.note["summary"])

    def test_sidecar_refuses_missing_read_and_changed_snapshot(self):
        _, current, _ = native_atlas_preview.workspace_snapshots(self.auth)
        with self.assertRaises(W.Problem):
            annotations.apply_sidecar_annotations(self.auth, current.revision, [self.note], read_fingerprints={})
        evidence = {"calc.py": current.files["calc.py"]}
        result = annotations.apply_sidecar_annotations(self.auth, current.revision, [self.note],
                                                       read_fingerprints=evidence)
        self.assertEqual(result["fileAnnotations"], 1)
        (self.code / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        with self.assertRaises(W.Problem) as raised:
            annotations.apply_sidecar_annotations(self.auth, current.revision, [self.note],
                                                   read_fingerprints=evidence)
        self.assertEqual(raised.exception.code, "atlas_changed")
        self.assertEqual(self.store.load()["files"]["calc.py"]["summary"], self.note["summary"])

    def test_revocation_immediately_before_replace_refuses_save(self):
        original_save = AnnotationStore._save

        def revoke_then_save(store, data, *, before_replace):
            self.grant(permission="none")
            return original_save(store, data, before_replace=before_replace)

        with patch.object(AnnotationStore, "_save", revoke_then_save):
            with self.assertRaises(W.Problem):
                self.atlas_tool("atlas_annotate", annotations=[self.note])
        self.assertFalse(self.store.path.exists(), "No Atlas store should be committed after revocation")

    def test_baseline_and_turn_retain_only_the_chat_and_checkout_history(self):
        original = (self.code / "calc.py").read_bytes()
        pinned = self.atlas_tool("atlas_pin_baseline", title="计算改动前")
        self.assertTrue(pinned["ok"])
        (self.code / "calc.py").write_text("def add(a, b):\n    return a * b\n", encoding="utf-8")
        turn = self.atlas_tool("atlas_record_turn", title="调整计算", kind="behavior")
        self.assertEqual((turn["seq"], turn["changedCount"]), (1, 1))
        ledger = annotations.turn_ledger(self.auth)
        baseline = ledger.get_baseline()
        self.assertEqual(baseline["id"], pinned["baselineId"])
        retained = ledger.get_turn(turn["turnId"])
        self.assertEqual(retained["baseRevision"], baseline["revision"])
        self.assertEqual(ledger.read_blob(retained["baseFiles"]["calc.py"]), original.replace(b"\r\n", b"\n"))
        self.assertEqual(ledger.read_blob(retained["headFiles"]["calc.py"]), b"def add(a, b):\n    return a * b\n")
        self.assertIsNone(annotations.turn_ledger(dict(self.auth, conversationId="other")).get_baseline())

    def test_long_index_opens_overview_and_reopens_the_same_checkout_ledger(self):
        # 复现首次开图时，索引下叠加会话和检出两个摘要后目录超过 Windows 的创建上限。
        index = self.root / "atlas-index" / ("a" * 96)
        path = f"/api/v2/conversations/threads/{self.t['id']}/atlas-preview"
        params = {"resourceId": self.resource, "scopeRevision": self.auth["scopeRevision"]}
        query = {k: [v] for k, v in dict(params, section="overview").items()}
        with patch.dict("os.environ", {"HARNESS_INDEX_DIR": str(index)}):
            self.assertIsNone(annotations.turn_ledger(self.auth, existing_only=True))
            status, body = W.handle("GET", path, query, {}, self.sv)
            self.assertEqual(status, 200, body)
            self.assertIn("calc.py", body["chunk"])
            status, saved = W.handle("POST", path + "/baseline", {},
                                     {**params, "title": "长目录基线", "_request_id": "long-index-1"}, self.sv)
            self.assertEqual(status, 200, saved)
            ledger = annotations.turn_ledger(self.auth, existing_only=True)
            self.assertIsNotNone(ledger)
            self.assertEqual(ledger.root, self.code)
            self.assertGreater(len(str(ledger.dir.parent)), 248)
            baseline = ledger.get_baseline()
            self.assertEqual(baseline["id"], saved["baselineId"])
            self.assertEqual(ledger.read_blob(baseline["files"]["calc.py"]),
                             (self.code / "calc.py").read_bytes().replace(b"\r\n", b"\n"))

    def test_long_index_still_rejects_cache_inside_checkout(self):
        inside = self.code / ("nested" * 20) / ("index" * 20)
        with self.assertRaises(BoundaryError):
            TurnLedger(self.code, inside, path_for_io=lambda p: io_path(p, tree=True))

    def test_normal_routes_pin_browse_and_dispatch_only_in_current_scope(self):
        path = f"/api/v2/conversations/threads/{self.t['id']}/atlas-preview"
        params = {"resourceId": self.resource, "scopeRevision": self.auth["scopeRevision"]}
        status, body = W.handle("POST", path + "/baseline", {},
                                {**params, "title": "工作区原版", "_request_id": "atlas-baseline-1"}, self.sv)
        self.assertEqual((status, body["title"]), (200, "工作区原版"))
        status, body = W.handle("GET", path + "/sidecar", {k: [v] for k, v in params.items()}, {}, self.sv)
        self.assertEqual((status, body["state"]), (200, "idle"))
        target = {"scope": "node", "layer": "2d", "targetId": "calc.py"}
        with patch.object(atlas_sidecar, "maybe_schedule", return_value={"state": "queued"}) as schedule:
            status, body = W.handle("POST", path + "/sidecar", {},
                                    {**params, "action": "annotate", "target": target,
                                     "_request_id": "atlas-sidecar-1"}, self.sv)
            self.assertEqual((status, body["state"]), (200, "queued"))
            schedule.assert_called_once_with(self.auth, mode="targeted", target=target, force=True)
        for action in ("baseline", "sidecar"):
            status, body = W.handle("POST", path + "/" + action, {}, {**params, "extra": True}, self.sv)
            self.assertEqual((status, body["code"]), (400, "atlas_arguments"))
        self.grant(permission="none")
        status, _ = W.handle("POST", path + "/sidecar", {}, {**params, "action": "cancel"}, self.sv)
        self.assertIn(status, (403, 409))

    def _seed_legacy_relation(self, *, file_note=False):
        """Real old writer, Git checkout and native overview. No working view has been read yet."""
        import json
        import os
        from pathlib import Path
        import shutil
        import subprocess
        import types
        from atlas_core.graph import module_paths_map
        from atlas_core.shared_projects import shared_cache_root

        executable = os.environ.get("HARNESS_GIT") or shutil.which("git")
        if not executable:
            self.skipTest("Git binary unavailable")
        repo_root = Path(__file__).resolve().parents[1]
        show = subprocess.run(
            [executable, "-C", str(repo_root), "show", "9bb5d976:atlas-core/atlas_core/annotations.py"],
            capture_output=True, text=True, encoding="utf-8",
        )
        if show.returncode != 0:
            self.skipTest("9bb5d976 commit unavailable")
        old_mod = types.ModuleType("atlas_core._legacy_9bb5d976_annotations_native")
        old_mod.__package__ = "atlas_core"
        exec(compile(show.stdout, "9bb5d976:atlas_core/annotations.py", "exec"), old_mod.__dict__)
        LegacyStore = old_mod.AnnotationStore
        LegacyStruct = old_mod.StructuralIndex

        files = {
            "ui/entry.py": (
                "from core.engine import run, safe_run, _hidden\n"
                "def main():\n"
                "    _hidden()\n"
                "    return run()\n"
            ),
            "ui/a.py": "def fa(): return 1\n",
            "ui/b.py": "def fb(): return 2\n",
            "ui/c.py": "def fc(): return 3\n",
            "ui/d.py": "def fd(): return 4\n",
            "ui/e.py": "def fe(): return 5\n",
            "core/engine.py": (
                "def _hidden(): return 0\n"
                "def run(): return 10\n"
                "def safe_run(): return 20\n"
            ),
            "core/c1.py": "def g1(): return 1\n",
            "core/c2.py": "def g2(): return 2\n",
            "core/c3.py": "def g3(): return 3\n",
            "core/c4.py": "def g4(): return 4\n",
            "core/c5.py": "def g5(): return 5\n",
        }
        for rel, content in files.items():
            p = self.code / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
        W.safe_git(self.ws, ["add", "."])
        W.safe_git(self.ws, ["commit", "-qm", "seed a3 modules"])
        base_head = W.safe_git(self.ws, ["rev-parse", "HEAD"]).stdout.decode("ascii").strip()

        _, base_snap, _ = native_atlas_preview.workspace_snapshots(self.auth)
        annotations = [
            {"targetType": "module", "target": "ui", "summary": "前端模块", "capabilities": ["界面"]},
            {"targetType": "module", "target": "core", "summary": "核心模块", "capabilities": ["执行"]},
            {"targetType": "relation", "target": "ui->core", "summary": "Calls run and _hidden"},
        ]
        if file_note:
            annotations.append({"targetType": "file", "target": "ui/entry.py", "summary": "calls run"})
        LegacyStore(self.code, shared_cache_root()).apply(
            annotations, live_files=base_snap.files,
            live_modules=module_paths_map(base_snap),
            structural_fp_fn=LegacyStruct(base_snap).fingerprint,
        )

        def fetch_relation(scope="working", *, clear_cache=True):
            if clear_cache:
                with native_atlas_preview._CACHE_LOCK:
                    native_atlas_preview._VIEWS.clear()
            path = f"/api/v2/conversations/threads/{self.t['id']}/atlas-preview"
            chunks = []
            offset = None
            page_rev = None
            while True:
                query = {
                    "resourceId": [self.resource],
                    "scopeRevision": [self.auth["scopeRevision"]],
                    "section": ["overview"],
                    "scope": [scope],
                }
                if offset is not None:
                    query["offset"] = [str(offset)]
                    query["pageRevision"] = [page_rev]
                status, page = W.handle("GET", path, query, {}, self.sv)
                self.assertEqual(status, 200, page)
                chunks.append(page["chunk"])
                offset = page.get("nextOffset")
                page_rev = page.get("pageRevision")
                if offset is None:
                    break
            body = json.loads("".join(chunks))
            return next(r for r in body["overview"]["relations"] if r["from"] == "ui" and r["to"] == "core")

        self.assertFalse(self.store._legacy_baseline_path().exists())
        return base_head, base_snap, fetch_relation

    def _commit_caller(self, *, comment_only=False):
        path = self.code / "ui/entry.py"
        text = path.read_text(encoding="utf-8")
        text = text + "# minor comment\n" if comment_only else text.replace("return run()", "return safe_run()")
        path.write_text(text, encoding="utf-8")
        W.safe_git(self.ws, ["add", "ui/entry.py"])
        W.safe_git(self.ws, ["commit", "-qm", "edit caller"])

    def _assert_relation_views(self, fetch_relation, *, stale):
        for _ in range(2):
            row = fetch_relation()
            self.assertEqual(row["label"], "Calls run and _hidden")
            self.assertEqual(row["labelStale"], stale)
        plan = self.atlas_tool("atlas_annotation_plan")
        self.assertEqual(plan["progress"]["functionalRelations"]["stale"], int(stale))

    def test_module_save_before_first_overview_keeps_original_relation(self):
        _, _, fetch = self._seed_legacy_relation()
        relation = self.store.load()["relations"]
        self._commit_caller()
        with patch.object(native_atlas_preview, "_queue_publication"):
            self.assertTrue(self.atlas_tool("atlas_annotate", annotations=[
                {"targetType": "module", "target": "core", "summary": "new module note"},
            ])["ok"])
        self.assertEqual(self.store.load()["modules"]["core"]["summary"], "new module note")
        self.assertEqual(self.store.load()["relations"], relation)
        self._assert_relation_views(fetch, stale=True)

    def test_relation_history_reaches_past_sixteen_commits(self):
        _, _, fetch = self._seed_legacy_relation()
        self._commit_caller()
        for n in range(15):
            (self.code / "notes.txt").write_text(str(n), encoding="utf-8")
            W.safe_git(self.ws, ["add", "notes.txt"])
            W.safe_git(self.ws, ["commit", "-qm", "documentation only"])
        self._assert_relation_views(fetch, stale=True)

    def test_comment_changes_file_without_invalidating_its_verified_call(self):
        _, _, fetch = self._seed_legacy_relation(file_note=True)
        self._commit_caller(comment_only=True)
        self._assert_relation_views(fetch, stale=False)
        self._commit_caller()
        self._assert_relation_views(fetch, stale=True)

    def test_a3_legacy_9bb5d976_relation_stays_stale_before_and_after_commit_and_reopen(self):
        """A3 三次复核回归：9bb5d976 保存的旧关系白话在提交前、提交后、冷重开后均保持过期，无关改动继续沿用。"""
        import json
        from atlas_core.graph import module_paths_map

        base_head, base_snap, fetch_relation = self._seed_legacy_relation()
        # 1. 原始基线：未改动，必须保持最新
        self.assertFalse(fetch_relation()["labelStale"])

        # 2. 同文件 run() -> safe_run()：提交前、提交后、重开后、冷开后均须过期
        (self.code / "ui/entry.py").write_text(
            "from core.engine import run, safe_run, _hidden\n"
            "def main():\n"
            "    _hidden()\n"
            "    return safe_run()\n",
            encoding="utf-8",
        )
        self.assertTrue(fetch_relation()["labelStale"])
        W.safe_git(self.ws, ["add", "ui/entry.py"])
        W.safe_git(self.ws, ["commit", "-qm", "swap run to safe_run"])
        self.assertTrue(fetch_relation()["labelStale"])
        # 每个入口独立冷开。即使副核心没有配置模型，建图时也不能把新调用记成旧白话的依据。
        bp = self.store._legacy_baseline_path()
        for first in ("overview", "plan", "refresh"):
            with self.subTest(first=first):
                bp.unlink(missing_ok=True)
                if first == "plan":
                    plan = self.atlas_tool("atlas_annotation_plan")
                    self.assertTrue(plan["ok"])
                    self.assertEqual(plan["progress"]["functionalRelations"]["stale"], 1)
                elif first == "refresh":
                    self._refresh_without_model()
                self.assertTrue(fetch_relation()["labelStale"])
                self.assertTrue(fetch_relation()["labelStale"])

        # 654dbd2d 的计划入口会把提交后的 safe_run 写成旧版 run 白话的依据。
        # 保留错误文件重开，修复只能更正这一条，不能清空同库其他记录或重写白话。
        from atlas_core.annotations import StructuralIndex
        _, committed, _ = native_atlas_preview.workspace_snapshots(self.auth)
        paths = module_paths_map(committed)
        wrong_fp = StructuralIndex(committed).relation_boundary_fingerprint(paths["ui"], paths["core"])
        notes = self.store.load()
        key = "ui->core\0" + notes["relations"]["ui->core"]["fingerprint"]
        other = {"boundaryFp": "rel:" + "a" * 64}
        bp.write_text(json.dumps({"version": 1, "entries": {
            key: {"boundaryFp": wrong_fp, "sourceMtimeNs": self.store.legacy_relation_anchor_mtime_ns()},
            "other->module\0old": other,
        }}), encoding="utf-8")
        self.assertTrue(fetch_relation()["labelStale"])
        repaired = bp.read_bytes()
        entries = json.loads(repaired)["entries"]
        orig_paths = module_paths_map(base_snap)
        expected = StructuralIndex(base_snap).relation_boundary_fingerprint(orig_paths["ui"], orig_paths["core"])
        self.assertEqual(entries[key]["boundaryFp"], expected)
        self.assertEqual(entries["other->module\0old"], other)
        self.assertEqual(self.store.load(), notes)
        self.assertTrue(fetch_relation()["labelStale"])
        self.assertEqual(bp.read_bytes(), repaired)

        # 副核心只补一个模块时，整份标注会重新落盘，未改写的关系不能因此变回有效。
        with patch.object(native_atlas_preview, "_queue_publication"):
            self.assertTrue(self.atlas_tool("atlas_annotate", annotations=[
                {"targetType": "module", "target": "core", "summary": "仅更新模块说明"},
            ])["ok"])
        self.assertEqual(self.store.load()["relations"], notes["relations"])
        self.assertTrue(fetch_relation()["labelStale"])
        self.assertEqual(bp.read_bytes(), repaired)

        # 3. 回退到基线，改为内部被调函数 _hidden 改签名：提交前、提交后、冷开后均须过期
        W.safe_git(self.ws, ["reset", "--hard", base_head])
        (self.code / "core/engine.py").write_text(
            "def _hidden(extra=None): return 0\n"
            "def run(): return 10\n"
            "def safe_run(): return 20\n",
            encoding="utf-8",
        )
        self.assertTrue(fetch_relation()["labelStale"])
        W.safe_git(self.ws, ["add", "core/engine.py"])
        W.safe_git(self.ws, ["commit", "-qm", "change _hidden signature"])
        self.assertTrue(fetch_relation()["labelStale"])
        if bp.exists():
            bp.unlink()
        self.assertTrue(fetch_relation()["labelStale"])

        # 4. 回退到基线，仅改同模块无关文件 ui/a.py：提交前与提交后均继续沿用原白话
        W.safe_git(self.ws, ["reset", "--hard", base_head])
        (self.code / "ui/a.py").write_text("def fa(): return 999\n", encoding="utf-8")
        self.assertFalse(fetch_relation()["labelStale"])
        W.safe_git(self.ws, ["add", "ui/a.py"])
        W.safe_git(self.ws, ["commit", "-qm", "unrelated ui/a.py change"])
        self.assertFalse(fetch_relation()["labelStale"])
        if bp.exists():
            bp.unlink()
        self.assertFalse(fetch_relation()["labelStale"])

    def _refresh_without_model(self):
        import time

        url = f"/api/v2/conversations/threads/{self.t['id']}/atlas-preview/sidecar"
        params = {"resourceId": self.resource, "scopeRevision": self.auth["scopeRevision"]}
        query = {k: [v] for k, v in params.items()}
        with patch.object(atlas_sidecar, "_provider", return_value=None):
            status, body = W.handle("POST", url, {}, dict(params, action="refresh"), self.sv)
            self.assertEqual(status, 200, body)
            deadline = time.monotonic() + 10
            while body["state"] in ("queued", "running") and time.monotonic() < deadline:
                time.sleep(0.02)
                status, body = W.handle("GET", url, query, {}, self.sv)
                self.assertEqual(status, 200, body)
            self.assertEqual(body["state"], "unavailable", body)
