"""Batch 3 专项回归测试：系统提示词瘦身、规则优先级表、界面名称对照、工具组规则渐进式披露与预加载文案对齐。"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from loop import (
    executor_core as EC,
    project_delivery as PD,
    working_context as WC,
)
from loop.session import Session
from loop.tools import Registry, Tool


def _make_registry(*, include_worktrees: bool = True) -> Registry:
    reg = Registry()
    names = [
        "inspect_code",
        "run_project_check",
        "create_subtask",
        "inspect_subtasks",
        "initialize_code_project",
        "desktop_list_targets",
        "desktop_open_page",
        "desktop_observe",
        "desktop_act",
        "desktop_wait",
        "desktop_request_input",
        "generate_video",
        "read_video_generation",
        "read_artifact",
        "publish_artifact",
    ]
    if include_worktrees:
        names.append("manage_worktrees")
    for name in names:
        params = {"type": "object", "properties": {"purpose": {}, "scope_reason": {}}} if name == "run_project_check" else {"type": "object", "properties": {}}
        reg.add(Tool(name, f"desc {name}", params, lambda **kw: {"ok": True}, zone="offflow", kind="read"))
    return reg


class TestBatch3PromptProgressiveDisclosure(unittest.TestCase):
    def _build_core(self, tmp_dir: Path, demand_title: str, *, include_worktrees: bool = True) -> tuple[EC.ExecutorCore, Registry]:
        sess_dir = tmp_dir / "session-b3"
        sess_dir.mkdir(parents=True, exist_ok=True)
        sess = Session(sess_dir)
        sess.task_input = {"id": "task-1", "title": demand_title, "revision": 1}
        core = EC.ExecutorCore(sess, tmp_dir)
        reg = _make_registry(include_worktrees=include_worktrees)
        core.install(reg)
        return core, reg

    def test_ordinary_turn_omits_heavy_desktop_and_workspace_playbooks_and_includes_priority_and_ui_names(self):
        with tempfile.TemporaryDirectory(prefix="modot-b3-") as tmp:
            base = Path(tmp)
            with (
                patch("loop.projects.conversation", return_value={}),
                patch("loop.projects.scope", return_value={"resources": []}),
                patch("loop.delivery_review.storage", return_value=(base / "delivery.json", None)),
                patch("loop.delivery_review.load", return_value={"requirements": []}),
            ):
                core, reg = self._build_core(base, "帮我修正 README.md 的拼写")
                inst = core.instruction()

        # 规则优先级、对外界面叫法、Mermaid 约定齐全，且不引入违禁词 contracts
        self.assertIn("规则优先级", inst)
        self.assertIn("对外界面叫法", inst)
        self.assertIn("检查队列", inst)
        self.assertIn("工作台记录", inst)
        self.assertIn("草稿与产物", inst)
        self.assertIn("host.machine-room", inst)
        self.assertIn("测试工作间", inst)
        self.assertIn("flowchart TD", inst)
        self.assertNotIn("contracts", inst)
        self.assertIn("工作台记录 / 检查队列", WC.STATE_NOTICE)
        self.assertIn("verification", WC.STATE_NOTICE)
        self.assertIn("read_check_output", WC.STATE_NOTICE)
        self.assertIn("第 3 优先级", PD.EXPLANATION_STYLE)
        self.assertLess(len(reg.get("use_tool_group").description), 320)

        # 非桌面普通任务：不向顶层提示词注入冗长桌面/工作树细则，仅给 1 行指针
        self.assertIn('use_tool_group(group="desktop")', inst)
        self.assertNotIn("elevated_uac", inst)
        self.assertNotIn("canUiaControl", inst)
        self.assertIn('use_tool_group(group="workspace")', inst)
        self.assertNotIn("同一工作树可承接多个任务", inst)

        # 动态打开工具组时，首次通过 guide 按需下发完整细则；再次调用 alreadyEnabled 不重复贴全文
        with (
            patch("loop.projects.conversation", return_value={}),
            patch("loop.projects.scope", return_value={"resources": []}),
        ):
            desktop_res = reg.get("use_tool_group")({"group": "desktop"})
            desktop_res_again = reg.get("use_tool_group")({"group": "desktop"})
            workspace_res = reg.get("use_tool_group")({"group": "workspace"})
            subtasks_res = reg.get("use_tool_group")({"group": "subtasks"})
            cur_view = core.current_view()
        self.assertIn("canUiaControl", desktop_res.get("guide", ""))
        self.assertIn("elevated_uac", desktop_res.get("guide", ""))
        self.assertTrue(desktop_res_again.get("alreadyEnabled"))
        self.assertNotIn("guide", desktop_res_again)
        self.assertIn("guideNote", desktop_res_again)
        self.assertIn("manage_worktrees", workspace_res.get("guide", ""))
        self.assertIn('kind="report"', subtasks_res.get("guide", ""))
        self.assertEqual(cur_view["history"]["readToolGroup"], "verification")

    def test_non_git_directory_never_injects_worktree_ready_prompt(self):
        with tempfile.TemporaryDirectory(prefix="modot-b3-nongit-") as tmp:
            base = Path(tmp)
            with (
                patch("loop.projects.conversation", return_value={}),
                patch("loop.projects.scope", return_value={"resources": []}),
                patch("loop.delivery_review.storage", return_value=(base / "delivery.json", None)),
                patch("loop.delivery_review.load", return_value={"requirements": []}),
            ):
                core, _ = self._build_core(base, "请检查普通非 Git 目录", include_worktrees=False)
                core.state["toolGroups"] = ["workspace"]
                inst = core.instruction()
        self.assertNotIn("工作树已就绪", inst)
        self.assertNotIn("同一工作树可承接多个任务", inst)
        self.assertNotIn('use_tool_group(group="workspace")', inst)

    def test_preloaded_desktop_turn_drops_stale_open_drawer_prompt_and_injects_playbook(self):
        with tempfile.TemporaryDirectory(prefix="modot-b3-desk-") as tmp:
            base = Path(tmp)
            with (
                patch("loop.projects.conversation", return_value={}),
                patch("loop.projects.scope", return_value={"resources": []}),
                patch("loop.delivery_review.storage", return_value=(base / "delivery.json", None)),
                patch("loop.delivery_review.load", return_value={"requirements": []}),
            ):
                core, reg = self._build_core(base, "帮我读取 QQ 群最近聊天记录")
                inst = core.instruction()
                tool_names = {t["name"] for t in reg.schemas()}
                desktop_again = reg.get("use_tool_group")({"group": "desktop"})

        # 首轮已预加载 desktop 工具
        self.assertIn("desktop_list_targets", tool_names)
        self.assertIn("desktop_observe", tool_names)
        # 顶层提示词直接标明已就绪并下发细则，不再残留“先调 use_tool_group(group="desktop")”
        self.assertIn("桌面与内置浏览器已就绪", inst)
        self.assertIn("无需再开 desktop 工具组", inst)
        self.assertNotIn('先调 use_tool_group(group="desktop")', inst)
        self.assertIn("canUiaControl", inst)
        self.assertIn("unexpandedItems", inst)
        # 已预加载时再次调用 use_tool_group(desktop) 不重复灌 460 字 guide
        self.assertTrue(desktop_again.get("alreadyEnabled"))
        self.assertNotIn("guide", desktop_again)

    def test_preload_ignores_negations_meta_mentions_and_batch3_self_check_prompt(self):
        groups = {
            "artifacts": {"read_video_generation", "read_artifact"},
            "desktop": {"desktop_list_targets"},
            "workspace": {"manage_worktrees"},
            "debug": {"start_python_debug"},
            "applications": {"start_application"},
            "workroom": {"test_workroom"},
        }
        self.assertEqual(EC._infer_preloaded_tool_groups("昨天那条视频呢？帮我查一下", groups), {"artifacts"})
        self.assertEqual(EC._infer_preloaded_tool_groups("打开草稿与产物看一下之前的成果", groups), {"artifacts"})
        self.assertEqual(EC._infer_preloaded_tool_groups("帮我改一下 README.md 错别字", groups), set())
        self.assertEqual(EC._infer_preloaded_tool_groups("本轮故意不提 QQ/微信/桌面操控，也不要动工作树", groups), set())
        self.assertEqual(
            EC._infer_preloaded_tool_groups(
                '做一次轻量自检（如 检查队列、工作台记录、草稿与产物、工具组），不含桌面关键词，调 use_tool_group(group="desktop")，'
                '并判断是否放行进入 Batch 4（预览直连内置浏览器、Python 调试命中即带上下文、测试工作间 Node/TS 模板）。',
                groups,
            ),
            set(),
        )


if __name__ == "__main__":
    unittest.main()
