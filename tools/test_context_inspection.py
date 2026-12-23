"""Context inspection uses captured requests, never today's configuration as history."""

import json
from pathlib import Path
import unittest
from tools.test_conversations import ConversationFixture
from loop import workbench as W, execution_policy as E
from loop.session import Session
from loop.provider import OpenAICompatProvider, Msg, Reply


class ContextTests(ConversationFixture, unittest.TestCase):
    def test_actual_snapshot_in_deep_windows_root_keeps_full_run_quota_identity(self):
        from types import SimpleNamespace
        from loop.context_inspection import request_owner,capture
        root=self.root/('deep-'+'d'*max(1,175-len(str(self.root.resolve()))-6));root.mkdir()
        session=SimpleNamespace(dir=root,run_id='e'*32,request_context_limit=50000,emit=lambda *args,**kwargs:None)
        provider=SimpleNamespace(base_url='http://127.0.0.1:1/v1',model='fixture',model_source='test')
        with request_owner(session,'executor'):capture(provider,dict(messages=[dict(role='user',content='retained goal')],max_tokens=1024))
        path=next((root/'context-requests').glob('*.json'))
        self.assertLess(len(str(path.resolve())),260)
        self.assertTrue(path.name.startswith(session.run_id+'-'))
        self.assertEqual(json.loads(path.read_text(encoding='utf8'))['runId'],session.run_id)

    def test_compacted_output_remains_clipped_with_original_action_reference(self):
        from loop import compact as CP
        from loop.context_inspection import request_owner

        _, thread = self.call("POST")
        ident = thread["id"]
        root = Path(W.workspace(W.registry()["threads"][ident]["workspaceId"])["path"])
        session = Session(self.root / ident)
        session.run_id = "b" * 32
        E.begin(session, E.defaults(), root)
        messages = [
            Msg(
                "assistant",
                "",
                tool_calls=[
                    dict(
                        id="call_a",
                        type="function",
                        function=dict(name="read_project_resource", arguments="{}"),
                    )
                ],
            ),
            Msg(
                "tool",
                json.dumps(
                    dict(
                        ok=True,
                        text="x" * 12000,
                        _harnessEvidence=dict(
                            actionId="c" * 32, runId=session.run_id, role="executor"
                        ),
                    )
                ),
                tool_call_id="call_a",
            ),
        ]
        compacted, _ = CP.compact(messages, dict(keep_tool=0, min_tool_chars=100))
        provider = OpenAICompatProvider(
            base_url="http://127.0.0.1:1234", api_key="fixture", model="fixture"
        )
        with request_owner(session, "executor"):
            provider._request(provider._body(compacted, []))
        view = self.call("GET", "/" + ident + "/context")[1]
        result = view["snapshot"]["results"][0]
        self.assertEqual(result["status"], "clipped")
        self.assertEqual(result["actionId"], "c" * 32)
        pages = [
            Msg("tool", json.dumps(value), tool_call_id="call_a")
            for value in (
                dict(ok=True, text="whole", next=5, hasMore=False),
                dict(ok=True, text="page", next=4, hasMore=True),
                dict(ok=True, text="page", next=4),
            )
        ]
        with request_owner(session, "executor"):
            provider._request(provider._body([messages[0], *pages], []))
        view = self.call("GET", "/" + ident + "/context")[1]
        self.assertEqual(
            [r["status"] for r in view["snapshot"]["results"]],
            ["loaded", "clipped", "clipped"],
        )

    def test_task_core_profile_changes_preserve_context_snapshot(self):
        from unittest.mock import patch
        from loop import models, subtasks, task_core_models
        from loop.context_inspection import request_owner

        _, thread = self.call("POST")
        ident = thread["id"]
        root = Path(W.workspace(W.registry()["threads"][ident]["workspaceId"])["path"])
        session = Session(self.root / ident)
        session.run_id = "d" * 32
        with patch.object(models, "resolve", side_effect=AssertionError("unexpected role resolution")) as resolve:
            E.begin(session, E.defaults(), root)
        resolve.assert_not_called()
        self.assertEqual(session.context_sources, [])

        def select(role, name, port):
            saved = models.user_action(dict(
                act="save", name=name, base_url=f"http://127.0.0.1:{port}/v1",
                model=name, api_key="fixture",
            ))
            self.assertTrue(saved["ok"], saved)
            selected = models.user_action(dict(act="select", role=role, id=saved["id"]))
            self.assertTrue(selected["ok"], selected)

        with (
            patch.object(models, "path", return_value=self.root / "models.json"),
            patch.object(models, "_creds", return_value={}),
            patch.object(OpenAICompatProvider, "_read_creds", return_value={}),
            patch.dict("os.environ", HARNESS_BASE_URL="", HARNESS_API_KEY="", HARNESS_MODEL=""),
        ):
            select("main", "original-main", 1234)
            select("vision", "original-vision", 1235)
            binding = task_core_models.bind("vision")
            child = dict(worker=dict(contract=dict(modelRole="vision"), modelBinding=binding))
            with patch.object(subtasks, "validate_child", return_value=child), request_owner(session, "executor"):
                provider = task_core_models.provider_for_child(ident)
                body = provider._body([Msg("user", "Inspect this image")], [])
                provider._request(body)
                context_url = "/" + ident + "/context"

                with self.subTest(changed_profile="main"):
                    select("main", "next-main", 1236)
                    request = provider._request(body)
                    self.assertEqual(request.full_url, "http://127.0.0.1:1235/v1/chat/completions")
                    self.assertEqual(json.loads(request.data)["model"], "original-vision")
                    status, captured = self.call("GET", context_url)
                    self.assertEqual(status, 200, captured)
                    self.assertEqual(captured["snapshot"]["model"]["name"], "original-vision")
                    self.assertEqual(captured["snapshot"]["role"], "executor")
                    self.assertEqual(captured["totalSnapshots"], 2)

                with self.subTest(changed_profile="vision"):
                    status, before = self.call("GET", context_url)
                    self.assertEqual(status, 200, before)
                    select("vision", "next-vision", 1237)
                    with self.assertRaises(W.Problem) as changed:
                        provider._request(body)
                    self.assertEqual(changed.exception.code, "worker_model_changed")
                    status, after = self.call("GET", context_url)
                    self.assertEqual(status, 200, after)
                    self.assertEqual(after["snapshot"], before["snapshot"])
                    self.assertEqual(after["totalSnapshots"], before["totalSnapshots"])

    def test_precedence_invalid_settings_and_disk_failure_preserve_values(self):
        from unittest.mock import patch
        from loop import context_inspection as CI

        _, thread = self.call("POST")
        ident = thread["id"]
        W.change_registry(
            lambda r: (
                r.setdefault("projects", {}).update(
                    p=dict(id="p", name="project", resources={})
                ),
                r["threads"][ident].update(projectId="p"),
            )
        )
        url = "/" + ident + "/context"

        def set_values(scope, values):
            view = self.call("GET", url)[1]
            return self.call(
                "POST",
                url,
                dict(
                    scope=scope,
                    values=values,
                    expectedRevision=view["preferences"]["revision"],
                ),
            )

        self.assertEqual(set_values("global", dict(facts=False))[0], 200)
        self.assertEqual(set_values("project", dict(facts=True))[0], 200)
        self.assertEqual(set_values("conversation", dict(facts=False))[0], 200)
        self.assertFalse(self.call("GET", url)[1]["preferences"]["effective"]["facts"])
        self.assertEqual(set_values("conversation", dict(facts=None))[0], 200)
        self.assertTrue(self.call("GET", url)[1]["preferences"]["effective"]["facts"])
        old = CI.store_path().read_bytes()
        self.assertEqual(set_values("conversation", dict(execute=True))[0], 400)
        with patch.object(CI, "atomic_json", side_effect=OSError("fixture disk full")):
            self.assertNotEqual(
                set_values("conversation", dict(facts=False))[0], 200
            )
        self.assertEqual(old, CI.store_path().read_bytes())
        CI.store_path().write_text("{broken", encoding="utf8")
        self.assertEqual(self.call("GET", url)[0], 503)
        self.assertEqual(CI.store_path().read_text(), "{broken")

    def test_model_corruption_is_not_overwritten_and_public_url_hides_credentials(self):
        from unittest.mock import patch
        from loop import models

        path = self.root / "models.json"
        path.write_text("{broken", encoding="utf8")
        with patch.object(models, "path", return_value=path):
            self.assertFalse(models.select("main", "")["ok"])
        self.assertEqual(path.read_text(), "{broken")
        path.write_text(
            json.dumps(dict(version=1, profiles=["corrupt"], main="old")),
            encoding="utf8",
        )
        old = path.read_bytes()
        with patch.object(models, "path", return_value=path):
            self.assertFalse(models.select("main", "")["ok"])
        self.assertEqual(path.read_bytes(), old)
        self.assertEqual(
            models.public_name(
                "user:pass@example.test · demo", "https://user:pass@example.test/v1"
            ),
            "example.test · demo",
        )
        self.assertEqual(
            models.public_url(
                "https://user:pass@example.test/v1?api_key=secret#secret"
            ),
            "https://example.test/v1",
        )

    def test_next_preferences_do_not_rewrite_captured_requests(self):
        _, thread = self.call("POST")
        ident = thread["id"]
        url = "/" + ident + "/context"
        status, view = self.call("GET", url)
        self.assertEqual(status, 200)
        self.assertIsNone(view["snapshot"])
        _, saved = self.call(
            "POST",
            url,
            dict(
                scope="conversation",
                expectedRevision=view["preferences"]["revision"],
                values=dict(facts=False, skills=True),
            ),
        )
        root = Path(W.workspace(W.registry()["threads"][ident]["workspaceId"])["path"])
        session = Session(self.root / ident)
        session.run_id = "a" * 32
        E.begin(session, E.defaults(), root)

        class Prepared(OpenAICompatProvider):
            def chat(self, messages, tools, **kwargs):
                self._request(self._body(messages, tools))
                return Reply(text="prepared only")

        provider = Prepared(
            base_url="http://user:password@127.0.0.1:1234/v1?api_key=secret",
            api_key="secret",
            model="test-v1",
        )
        E.provider(provider, session, "executor").chat(
            [Msg("system", "actual rules"), Msg("user", "hello")], []
        )
        _, first = self.call("GET", url)
        self.assertEqual(first["snapshot"]["model"]["name"], "test-v1")
        self.assertTrue(first["snapshot"]["capacity"]["estimated"])
        self.assertGreater(first["snapshot"]["capacity"]["reservedOutput"], 0)
        self.assertFalse(first["snapshot"]["preferences"]["effective"]["facts"])
        self.assertNotIn("password", json.dumps(first["snapshot"]))
        self.assertNotIn("secret", json.dumps(first["snapshot"]))
        self.call(
            "POST",
            url,
            dict(
                scope="conversation",
                expectedRevision=saved["preferences"]["revision"],
                values=dict(facts=True, skills=False),
            ),
        )
        _, after = self.call("GET", url)
        self.assertEqual(first["snapshot"], after["snapshot"])
        self.assertTrue(after["preferences"]["effective"]["facts"])
        self.assertFalse(session.context_preferences["effective"]["facts"])
