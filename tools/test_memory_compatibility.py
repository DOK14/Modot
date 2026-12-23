"""Original tree semantics, exercised only against owned temporary memory."""

import tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from loop import charter as C, rulenodes as R, habits as H, distill as D


class Compatibility(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "tree").mkdir()
        self.cfg = dict(
            roots=[str(self.root)],
            modes={
                "whole": {"auto": True, "max_chars": 10000},
                "small": {"layers": ["A"]},
            },
            charter=["A"],
            active_mode="whole",
        )
        for name, priority, text in [
            (
                "A",
                10,
                "# A\nIntro retained\n## First\nKeep first.\n## Second\nKeep second.",
            ),
            ("B", 20, "# B\n## Block\n" + "x" * 200),
            ("C", 30, "# C\n## End\nSmall."),
        ]:
            (self.root / "tree" / (name + ".md")).write_text(
                "<!-- wb-layer\npriority: " + str(priority) + "\n-->\n" + text,
                encoding="utf8",
            )
        p = patch.object(C, "ROOT", self.root)
        p.start()
        self.addCleanup(p.stop)
        p = patch.object(H, "path", return_value=self.root / "absent-habits.md")
        p.start()
        self.addCleanup(p.stop)

    def test_full_is_exact_and_introduction_follows_selection(self):
        self.assertEqual(
            C.build(self.cfg)["text"],
            C.build(self.cfg, layers=C.all_layers(self.root))["text"],
        )
        ids = C.all_node_ids(self.root)
        R.toggle(self.root, "A::First", "whole", ids, ids)
        text = C.build(self.cfg)["text"]
        self.assertNotIn("Keep first.", text)
        self.assertIn("Intro retained", text)
        self.assertIn("Keep second.", text)

    def test_priority_stops_at_first_oversized_layer(self):
        cap = C.layer_chars(self.root, "A") + C.layer_chars(self.root, "C")
        self.assertEqual(C.auto_layers(self.cfg, self.root, cap), ["A"])

    def test_modes_keep_independent_exceptions_without_read_writes(self):
        ids = C.all_node_ids(self.root)
        self.assertFalse(R.path(self.root).exists())
        R.effective("whole", self.root, ids, ids)
        self.assertFalse(R.path(self.root).exists())
        R.toggle(self.root, "A::First", "whole", ids, ids)
        self.assertNotIn("A::First", R.effective("whole", self.root, ids, ids))
        self.assertIn(
            "A::First",
            R.effective(
                "small", self.root, ids, C.mode_base_ids(self.cfg, self.root, "small")
            ),
        )

    def test_reference_state_keeps_tree_body(self):
        p = self.root / "tree/A.md"
        p.write_text(
            p.read_text().replace(
                "## First", "## First\n<!-- key: first | state: reference -->"
            ),
            encoding="utf8",
        )
        self.assertNotIn("Keep first.", C.build(self.cfg)["text"])
        self.assertIn("Keep first.", p.read_text())

    def test_subfiles_keep_exact_full_selection(self):
        (self.root / "tree/A").mkdir()
        (self.root / "tree/A/01.md").write_text(
            "## Subleaf\nSubcontent", encoding="utf8"
        )
        self.assertEqual(
            C.build(self.cfg)["text"],
            C.build(self.cfg, layers=C.all_layers(self.root))["text"],
        )

    def test_distill_parser_accepts_empty_without_writing_tree(self):
        before = {p.name: p.read_bytes() for p in (self.root / "tree").glob("*.md")}
        self.assertEqual(D._parse_json_array("[]"), [])
        self.assertEqual(
            before, {p.name: p.read_bytes() for p in (self.root / "tree").glob("*.md")}
        )


if __name__ == "__main__":
    unittest.main()
