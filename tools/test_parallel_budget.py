"""Shared logical calls cannot be spent twice by parent and children."""

import json
import unittest
from loop import parallel_budget as B, execution_policy as E, workbench as W
from tools.test_conversations import ConversationFixture


class ParallelBudgetTests(ConversationFixture, unittest.TestCase):
    def test_reservation_and_child_charge_share_one_limit(self):
        target = self.root / "budget.json"
        W.atomic_json(target, dict(config=dict(modelCalls=5), usedCalls=1, byRole={}))
        B.reserve(target, "a", 3)
        row = B.consume(target, "executor")
        self.assertEqual(row["usedCalls"], 2)
        with self.assertRaises(E.BudgetExhausted):
            B.consume(target, "executor")
        for _ in range(3):
            B.consume(target, "executor", "a")
        self.assertEqual(json.loads(target.read_text())["usedCalls"], 5)
        with self.assertRaises(E.BudgetExhausted):
            B.consume(target, "executor", "a")

    def test_only_confirmed_terminal_releases_unused_calls(self):
        target = self.root / "budget.json"
        W.atomic_json(target, dict(config=dict(modelCalls=4), usedCalls=0, byRole={}))
        B.reserve(target, "a", 4)
        with self.assertRaises(E.BudgetExhausted):
            B.consume(target, "executor")
        B.release(target, "a", confirmed=False)
        with self.assertRaises(E.BudgetExhausted):
            B.consume(target, "executor")
        B.consume(target, "executor", "a")
        B.release(target, "a", confirmed=True)
        self.assertEqual(B.consume(target, "executor")["usedCalls"], 2)
