"""Regressions for project activity and worktree handoff."""

from contextlib import nullcontext
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

from loop import project_activity, workbench as W
from tools.test_conversations import ConversationFixture


class ReviewClosureTests(ConversationFixture, unittest.TestCase):
    def test_model_activity_exposes_only_own_text(self):
        with sqlite3.connect(":memory:") as db:
            project_activity.ensure_tables(db)
            db.executemany(
                """INSERT INTO activity_runs(project,thread,run,title,started,finished,state,task,result)
                   VALUES('p',?,?,?,?,?,'completed',?,?)""",
                [("private", "private-run", "private title", 1, 4, "private prompt", "private result"),
                 ("reader", "own-run", "own title", 2, 3, "own prompt", "own result")],
            )
            with (patch("loop.tools.current_call", return_value={"sessionId": "reader"}),
                  patch("loop.execution_policy.binding", return_value={"id": "reader"}),
                  patch.object(project_activity, "_scope", return_value=("p", {})),
                  patch.object(project_activity, "database", return_value=nullcontext(db))):
                result = project_activity.tool_read(".")
                _, desktop = project_activity.route("reader", "GET", {"view": ["progress"]}, {})
            rows = {row["conversationId"]: row for row in result["history"]}
            self.assertEqual(rows["reader"]["result"], "own result")
            self.assertEqual(rows["private"]["state"], "completed")
            self.assertNotIn("private prompt", str(rows["private"]))
            self.assertNotIn("private result", str(rows["private"]))
            self.assertNotIn("private title", str(rows["private"]))
            self.assertTrue(any(row["task"] == "private prompt" for row in desktop["history"]))

    def test_history_pages_follow_completion_time_with_stable_ties(self):
        with sqlite3.connect(":memory:") as db:
            project_activity.ensure_tables(db)
            db.executemany(
                """INSERT INTO activity_runs(project,thread,run,title,started,finished,state)
                   VALUES('p','thread',?,'task',?,?,'completed')""",
                [("started-first", 1, 6), ("started-second", 2, 4),
                 ("started-third", 3, 4), ("started-last", 4, 5)],
            )
            page = project_activity._run_rows(db, "p", None, None, 2)
            next_page = project_activity._run_rows(db, "p", page["nextBefore"], None, 2)
            self.assertEqual([row["runId"] for row in page["history"]], ["started-first", "started-last"])
            self.assertEqual([row["runId"] for row in next_page["history"]], ["started-third", "started-second"])
            self.assertIsNone(next_page["nextBefore"])

    def test_handoff_protects_ignored_file(self):
        from loop import conversation_worktrees as trees
        workspace = self.root / "source"
        workspace.mkdir()
        source = {"path": str(workspace)}
        def git(ws, *args):
            return W.safe_git(ws, list(args))
        def commit(ws):
            git(ws, "-c", "user.name=Harness", "-c", "user.email=test@example.invalid", "commit", "-m", "fixture")
        git(source, "init", "-b", "agent/local")
        (workspace / ".gitignore").write_text("ignored.txt\n")
        (workspace / "ignored.txt").write_text("local bytes")
        git(source, "add", ".gitignore")
        commit(source)
        _, project = W.handle("POST", "/api/v2/projects", {}, {"name": "fixture"}, self.sv)
        _, thread = self.call("POST", body={"title": "fixture", "projectId": project["id"]})
        resources = "/api/v2/projects/" + project["id"] + "/resources"
        _, resource = W.handle("POST", resources, {}, {"path": str(workspace), "kind": "code"}, self.sv)
        self.assertEqual(W.handle("POST", resources + "/" + resource["id"] + "/permission", {},
                                  {"permission": "read", "write": True, "confirm": True}, self.sv)[0], 200)
        self.assertEqual(self.call("POST", "/" + thread["id"] + "/scope",
                                   {"projectId": project["id"], "resourceIds": [resource["id"]]})[0], 200)
        def preview():
            return trees.route(thread["id"], "worktree-session", "GET", {"resource": [resource["id"]]}, {}, self.sv)[1]
        def move(token):
            return self.call("POST", "/" + thread["id"] + "/worktree-session",
                             {"resourceId": resource["id"], "token": token, "confirm": True})
        plan = preview()
        self.assertEqual(move(plan["token"])[0], 200)
        target = Path(plan["target"])
        self.addCleanup(git, source, "worktree", "remove", "--force", str(target))
        (target / "ignored.txt").write_text("incoming bytes")
        git({"path": str(target)}, "add", "-f", "ignored.txt")
        commit({"path": str(target)})
        returning = preview()
        self.assertTrue(any("忽略文件" in reason for reason in returning["blocked"]), returning)
        self.assertEqual(move(returning["token"])[0], 409)
        self.assertEqual((workspace / "ignored.txt").read_text(), "local bytes")
