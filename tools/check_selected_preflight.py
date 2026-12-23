"""Real edit seam: invalid anchors skip baseline; valid edits/CAS remain protected."""
import json
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0,sys.argv[1])
sys.path.insert(1,str(Path(__file__).resolve().parents[1]))
from tools.test_agent_code import AgentCodeTests
from loop import code_service as C, change_history as H
from loop.tools import set_call,reset_call

t=AgentCodeTests();t.setUp()
try:
    t.setup_code();C.W.safe_git(t.ws,['switch','-c','agent/preflight'])
    target=t.root/'code/calc.py'
    def edit(n,old,new):
        token=set_call(dict(sessionId=t.t['id'],runId='a'*32,actionId=f'{n:032x}',role='executor'))
        try:return C.invoke(t.execution_root,'edit',t.r['id'],relative_path='calc.py',
                            expected_revision=C.W.digest(target.read_bytes()),old_text=old,new_text=new)
        finally:reset_call(token)
    initial=target.read_bytes()
    with patch.object(H,'prepare',wraps=H.prepare) as prepare:
        bad=edit(1,'nonexistent unique anchor','replacement')
        assert not bad['ok'] and target.read_bytes()==initial,bad
        assert prepare.call_count==0, f'invalid edit prepared {prepare.call_count} full baselines'
        good=edit(2,'return a-b','return a+b')
        assert good['ok'] and b'return a+b' in target.read_bytes(),good
        assert prepare.call_count==1
    original=H.prepare
    def intervening(*args,**kwargs):
        result=original(*args,**kwargs);target.write_bytes(b'# user saved this\n');return result
    with patch.object(H,'prepare',side_effect=intervening):
        raced=edit(3,'return a+b','return a*b')
        assert not raced['ok'] and target.read_bytes()==b'# user saved this\n',raced
    print(json.dumps(dict(invalidBaselineCalls=0,validBaselineCalls=1,userSavePreserved=True)))
finally:t.doCleanups()
