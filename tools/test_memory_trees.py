"""Shared-root isolation, real tree selection, CAS and retained versions."""

import unittest
from unittest.mock import patch
from uuid import uuid4
from tools.test_conversations import ConversationFixture
from loop import workbench as W, memory_service as M


class ConversationMemorySources(ConversationFixture, unittest.TestCase):
    def attach(self, ident):
        source = self.root / "memo.txt"
        source.write_text("local note", encoding="utf-8")
        rid = uuid4().hex
        path = f"/{ident}/attachments"
        status, item = self.call("POST", path, dict(referencePath=str(source), importId=rid, staged=True))
        self.assertEqual(status, 200, item)
        self.assertEqual(self.call("POST", path, dict(activate=rid))[0], 200)
        return rid

    def save(self, ident, scope="session"):
        store = M.target(ident, scope=scope)[0]
        status, result = self.call("POST", f"/{ident}/memory", dict(
            operation="upsert", scope=scope, expectedRevision=store.load()["revision"],
            title="Note", body="Use the second draft",
        ))
        self.assertEqual(status, 200, result)
        return result["id"]

    def read(self, ident, node_id):
        status, view = self.call("GET", f"/{ident}/memory")
        self.assertEqual(status, 200, view)
        return next(n for n in view["nodes"] if n["id"] == node_id)

    def test_standalone_uses_its_own_work_folder_as_a_source(self):
        ident = self.call("POST", body=dict(workFolder=True))[1]["id"]
        node = self.read(ident, self.save(ident))
        self.assertEqual(node["body"], "Use the second draft")
        self.assertEqual(node["sources"][0]["resourceIds"], [M.projects.conversation(ident)["workResource"]["id"]])

    def test_standalone_with_default_work_folder_and_attachment(self):
        ident = self.call("POST", body=dict(workFolder=True))[1]["id"]
        rid = self.attach(ident)
        node_id = self.save(ident)
        node = self.read(ident, node_id)
        self.assertEqual(node["body"], "Use the second draft")
        self.assertTrue(node["selected"])
        self.assertIn(rid, node["sources"][0]["resourceIds"])
        self.assertEqual(M.model_page(ident, node_id=node_id)["nodes"][0]["body"], node["body"])
        self.assertEqual(self.call("POST", f"/{ident}/attachments", dict(remove=rid))[0], 200)
        self.assertEqual(self.read(ident, node_id)["reason"], "permission")
        self.assertNotEqual(self.attach(ident), rid)
        self.assertEqual(self.read(ident, node_id)["body"], "")

    def test_attachment_source_is_local_even_for_a_project_fact(self):
        project = W.handle("POST", "/api/v2/projects", {}, dict(name="notes"), self.sv)[1]
        a, b = [self.call("POST", body=dict(projectId=project["id"]))[1]["id"] for _ in range(2)]
        rid = self.attach(a)
        local = self.save(a)
        shared = self.save(a, "project")
        self.assertEqual(self.read(a, local)["body"], "Use the second draft")
        self.assertEqual(self.read(a, shared)["body"], "Use the second draft")
        self.assertEqual(self.read(b, shared)["reason"], "permission")
        self.assertEqual(self.call("POST", f"/{a}/attachments", dict(remove=rid))[0], 200)
        self.assertEqual(self.read(a, local)["body"], "")
        self.assertEqual(self.read(a, shared)["body"], "")


class Trees(ConversationFixture, unittest.TestCase):
    def test_ineligible_nodes_do_not_charge_their_layer(self):
        from loop.memory_tree import select

        active = dict(id="active", tree="facts", title="Keep", body="Applicable",
                      layer=["same layer"], priority=2, state="active", branches=[])
        nodes = {"active": active}
        for name, patch in {
            "retired": {"state": "retired"},
            "branch": {"branches": ["other"]},
            "denied": {},
        }.items():
            nodes[name] = {**active, "id": name, "body": "x" * 100, "priority": 1, **patch}
        row = dict(nodes=nodes, choices={})
        selected = select(row, branch="main", max_chars=40, allowed=lambda n: n["id"] != "denied")
        self.assertEqual({n["id"]: n["reason"] for n in selected}, {
            "active": "selected", "retired": "state", "branch": "branch", "denied": "permission",
        })

    def setUp(self):
        super().setUp()
        from loop import habits as H
        for attr, path in [('path', self.root / 'owned-habits.md'), ('index_path', self.root / 'owned-habits.json')]:
            p = patch.object(H, attr, return_value=path)
            p.start()
            self.addCleanup(p.stop)
        self.p = W.handle(
            "POST", "/api/v2/projects", {}, dict(name="owned project"), self.sv
        )[1]
        self.a = self.call("POST", body=dict(projectId=self.p["id"]))[1]["id"]
        self.b = self.call("POST", body=dict(projectId=self.p["id"]))[1]["id"]
        self.other = self.call("POST")[1]["id"]

    def add(self, ident, **kw):
        return M.mutate(
            ident,
            dict(
                dict(
                    expectedRevision=M.target(ident)[0].load()["revision"],
                    title="Fact",
                    body="An observed project fact",
                    scope='project',
                ),
                **kw,
            ),
        )

    def view(self, ident):
        return M.resolve(ident, include_external_habits=False)

    def test_preview_does_not_create_conversation_or_store(self):
        before = len(W.registry()["threads"])
        store, _, _ = M.target(project_id=self.p["id"])
        self.assertFalse(store.path.exists())
        self.assertEqual(
            M.resolve(project_id=self.p["id"], include_external_habits=False)["nodes"], []
        )
        self.assertFalse(store.path.exists())
        self.assertEqual(before, len(W.registry()["threads"]))

    def test_same_project_shared_private_paths_not_shared(self):
        self.add(self.a)
        self.assertEqual(len(self.view(self.b)["nodes"]), 1)
        self.assertEqual(self.view(self.other)["nodes"], [])
        ts = W.registry()["threads"]
        self.assertNotEqual(ts[self.a]["workspaceId"], ts[self.b]["workspaceId"])

    def test_revision_conflict_and_restore(self):
        item = self.add(self.a)
        with self.assertRaises(W.Problem) as e:
            self.add(self.b, expectedRevision=0)
        self.assertEqual(e.exception.code, "memory_stale")
        store = M.target(self.a)[0]
        M.mutate(
            self.a,
            dict(
                id=item["id"],
                expectedRevision=1,
                title="Fact",
                body="New body changed for review",
            ),
        )
        restored_at = store.load()["nodes"][item["id"]]["updated"] + 100
        with patch("loop.memory_tree.time.time", return_value=restored_at):
            M.mutate(
                self.a,
                dict(
                    operation="configure",
                    expectedRevision=2,
                    id=item["id"],
                    restoreVersion=1,
                ),
            )
        self.assertEqual(
            store.load()["nodes"][item["id"]]["body"], "An observed project fact"
        )
        restored = store.load()["nodes"][item["id"]]
        self.assertEqual(restored["updated"], restored_at)

    def test_disabled_and_retired_nodes_not_implicitly_reopened(self):
        item = self.add(self.a)
        M.mutate(
            self.a,
            dict(
                operation="configure",
                expectedRevision=1,
                id=item["id"],
                on=False,
                mode="full",
            ),
        )
        self.assertEqual(self.view(self.a)["nodes"][0]["reason"], "not_selected")
        self.assertTrue(self.view(self.b)["nodes"][0]["selected"])
        self.assertTrue(
            M.resolve(project_id=self.p["id"], include_external_habits=False)["nodes"][0][
                "selected"
            ]
        )
        M.mutate(
            self.a,
            dict(
                operation="configure",
                expectedRevision=2,
                id=item["id"],
                state="retired",
            ),
        )
        self.assertFalse(self.view(self.b)["nodes"][0]["selected"])

    def test_layer_budget_stops_without_skipping_and_branch_conditions(self):
        self.add(self.a, layer=["A"], priority=10)
        self.add(self.a, layer=["B"], priority=20, key="large", id=None)
        store = M.target(self.a)[0]
        r = store.load()
        node = next(n for n in r["nodes"].values() if n["layer"] == ["B"])
        M.mutate(
            self.a,
            dict(
                expectedRevision=r["revision"],
                id=node["id"],
                title="Big",
                body="x" * 300,
                layer=["B"],
                priority=20,
                key="large",
            ),
        )
        self.add(self.a, layer=["C"], priority=30, key="small", branches=["main"])
        nodes = M.resolve(self.a, include_external_habits=False, max_chars=100, branch="main")[
            "nodes"
        ]
        self.assertEqual([n["layer"] for n in nodes if n["selected"]], [["A"]])

    def test_symlink_or_corrupt_store_fails_closed(self):
        store = M.target(self.a)[0]
        store.path.parent.mkdir(parents=True, exist_ok=True)
        store.path.write_text("{broken", encoding="utf8")
        with self.assertRaises(W.Problem):
            store.load()


if __name__ == "__main__":
    unittest.main()
