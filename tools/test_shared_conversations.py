import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from loop import projects, shared_conversations as shared, workbench as W
from loop.tools import reset_call, set_call
from tools.test_conversations import ConversationFixture


class SharedConversationTests(ConversationFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        resolver = patch("loop.code_service.RuntimeView._resolve_sid", side_effect=self.sv._resolve_sid)
        resolver.start()
        self.addCleanup(resolver.stop)
        self.project = W.handle("POST", "/api/v2/projects", {}, {"name":"Compiler"}, self.sv)[1]["id"]

    def chat(self, title, project=None):
        return self.call("POST", body={"title":title, "projectId":project})[1]["id"]

    def events(self, ident, *rows):
        path = self.root / ident / "events.jsonl"
        with path.open("a", encoding="utf8", newline="\n") as stream:
            for row in rows:
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")

    def identity(self, ident):
        token = set_call(dict(sessionId=ident, runId="live-test", role="executor"))
        self.addCleanup(reset_call, token)
        return W.workspace(projects.conversation(ident)["workspaceId"])["path"]

    def saved_action(self, ident, tool, args, result, *, at=2, impact=None):
        from uuid import uuid4
        from loop import evidence
        from loop.session import Session
        session = Session(self.root / ident)
        aid = uuid4().hex
        output = evidence.capture(session, aid, result)
        session.emit("action", action_id=aid, run_id="prior", role="executor", tool=tool,
                     args=args, startedAt=at, state="completed", impact=impact or {}, outputEvidence=output)
        return aid

    def save_request(self, ident, name, at, resource):
        path = self.root / ident / "context-requests"
        path.mkdir(exist_ok=True)
        W.atomic_json(path / ("prior-" + name + ".json"), dict(runId="prior", role="executor", at=at,
                      resourceScope=dict(resources=[resource])))

    def test_attachment_search_uses_authorized_name_and_id_until_removed(self):
        from loop import conversation_history, evidence

        owner = self.chat("A", self.project)
        peer = self.chat("B", self.project)
        route = "/" + owner + "/attachments"
        name = "计划-Notes.txt"
        self.assertEqual(self.call("POST", route, dict(name=name, data="YWJj"))[0], 200)
        projects.snapshot(owner)
        attachment = next(r for r in projects.scope(owner)["resources"] if r["kind"] == "attachment")
        rid = attachment["id"]
        self.save_request(owner, "attachment", 1, attachment)
        aid = self.saved_action(owner, "read_project_resource", dict(resource_id=rid), {"text": "abc"})
        peer_root = self.identity(peer)
        for query in (name, rid):
            self.assertEqual(conversation_history.search(peer_root, kind="action", conversation_id=owner,
                                                         contains=query)["items"], [])

        root = self.identity(owner)

        def lookup(query):
            return conversation_history.search(root, kind="action", contains=query)["items"]

        for query in (name.casefold(), rid):
            hit, = lookup(query)
            self.assertEqual((hit["actionId"], hit["attachmentName"], hit["resourceId"]), (aid, name, rid))
            self.assertNotIn(attachment["path"], hit.values())
            receipt = evidence.tool_read(root, **hit["read"]["arguments"])
            self.assertEqual(json.loads(receipt["text"])["text"], "abc")

        self.assertEqual(self.call("POST", route, dict(remove=rid))[0], 200)
        self.assertEqual(lookup(name), [])
        self.assertEqual(lookup(rid), [])
        hidden, = lookup(aid)
        self.assertNotIn("attachmentName", hidden)
        self.assertNotIn("resourceId", hidden)
        self.assertEqual(self.call("POST", route, dict(name=name, data="ZGVm"))[0], 200)
        projects.snapshot(owner)
        self.assertEqual(lookup(name), [])
        self.assertEqual(lookup(rid), [])

    def test_progress_receipt_is_a_snapshot_and_rechecks_the_source_conversation(self):
        from loop import conversation_history, evidence
        a, b = self.chat("A", self.project), self.chat("B", self.project)
        root = self.identity(b)
        self.events(a, dict(seq=1, act="say", text="一校"))
        args = dict(conversation_id=a)
        aid = self.saved_action(b, "read_shared_conversation", args, shared.tool_read(root, **args))
        self.events(a, dict(seq=2, act="say", text="二校"))
        hit, = conversation_history.search(root, kind="action", contains=aid)["items"]
        for ref in (hit["read"]["arguments"], {"action_id": aid}):
            receipt = evidence.tool_read(root, **ref)
            self.assertEqual(json.loads(receipt["text"])["turns"][-1]["text"], "一校")
        self.assertEqual(shared.tool_read(root, **args)["turns"][-1]["text"], "二校")
        W.change_registry(lambda data: data["threads"][a].update(projectId=None))
        with self.assertRaises(W.Problem) as denied:
            evidence.tool_read(root, aid, "prior")
        self.assertEqual(denied.exception.code, "conversation_not_shared")

    def test_peer_search_and_receipt_follow_actual_checkout_across_switches(self):
        from loop import conversation_history, evidence
        repo, origin, a, b = self._git_pair()
        original = projects.scope(a)["resources"][0]
        self.save_request(a, "1", 1, original)
        self.call("POST", "/" + a + "/worktree-session", dict(operation="create", resourceId=origin, name="Variant"))
        tree = projects.scope(a)["resources"][0]
        projects.snapshot(a)
        self.save_request(a, "2", 3, tree)
        self.save_request(a, "3", 5, original)
        aid = self.saved_action(a, "inspect_code", {"relative_path": "offer.py"}, {"text": "variant\noriginal receipt"},
                                at=4, impact={"resourceId": tree["id"]})
        listing = self.saved_action(a, "inspect_code", {"relative_path": "."},
                                    {"resourceId": tree["id"], "entries": []}, at=4, impact={"readKind": "directory"})
        root = self.identity(b)
        path = self.root / a / "events.jsonl"
        history = path.read_bytes()
        for switch in (False, True):
            if switch:
                self.call("POST", "/" + a + "/worktree-session", dict(operation="select", resourceId=origin,
                                                                       checkoutId=origin))
                self.assertEqual(projects.scope(a)["resources"][0]["path"], str(repo))
            hit, = conversation_history.search(root, conversation_id=a, contains=aid)["items"]
            self.assertEqual(hit["checkoutName"], "Variant")
            hits = conversation_history.search(root, conversation_id=a, contains="Variant")["items"]
            self.assertEqual({item["actionId"] for item in hits}, {aid, listing})
            ref = hit["read"]["arguments"]
            self.assertEqual(ref["conversation_id"], a)
            result = evidence.tool_read(root, **ref)
            self.assertEqual(result["source"]["conversationId"], a)
            self.assertEqual(json.loads(result["text"])["text"], "variant\noriginal receipt")
            self.assertTrue(evidence.tool_read(root, listing, conversation_id=a)["ok"])
            batch = evidence.tool_read(root, conversation_id=a, items=[dict(action_id=aid)], view="head")
            self.assertEqual(batch["items"][0]["text"], "variant")
            self.assertEqual(projects.scope(b)["resources"][0]["path"], str(repo))
        self.assertEqual(path.read_bytes(), history)
        W.change_registry(lambda data: data["threads"][b].update(resourceIds=[]))
        with self.assertRaises(W.Problem) as denied:
            evidence.tool_read(root, **ref)
        self.assertEqual(denied.exception.code, "resource_denied")

    def secondary_receipt(self, *, automatic=False):
        from loop import managed_checkouts
        _, main, owner, peer = self._git_pair()
        folder = self.root / "Secondary"
        folder.mkdir()
        ws = dict(path=str(folder))
        W.git(ws, ["init", "-b", "dev"])
        W.git(ws, ["-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                   "commit", "--allow-empty", "-m", "base"])
        linked = projects.attach_repository(owner, dict(
            confirm=True, path=str(folder), scopeRevision=projects.scope(owner)["revision"]), self.sv)
        extra = linked["resourceId"]
        if automatic:
            status, result = self.call("POST", f"/{owner}/worktree-session", dict(operation="auto", resourceId=extra))
            self.assertEqual(status, 200, result)
            projects.snapshot(owner)
            source = next(r for r in projects.scope(owner)["resources"] if r["id"] == extra)
            active = managed_checkouts.ensure_for_action(projects.conversation(owner), source)
            self.assertNotEqual(active, extra)
        else:
            status, choices = self.call("POST", f"/{owner}/worktree-session",
                                        dict(operation="create", resourceId=extra, name="Extra task"))
            self.assertEqual(status, 200, choices)
            active = choices["current"]
        projects.snapshot(owner)
        tree = next(r for r in projects.scope(owner)["resources"] if r["id"] == active)
        self.save_request(owner, "extra", 1, tree)
        aid = self.saved_action(owner, "inspect_code", dict(resource_id=tree["id"], relative_path="."),
                                dict(resourceId=tree["id"], entries=[]), impact=dict(readKind="directory"))
        status, result = self.call("POST", f"/{owner}/worktree-session",
                                   dict(operation="select", resourceId=extra, checkoutId=extra))
        self.assertEqual(status, 200, result)
        return main, extra, owner, peer, tree, aid

    def test_parked_secondary_receipt_is_readable_but_not_a_live_checkout(self):
        from loop import code_service, conversation_history, evidence
        main, extra, owner, _, tree, aid = self.secondary_receipt()
        projects.snapshot(owner)
        root = self.identity(owner)
        hit, = conversation_history.search(root, contains=aid)["items"]
        self.assertEqual(hit["access"], "available")
        self.assertEqual(hit["checkoutName"], "Extra task")
        result = evidence.tool_read(root, **hit["read"]["arguments"])
        self.assertEqual(json.loads(result["text"])["resourceId"], tree["id"])
        self.assertEqual({r["id"] for r in projects.scope(owner)["resources"]}, {main, extra})
        with self.assertRaises(W.Problem):
            code_service.context_resource(root, tree["id"], "write")

    def test_merged_secondary_checkout_keeps_only_its_receipt_after_sweep(self):
        from loop import checkout_reclaim, evidence
        from tools.test_checkout_reclaim import commit, git
        main, extra, owner, peer, tree, aid = self.secondary_receipt(automatic=True)
        folder = Path(tree["path"])
        self.assertTrue(folder.is_relative_to(self.root) and folder != self.root / "Secondary")
        (folder / "part.txt").write_bytes(b"completed")
        tip = commit(folder, "complete secondary work")
        git(self.root / "Secondary", "merge", "--ff-only", tip)
        self.assertEqual(checkout_reclaim.sweep(self.sv), [tree["id"]])
        self.assertFalse(folder.exists())
        projects.snapshot(owner)
        pid = projects.conversation(owner)["projectId"]
        status, result = self.call("POST", f"/{peer}/scope", dict(projectId=pid, resourceIds=[main, extra]))
        self.assertEqual(status, 200, result)
        projects.snapshot(peer)
        for actor in (owner, peer):
            page = evidence.tool_read(self.identity(actor), aid, conversation_id=owner)
            self.assertEqual(json.loads(page["text"])["resourceId"], tree["id"])
            self.assertNotIn(tree["id"], projects.history_read_resources(actor))

    def test_secondary_receipt_follows_each_readers_selection_not_the_main_repo(self):
        from loop import evidence
        main, extra, owner, peer, tree, aid = self.secondary_receipt()
        pid = projects.conversation(owner)["projectId"]
        root = self.identity(peer)
        def select(ident, ids):
            status, result = self.call("POST", f"/{ident}/scope", dict(projectId=pid, resourceIds=ids))
            self.assertEqual(status, 200, result)
            projects.snapshot(ident)

        def denied():
            with self.assertRaises(W.Problem) as error:
                evidence.tool_read(root, aid, conversation_id=owner)
            self.assertEqual(error.exception.code, "resource_denied")

        denied()
        select(peer, [extra])
        raw = evidence.tool_read(root, aid, conversation_id=owner)
        self.assertEqual(json.loads(raw["text"])["resourceId"], tree["id"])
        select(peer, [main])
        denied()
        select(peer, [main, extra])
        select(owner, [main])
        denied()

    def test_repository_list_receipt_checks_every_listed_repository(self):
        from loop import evidence
        main, extra, owner, peer, _, _ = self.secondary_receipt()
        projects.snapshot(owner)
        listing = dict(ok=True, resourceId=main, items=[dict(id=main)],
                       repositories=[dict(resourceId=main), dict(resourceId=extra, name="Secondary")])
        aid = self.saved_action(owner, "manage_worktrees", dict(action="list"), listing)
        root = self.identity(peer)
        with self.assertRaises(W.Problem) as denied:
            evidence.tool_read(root, aid, conversation_id=owner)
        self.assertEqual(denied.exception.code, "resource_denied")
        pid = projects.conversation(owner)["projectId"]
        status, result = self.call("POST", f"/{peer}/scope", dict(projectId=pid, resourceIds=[main, extra]))
        self.assertEqual(status, 200, result)
        projects.snapshot(peer)
        page = evidence.tool_read(root, aid, conversation_id=owner)
        self.assertEqual(json.loads(page["text"]), listing)

    def test_history_distinguishes_same_file_in_primary_and_secondary_by_repository(self):
        from loop import conversation_history
        main, extra, owner, peer, _, previous = self.secondary_receipt()
        pid = projects.conversation(owner)["projectId"]
        for i, resource in enumerate(projects.scope(owner)["resources"]):
            self.save_request(owner, resource["id"], 3 + i * 2, resource)
            self.saved_action(owner, "inspect_code", dict(resource_id=resource["id"], relative_path="common.py"),
                              {"text": "PRIVATE"}, at=4 + i * 2)
        root = self.identity(peer)

        def lookup(query):
            return conversation_history.search(root, conversation_id=owner, contains=query)["items"]

        self.assertFalse(lookup("Secondary"))
        code, result = self.call("POST", f"/{peer}/scope", dict(projectId=pid, resourceIds=[main, extra]))
        self.assertEqual(code, 200, result)
        projects.snapshot(peer)
        matches = lookup("common.py")
        self.assertEqual({h["checkoutName"] for h in matches}, {"项目原目录"})
        self.assertEqual({(h["repositoryName"], h["repositoryId"]) for h in matches},
                         {("project", main), ("Secondary", extra)})
        self.assertNotIn("PRIVATE", json.dumps(matches))
        extras = lookup("secondary")
        self.assertEqual({h["checkoutName"] for h in extras}, {"项目原目录", "Extra task"})
        self.assertIn(previous, {h["actionId"] for h in extras})
        self.assertEqual({h["repositoryId"] for h in extras}, {extra})
        code, result = self.call("POST", f"/{peer}/scope", dict(projectId=pid, resourceIds=[main]))
        self.assertEqual(code, 200, result)
        self.assertFalse(lookup("Secondary"))
        self.assertEqual([h["repositoryId"] for h in lookup("common.py")], [main])

    def test_peer_can_read_test_output_but_not_another_project_or_private_attachment(self):
        from loop import conversation_history, evidence
        _, origin, a, b = self._git_pair()
        outside = W.handle("POST", "/api/v2/projects", {}, {"name":"Outside"}, self.sv)[1]
        foreign = self.chat("Other project", outside["id"])
        projects.snapshot(a)
        self.save_request(a, "test", 1, projects.scope(a)["resources"][0])
        aid = self.saved_action(a, "run_project_check", dict(resource_id=origin), {"stdout": "23 passed"})
        root = self.identity(b)
        hit, = conversation_history.search(root, conversation_id=a, contains="run_project_check")["items"]
        self.assertEqual(hit["checkoutName"], "项目原目录")
        receipt = evidence.tool_read(root, **hit["read"]["arguments"])
        self.assertEqual(json.loads(receipt["text"])["stdout"], "23 passed")
        self.assertEqual(receipt["source"]["actionId"], aid)
        attachment = self.call("POST", "/" + a + "/attachments", {"name":"private.txt", "data":"YWJj"})
        self.assertEqual(attachment[0], 200)
        projects.snapshot(a)
        private = next(r for r in projects.scope(a)["resources"] if r["kind"] == "attachment")
        self.save_request(a, "private", 3, private)
        other = self.saved_action(a, "read_project_resource", dict(resource_id=private["id"]), {"text":"abc"}, at=4)
        with self.assertRaises(W.Problem) as revoked:
            evidence.tool_read(root, other, conversation_id=a)
        self.assertEqual(revoked.exception.code, "resource_denied")
        for query in (lambda: conversation_history.search(root, conversation_id=foreign),
                      lambda: evidence.tool_read(root, aid, "prior", conversation_id=foreign)):
            with self.assertRaises(W.Problem) as denied:
                query()
            self.assertEqual(denied.exception.code, "conversation_not_shared")

    def test_project_read_is_ondemand_public_and_revocable(self):
        owner = self.chat("Build", self.project)
        source = self.chat("Compiler handoff", self.project)
        outside = self.chat("Unrelated")
        tool_root = self.identity(owner)
        long = "词法单元" * 1500
        self.events(source, dict(seq=1, act="user", text="工单"),
                    dict(seq=2, act="say", text=long, role="executor"),
                    dict(seq=3, act="ask_human", question="选择编译目标？", role="executor"),
                    dict(seq=4, act="say", text="PRIVATE-CHILD", agent_id="isolated"),
                    dict(seq=5, act="say", text="PRIVATE-PRELUDE", toolPrelude=True),
                    dict(seq=6, act="agent_thought_chunk", text="PRIVATE-THINK"),
                    *(dict(seq=i, act="tool", text="PRIVATE-RECEIPT") for i in range(7, 120)))
        self.assertEqual([t["id"] for t in shared.tool_list(tool_root,query="handoff")["conversations"]],[source])
        self.assertEqual(shared.tool_list(tool_root,query="Unrelated")["conversations"],[])
        page = shared.tool_read(tool_root, conversation_id=source)
        self.assertEqual([t["seq"] for t in page["turns"]], [1,2,3])
        self.assertNotIn("PRIVATE-", json.dumps(page))
        second = page["turns"][1]
        params = dict(position=second["position"], offset=second["nextOffset"], generation=page["generation"])
        text = second["text"]
        while params["offset"] is not None:
            rest = shared.tool_read(tool_root, conversation_id=source, **params)["turns"][0]
            text += rest["text"]
            params["offset"] = rest["nextOffset"]
        self.assertEqual(text,long)
        with self.assertRaises(W.Problem) as outside_error:
            shared.tool_read(tool_root, conversation_id=outside)
        self.assertEqual(outside_error.exception.status,403)
        W.change_registry(lambda d:d["threads"][source].update(projectId=None))
        with self.assertRaises(W.Problem) as revoked:
            shared.tool_read(tool_root, conversation_id=source, before=second["position"],generation=page["generation"])
        self.assertEqual(revoked.exception.status,403)

    def test_fork_frozen_nested_projectless_and_rebuilt_source(self):
        a = self.chat("ordinary")
        self.events(a, dict(seq=1,act="user",text="retained decision"))
        code,b = self.call("POST","/"+a+"/fork")
        self.assertEqual(code,200)
        code,c = self.call("POST","/"+b["id"]+"/fork")
        self.assertEqual(code,200)
        self.events(a,dict(seq=2,act="user",text="later decision"))
        self.assertEqual(shared.read(b["id"])["turns"][0]["text"],"retained decision")
        earlier = shared.read(c["id"])
        self.assertEqual(earlier["earlierSource"],a)
        self.assertEqual(shared.read(c["id"],a)["turns"][0]["text"],"retained decision")
        another = self.chat("other")
        with self.assertRaises(W.Problem):
            shared.read(another,a)
        (self.root/a/"events.jsonl").write_text(json.dumps(dict(seq=1,act="user",text="rewritten"))+"\n",encoding="utf8")
        with self.assertRaises(W.Problem) as changed:
            shared.read(b["id"])
        self.assertEqual(changed.exception.code,"history_changed")

    def test_same_project_explicit_lookup_is_live_but_fork_preview_and_initial_turn_are_frozen(self):
        a = self.chat("Source", self.project)
        self.events(a, dict(seq=1, act="user", text="old number"))
        b = self.call("POST", "/" + a + "/fork")[1]["id"]
        c = self.call("POST", "/" + b + "/fork")[1]["id"]
        self.events(a, dict(seq=2, act="say", text="new number"),
                    dict(seq=3, act="agent_message_chunk", text="not posted"))
        page = self.call("GET", "/" + b + "/fork")[1]
        self.assertEqual([t["text"] for t in page["turns"]], ["old number"])
        for child in (b, c):
            background = shared.initial_context(projects.conversation(child), self.root / child)
            self.assertIn("old number", background)
            self.assertNotIn("new number", background)
            tool_root = self.identity(child)
            latest = shared.tool_read(tool_root, conversation_id=a)
            self.assertEqual([turn["text"] for turn in latest["turns"]], ["old number", "new number"])
            self.assertIsNone(latest["boundary"])
        self.assertEqual(shared.read(b)["boundary"], 1)

    def test_projectless_parent_can_find_and_query_direct_branch_only(self):
        a = self.chat("A")
        other = self.chat("Unrelated")
        b = self.call("POST", "/" + a + "/fork")[1]["id"]
        c = self.call("POST", "/" + b + "/fork")[1]["id"]
        self.events(b, dict(seq=1, act="say", text="task completed"))
        root = self.identity(a)
        visible = shared.tool_list(root)["conversations"]
        self.assertEqual([(r["id"], r["relation"]) for r in visible], [(b, "branch")])
        page = shared.tool_read(root, conversation_id=b)
        self.assertEqual(page["turns"][0]["text"], "task completed")
        self.assertNotIn("progress", page)
        for denied in (other, c):
            with self.assertRaises(W.Problem):
                shared.tool_read(root, conversation_id=denied)
        W.change_registry(lambda d: d["threads"][b].update(projectId=self.project))
        self.assertEqual(shared.tool_list(root)["conversations"], [])
        with self.assertRaises(W.Problem):
            shared.tool_read(root, conversation_id=b)

    def _git_pair(self):
        data = self.root / "data"
        data.mkdir()
        change = patch.object(W.P, "data_root", return_value=data)
        change.start()
        self.addCleanup(change.stop)
        repo = self.root / "project"
        repo.mkdir()
        ws = dict(path=str(repo))
        W.git(ws, ["init", "-b", "dev"])
        (repo / "offer.py").write_bytes(b"original")
        W.git(ws, ["add", "offer.py"])
        W.git(ws, ["-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "base"])
        project = projects.route("POST", ["projects"], dict(path=str(repo), confirm=True))[1]
        a, b = self.chat("Discount", project["id"]), self.chat("Coupon", project["id"])
        projects.snapshot(b)
        return repo, project["folderResourceId"], a, b

    def test_conversation_list_receipt_follows_membership_without_file_grants(self):
        from loop import conversation_history, evidence
        a, b = self.chat("Search", self.project), self.chat("Target", self.project)
        root = self.identity(a)
        args = dict(query="Target")
        snapshot = shared.tool_list(root, **args)
        self.assertEqual([row["id"] for row in snapshot["conversations"]], [b])
        aid = self.saved_action(a, "list_project_conversations", args, snapshot)
        hit, = conversation_history.search(root, kind="action", contains=aid)["items"]
        self.assertEqual(json.loads(evidence.tool_read(root, **hit["read"]["arguments"])["text"]), snapshot)
        self.assertEqual(json.loads(evidence.tool_read(self.identity(b), aid, conversation_id=a)["text"]), snapshot)
        W.change_registry(lambda data: data["threads"][b].update(projectId=None))
        with self.assertRaises(W.Problem) as denied:
            evidence.tool_read(self.identity(a), aid)
        self.assertEqual(denied.exception.code, "conversation_not_shared")

    def test_worktree_receipts_keep_their_tree_and_do_not_switch_the_reader(self):
        from loop import conversation_history, evidence
        repo, origin, a, b = self._git_pair()
        _, tree = self.call("POST", "/" + a + "/worktree-session",
                            dict(operation="create", resourceId=origin, name="Draft"))
        projects.snapshot(a)
        current = tree["current"]
        refs = [self.saved_action(a, "manage_worktrees", dict(action=verb), dict(tree, ok=True))
                for verb in ("create", "list")]
        self.call("POST", "/" + a + "/worktree-session", dict(operation="select", resourceId=origin,
                                                              checkoutId=origin))
        projects.snapshot(a)
        for actor in (a, b):
            root = self.identity(actor)
            hits = conversation_history.search(root, conversation_id=a, contains="manage_worktrees")["items"]
            self.assertEqual({h["actionId"] for h in hits}, set(refs))
            for hit in hits:
                page = evidence.tool_read(root, **hit["read"]["arguments"])
                self.assertEqual(json.loads(page["text"])["current"], current)
            self.assertEqual(projects.scope(actor)["resources"][0]["path"], str(repo))
        W.change_registry(lambda data: data["threads"][b].update(resourceIds=[]))
        with self.assertRaises(W.Problem) as denied:
            evidence.tool_read(root, refs[0], conversation_id=a)
        self.assertEqual(denied.exception.code, "resource_denied")

    def test_saved_checkout_progress_tracks_the_same_grant_as_live_progress(self):
        from loop import conversation_history, evidence
        _, origin, a, b = self._git_pair()
        root = self.identity(b)
        args = dict(conversation_id=a)
        first = shared.tool_read(root, **args)
        self.assertIn("checkout", first["progress"])
        aid = self.saved_action(b, "read_shared_conversation", args, first)
        self.assertTrue(evidence.tool_read(root, aid)["ok"])
        W.change_registry(lambda data: data["threads"][b].update(resourceIds=[]))
        second = shared.tool_read(root, **args)
        self.assertNotIn("checkout", second["progress"])
        plain = self.saved_action(b, "read_shared_conversation", args, second)
        self.assertTrue(evidence.tool_read(root, plain)["ok"])
        with self.assertRaises(W.Problem) as denied:
            evidence.tool_read(root, aid)
        self.assertEqual(denied.exception.code, "resource_denied")
        found, = conversation_history.search(root, kind="action", contains=aid)["items"]
        self.assertEqual(found["access"], "resource_denied")
        W.change_registry(lambda data: data["threads"][b].update(resourceIds=[origin]))
        self.assertTrue(evidence.tool_read(root, aid)["ok"])
        c = self.chat("Review", projects.conversation(a)["projectId"])
        projects.snapshot(c)
        reviewer = self.identity(c)
        self.assertTrue(evidence.tool_read(reviewer, aid, conversation_id=b)["ok"])
        W.change_registry(lambda data: data["threads"][c].update(resourceIds=[]))
        with self.assertRaises(W.Problem) as denied:
            evidence.tool_read(reviewer, aid, conversation_id=b)
        self.assertEqual(denied.exception.code, "resource_denied")
        self.assertTrue(evidence.tool_read(reviewer, plain, conversation_id=b)["ok"])
        root = self.identity(b)
        W.change_registry(lambda data: data["threads"][a].update(resourceIds=[]))
        with self.assertRaises(W.Problem) as denied:
            evidence.tool_read(root, aid)
        self.assertEqual(denied.exception.code, "resource_denied")
        self.assertTrue(evidence.tool_read(root, plain)["ok"])

    def test_progress_and_saved_snapshot_follow_each_repository_and_selected_tree(self):
        from loop import evidence, project_transaction, project_task_view
        main, extra, owner, peer, tree, _ = self.secondary_receipt()
        pid = projects.conversation(owner)["projectId"]
        root = self.identity(peer)
        args = dict(conversation_id=owner)

        def select(ident, ids):
            code, result = self.call("POST", f"/{ident}/scope", dict(projectId=pid, resourceIds=ids))
            self.assertEqual(code, 200, result)
            projects.snapshot(ident)

        def read():
            return shared.tool_read(root, **args)

        code, result = self.call("POST", f"/{owner}/worktree-session",
                                 dict(operation="select", resourceId=extra, checkoutId=tree["id"]))
        self.assertEqual(code, 200, result)
        folder = Path(tree["path"])
        (folder / "common.py").write_bytes(b"PRIVATE-GIT")
        view = project_transaction.View.create(project_task_view.store(), folder, [owner, "run", tree["id"]],
                                               delivery=dict(conversationId=owner, resourceId=tree["id"], taskId="draft"))
        view.replace("draft.py", b"PRIVATE-DRAFT")
        self.assertNotIn("additionalCheckouts", read()["progress"])
        select(peer, [main, extra])
        snapshot = read()
        progress = snapshot["progress"]
        self.assertEqual(progress["checkout"]["gitChanges"]["count"], 0)
        self.assertEqual(progress["checkout"]["drafts"], [])
        other, = progress["additionalCheckouts"]
        self.assertEqual((other["repositoryName"], other["repositoryId"], other["name"]),
                         ("Secondary", extra, "Extra task"))
        self.assertEqual([f["path"] for f in other["gitChanges"]["files"]], ["common.py"])
        self.assertEqual(other["drafts"][0]["paths"], ["draft.py"])
        self.assertNotIn("PRIVATE-", json.dumps(progress))
        saved = self.saved_action(peer, "read_shared_conversation", args, snapshot)
        select(peer, [extra])
        self.assertNotIn("checkout", read()["progress"])
        self.assertEqual(read()["progress"]["additionalCheckouts"], [other])
        extra_only = self.saved_action(peer, "read_shared_conversation", args, read())
        select(peer, [main])
        for aid in (saved, extra_only):
            with self.assertRaises(W.Problem) as denied:
                evidence.tool_read(root, aid)
            self.assertEqual(denied.exception.code, "resource_denied")
        select(peer, [main, extra])
        self.assertTrue(evidence.tool_read(root, saved)["ok"])
        reviewer = self.chat("Review", pid)
        select(reviewer, [main])
        review_root = self.identity(reviewer)
        with self.assertRaises(W.Problem) as denied:
            evidence.tool_read(review_root, saved, conversation_id=peer)
        self.assertEqual(denied.exception.code, "resource_denied")
        select(reviewer, [main, extra])
        self.assertTrue(evidence.tool_read(review_root, saved, conversation_id=peer)["ok"])
        root = self.identity(peer)
        code, result = self.call("POST", f"/{owner}/worktree-session",
                                 dict(operation="select", resourceId=extra, checkoutId=extra))
        self.assertEqual(code, 200, result)
        current, = read()["progress"]["additionalCheckouts"]
        self.assertEqual((current["name"], current["drafts"], current["gitChanges"]["count"]), ("项目原目录", [], 0))
        self.assertEqual(json.loads(evidence.tool_read(root, saved)["text"])["progress"], progress)
        select(owner, [main])
        self.assertNotIn("additionalCheckouts", read()["progress"])
        with self.assertRaises(W.Problem) as denied:
            evidence.tool_read(root, saved)
        self.assertEqual(denied.exception.code, "resource_denied")

    def test_live_progress_follows_peer_checkout_and_omits_private_tool_details(self):
        repo, origin, a, b = self._git_pair()
        root = self.identity(b)
        self.events(a, dict(seq=1, act="user", text="Discount plan", run_id="a"))
        child = self.call("POST", "/" + a + "/fork")[1]["id"]
        self.assertNotIn("progress", shared.read(child))
        code, _ = self.call("POST", "/" + a + "/worktree-session",
                            dict(operation="create", resourceId=origin, name="Discount"))
        self.assertEqual(code, 200)
        folder = Path(projects.scope(a)["resources"][0]["path"])
        self.assertNotEqual(folder, repo)
        (repo / "reader.py").write_bytes(b"PRIVATE-READER")
        (folder / "offer.py").write_bytes(b"PRIVATE-CODE")
        (folder / "test_offer.py").write_bytes(b"PRIVATE-TEST")
        self.events(a, dict(seq=2, act="tool", tool="run_command", at=12, ok=True, run_id="a",
                            args={"argv":["PRIVATE-ARGS"]}, summary="PRIVATE-SUMMARY", text="PRIVATE-OUTPUT"),
                    dict(seq=3, act="tool", tool="PRIVATE-CHILD", run_id="a", childId="other"))
        W.atomic_json(self.root / a / "runtime.json", dict(pid=os.getpid(), identity=W.RT.identity(os.getpid()),
                                                          run_id="a", state="running"))
        listing = shared.tool_list(root, query="Discount")
        self.assertTrue(listing["checkedAt"])
        progress = shared.tool_read(root, conversation_id=a)["progress"]
        self.assertTrue(progress["checkedAt"])
        self.assertTrue(progress["active"])
        self.assertEqual(progress["lastAction"], dict(tool="run_command", state="completed", at=12))
        current = progress["checkout"]
        self.assertEqual(current["name"], "Discount")
        self.assertEqual(current["path"], str(folder))
        self.assertEqual({v["path"] for v in current["gitChanges"]["files"]}, {"offer.py", "test_offer.py"})
        self.assertNotIn("PRIVATE-", json.dumps(progress))
        (folder / "test_offer.py").unlink()
        latest = shared.tool_read(root, conversation_id=a)["progress"]
        self.assertEqual(latest["checkout"]["gitChanges"]["count"], 1)
        W.change_registry(lambda data: data["threads"][b].update(resourceIds=[]))
        self.assertNotIn("checkout", shared.tool_read(root, conversation_id=a)["progress"])

    def test_peer_reads_selected_tree_and_resumed_task_before_new_reply(self):
        repo, _, a, b = self._git_pair()
        root = self.identity(b)
        self.events(a, dict(seq=1, act="user", run_id="alt", text="改备稿"),
                    dict(seq=2, act="task_input", run_id="alt", id="alt", title="改备稿", kind="new"),
                    dict(seq=3, act="say", run_id="alt", text="备稿二校已完成"))
        W.atomic_json(self.root / a / "runtime.json", dict(pid=os.getpid(), identity=W.RT.identity(os.getpid()),
                                                          run_id="back", state="running"))
        # 本轮在等主模型选择任务，不能拿上一轮的答复或任务填空。
        before = shared.tool_read(root, conversation_id=a)["progress"]
        self.assertEqual(before["checkout"]["name"], "项目原目录")
        self.assertNotIn("runTask", before)
        self.events(a, dict(seq=4, act="user", run_id="back", text="再查一下主稿"),
                    dict(seq=5, act="task_input", run_id="back", id="main", kind="resume", title="制作主稿",
                         readBindings={"PRIVATE-ROOT": "PRIVATE-PATH"}),
                    dict(seq=6, act="task_input", run_id="back", id="child", title="PRIVATE-CHILD", childId="c"))
        result = shared.tool_read(root, conversation_id=a)
        self.assertEqual(result["turns"][-2]["text"], "备稿二校已完成")
        self.assertEqual(result["progress"]["runTask"], dict(id="main", title="制作主稿", kind="resume"))
        self.assertNotIn("PRIVATE-", json.dumps(result))
        self.assertEqual(result["progress"]["checkout"]["path"], str(repo))
        self.assertNotIn("progress", shared.tool_read(root, conversation_id=a, position=result["turns"][0]["position"],
                                                    generation=result["generation"]))

    def test_long_peer_run_can_locate_task_without_scanning_history(self):
        from loop.session import Session
        _, _, a, b = self._git_pair()
        root = self.identity(b)
        directory = self.root / a
        W.RT.register(directory, os.getpid())
        writer = Session(directory)
        writer.emit("user", text="重算优惠")
        writer.emit("task_input", id="pricing", title="重算优惠", kind="new")
        self.events(a, *(dict(seq=n, act="action", run_id=writer.run_id, tool="inspect_code", state="completed")
                         for n in range(3, 405)))
        with patch.object(shared.event_index, "page", wraps=shared.event_index.page) as pages:
            result = shared.tool_read(root, conversation_id=a)["progress"]
        self.assertEqual(result["runTask"]["title"], "重算优惠")
        self.assertEqual(result["lastAction"]["tool"], "inspect_code")
        self.assertEqual(pages.call_args.kwargs["limit"], 1)
        self.assertLessEqual(pages.call_count, 5)

    def test_non_git_progress_only_attributes_verified_writes_for_the_current_run(self):
        from loop import code_service, permissions

        repo = self.root / "plain"
        repo.mkdir()
        project = projects.route("POST", ["projects"], dict(path=str(repo), confirm=True))[1]
        a, b = self.chat("Source", project["id"]), self.chat("Reader", project["id"])
        projects.snapshot(a)
        projects.snapshot(b)
        permissions.freeze("write-run", a)
        root = W.workspace(projects.conversation(a)["workspaceId"])["path"]
        token = set_call(dict(sessionId=a, runId="write-run", actionId="save", nativeExecutor=True, role="executor"))
        try:
            written = code_service.invoke(root, "write", project["folderResourceId"], create=True,
                                          relative_path="price.py", text="PRIVATE-CONTENT")
            self.assertTrue(written["ok"], written)
        finally:
            reset_call(token)
        (repo / "unrelated.txt").write_bytes(b"external")
        self.events(a, dict(seq=1, act="user", text="Price", run_id="write-run"),
                    dict(seq=2, act="tool", tool="write_project_file", run_id="write-run", ok=True,
                         args={"text":"PRIVATE-CONTENT"}))
        runtime = self.root / a / "runtime.json"
        W.atomic_json(runtime, dict(run_id="write-run", state="completed"))
        reader = self.identity(b)
        current = shared.tool_read(reader, conversation_id=a)["progress"]["checkout"]
        self.assertIsNone(current["gitChanges"])
        self.assertEqual([w["path"] for w in current["recentVerifiedWrites"]], ["price.py"])
        self.assertNotIn("PRIVATE-CONTENT", json.dumps(current))
        W.atomic_json(runtime, dict(run_id="other-run", state="completed"))
        self.assertFalse(shared.tool_read(reader, conversation_id=a)["progress"]["checkout"]["recentVerifiedWrites"])

    def test_shared_progress_distinguishes_pending_draft_from_disk_changes(self):
        from loop import project_transaction, project_task_view

        repo, origin, a, b = self._git_pair()
        root = self.identity(b)
        self.events(a, dict(seq=1, act="user", text="Draft"))
        view = project_transaction.View.create(project_task_view.store(), repo, [a, "run-a", origin],
                                               delivery=dict(conversationId=a, resourceId=origin, taskId="draft"))
        view.replace("offer.py", b"PRIVATE-DRAFT")
        current = shared.tool_read(root, conversation_id=a)["progress"]["checkout"]
        self.assertEqual(current["gitChanges"]["count"], 0)
        self.assertEqual(current["drafts"][0]["paths"], ["offer.py"])
        self.assertEqual(current["drafts"][0]["state"], "pending")
        self.assertNotIn("PRIVATE-DRAFT", json.dumps(current))
        self.assertEqual((repo / "offer.py").read_bytes(), b"original")

    def test_model_branch_assigns_one_task_and_preserves_the_human_request(self):
        from loop import agent_gateway, permissions

        a = self.chat("Development", self.project)
        permissions.change_preset({"mode": "auto", "expectedRevision": 1}, session=a)
        self.events(a, dict(seq=1, act="user", text="Please fork a review"))
        permissions.bind_intent("run-a", a, "Please fork a review")
        assignment = dict(title="Review draft", task="Review the pending changes", mode="fork")
        def dispatch(source, run):
            context = dict(sessionId=source, runId=run, tool="fork_conversation", actionId="fork-action")
            return agent_gateway.dispatch(source, dict(operation="conversation-fork", context=context,
                                                      args=assignment), server=self.sv)

        starts = []
        def launch(directory, text, **kwargs):
            starts.append((directory.name, text))
            with patch.dict(os.environ, permissions.launch_intent(directory, text)):
                message, verified = permissions.runner_intent(directory, None, managed=True)
                permissions.bind_intent("branch-" + directory.name, directory.name, message, verified=verified)
            return 200, dict(session=directory.name, runId="branch-" + directory.name)
        self.sv._continue = launch
        result = dispatch(a, "run-a")
        self.assertTrue(result["ok"], result)
        b = result["conversationId"]
        self.assertEqual(starts, [(b, assignment["task"])])
        self.assertEqual(shared.list_threads(a, "Review draft")["conversations"][0]["id"], b)
        self.assertEqual(shared.read(b)["turns"][0]["text"], "Please fork a review")
        row = permissions.freeze(result["runId"], b)
        self.assertEqual(row["userRequests"], ["Please fork a review"])
        self.assertEqual(row["delegatedTask"], assignment["task"])
        self.assertNotIn("humanInput", row)
        nested = dispatch(b, result["runId"])
        self.assertTrue(nested["ok"], nested)
        self.assertEqual(permissions.freeze(nested["runId"], nested["conversationId"])["userRequests"],
                         ["Please fork a review"])
        permissions.bind_intent("manual-followup", b, "Open another review")
        self.assertTrue(dispatch(b, "manual-followup")["ok"])

    def _approve_next_pending(self, session_id, *, decision="allow", expect_cross=None):
        import threading
        import time
        from loop import permissions

        seen = {}
        def worker():
            deadline = time.time() + 5.0
            while time.time() < deadline:
                rows = permissions.listing(session=session_id)
                pending = [r for r in rows if r["state"] == "pending"]
                if pending:
                    req = pending[0]
                    seen["request"] = req
                    if expect_cross is not None:
                        seen["cross"] = req["action"].get("crossProject")
                    permissions.route(
                        "POST",
                        [req["id"]],
                        dict(decision=decision, fingerprint=req["fingerprint"]),
                    )
                    return
                time.sleep(0.03)
        t = threading.Thread(target=worker, daemon=True)
        t.start()
        return t, seen

    def test_same_project_handoff_respects_permission_modes_and_is_lightweight(self):
        from loop import agent_gateway, permissions

        a = self.chat("Main Task", self.project)
        self.events(a, dict(seq=1, act="user", text="Very bulky old history"))
        permissions.bind_intent("run-ask", a, "Open a lightweight handoff")

        relays = []
        def launch(directory, text, **kwargs):
            relays.append((directory.name, text, kwargs.get("relayed_from")))
            with patch.dict(os.environ, permissions.launch_intent(directory, text)):
                message, verified = permissions.runner_intent(directory, None, managed=True)
                permissions.bind_intent("child-" + directory.name, directory.name, message, verified=verified)
            return 200, dict(session=directory.name, runId="child-" + directory.name)
        self.sv._continue = launch

        # 1. ask mode: same-project handoff requires manual approval.
        approver, seen = self._approve_next_pending(a, expect_cross=False)
        ctx = dict(sessionId=a, runId="run-ask", tool="fork_conversation", actionId="act-ask")
        res = agent_gateway.dispatch(
            a,
            dict(operation="conversation-fork", context=ctx, args=dict(title="Focused QA", task="Run focused checks")),
            server=self.sv,
        )
        approver.join(timeout=5)
        self.assertTrue(res["ok"], res)
        self.assertIn("request", seen)
        self.assertFalse(seen["cross"])
        self.assertEqual(res["mode"], "handoff")
        self.assertFalse(res["crossProject"])
        b = res["conversationId"]
        child_thread = projects.conversation(b)
        self.assertIn("handoffFrom", child_thread)
        self.assertNotIn("forkOf", child_thread)
        # Lightweight handoff does NOT inject bulky source history into initial_context!
        self.assertEqual(shared.initial_context(child_thread, self.root / b), "")
        self.assertEqual(relays[-1][2]["conversationId"], a)
        self.assertEqual(relays[-1][2]["mode"], "handoff")
        self.assertEqual(res["conversationCard"]["conversationId"], b)
        self.assertEqual(permissions.freeze(res["runId"], b)["userRequests"], ["Open a lightweight handoff"])

        # 2. auto mode: same-project handoff & relay execute smoothly without blocking for human approval.
        permissions.change_preset({"mode": "auto", "expectedRevision": 1}, session=a)
        permissions.bind_intent("run-auto", a, "Send follow-up to peer")
        relay_ctx = dict(sessionId=a, runId="run-auto", tool="send_to_conversation", actionId="act-relay")
        relay_res = agent_gateway.dispatch(
            a,
            dict(operation="conversation-relay", context=relay_ctx, args=dict(conversation_id=b, message="Check edge case 2")),
            server=self.sv,
        )
        self.assertTrue(relay_res["ok"], relay_res)
        self.assertEqual(relay_res["conversationCard"]["kind"], "relay")
        self.assertEqual(relays[-1][1], "Check edge case 2")
        self.assertEqual(relays[-1][2]["mode"], "relay")

    def test_cross_project_handoff_and_relay_always_require_human_approval_even_under_full(self):
        from loop import agent_gateway, permissions

        other_project = W.handle("POST", "/api/v2/projects", {}, {"name": "DesignSystem"}, self.sv)[1]["id"]
        a = self.chat("Backend Work", self.project)
        b_existing = self.chat("UI Tokens", other_project)
        # Upgrade source thread to FULL ACCESS!
        permissions.change_preset({"mode": "full", "confirm": True, "expectedRevision": 1}, session=a)
        permissions.bind_intent("run-full", a, "Coordinate with DesignSystem project")

        launches = []
        def launch(directory, text, **kwargs):
            launches.append((directory.name, text, kwargs.get("relayed_from")))
            return 200, dict(session=directory.name, runId="xrun-" + directory.name)
        self.sv._continue = launch

        # Cross-project fork mode is rejected cleanly (must use handoff).
        with self.assertRaises(W.Problem) as bad_mode:
            agent_gateway.dispatch(
                a,
                dict(
                    operation="conversation-fork",
                    context=dict(sessionId=a, runId="run-full", tool="fork_conversation", actionId="act-bad-fork"),
                    args=dict(title="Bad", task="Nope", mode="fork", project_id=other_project),
                ),
                server=self.sv,
            )
        self.assertEqual(bad_mode.exception.code, "invalid_arguments")

        # Cross-project handoff under FULL access MUST STILL pause for human approval!
        approver1, seen1 = self._approve_next_pending(a, expect_cross=True)
        res1 = agent_gateway.dispatch(
            a,
            dict(
                operation="conversation-fork",
                context=dict(sessionId=a, runId="run-full", tool="fork_conversation", actionId="act-xcreate"),
                args=dict(title="Sync API Contract", task="Update button tokens", project_id="DesignSystem"),
            ),
            server=self.sv,
        )
        approver1.join(timeout=5)
        self.assertTrue(res1["ok"], res1)
        self.assertIn("request", seen1)
        self.assertTrue(seen1["cross"])
        self.assertEqual(seen1["request"]["reviewer"], "human")
        self.assertEqual(res1["projectId"], other_project)
        self.assertTrue(res1["crossProject"])
        # Cross-project new thread does NOT inherit parent's `full` permission mode.
        self.assertNotEqual(permissions.profile(res1["conversationId"])["mode"], "full")

        # Cross-project relay without cross_project=True is blocked.
        with self.assertRaises(W.Problem) as missing_flag:
            agent_gateway.dispatch(
                a,
                dict(
                    operation="conversation-relay",
                    context=dict(sessionId=a, runId="run-full", tool="send_to_conversation", actionId="act-xnoflag"),
                    args=dict(conversation_id=b_existing, message="Sync tokens"),
                ),
                server=self.sv,
            )
        self.assertEqual(missing_flag.exception.code, "cross_project_required")

        # Cross-project relay WITH cross_project=True under FULL access MUST STILL require manual approval!
        approver2, seen2 = self._approve_next_pending(a, expect_cross=True)
        res2 = agent_gateway.dispatch(
            a,
            dict(
                operation="conversation-relay",
                context=dict(sessionId=a, runId="run-full", tool="send_to_conversation", actionId="act-xrelay"),
                args=dict(conversation_id=b_existing, message="Please align dark contrast", cross_project=True),
            ),
            server=self.sv,
        )
        approver2.join(timeout=5)
        self.assertTrue(res2["ok"], res2)
        self.assertIn("request", seen2)
        self.assertTrue(seen2["cross"])
        self.assertTrue(res2["crossProject"])
        self.assertEqual(res2["conversationId"], b_existing)

    def test_cross_project_readonly_list_read_and_native_wait_ms(self):
        import threading
        import time
        from loop import runtime

        other_project = W.handle("POST", "/api/v2/projects", {}, {"name": "MobileApp"}, self.sv)[1]["id"]
        a = self.chat("Release Manager", self.project)
        b = self.chat("iOS Build", other_project)
        c = self.chat("Scratch Notes")
        self.events(
            b,
            dict(seq=1, act="user", text="Build release candidate", run_id="r-ios"),
            dict(seq=2, act="action", tool="run_project_shell", state="running", at=10, run_id="r-ios",
                 args={"argv": ["PRIVATE-SECRET-CMD"]}, error="PRIVATE-ERR"),
        )
        root = self.identity(a)

        # Default scope="project" stays same-project only.
        same = shared.tool_list(root)
        self.assertEqual(same["conversations"], [])

        # scope="all" reveals active projects and cross-project/projectless threads read-only.
        all_list = shared.tool_list(root, scope="all")
        ids = {row["id"] for row in all_list["conversations"]}
        self.assertEqual(ids, {b, c})
        self.assertEqual({p["name"] for p in all_list["projects"]}, {"Compiler", "MobileApp"})

        # Reading cross-project without cross_project=True still raises 403 conversation_not_shared.
        with self.assertRaises(W.Problem) as denied:
            shared.tool_read(root, conversation_id=b)
        self.assertEqual(denied.exception.code, "conversation_not_shared")

        # Native wait_ms waits until target finishes and returns safe live progress without PRIVATE leaks!
        def fake_status_seq():
            state = {"done": False}
            def flip():
                time.sleep(0.18)
                self.events(b, dict(seq=3, act="say", text="iOS RC build green", run_id="r-ios", role="executor"))
                state["done"] = True
            threading.Thread(target=flip, daemon=True).start()
            return lambda _d: dict(state="completed" if state["done"] else "running", active=not state["done"], run_id="r-ios")

        with patch.object(runtime, "status", side_effect=fake_status_seq()):
            page = shared.tool_read(root, conversation_id=b, cross_project=True, wait_ms=2500)
        self.assertTrue(page["ok"])
        self.assertEqual(page["wait"]["reason"], "completed")
        self.assertFalse(page["wait"]["stillActive"])
        self.assertEqual(page["turns"][-1]["text"], "iOS RC build green")
        self.assertEqual(page["progress"]["lastAction"]["tool"], "run_project_shell")
        self.assertEqual(len(page["progress"]["recentActions"]), 1)
        self.assertNotIn("PRIVATE-", json.dumps(page["progress"]))

    def test_removed_project_can_be_permanently_deleted_with_or_without_chats_preserving_disk(self):
        # 1. Create a folder-backed project and verify active project cannot be deleted before removal.
        folder = Path(self.temp.name) / "CAD-User-Folder"
        folder.mkdir()
        (folder / "keep.txt").write_text("user data", encoding="utf-8")
        _, proj_a = W.handle("POST", "/api/v2/projects", {}, {"path": str(folder), "confirm": True}, self.sv)
        pid_a = proj_a["id"]
        chat_a = self.chat("CAD Notes", pid_a)

        bad_code, bad_body = W.handle("POST", f"/api/v2/projects/{pid_a}/delete", {},
                                      {"expectedRevision": 1, "confirm": True}, self.sv)
        self.assertEqual(bad_code, 409)
        self.assertEqual(bad_body["code"], "project_not_removed")

        # Remove project first, then permanently delete while detaching chats (deleteConversations=False).
        _, removed_a = W.handle("POST", f"/api/v2/projects/{pid_a}/visibility", {},
                                {"removed": True, "expectedRevision": 1, "confirm": True}, self.sv)
        code, res_a = W.handle("POST", f"/api/v2/projects/{pid_a}/delete", {},
                               {"expectedRevision": removed_a["visibilityRevision"], "confirm": True, "deleteConversations": False},
                               self.sv)
        self.assertEqual(code, 200)
        self.assertEqual(res_a["deleted"], pid_a)
        self.assertEqual(res_a["detachedConversations"], [chat_a])
        self.assertNotIn(pid_a, W.registry()["projects"])
        # Conversation is preserved as an ordinary general chat, and user folder on disk is completely untouched!
        self.assertIsNone(W.registry()["threads"][chat_a]["projectId"])
        self.assertTrue((folder / "keep.txt").is_file())

        # 2. Second project: permanently delete WITH its conversations (deleteConversations=True).
        folder2 = Path(self.temp.name) / "Comfy-User-Folder"
        folder2.mkdir()
        (folder2 / "model.txt").write_text("do not delete", encoding="utf-8")
        _, proj_b = W.handle("POST", "/api/v2/projects", {}, {"path": str(folder2), "confirm": True}, self.sv)
        pid_b = proj_b["id"]
        chat_b = self.chat("Comfy Run", pid_b)
        _, removed_b = W.handle("POST", f"/api/v2/projects/{pid_b}/visibility", {},
                                {"removed": True, "expectedRevision": 1, "confirm": True}, self.sv)
        code2, res_b = W.handle("POST", f"/api/v2/projects/{pid_b}/delete", {},
                                {"expectedRevision": removed_b["visibilityRevision"], "confirm": True, "deleteConversations": True},
                                self.sv)
        self.assertEqual(code2, 200)
        self.assertEqual(res_b["deleted"], pid_b)
        self.assertEqual(res_b["deletedConversations"], [chat_b])
        self.assertNotIn(pid_b, W.registry()["projects"])
        self.assertNotIn(chat_b, W.registry()["threads"])
        self.assertTrue((folder2 / "model.txt").is_file())

    def test_restricted_threads_removed_projects_and_wrong_runtime_root(self):
        a=self.chat("Main",self.project)
        b=self.chat("Peer",self.project)
        restricted=self.chat("Evidence",self.project)
        W.change_registry(lambda d:d["threads"][restricted].update(readonlyEvidence=True))
        tool_root=self.identity(a)
        for source in (a, restricted, "missing"):
            with self.assertRaises(W.Problem):
                shared.tool_read(tool_root, conversation_id=source)
        with self.assertRaises(W.Problem):
            shared.read(restricted,a)
        with self.assertRaises(W.Problem):
            shared.tool_read(W.workspace(projects.conversation(b)["workspaceId"])["path"],conversation_id=a)
        W.change_registry(lambda d:d["projects"][self.project].update(removed=True))
        with self.assertRaises(W.Problem):
            shared.tool_list(tool_root)
        with self.assertRaises(W.Problem):
            shared.tool_read(tool_root,conversation_id=b)

    def test_empty_freeze_and_malformed_paging(self):
        a=self.chat("Empty")
        b=self.call("POST","/"+a+"/fork")[1]["id"]
        self.events(a,dict(seq=1,act="user",text="posted after fork"))
        self.assertEqual(shared.read(b)["turns"],[])
        code,err=W.handle("GET","/api/v2/conversations/threads/"+b+"/fork",{"position":["bad"]},{},self.sv)
        self.assertEqual((code,err["code"]),(400,"invalid_cursor"))

    def test_message_level_fork_truncates_later_turns_and_validates_position(self):
        from loop import event_index
        a = self.chat("Multi-turn")
        self.events(
            a,
            dict(seq=1, act="user", text="First question"),
            dict(seq=2, act="say", text="First answer", role="executor"),
            dict(seq=3, act="user", text="Second question"),
            dict(seq=4, act="say", text="Second answer", role="executor"),
        )
        rows, _, meta = event_index.page(self.root / a / "events.jsonl", limit=10)
        first_answer_offset = next(row["sourceOffset"] for row in rows if row.get("seq") == 2)
        code, forked = self.call("POST", "/" + a + "/fork", {"position": first_answer_offset, "generation": meta["generation"]})
        self.assertEqual(code, 200, forked)
        page = shared.read(forked["id"])
        self.assertEqual([t["seq"] for t in page["turns"]], [1, 2])
        self.assertEqual([t["text"] for t in page["turns"]], ["First question", "First answer"])
        ctx = shared.initial_context(projects.conversation(forked["id"]), self.root / forked["id"])
        self.assertIn("First answer", ctx)
        self.assertNotIn("Second answer", ctx)
        self.assertEqual(self.call("POST", "/" + a + "/fork", {"position": -1})[0], 400)
        self.assertEqual(self.call("POST", "/" + a + "/fork", {"position": "bad"})[0], 400)
        self.assertEqual(self.call("POST", "/" + a + "/fork", {"position": first_answer_offset + 1})[0], 409)
        self.assertEqual(
            self.call("POST", "/" + a + "/fork", {"position": first_answer_offset, "generation": "stale-gen"})[1]["code"],
            "history_changed",
        )
