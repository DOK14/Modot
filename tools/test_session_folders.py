"""Nested ASCII session folders, worktree binding, index/transcript/asset sync, and location resolve API."""
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from loop import (
    archived_conversations,
    artifacts,
    checkout_reclaim,
    managed_checkouts,
    project_workroom,
    projects,
    session_folders,
    work_folders,
    workbench as W,
)
from tools.test_conversations import ConversationFixture


def _init_repo(path: Path):
    path.mkdir(parents=True, exist_ok=True)
    ws = {"path": str(path)}
    W.git(ws, ["init", "-b", "main"])
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    W.git(ws, ["add", "."])
    W.git(ws, ["-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "init"])
    return ws


class SessionFolderTests(ConversationFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        data = self.root / "data"
        data.mkdir()
        p = patch.object(W.P, "data_root", return_value=data)
        p.start()
        self.addCleanup(p.stop)
        r = patch("loop.code_service.RuntimeView._resolve_sid", side_effect=self.sv._resolve_sid)
        r.start()
        self.addCleanup(r.stop)
        work = self.root / "my-work-root"
        work.mkdir()
        work_folders.configure(str(work))
        self.work_root = work

    def test_ascii_slugs_collision_and_chinese_project_index_clarity(self):
        repo_en = self.root / "Modot"
        _init_repo(repo_en)
        proj_en = projects.route("POST", ["projects"], {"path": str(repo_en), "confirm": True})[1]

        repo_dup = self.root / "dup" / "Modot"
        _init_repo(repo_dup)
        proj_dup = projects.route("POST", ["projects"], {"path": str(repo_dup), "confirm": True})[1]

        repo_cn = self.root / "中文项目"
        _init_repo(repo_cn)
        proj_cn = projects.route("POST", ["projects"], {"path": str(repo_cn), "confirm": True})[1]

        slug_en = session_folders.ensure_project_slug(proj_en["id"])
        slug_dup = session_folders.ensure_project_slug(proj_dup["id"])
        slug_cn = session_folders.ensure_project_slug(proj_cn["id"])

        self.assertEqual(slug_en, "Modot")
        self.assertTrue(slug_dup.startswith("Modot-") and slug_dup != slug_en)
        self.assertTrue(slug_cn.startswith("proj-"))
        for slug in (slug_en, slug_dup, slug_cn):
            self.assertTrue(slug.isascii(), slug)

        # Resolving project-sessions prepares the dir and updates `_INDEX.md` with human-readable Chinese names & paths.
        code, res_cn = project_workroom.route("POST", ["locations", "resolve"], {}, {
            "target": "project-sessions",
            "projectId": proj_cn["id"],
        })
        self.assertEqual(code, 200)
        self.assertTrue(Path(res_cn["path"]).is_dir())
        top_index = (self.work_root / "sessions" / "_INDEX.md").read_text(encoding="utf-8")
        self.assertIn(slug_cn, top_index)
        self.assertIn("中文项目", top_index)
        self.assertIn(str(repo_cn), top_index)
        proj_index = (Path(res_cn["path"]) / "_INDEX.md").read_text(encoding="utf-8")
        self.assertIn("中文项目", proj_index)
        self.assertIn(str(repo_cn), proj_index)

    def test_worktrees_bind_inside_conversation_folder_and_reclaim_cleanly(self):
        repo = self.root / "demo-repo"
        _init_repo(repo)
        proj = projects.route("POST", ["projects"], {"path": str(repo), "confirm": True})[1]
        origin = proj["folderResourceId"]
        chat_id = self.call("POST", body={"projectId": proj["id"], "title": "排查登录问题"})[1]["id"]

        code, view = self.call("POST", f"/{chat_id}/worktree-session", {
            "operation": "create",
            "resourceId": origin,
            "name": "登录修复",
            "source": "committed",
        })
        self.assertEqual(code, 200, view)
        wt_item = next(item for item in view["items"] if item["id"] != origin)
        wt_path = Path(wt_item["path"])
        self.assertTrue(wt_path.is_dir())
        self.assertTrue(str(wt_path).isascii(), str(wt_path))
        self.assertEqual(wt_path.parent.name, "worktrees")
        expected_session_dir = self.work_root / "sessions" / "demo-repo" / session_folders.conversation_dir_name(chat_id)
        self.assertEqual(wt_path.parent.parent, expected_session_dir)

        # Project index should show the conversation title and worktree count.
        proj_index = (self.work_root / "sessions" / "demo-repo" / "_INDEX.md").read_text(encoding="utf-8")
        self.assertIn("排查登录问题", proj_index)
        self.assertIn(expected_session_dir.name, proj_index)

        # Locations API exposes the worktree and resolves it cleanly.
        code, locs = W.conversation_route("GET", ["conversations", "threads", chat_id, "locations"], {}, {}, self.sv)
        self.assertEqual(code, 200)
        self.assertEqual(len(locs["worktrees"]), 1)
        self.assertEqual(locs["worktrees"][0]["path"], str(wt_path))
        self.assertTrue(locs["worktrees"][0]["active"])

        code, resolved = project_workroom.route("POST", ["locations", "resolve"], {}, {
            "target": "conversation-worktree",
            "conversationId": chat_id,
        })
        self.assertEqual(code, 200)
        self.assertEqual(Path(resolved["path"]), wt_path)

        # Verify checkout_reclaim recognizes the nested worktree path as managed.
        self.assertTrue(session_folders.is_managed_worktree_path(
            wt_path, checkout_base=managed_checkouts.checkout_root(),
            thread=W.registry()["threads"][chat_id],
        ))
        # Legacy flat path format also remains recognized for backward compatibility.
        legacy = session_folders.legacy_checkout_root() / ("chat-" + "a" * 24)
        self.assertTrue(session_folders.is_managed_worktree_path(legacy))

    def test_conversation_resolve_syncs_assets_transcript_and_rejects_invalid(self):
        repo = self.root / "atlas-app"
        _init_repo(repo)
        proj = projects.route("POST", ["projects"], {"path": str(repo), "confirm": True})[1]
        chat_id = self.call("POST", body={"projectId": proj["id"], "title": "生成发布报告"})[1]["id"]

        # Create sample events.jsonl for transcript sync.
        run_dir = W.P.data_root() / "runs" / chat_id
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "events.jsonl").write_text(
            json.dumps({"act": "user", "text": "帮我总结一下今天的改动", "t": "19:30:00"}, ensure_ascii=False) + "\n"
            + json.dumps({"act": "say", "role": "executor", "text": "今天完成了目录嵌套重构。", "t": "19:30:05"}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

        # Publish an artifact for this conversation.
        published = artifacts.publish(
            chat_id,
            {"title": "发布总结", "format": "markdown", "text": "# 总结\n一切正常\n"},
            {"actor": "user"},
        )
        aid = published["id"]

        # Resolve conversation-artifact lazily prepares assets/ and returns mode="reveal" for the exact file.
        code, res_art = project_workroom.route("POST", ["locations", "resolve"], {}, {
            "target": "conversation-artifact",
            "conversationId": chat_id,
            "artifactId": aid,
        })
        self.assertEqual(code, 200)
        self.assertEqual(res_art["mode"], "reveal")
        art_path = Path(res_art["path"])
        self.assertTrue(art_path.is_file())
        self.assertEqual(art_path.name, "发布总结.md")
        self.assertEqual(art_path.parent.name, "assets")

        # Unknown or missing artifactId is rejected cleanly.
        with self.assertRaises(W.Problem) as missing_err:
            project_workroom.route("POST", ["locations", "resolve"], {}, {
                "target": "conversation-artifact",
                "conversationId": chat_id,
                "artifactId": "0" * 32,
            })
        self.assertEqual(missing_err.exception.status, 404)

        # Resolve conversation folder — returns the same nested dir and writes transcript.md.
        code, res = project_workroom.route("POST", ["locations", "resolve"], {}, {
            "target": "conversation-folder",
            "conversationId": chat_id,
        })
        self.assertEqual(code, 200)
        sdir = Path(res["path"])
        self.assertTrue(sdir.is_dir())
        self.assertEqual(art_path, (sdir / "assets" / "发布总结.md").resolve())
        transcript = (sdir / "transcript.md").read_text(encoding="utf-8")
        self.assertIn("生成发布报告", transcript)
        self.assertIn("atlas-app", transcript)
        self.assertIn("今天完成了目录嵌套重构", transcript)

        # Revoking artifact read permission blocks revealing it even though the mirrored file already exists.
        W.change_registry(lambda reg: reg["threads"][chat_id]["artifacts"][aid].update(permission="revoked"))
        with self.assertRaises(W.Problem) as revoked_err:
            project_workroom.route("POST", ["locations", "resolve"], {}, {
                "target": "conversation-artifact",
                "conversationId": chat_id,
                "artifactId": aid,
            })
        self.assertEqual(revoked_err.exception.status, 404)

        # Reveal transcript returns mode="reveal".
        code, res_t = project_workroom.route("POST", ["locations", "resolve"], {}, {
            "target": "conversation-transcript",
            "conversationId": chat_id,
        })
        self.assertEqual(code, 200)
        self.assertEqual(res_t["mode"], "reveal")
        self.assertEqual(Path(res_t["path"]), sdir / "transcript.md")

        # Global targets and project-source resolve cleanly.
        for global_target in ("work-root", "projects-root", "sessions-root", "data-root"):
            code, g = project_workroom.route("POST", ["locations", "resolve"], {}, {"target": global_target})
            self.assertEqual(code, 200, global_target)
            self.assertTrue(Path(g["path"]).is_dir())
        code, psrc = project_workroom.route("POST", ["locations", "resolve"], {}, {
            "target": "project-source",
            "projectId": proj["id"],
        })
        self.assertEqual(code, 200)
        self.assertEqual(Path(psrc["path"]), repo.resolve())

        # Reject unknown target or extra client-supplied path field.
        with self.assertRaises(W.Problem):
            project_workroom.route("POST", ["locations", "resolve"], {}, {"target": "arbitrary", "path": "C:\\Windows"})
        with self.assertRaises(W.Problem):
            project_workroom.route("POST", ["locations", "resolve"], {}, {
                "target": "work-root",
                "path": "C:\\Windows",
            })

        # Archiving and deleting the conversation cleans up its owned sessionDir without touching the project repo!
        W.change_registry(lambda reg: reg["threads"][chat_id].update(archived=True))
        code, deleted = archived_conversations.delete(chat_id, {"confirm": True})
        self.assertEqual(code, 200, deleted)
        self.assertFalse(sdir.exists())
        self.assertTrue((repo / "README.md").is_file())


if __name__ == "__main__":
    unittest.main(verbosity=2)
