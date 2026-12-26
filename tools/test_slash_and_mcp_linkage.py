#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""斜杠命令 API（/api/v2/commands*）与 Modot Local MCP 技能/插件联动回归测试。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.test_conversations import ConversationFixture  # noqa: E402
from loop import (  # noqa: E402
    cli_engines,
    commands,
    modot_mcp_server as MCP,
    plugin_mcp,
    plugin_runtime,
    plugins,
    projects,
    skills,
    workbench as W,
)
from loop.engines import mcp_bridge  # noqa: E402
from tools import build_compiled_core  # noqa: E402


class CommandsModuleTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.fake_home = self.base / "home"
        self.fake_home.mkdir(parents=True, exist_ok=True)
        self.proj_a = self.base / "proj-a"
        self.proj_b = self.base / "proj-b"
        self.proj_a.mkdir()
        self.proj_b.mkdir()
        self._home_patch = mock.patch.object(commands, "HOME", self.fake_home)
        self._home_patch.start()

    def tearDown(self) -> None:
        self._home_patch.stop()
        self._tmp.cleanup()

    def _write_cmd(self, directory: Path, filename: str, content: str) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        p = directory / filename
        p.write_text(content, encoding="utf-8")
        return p

    def test_discovery_priority_across_claude_and_harness_roots(self) -> None:
        self._write_cmd(
            self.fake_home / ".claude" / "commands",
            "shared.md",
            "---\ndescription: user claude\nargument-hint: <target>\n---\nFROM_USER_CLAUDE $ARGUMENTS",
        )
        self._write_cmd(
            self.fake_home / ".claude" / "commands",
            "only-uc.md",
            "---\ndescription: only user claude\n---\nUC_BODY",
        )
        self._write_cmd(
            self.fake_home / ".harness" / "commands",
            "shared.md",
            "---\ndescription: user harness\nargs: <item>\n---\nFROM_USER_HARNESS $ARGUMENTS",
        )
        self._write_cmd(
            self.fake_home / ".harness" / "commands",
            "uh-vs-pc.md",
            "---\ndescription: user harness\n---\nFROM_USER_HARNESS",
        )
        self._write_cmd(
            self.proj_a / ".claude" / "commands",
            "shared.md",
            "---\ndescription: project claude\n---\nFROM_PROJ_CLAUDE $ARGUMENTS",
        )
        self._write_cmd(
            self.proj_a / ".claude" / "commands",
            "uh-vs-pc.md",
            "---\ndescription: project claude wins over user harness\n---\nFROM_PROJ_CLAUDE",
        )
        self._write_cmd(
            self.proj_a / ".harness" / "commands",
            "shared.md",
            "---\r\ndescription: project harness\r\nargs: 主题\r\n---\r\nFROM_PROJ_HARNESS {{args}}",
        )
        self._write_cmd(
            self.proj_a / ".harness" / "commands",
            "_draft.md",
            "hidden draft",
        )

        # User-only scan: ~/.harness overrides ~/.claude
        user_only = {c["name"]: c for c in commands.scan()}
        self.assertEqual(sorted(user_only), ["only-uc", "shared", "uh-vs-pc"])
        self.assertEqual(user_only["only-uc"]["source"], "claude")
        self.assertEqual(user_only["only-uc"]["level"], "用户")
        self.assertEqual(user_only["shared"]["source"], "harness")
        self.assertEqual(user_only["shared"]["desc"], "user harness")

        # Project scan: project .harness > project .claude > user .harness > user .claude
        with_proj = {c["name"]: c for c in commands.scan(self.proj_a)}
        self.assertNotIn("_draft", with_proj)
        self.assertEqual(with_proj["shared"]["level"], "项目")
        self.assertEqual(with_proj["shared"]["source"], "harness")
        self.assertEqual(with_proj["shared"]["args"], "主题")
        self.assertEqual(with_proj["uh-vs-pc"]["level"], "项目")
        self.assertEqual(with_proj["uh-vs-pc"]["source"], "claude")
        self.assertIn("file", with_proj["shared"])

        # public_scan strips absolute file paths completely
        pub = commands.public_scan([self.proj_a, self.proj_a])
        for row in pub:
            self.assertEqual(
                set(row.keys()),
                {"name", "desc", "args", "level", "chars", "source"},
            )
            self.assertNotIn("file", row)

        # Multiple project roots iterable support
        self._write_cmd(
            self.proj_b / ".harness" / "commands",
            "proj-b-only.md",
            "---\ndescription: second repo\n---\nSECOND_BODY",
        )
        multi = {c["name"]: c for c in commands.public_scan([self.proj_a, self.proj_b])}
        self.assertIn("proj-b-only", multi)
        self.assertEqual(multi["proj-b-only"]["level"], "项目")
        self.assertEqual(multi["proj-b-only"]["source"], "harness")

    def test_render_placeholders_and_append(self) -> None:
        self._write_cmd(
            self.proj_a / ".harness" / "commands",
            "with-dollar.md",
            "Run check for $ARGUMENTS now.",
        )
        self._write_cmd(
            self.proj_a / ".harness" / "commands",
            "with-braces.md",
            "Review {{args}} carefully.",
        )
        self._write_cmd(
            self.proj_a / ".harness" / "commands",
            "plain.md",
            "Summarize recent changes.",
        )

        r1 = commands.render("with-dollar", "module-x", self.proj_a)
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["text"], "Run check for module-x now.")
        self.assertTrue(r1["used_args"])
        self.assertTrue(r1["had_placeholder"])

        r2 = commands.render("/with-braces", "PR #12", self.proj_a)
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["text"], "Review PR #12 carefully.")
        self.assertTrue(r2["used_args"])
        self.assertTrue(r2["had_placeholder"])

        r3 = commands.render("plain", "focus on tests", self.proj_a)
        self.assertTrue(r3["ok"])
        self.assertEqual(r3["text"], "Summarize recent changes.\n\nfocus on tests")
        self.assertTrue(r3["used_args"])
        self.assertFalse(r3["had_placeholder"])

        r4 = commands.render("plain", "", self.proj_a)
        self.assertTrue(r4["ok"])
        self.assertEqual(r4["text"], "Summarize recent changes.")
        self.assertFalse(r4["used_args"])
        self.assertFalse(r4["had_placeholder"])

    def test_security_rejects_traversal_and_escaping_symlinks(self) -> None:
        self._write_cmd(self.proj_a / ".harness" / "commands", "ok.md", "Safe body")
        for bad in ("", "   ", "/", "../secret", "a/b", "a\\b", "//ok", "..", "foo..bar", ".hidden", "C:ok", "ok\x00x"):
            res = commands.load(bad, self.proj_a)
            self.assertFalse(res["ok"], f"expected rejection for {bad!r}")
            self.assertEqual(res.get("code"), "invalid_name")
            if bad.strip().lstrip("/"):
                self.assertIn("不合法", res.get("error", ""))

        # Missing command keeps helpful hint
        miss = commands.load("nonexistent", self.proj_a)
        self.assertFalse(miss["ok"])
        self.assertEqual(miss.get("code"), "command_not_found")
        self.assertIn("ok", miss.get("hint", ""))

        # Symlink escaping command root must be rejected (real symlink if OS permits, else deterministic mock)
        outside = self.base / "secret.md"
        outside.write_text("TOP_SECRET_DATA", encoding="utf-8")
        cmd_dir = self.proj_a / ".harness" / "commands"
        link_path = cmd_dir / "escape.md"
        created_real_link = False
        try:
            os.symlink(outside, link_path)
            created_real_link = True
        except OSError:
            created_real_link = False

        if created_real_link:
            self.assertNotIn("escape", [c["name"] for c in commands.scan(self.proj_a)])
            blocked = commands.load("escape", self.proj_a)
            self.assertFalse(blocked["ok"])
            self.assertEqual(blocked.get("code"), "invalid_name")
            self.assertNotIn("TOP_SECRET_DATA", json.dumps(blocked))
        else:
            fake_link = self._write_cmd(cmd_dir, "escape.md", "placeholder")
            orig_resolve = Path.resolve
            orig_is_symlink = Path.is_symlink

            def patched_is_symlink(p: Path) -> bool:
                if p == fake_link:
                    return True
                return orig_is_symlink(p)

            def patched_resolve(p: Path, strict: bool = False) -> Path:
                if p == fake_link:
                    return outside.resolve()
                return orig_resolve(p, strict=strict)

            with mock.patch.object(Path, "is_symlink", patched_is_symlink), mock.patch.object(
                Path, "resolve", patched_resolve
            ):
                self.assertNotIn("escape", [c["name"] for c in commands.scan(self.proj_a)])
                blocked = commands.load("escape", self.proj_a)
                self.assertFalse(blocked["ok"])
                self.assertEqual(blocked.get("code"), "invalid_name")


class WorkbenchCommandsAndMcpLinkageTests(ConversationFixture, unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.fake_home = self.root / "fake-home"
        self.fake_home.mkdir(parents=True, exist_ok=True)
        self.user_skills_dir = self.root / "user-skills"
        self.user_skills_dir.mkdir(parents=True, exist_ok=True)
        self._cmd_home_patch = mock.patch.object(commands, "HOME", self.fake_home)
        self._cmd_home_patch.start()
        self._skills_env_patch = mock.patch.dict(
            os.environ, {"HARNESS_SKILLS": str(self.user_skills_dir)}, clear=False
        )
        self._skills_env_patch.start()

    def tearDown(self) -> None:
        self._skills_env_patch.stop()
        self._cmd_home_patch.stop()
        super().tearDown()

    def _make_project_with_code(
        self,
        name: str,
        repo_dir: Path,
        *,
        permission: str = "read",
    ) -> tuple[dict, dict]:
        repo_dir.mkdir(parents=True, exist_ok=True)
        _, proj = projects.route("POST", ["projects"], {"name": name})
        _, res = projects.route(
            "POST", ["projects", proj["id"], "resources"], {"path": str(repo_dir), "kind": "code"}
        )
        if permission == "read":
            projects.route(
                "POST",
                ["projects", proj["id"], "resources", res["id"], "permission"],
                {"permission": "read", "confirm": True},
            )
        return proj, res

    def _make_plugin_package(
        self,
        pkg_name: str,
        *,
        skills_map: dict[str, str],
        server_name: str = "remote",
        server_url: str | None = "https://example.invalid/mcp",
    ) -> Path:
        root = self.root / f"pkg-{pkg_name}"
        (root / ".codex-plugin").mkdir(parents=True, exist_ok=True)
        manifest: dict = {"name": pkg_name, "version": "1.0.0", "description": f"Plugin {pkg_name}"}
        if server_url:
            manifest["mcpServers"] = "./.mcp.json"
            (root / ".mcp.json").write_text(
                json.dumps({"mcpServers": {server_name: {"type": "http", "url": server_url}}}),
                encoding="utf-8",
            )
        (root / ".codex-plugin" / "plugin.json").write_text(
            json.dumps(manifest),
            encoding="utf-8",
        )
        for skill_slug, content in skills_map.items():
            sdir = root / "skills" / skill_slug
            sdir.mkdir(parents=True, exist_ok=True)
            (sdir / "SKILL.md").write_text(content, encoding="utf-8")
        return root

    def _install_plugin(self, pkg_dir: Path) -> dict:
        preview = plugins.preview(str(pkg_dir))
        return plugins.install(str(pkg_dir), preview["fingerprint"])

    def _auth_ctx(self, conv_id: str, groups: tuple[str, ...] = ("plugins",)) -> dict:
        return {
            "conversationId": conv_id,
            "runId": "run-test-001",
            "groups": list(groups),
            "external": True,
            "token": "",
        }

    def test_v2_commands_list_and_expand_scoping_and_errors(self) -> None:
        # User-level command
        ucmd = self.fake_home / ".harness" / "commands"
        ucmd.mkdir(parents=True, exist_ok=True)
        (ucmd / "daily.md").write_text("---\ndescription: User daily\n---\nDaily report: $ARGUMENTS", encoding="utf-8")

        # Authorized project command
        proj_dir = self.root / "repo-authorized"
        (proj_dir / ".harness" / "commands").mkdir(parents=True, exist_ok=True)
        (proj_dir / ".harness" / "commands" / "ship.md").write_text(
            "---\ndescription: Ship release\nargs: target\n---\nShip target={{args}}",
            encoding="utf-8",
        )
        (proj_dir / ".claude" / "commands").mkdir(parents=True, exist_ok=True)
        (proj_dir / ".claude" / "commands" / "lint.md").write_text(
            "---\ndescription: Lint check\n---\nRun linter now.",
            encoding="utf-8",
        )

        # Unauthorized code resource inside same project
        denied_dir = self.root / "repo-denied"
        (denied_dir / ".harness" / "commands").mkdir(parents=True, exist_ok=True)
        (denied_dir / ".harness" / "commands" / "secret-cmd.md").write_text(
            "Must never appear", encoding="utf-8"
        )

        proj, res_ok = self._make_project_with_code("cmd-proj", proj_dir, permission="read")
        _, res_denied = projects.route(
            "POST", ["projects", proj["id"], "resources"], {"path": str(denied_dir), "kind": "code"}
        )

        _, thread = self.call("POST")
        cid = thread["id"]
        W.change_registry(
            lambda data: data["threads"][cid].update(
                projectId=proj["id"],
                resourceIds=[res_ok["id"], res_denied["id"]],
            )
        )

        # 1. Empty query -> user-level only
        code, body = W.handle("GET", "/api/v2/commands", {}, {}, self.sv)
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual([c["name"] for c in body["commands"]], ["daily"])
        self.assertNotIn("file", body["commands"][0])

        # 2. conversationId scope -> user + authorized project commands, excluding denied resource
        code, body = W.handle("GET", "/api/v2/commands", {"conversationId": [cid]}, {}, self.sv)
        self.assertEqual(code, 200)
        names = [c["name"] for c in body["commands"]]
        self.assertEqual(names, ["daily", "lint", "ship"])
        self.assertNotIn("secret-cmd", names)

        # 3. projectId scope (new-chat screen) -> user + readable project resources only
        code, body = W.handle("GET", "/api/v2/commands", {"projectId": [proj["id"]]}, {}, self.sv)
        self.assertEqual(code, 200)
        self.assertEqual([c["name"] for c in body["commands"]], ["daily", "lint", "ship"])

        # 4. Unknown conversationId / projectId -> 404
        code, _ = W.handle("GET", "/api/v2/commands", {"conversationId": ["no-such-conv"]}, {}, self.sv)
        self.assertEqual(code, 404)
        code, _ = W.handle("GET", "/api/v2/commands", {"projectId": ["no-such-proj"]}, {}, self.sv)
        self.assertEqual(code, 404)

        # 5. POST /api/v2/commands/expand success (placeholder + append + projectId)
        code, exp = W.handle(
            "POST",
            "/api/v2/commands/expand",
            {},
            {"name": "ship", "args": "v2", "conversationId": cid},
            self.sv,
        )
        self.assertEqual(code, 200)
        self.assertEqual(
            exp,
            {
                "ok": True,
                "name": "ship",
                "text": "Ship target=v2",
                "usedArgs": True,
                "hadPlaceholder": True,
            },
        )

        code, exp2 = W.handle(
            "POST",
            "/api/v2/commands/expand",
            {},
            {"name": "lint", "args": "src/", "projectId": proj["id"]},
            self.sv,
        )
        self.assertEqual(code, 200)
        self.assertEqual(exp2["text"], "Run linter now.\n\nsrc/")
        self.assertTrue(exp2["usedArgs"])
        self.assertFalse(exp2["hadPlaceholder"])

        # 6. POST /api/v2/commands/expand errors (404 not found, 400 invalid name)
        code, err_nf = W.handle(
            "POST",
            "/api/v2/commands/expand",
            {},
            {"name": "missing-cmd", "conversationId": cid},
            self.sv,
        )
        self.assertEqual(code, 404)
        self.assertEqual(err_nf["code"], "command_not_found")

        for bad_name in ("", "   ", "../evil", "a/b", ".hidden"):
            code, err_bad = W.handle(
                "POST",
                "/api/v2/commands/expand",
                {},
                {"name": bad_name, "conversationId": cid},
                self.sv,
            )
            self.assertEqual(code, 400, f"expected 400 for {bad_name!r}, got {code}: {err_bad}")
            self.assertEqual(err_bad["code"], "invalid_command")

    def test_mcp_tool_catalog_and_preamble_include_skill_tools(self) -> None:
        by_name = {t["name"]: t for t in MCP.TOOL_CATALOG}
        self.assertIn("modot_list_skills", by_name)
        self.assertIn("modot_read_skill", by_name)
        self.assertEqual(by_name["modot_list_skills"]["group"], "plugins")
        self.assertEqual(by_name["modot_read_skill"]["group"], "plugins")
        self.assertEqual(by_name["modot_read_skill"]["inputSchema"]["required"], ["name"])
        self.assertIn("source_token", by_name["modot_read_skill"]["inputSchema"]["properties"])

        plugin_tools = {t["name"] for t in MCP.enabled_tools(["plugins"])}
        self.assertTrue({"modot_inspect_plugin_tools", "modot_call_plugin_tool", "modot_list_skills", "modot_read_skill"} <= plugin_tools)
        sup_tools = {t["name"] for t in MCP.enabled_tools(["supervision"])}
        self.assertNotIn("modot_list_skills", sup_tools)
        self.assertNotIn("modot_read_skill", sup_tools)

        srv = MCP.ModotMcpServer(groups=["supervision"], call_handler=lambda n, a: {"ok": True})
        blocked = srv.invoke_tool("modot_list_skills", {})
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["code"], "tool_not_enabled")

        preamble = cli_engines.build_runtime_context_preamble("codex", "conv-123")
        for token in (
            "modot_inspect_plugin_tools",
            "modot_call_plugin_tool",
            "modot_list_skills",
            "modot_read_skill",
        ):
            self.assertIn(token, preamble)

    def test_mcp_bridge_list_read_skills_and_inspect_plugins(self) -> None:
        # 1. Prepare local skills: user skill, project override, long paginated skill, disabled & unsupported skills
        (self.user_skills_dir / "shared-skill").mkdir(parents=True)
        (self.user_skills_dir / "shared-skill" / "SKILL.md").write_text(
            "---\nname: shared-skill\ndescription: User version\n---\nUSER_SKILL_BODY",
            encoding="utf-8",
        )
        (self.user_skills_dir / "long-local").mkdir(parents=True)
        long_body = ("LOCAL_CHUNK_" * 2000) + "LOCAL_END_MARKER"
        (self.user_skills_dir / "long-local" / "SKILL.md").write_text(
            f"---\nname: long-local\ndescription: Paginated local skill\n---\n{long_body}",
            encoding="utf-8",
        )
        (self.user_skills_dir / "manual-only").mkdir(parents=True)
        (self.user_skills_dir / "manual-only" / "SKILL.md").write_text(
            "---\nname: manual-only\ndescription: User manual only\ndisable-model-invocation: true\n---\nSECRET_MANUAL",
            encoding="utf-8",
        )
        (self.user_skills_dir / "override-blocked").mkdir(parents=True)
        (self.user_skills_dir / "override-blocked" / "SKILL.md").write_text(
            "---\nname: override-blocked\ndescription: User allows model\n---\nUSER_FALLBACK_MUST_NOT_LEAK",
            encoding="utf-8",
        )
        (self.user_skills_dir / "unsupported-local").mkdir(parents=True)
        (self.user_skills_dir / "unsupported-local" / "SKILL.md").write_text(
            "---\nname: unsupported-local\ndescription: Needs hooks\nhooks: true\n---\nUNSUPPORTED",
            encoding="utf-8",
        )

        proj_dir = self.root / "skill-project"
        (proj_dir / ".harness" / "skills" / "shared-skill").mkdir(parents=True)
        (proj_dir / ".harness" / "skills" / "shared-skill" / "SKILL.md").write_text(
            "---\nname: shared-skill\ndescription: Project override version\n---\nPROJECT_SKILL_BODY",
            encoding="utf-8",
        )
        (proj_dir / ".harness" / "skills" / "override-blocked").mkdir(parents=True)
        (proj_dir / ".harness" / "skills" / "override-blocked" / "SKILL.md").write_text(
            "---\nname: override-blocked\ndescription: Project disables model\ndisable-model-invocation: true\n---\nBLOCKED_BY_PROJECT",
            encoding="utf-8",
        )

        denied_proj_dir = self.root / "denied-skill-project"
        (denied_proj_dir / ".harness" / "skills" / "denied-repo-skill").mkdir(parents=True)
        (denied_proj_dir / ".harness" / "skills" / "denied-repo-skill" / "SKILL.md").write_text(
            "---\nname: denied-repo-skill\ndescription: Must not leak\n---\nDENIED_BODY",
            encoding="utf-8",
        )

        proj, res_ok = self._make_project_with_code("skill-proj", proj_dir, permission="read")
        _, res_denied = projects.route(
            "POST", ["projects", proj["id"], "resources"], {"path": str(denied_proj_dir), "kind": "code"}
        )

        # 2. Install two plugins: one enabled with skills (including long + manual-only + unsupported), one disabled
        long_plugin_text = ("PLUGIN_PAGE_" * 900) + "PLUGIN_END_MARKER"
        pkg_enabled_dir = self._make_plugin_package(
            "alpha-pack",
            skills_map={
                "alpha-guide": f"---\nname: alpha-guide\ndescription: Alpha plugin workflow\n---\n{long_plugin_text}",
                "alpha-manual": "---\nname: alpha-manual\ndescription: Manual only plugin skill\ndisable-model-invocation: true\n---\nPLUGIN_MANUAL_SECRET",
                "alpha-hooks": "---\nname: alpha-hooks\ndescription: Unsupported hook skill\ncontext: fork\n---\nUNSUPPORTED",
            },
        )
        pkg_disabled_dir = self._make_plugin_package(
            "beta-pack",
            skills_map={
                "beta-guide": "---\nname: beta-guide\ndescription: Disabled plugin skill\n---\nBETA_SECRET",
            },
        )
        pkg_late_dir = self._make_plugin_package(
            "gamma-pack",
            skills_map={
                "gamma-guide": "---\nname: gamma-guide\ndescription: Enabled after turn start\n---\nGAMMA_LATE",
            },
        )

        p_alpha = self._install_plugin(pkg_enabled_dir)
        p_alpha = plugins.change(
            p_alpha["id"],
            {"expectedRevision": p_alpha["revision"], "skillsEnabled": True, "confirm": True},
        )
        p_beta = self._install_plugin(pkg_disabled_dir)
        p_gamma = self._install_plugin(pkg_late_dir)

        _, thread = self.call("POST")
        cid = thread["id"]
        W.change_registry(
            lambda data: data["threads"][cid].update(
                projectId=proj["id"],
                resourceIds=[res_ok["id"], res_denied["id"]],
            )
        )
        # Freeze turn snapshot BEFORE enabling gamma-pack
        projects.snapshot(cid)
        p_gamma = plugins.change(
            p_gamma["id"],
            {"expectedRevision": p_gamma["revision"], "skillsEnabled": True, "confirm": True},
        )

        ctx = self._auth_ctx(cid)

        # 3. modot_inspect_plugin_tools listing includes skillsEnabled & skillCount
        insp = mcp_bridge.dispatch_mcp_call(
            ctx, {"tool": "modot_inspect_plugin_tools", "arguments": {}}, self.sv
        )
        self.assertTrue(insp["ok"])
        by_pid = {row["pluginId"]: row for row in insp["plugins"]}
        self.assertTrue(by_pid[p_alpha["id"]]["skillsEnabled"])
        self.assertEqual(by_pid[p_alpha["id"]]["skillCount"], 3)
        self.assertFalse(by_pid[p_beta["id"]]["skillsEnabled"])
        self.assertEqual(by_pid[p_beta["id"]]["skillCount"], 1)

        # 4. modot_list_skills returns local + turn-enabled plugin skills only
        listed = mcp_bridge.dispatch_mcp_call(
            ctx, {"tool": "modot_list_skills", "arguments": {}}, self.sv
        )
        self.assertTrue(listed["ok"])
        skill_keys = {(s["source"], s["name"]) for s in listed["skills"]}
        self.assertEqual(
            skill_keys,
            {
                ("local", "long-local"),
                ("local", "shared-skill"),
                ("plugin", "alpha-guide"),
            },
        )
        for s in listed["skills"]:
            self.assertNotIn("dir", s)
        shared_entry = next(s for s in listed["skills"] if s["name"] == "shared-skill")
        self.assertEqual(shared_entry["level"], "项目")
        self.assertEqual(shared_entry["description"], "Project override version")

        # Query filtering works across local and plugin skills
        q_res = mcp_bridge.dispatch_mcp_call(
            ctx, {"tool": "modot_list_skills", "arguments": {"query": "alpha"}}, self.sv
        )
        self.assertTrue(q_res["ok"])
        self.assertEqual([s["name"] for s in q_res["skills"]], ["alpha-guide"])

        # 5. modot_read_skill local: project override wins + no dir leaked
        local_read = mcp_bridge.dispatch_mcp_call(
            ctx, {"tool": "modot_read_skill", "arguments": {"name": "shared-skill"}}, self.sv
        )
        self.assertTrue(local_read["ok"])
        self.assertEqual(local_read["source"], "local")
        self.assertEqual(local_read["level"], "项目")
        self.assertIn("PROJECT_SKILL_BODY", local_read["body"])
        self.assertNotIn("USER_SKILL_BODY", local_read["body"])
        self.assertNotIn("dir", local_read)

        # Local pagination requires source_token on offset > 0 and works seamlessly when provided
        lp1 = mcp_bridge.dispatch_mcp_call(
            ctx, {"tool": "modot_read_skill", "arguments": {"name": "long-local", "offset": 0}}, self.sv
        )
        self.assertTrue(lp1["ok"])
        self.assertTrue(lp1["truncated"])
        self.assertTrue(lp1["hasMore"])
        self.assertEqual(lp1["nextOffset"], 20000)
        self.assertTrue(lp1["source_token"])

        lp_no_tok = mcp_bridge.dispatch_mcp_call(
            ctx, {"tool": "modot_read_skill", "arguments": {"name": "long-local", "offset": 20000}}, self.sv
        )
        self.assertFalse(lp_no_tok["ok"])
        self.assertEqual(lp_no_tok["code"], "skill_changed")

        lp2 = mcp_bridge.dispatch_mcp_call(
            ctx,
            {
                "tool": "modot_read_skill",
                "arguments": {
                    "name": "long-local",
                    "offset": lp1["nextOffset"],
                    "source_token": lp1["source_token"],
                },
            },
            self.sv,
        )
        self.assertTrue(lp2["ok"])
        self.assertFalse(lp2["truncated"])
        self.assertIn("LOCAL_END_MARKER", lp2["body"])

        # Local disable-model-invocation blocked (both standalone and project-overriding-user)
        for blocked_name in ("manual-only", "override-blocked", "unsupported-local", "denied-repo-skill"):
            res = mcp_bridge.dispatch_mcp_call(
                ctx, {"tool": "modot_read_skill", "arguments": {"name": blocked_name}}, self.sv
            )
            self.assertFalse(res["ok"], f"expected {blocked_name} to be blocked")

        # 6. modot_read_skill plugin: enabled + paginated
        pp1 = mcp_bridge.dispatch_mcp_call(
            ctx,
            {"tool": "modot_read_skill", "arguments": {"name": "alpha-guide", "plugin_id": p_alpha["id"]}},
            self.sv,
        )
        self.assertTrue(pp1["ok"])
        self.assertEqual(pp1["source"], "plugin")
        self.assertTrue(pp1["hasMore"])
        self.assertIsNotNone(pp1["nextOffset"])

        pp2 = mcp_bridge.dispatch_mcp_call(
            ctx,
            {
                "tool": "modot_read_skill",
                "arguments": {
                    "name": "alpha-guide",
                    "plugin_id": p_alpha["id"],
                    "offset": pp1["nextOffset"],
                },
            },
            self.sv,
        )
        self.assertTrue(pp2["ok"])
        self.assertFalse(pp2["hasMore"])
        self.assertIn("PLUGIN_END_MARKER", pp2["text"])

        # Plugin disable-model-invocation & unsupported blocked
        for pname in ("alpha-manual", "alpha-hooks"):
            res = mcp_bridge.dispatch_mcp_call(
                ctx,
                {"tool": "modot_read_skill", "arguments": {"name": pname, "plugin_id": p_alpha["id"]}},
                self.sv,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["code"], "plugin_skill")
            self.assertEqual(res["httpStatus"], 403)

        # Disabled plugin & post-snapshot enabled plugin blocked
        for pid_blocked, sname in ((p_beta["id"], "beta-guide"), (p_gamma["id"], "gamma-guide")):
            res = mcp_bridge.dispatch_mcp_call(
                ctx,
                {"tool": "modot_read_skill", "arguments": {"name": sname, "plugin_id": pid_blocked}},
                self.sv,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["code"], "plugin_denied")
            self.assertEqual(res["httpStatus"], 403)

        # Mid-turn revocation of alpha-pack immediately blocks further reads
        plugins.change(
            p_alpha["id"],
            {"expectedRevision": p_alpha["revision"], "skillsEnabled": False},
        )
        revoked = mcp_bridge.dispatch_mcp_call(
            ctx,
            {"tool": "modot_read_skill", "arguments": {"name": "alpha-guide", "plugin_id": p_alpha["id"]}},
            self.sv,
        )
        self.assertFalse(revoked["ok"])
        self.assertEqual(revoked["code"], "plugin_denied")
        self.assertEqual(revoked["httpStatus"], 403)

    def test_mcp_bridge_inspect_and_call_paginate_and_match_nested_spec(self) -> None:
        _, thread = self.call("POST")
        cid = thread["id"]
        ctx = self._auth_ctx(cid)

        all_rows = [
            {
                "spec": {
                    "name": f"host_tool_{i:02d}",
                    "description": f"Synthetic host operation #{i}",
                    "inputSchema": {"type": "object", "properties": {}},
                },
                "schemaHash": f"sha_{i:02d}",
                "callable": True,
                "requiresHuman": False,
                "notice": "",
            }
            for i in range(55)
        ]

        inspect_calls: list[dict] = []
        call_invocations: list[dict] = []

        def fake_invoke(ident, operation, args, validate_live=None, **_kw):
            if operation == "inspect":
                inspect_calls.append(dict(args))
                after = int(args.get("after") or 0)
                chunk = all_rows[after:after + 40]
                return {
                    "ok": True,
                    "pluginId": args["plugin_id"],
                    "server": args["server"],
                    "catalogHash": "cat-hash-55",
                    "tools": chunk,
                    "next": after + len(chunk),
                    "hasMore": (after + len(chunk)) < len(all_rows),
                    "total": len(all_rows),
                }
            if operation == "call":
                call_invocations.append(dict(args))
                return {"ok": True, "tool": args["tool"], "schemaHash": args["schema_hash"], "result": {"done": True}}
            raise AssertionError(f"unexpected op {operation}")

        with mock.patch.object(plugin_runtime, "invoke", side_effect=fake_invoke):
            # 1. Full inspect paginates across >40 tools without dropping tools #41..#55
            full_res = mcp_bridge.dispatch_mcp_call(
                ctx,
                {"tool": "modot_inspect_plugin_tools", "arguments": {"plugin_id": "pid-host", "server": "host"}},
                self.sv,
            )
            self.assertTrue(full_res["ok"])
            self.assertEqual(len(full_res["tools"]), 55)
            self.assertFalse(full_res["hasMore"])
            self.assertEqual(len(inspect_calls), 2)
            self.assertEqual(inspect_calls[1].get("after"), 40)
            self.assertEqual(inspect_calls[1].get("catalog_hash"), "cat-hash-55")

            # 2. Query matches nested spec.name and spec.description on page 2
            by_name = mcp_bridge.dispatch_mcp_call(
                ctx,
                {
                    "tool": "modot_inspect_plugin_tools",
                    "arguments": {"plugin_id": "pid-host", "server": "host", "query": "host_tool_48"},
                },
                self.sv,
            )
            self.assertTrue(by_name["ok"])
            self.assertEqual([t["spec"]["name"] for t in by_name["tools"]], ["host_tool_48"])

            by_desc = mcp_bridge.dispatch_mcp_call(
                ctx,
                {
                    "tool": "modot_inspect_plugin_tools",
                    "arguments": {"plugin_id": "pid-host", "server": "host", "query": "operation #52"},
                },
                self.sv,
            )
            self.assertTrue(by_desc["ok"])
            self.assertEqual([t["spec"]["name"] for t in by_desc["tools"]], ["host_tool_52"])

            # 3. modot_call_plugin_tool without schema_hash finds tool #49 on page 2 via spec.name
            call_res = mcp_bridge.dispatch_mcp_call(
                ctx,
                {
                    "tool": "modot_call_plugin_tool",
                    "arguments": {
                        "plugin_id": "pid-host",
                        "server": "host",
                        "tool": "host_tool_49",
                        "arguments": {"k": "v"},
                    },
                },
                self.sv,
            )
            self.assertTrue(call_res["ok"])
            self.assertEqual(len(call_invocations), 1)
            self.assertEqual(call_invocations[0]["tool"], "host_tool_49")
            self.assertEqual(call_invocations[0]["schema_hash"], "sha_49")

    def test_plugin_mcp_readonly_hint_allows_omitted_destructive_and_keeps_true_fail_closed(self) -> None:
        self.assertTrue(
            plugin_mcp.readonly(
                {"name": "list_items", "annotations": {"readOnlyHint": True}},
                endpoint="http://127.0.0.1:43123/mcp",
            )
        )
        self.assertTrue(
            plugin_mcp.readonly(
                {"name": "get_item", "annotations": {"readOnlyHint": True, "destructiveHint": False}},
                endpoint="https://example.invalid/mcp",
            )
        )
        self.assertTrue(
            plugin_mcp.readonly(
                {"name": "get_item_none", "annotations": {"readOnlyHint": True, "destructiveHint": None}},
                endpoint="https://example.invalid/mcp",
            )
        )
        self.assertFalse(
            plugin_mcp.readonly(
                {"name": "danger", "annotations": {"readOnlyHint": True, "destructiveHint": True}},
                endpoint="http://127.0.0.1:43123/mcp",
            )
        )
        self.assertFalse(
            plugin_mcp.readonly(
                {"name": "malformed", "annotations": {"readOnlyHint": True, "destructiveHint": "false"}},
                endpoint="http://127.0.0.1:43123/mcp",
            )
        )
        self.assertFalse(plugin_mcp.readonly({"name": "write", "annotations": {"readOnlyHint": False}}))
        self.assertFalse(plugin_mcp.readonly({"name": "unannotated"}))

    def test_cli_engines_disable_desktop_tools_and_host_mcp_preamble(self) -> None:
        pkg_dir = self._make_plugin_package(
            "host-ops",
            skills_map={"host-guide": "---\nname: host-guide\ndescription: Host guide\n---\nGUIDE"},
            server_name="host",
            server_url="http://127.0.0.1:43123/mcp",
        )
        p_host = self._install_plugin(pkg_dir)
        p_host = plugins.change(
            p_host["id"],
            {
                "expectedRevision": p_host["revision"],
                "remoteEnabled": True,
                "skillsEnabled": True,
                "confirm": True,
            },
        )
        _, thread = self.call("POST")
        cid = thread["id"]
        projects.snapshot(cid)

        # Standalone default: no host boundary when MODOT_HOST_PREFER_MCP is unset
        clean_env = {
            "MODOT_DISABLE_DESKTOP_TOOLS": "",
            "MODOT_HOST_PREFER_MCP": "",
            "MODOT_HOST_APP_NAME": "",
            "MODOT_HOST_MCP_PLUGINS": "",
        }
        with mock.patch.dict(os.environ, clean_env, clear=False):
            self.assertIn("desktop", cli_engines._effective_cli_mcp_groups())
            stand_pre = cli_engines.build_runtime_context_preamble("codex", cid)
            self.assertIn("本轮已启用 Modot 插件索引", stand_pre)
            self.assertIn(p_host["id"], stand_pre)
            self.assertIn("MCP 插件优先于桌面操控", stand_pre)
            self.assertNotIn("嵌入式宿主边界", stand_pre)

        # Embedded host mode: desktop stripped across CLI groups, MCP server, and bridge; host boundary injected
        host_env = {
            "MODOT_DISABLE_DESKTOP_TOOLS": "1",
            "MODOT_HOST_PREFER_MCP": "1",
            "MODOT_HOST_APP_NAME": "DemoHostApp",
            "MODOT_HOST_MCP_PLUGINS": "host-ops",
        }
        with mock.patch.dict(os.environ, host_env, clear=False):
            self.assertNotIn("desktop", cli_engines._effective_cli_mcp_groups())
            snippets = cli_engines.external_mcp_snippets("http://127.0.0.1:18791")
            self.assertNotIn("desktop", snippets["groups"])
            self.assertNotIn("desktop", snippets["mcpJson"])

            self.assertNotIn("desktop", MCP.parse_groups_env("desktop,plugins"))
            self.assertFalse(any(t["name"].startswith("desktop_") for t in MCP.enabled_tools(["desktop", "plugins"])))
            srv = MCP.ModotMcpServer(groups=["desktop", "plugins"], call_handler=lambda n, a: {"ok": True})
            self.assertEqual(srv.invoke_tool("desktop_list_targets", {})["code"], "tool_not_enabled")

            ctx_desk = self._auth_ctx(cid, groups=("desktop", "plugins"))
            denied_desk = mcp_bridge.dispatch_mcp_call(
                ctx_desk, {"tool": "desktop_list_targets", "arguments": {}}, self.sv
            )
            self.assertFalse(denied_desk["ok"])
            self.assertEqual(denied_desk["code"], "group_disabled")

            host_pre = cli_engines.build_runtime_context_preamble("codex", cid)
            self.assertIn("嵌入式宿主边界（DemoHostApp）", host_pre)
            self.assertIn("host-ops", host_pre)
            self.assertIn("禁止走 Computer Use", host_pre)
            self.assertIn("已禁用桌面操控工具", host_pre)
            self.assertNotIn("Windows 桌面操控（Computer Use）", host_pre)

    def test_compiled_core_manifest_includes_commands_and_base_packages(self) -> None:
        self.assertIn("loop.commands", build_compiled_core.BASE_INCLUDE_MODULES)
        self.assertTrue(
            {"loop.workbench_parts", "loop.tool_impl", "loop.desktop_cu"}
            <= set(build_compiled_core.BASE_INCLUDE_PACKAGES)
        )
        self.assertEqual(tuple(build_compiled_core.CLIHUB_INCLUDE_PACKAGES), ("loop.engines",))


if __name__ == "__main__":
    unittest.main()
