import unittest

from loop import review_units
from loop.workbench import Problem


class ReviewUnitBindingTests(unittest.TestCase):
    def test_watch_paths_are_relative(self):
        for value in ("../host.txt", "/host.txt", "C:/host.txt", "C:host.txt", "folder\\..\\host.txt"):
            with self.subTest(value=value), self.assertRaises(Problem):
                review_units.relative_path(value)
        self.assertEqual(review_units.relative_path("src\\package.py"), "src/package.py")
