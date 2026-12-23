"""A real process dies after publishing a checkpoint; a new one audits it safely."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from loop import context_manager as C
from tools.test_conversations import ConversationFixture
from tools import test_agent_code as A


HELPER=r'''
import json,os,sys
from pathlib import Path
from loop import workbench as W,runtime as RT,context_manager as C,execution_policy as E
from loop.session import Session
from loop.provider import OpenAICompatProvider,Msg
from loop.tools import Registry
from loop.loop import run
from tools.test_context_checkpoints import fixture_input_tokens
mode,ident,root=sys.argv[1:];root=Path(root);directory=W.P.data_root()/'runs'/ident
if mode=='crash':
    directory.mkdir(parents=True,exist_ok=True);RT.register(directory,os.getpid());session=Session(directory)
    E.begin(session,dict(E.defaults(),crew='l0',modelCalls=9),root)
    p=OpenAICompatProvider(base_url='http://127.0.0.1:1/v1',api_key='local-fixture',model='fixture');p.max_tokens=1024
    C.bind_capacity(session,p,40000)
    p.count_input_tokens=fixture_input_tokens
    counter=W.P.data_root()/'effect-count.txt';counter.write_text('1')
    messages=[Msg('system','No added permissions'),Msg('user','Preserve original requirement; one check is still pending')]
    for i in range(14):
        call='old-'+str(i)
        messages.extend([Msg('assistant','actual retained fixture',tool_calls=[dict(id=call,type='function',function=dict(name='old_fixture',arguments='{}'))]),
                         Msg('tool',json.dumps(dict(ok=True,text='x'*9000)),tool_call_id=call)])
    def crash_after_durable_request(*args,**kwargs):os._exit(86)
    p._once=crash_after_durable_request
    run('continue',E.provider(p,session,'executor'),Registry(),lambda:dict(ok=False),session=session,resume_msgs=messages,max_turns=1)
    raise RuntimeError('Expected physical exit')
session=Session(directory)
saved=session.load();runtime=RT.read(directory);budget=W.read(directory/'execution-runs'/(runtime['run_id']+'.json'))
C.validate_pairs([Msg.load(m).to_dict() for m in saved['msgs']])
page=C.checkpoint_page(directory)
print(json.dumps(dict(counter=(W.P.data_root()/'effect-count.txt').read_text(),used=budget['usedCalls'],
    goal=any('one check is still pending' in str(m.get('content')) for m in saved['msgs']),
    checkpoints=page['totalCheckpoints'],active=RT.status(directory)['active'],newOwner=session.owned_run_id())))
'''


class ProcessContextTests(ConversationFixture,unittest.TestCase):
    setup_code=A.AgentCodeTests.setup_code
    grant=A.AgentCodeTests.grant
    def test_process_restart_preserves_checkpoint_budget_pending_goal_and_never_replays_effects(self):
        self.setup_code();ident=self.t['id']
        env=dict(os.environ,HARNESS_DATA=str(self.root),HARNESS_MODELS=str(self.root/'no-models.json'),HARNESS_CREDS=str(self.root/'no-credentials'),HARNESS_HOOKS=str(self.root/'no-hooks.json'))
        command=[sys.executable,'-X','utf8','-c',HELPER]
        crash=subprocess.run([*command,'crash',ident,str(self.execution_root)],env=env,capture_output=True,text=True,timeout=30)
        self.assertEqual(crash.returncode,86,crash.stderr[-2000:])
        directory=self.root/'runs'/ident
        paths=[*directory.glob('context-checkpoints/*.json'),*directory.glob('execution-runs/*.json')]
        original={p:hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
        recovered=subprocess.run([*command,'inspect',ident,str(self.execution_root)],env=env,capture_output=True,text=True,timeout=30)
        self.assertEqual(recovered.returncode,0,recovered.stderr[-2000:])
        result=json.loads(recovered.stdout.strip())
        self.assertEqual(result,dict(counter='1',used=1,goal=True,checkpoints=1,active=False,newOwner=None))
        self.assertTrue(all(hashlib.sha256(p.read_bytes()).hexdigest()==digest for p,digest in original.items()))


def _rotate(directory, stop_at):
    """Exit the child immediately after a real atomic write, without unwinding Python."""
    from types import SimpleNamespace
    from loop.context_inspection import request_owner
    from loop.provider import OpenAICompatProvider
    from tools.test_context_checkpoints import CheckpointTests, fixture_input_tokens

    session = SimpleNamespace(dir=Path(directory), run_id="a" * 32, request_context_limit=50000,
                              emit=lambda *args, **kwargs: None)
    fixture = CheckpointTests()
    fixture.provider = OpenAICompatProvider(base_url="http://127.0.0.1:1/v1", api_key="fixture", model="fixture")
    fixture.provider.max_tokens = 1024
    fixture.provider.count_input_tokens = fixture_input_tokens
    save = C.atomic_json

    def write(path, value):
        save(path, value)
        if ((stop_at == "candidate" and path.name.startswith("cp-"))
                or (stop_at == "published" and path.name.endswith("-latest.json"))):
            os._exit(86)

    C.atomic_json = write
    with request_owner(session, "executor"):
        C.prepare(fixture.provider, fixture.body())


class CheckpointRotationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.directory = self.root / "context-checkpoints"
        self.directory.mkdir()
        for i in range(255):
            row = dict(id=f"{i:032x}", runId="b" * 32, role="executor", at=i,
                       original={}, candidate={}, sourceVersion=C.fingerprint({}), candidateVersion=C.fingerprint({}),
                       handoff=dict(strategy="tool-archive", userMessages=[]), before={}, after={})
            row["recordVersion"] = C.fingerprint(row)
            path = self.directory / f"cp-{i:032x}.json"
            path.write_text(json.dumps(row), encoding="utf8")
            os.utime(path, (1700000000 + i,) * 2)
        self.rotate()
        self.pointer = next(self.directory.glob("p-*-latest.json"))
        self.original = self.snapshot()
        self.oldest = f"cp-{0:032x}.json"

    def rotate(self, stop_at=""):
        command = "from tools.test_context_process import _rotate; import sys; _rotate(*sys.argv[1:])"
        result = subprocess.run([sys.executable, "-B", "-c", command, str(self.root), stop_at],
                                cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 86 if stop_at else 0, result.stderr[-2000:])

    def snapshot(self):
        return {p.name: hashlib.sha256(p.read_bytes()).digest() for p in self.directory.glob("cp-*.json")}

    def test_reopen_before_publish_preserves_all_previous_checkpoints(self):
        pointer = self.pointer.read_bytes()
        self.rotate("candidate")
        self.assertEqual(C.checkpoint_page(self.root)["totalCheckpoints"], 256)
        self.assertEqual(len(C.checkpoint_page(self.root, 20)["checkpoints"]), 20)
        self.assertEqual(self.pointer.read_bytes(), pointer)
        self.assertEqual(self.snapshot(), self.original)

    def assert_one_rotation(self):
        current = self.snapshot()
        active = json.loads(self.pointer.read_text(encoding="utf8"))["id"]
        self.assertEqual(self.original.keys() - current.keys(), {self.oldest})
        self.assertEqual(current.keys() - self.original.keys(), {f"cp-{active}.json"})
        for name in current.keys() & self.original.keys():
            self.assertEqual(current[name], self.original[name])

    def test_next_compaction_without_opening_the_list_retires_only_one_record(self):
        self.rotate("candidate")
        self.rotate()
        self.assert_one_rotation()

    def test_reopen_after_publish_finishes_the_same_rotation_once(self):
        previous = self.pointer.read_bytes()
        self.rotate("published")
        published = self.pointer.read_bytes()
        self.assertNotEqual(published, previous)
        for offset in (20, 0):
            self.assertEqual(C.checkpoint_page(self.root, offset)["totalCheckpoints"], 256)
        self.assertEqual(self.pointer.read_bytes(), published)
        self.assert_one_rotation()


if __name__=='__main__':unittest.main()
