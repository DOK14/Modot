"""Execution routes never grant capabilities; budgets span a run."""

import json
from pathlib import Path
import subprocess
import sys
import unittest
from tools.test_conversations import ConversationFixture
from loop import execution_policy as E, workbench as W
from loop.provider import MockProvider
from loop.session import Session


class ExecutionTests(ConversationFixture, unittest.TestCase):
    def test_removed_mode_cannot_be_started_or_recovered(self):
        saved = dict(E.defaults(), crew="l3", parallelRoles=True, modelCalls=32)
        with self.assertRaises(W.Problem) as error:
            E.runner_config(saved)
        self.assertEqual(error.exception.code, "invalid_execution")
        native = E.saved_config(dict(execution=saved, executionRolesVersion=E.ROLE_LAYOUT_VERSION))
        self.assertEqual(native["crew"], "l0")
        self.assertFalse(native["parallelRoles"])
        self.assertEqual(native["modelCalls"], 32)
        self.assertFalse(any(route["id"] == "l3" for route in E.ROUTES))

    def test_retired_job_stays_readable_and_never_launches(self):
        app = Path(__file__).resolve().parents[1]
        for fields in (dict(crew="l3", executionRolesVersion=E.ROLE_LAYOUT_VERSION), dict(crew="l2")):
            with self.subTest(fields=fields):
                job = self.root / f"retired-{fields['crew']}"
                job.mkdir()
                saved = job / "job.json"
                original = json.dumps(fields).encode("utf-8")
                saved.write_bytes(original)

                def command(name):
                    return subprocess.run([sys.executable, "-X", "utf8", str(app / "bin/job.py"),
                                           name, "--job", str(job)], cwd=job, capture_output=True,
                                          encoding="utf-8", timeout=10)

                history = command("status")
                self.assertEqual(history.returncode, 0, history.stderr)
                self.assertIn(fields["crew"], history.stdout)
                before_launch = {file.name: file.read_bytes() for file in job.iterdir()}
                for action in ("run", "loop"):
                    result = command(action)
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn("invalid choice", result.stderr)
                self.assertEqual({file.name: file.read_bytes() for file in job.iterdir()}, before_launch)
                self.assertEqual(saved.read_bytes(), original)

    def test_saved_old_preferences_keep_limits_without_reenabling_roles(self):
        for crew in ("l1", "l2", "l3", "l4"):
            prefs = E.saved_config({"execution": {"crew": crew, "charter": "legacy", "contextLimit": 131072}})
            self.assertEqual((prefs["crew"], prefs["charter"], prefs["contextLimit"]), ("l0", "off", 131072))
        self.assertEqual(E.validate(dict(crew="l4", charter="legacy"))["charter"], "off")

    def test_restored_context_limit_caps_roles_without_resetting_budget(self):
        self.thread()
        from loop import context_manager as C
        from loop.provider import OpenAICompatProvider
        primary=OpenAICompatProvider('http://127.0.0.1:1/v1','unused','primary')
        reviewer=OpenAICompatProvider('http://127.0.0.1:1/v1','unused','reviewer')
        C.bind_capacity(self.sess,primary,600000);C.bind_capacity(self.sess,reviewer,32000)
        E.begin(self.sess,dict(E.defaults(),contextLimit=307200),self.root_dir)
        self.assertEqual(C.capacity_for(self.sess,primary),307200)
        self.assertEqual(C.capacity_for(self.sess,reviewer),32000)
        E.consume(self.sess,'planner');E.consume(self.sess,'executor')
        self.assertEqual(json.loads(E.path(self.sess).read_text(encoding='utf-8'))['usedCalls'],2)
        with self.assertRaises(W.Problem):E.validate(dict(E.defaults(),contextLimit=True))
        with self.assertRaises(W.Problem):E.validate(dict(E.defaults(),contextLimit=2000001))

    def test_retired_l4_runner_does_not_start_through_another_mode(self):
        with self.assertRaises(W.Problem) as error:
            E.runner_config(dict(crew="l4"))
        self.assertEqual(error.exception.code, "delegation_retired")

    def test_new_run_without_snapshot_never_borrows_old_budget(self):
        ident = self.thread()
        E.begin(self.sess, E.defaults(), self.root_dir)
        W.atomic_json(
            self.sess.dir / "runtime.json",
            dict(run_id="b" * 32, pid=0, state="running"),
        )
        current = E.view(ident, self.sv)["current"]
        self.assertEqual(current["state"], "unknown")
        self.assertEqual(current["runId"], "b" * 32)
        self.assertNotIn("usedCalls", current)

    def test_shared_configuration_route_never_accepts_a_policy_escalation(self):
        ident = self.thread()
        code, _ = self.call(
            "POST",
            "/" + ident + "/execution",
            dict(expectedRevision=1, policy="trusted"),
        )
        self.assertEqual(code, 400)
        code, response = self.call(
            "POST",
            "/" + ident + "/send",
            dict(text="hello", crew="l0", policy="trusted"),
        )
        self.assertEqual((code, response["policy"]), (200, "readonly"))
        code, _ = self.call(
            "POST", "/" + ident + "/execution", dict(expectedRevision=1, crew="l4")
        )
        self.assertEqual(code, 409)
        code, result = self.call("POST", "/" + ident + "/send", dict(text="hello", crew="l4"))
        self.assertEqual((code, result["code"]), (409, "delegation_required"))

    def thread(self):
        _, self.t = self.call("POST")
        self.ws = W.workspace(W.registry()["threads"][self.t["id"]]["workspaceId"])
        self.root_dir = Path(self.ws["path"])
        self.sess = Session(self.root / self.t["id"])
        self.sess.run_id = "a" * 32
        W.atomic_json(
            self.sess.dir / "runtime.json",
            dict(run_id=self.sess.run_id, pid=0, state="completed"),
        )
        return self.t["id"]

    def test_next_config_is_optimistic_and_snapshot_does_not_follow_edits(self):
        ident = self.thread()
        original = E.view(ident, self.sv)
        updated = E.configure(
            ident,
            dict(
                expectedRevision=original["next"]["revision"],
                crew="l0",
                maxTurns=3,
                modelCalls=5,
                charter="off",
            ),
        )
        snapshot = E.for_send(ident, {})
        E.begin(self.sess, snapshot, self.root_dir)
        E.configure(
            ident, dict(expectedRevision=updated["revision"], crew="l0", modelCalls=1)
        )
        current = E.view(ident, self.sv)
        self.assertEqual(current["next"]["crew"], "l0")
        self.assertEqual(current["current"]["config"]["crew"], "l0")
        self.assertEqual(current["current"]["config"]["modelCalls"], 5)
        self.assertEqual(W.registry()["threads"][ident].get("resourceIds", []), [])
        with self.assertRaises(W.Problem):
            E.configure(
                ident, dict(expectedRevision=original["next"]["revision"], crew="l1")
            )

    def test_all_roles_share_bounded_budget_and_no_auto_refill(self):
        ident = self.thread()
        snapshot = dict(E.defaults(), modelCalls=2)
        E.begin(self.sess, snapshot, self.root_dir)
        for role in ("planner", "executor"):
            E.provider(MockProvider([{"text": "observed"}]), self.sess, role).chat(
                [], []
            )
        with self.assertRaises(E.BudgetExhausted):
            E.provider(
                MockProvider([{"text": "must not run"}]), self.sess, "reviewer"
            ).chat([], [])
        row = E.view(ident, self.sv)["current"]
        self.assertEqual(row["usedCalls"], 2)
        self.assertEqual(row["state"], "exhausted")
        self.assertEqual(row["byRole"], {"planner": 1, "executor": 1})

    def test_invalid_or_unbounded_settings_do_not_reset_or_grant(self):
        ident = self.thread()
        for changes in (
            {"modelCalls": -1},
            {"maxTurns": True},
            {"crew": "trusted"},
            {"policy": "trusted"},
            {"modelCalls": 1000001},
        ):
            with self.assertRaises(W.Problem):
                E.configure(ident, dict(expectedRevision=1, **changes))
        self.assertEqual(E.view(ident, self.sv)["next"], E.defaults())


if __name__ == "__main__":
    unittest.main()
