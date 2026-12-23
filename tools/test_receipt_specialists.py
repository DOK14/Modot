"""Original task material and locally retained cache accounting."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from loop import prepared_sources as P, task_input


class SpecialistTests(TestCase):
    def test_storage_counts_only_current_data_root_short_cache(self):
        from loop.local_storage import inventory
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(patch.dict("os.environ", HARNESS_PREPARED_ROOT=str(Path(tmp.name) / "p")))
        data = Path(tmp.name) / "data"
        runs = data / "runs"
        runs.mkdir(parents=True)
        cache, _ = P.cache_path(runs / "app-owned")
        cache.mkdir(parents=True)
        (cache / "file.bin").write_bytes(b"x" * 42)
        unrelated, _ = P.cache_path(runs / "app-other")
        unrelated.mkdir()
        (unrelated / "file.bin").write_bytes(b"x" * 100)
        registry = dict(threads={"app-owned": {}}, workspaces={})
        result = inventory(data, registry)
        self.assertEqual(result["totalBytes"], 42)

    def test_resume_without_new_input_does_not_change_requirement_identity(self):
        first = task_input.effective({}, dict(id="task", revision=1, kind="new"), "goal", "goal", {})
        resumed = task_input.effective(first, dict(id="task", revision=1, kind="resume"), "goal", "继续", {})
        self.assertEqual(first["contentHash"], resumed["contentHash"])

    def test_requirement_material_keeps_followup_answer_and_long_goal(self):
        from loop.task_input import effective, effective_text
        goal = "保持旧行为。" * 1000
        first = effective({}, dict(id="task", revision=1, kind="new"), goal, goal, {})
        second = effective(first, dict(id="task", revision=2, kind="amend"), goal,
                           "新增 search 和 module index", {})
        third = effective(second, dict(id="task", revision=2, kind="answer"), goal,
                          "沿用原有外链策略", dict(waitQuestion="外链如何处理？"))
        text = effective_text(third)
        self.assertIn(goal, text)
        self.assertIn("search 和 module index", text)
        self.assertIn("外链如何处理？", text)
        self.assertIn("沿用原有外链策略", text)
        self.assertNotEqual(third["contentHash"], second["contentHash"])
        new = effective(third, dict(id="other", revision=1, kind="new"), "新目标", "新目标", {})
        self.assertEqual(len(new["entries"]), 1)
