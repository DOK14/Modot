"""Advertise preview tools using the effective conversation sandbox."""

import os
import unittest

from loop import permissions, workbench
from loop.executor_core import ExecutorCore
from loop.tools import default_registry
from tools import test_agent_code
from tools.test_conversations import ConversationFixture


EXISTING_PREVIEW_TOOLS = {"inspect_application", "stop_application"}
PREVIEW_TOOLS = EXISTING_PREVIEW_TOOLS | {"start_application"}


class PreviewToolVisibilityTests(ConversationFixture, unittest.TestCase):
    setup_code = test_agent_code.AgentCodeTests.setup_code
    grant = test_agent_code.AgentCodeTests.grant

    def setUp(self):
        super().setUp()
        self.setup_code()

    def select_preview_tools(self, mode, sandbox, expected):
        session_id = self.t["id"]
        status, profile = self.call("POST", f"/{session_id}/permissions", {
            "mode": mode,
            "expectedRevision": permissions.profile(session_id)["revision"],
            "confirm": True,
        })
        self.assertEqual(status, 200, profile)
        self.assertEqual(profile["mode"], mode)
        self.session.run_id = workbench.RT.register(self.session.dir, os.getpid())["run_id"]
        self.assertEqual(permissions.run_sandbox(self.session.run_id, session_id), sandbox)

        registry = default_registry(self.execution_root)
        ExecutorCore(self.session, self.execution_root).install(registry)
        self.assertFalse(PREVIEW_TOOLS.intersection(schema["name"] for schema in registry.schemas()))
        choose = registry.get("use_tool_group")
        selection = choose({"group": "applications"})
        self.assertEqual(set(selection["tools"]), expected, selection)
        schemas = {schema["name"]: schema for schema in registry.schemas()}
        self.assertEqual(schemas.keys() & PREVIEW_TOOLS, expected)
        self.assertIsNotNone(registry.get("start_application"))

        application_help = choose.description.split("applications=", 1)[1].split("；", 1)[0]
        if "start_application" in expected:
            self.assertIn("启停", application_help)
        else:
            self.assertIn("查看", application_help)
            self.assertIn("停止", application_help)
            self.assertNotIn("启停", application_help)
        return schemas, application_help

    def test_request_approval_keeps_only_existing_preview_actions_visible(self):
        self.select_preview_tools("ask", "workspace-write", EXISTING_PREVIEW_TOOLS)

    def test_auto_approval_keeps_only_existing_preview_actions_visible(self):
        self.select_preview_tools("auto", "workspace-write", EXISTING_PREVIEW_TOOLS)

    def test_full_access_advertises_start_and_explains_independent_branch_precondition(self):
        repository = workbench.git_status(self.ws)
        self.assertEqual(repository["branch"], "master")
        self.assertTrue(repository["protected"])

        schemas, application_help = self.select_preview_tools("full", "danger-full-access", PREVIEW_TOOLS)
        self.assertIn("启停", application_help)
        self.assertNotIn("功能分支", application_help)
        start_description = schemas["start_application"]["description"]
        self.assertIn("功能分支", start_description)
        self.assertIn("projectRevision", start_description)
