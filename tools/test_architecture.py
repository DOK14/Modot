"""Offline fault regressions for the architecture hardening work."""
import concurrent.futures
from contextlib import ExitStack
import http.client
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from email.message import Message
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
TEMP = ROOT / 'runs' / '_architecture-tests'
TEMP.mkdir(parents=True, exist_ok=True)
from loop import snapshot, operations, runtime, event_index
from loop.lease import Lease
from loop.session import Session
spec = importlib.util.spec_from_file_location('architecture_server', ROOT / 'bin/server.py')
SV = importlib.util.module_from_spec(spec)
spec.loader.exec_module(SV)

class ArchitectureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=TEMP)
        self.addCleanup(self.tmp.cleanup)
        self.d = Path(self.tmp.name)
        from loop import paths
        data_patch=patch.object(paths,"data_root",return_value=self.d)
        data_patch.start()
        self.addCleanup(data_patch.stop)

    def test_operations_dedupe_and_payload_conflict(self):
        def claim(_):
            return operations.claim(self.d, 'request-1', '/say', {'text':'a'})[0]
        with concurrent.futures.ThreadPoolExecutor(8) as ex:
            self.assertEqual(sum(ex.map(claim, range(12))), 1)
        with self.assertRaises(ValueError):
            operations.claim(self.d, 'request-1', '/say', {'text':'b'})
        operations.finish(self.d, 'request-1', 200, {'ok':True})
        self.assertEqual(operations.get(self.d, 'request-1')['state'], 'completed')
        operations.finish(self.d, 'request-1', 200, {'queued':True})
        self.assertEqual(operations.get(self.d, 'request-1')['state'], 'completed')

    def test_empty_lock_after_creator_exit_can_be_acquired(self):
        from loop.filelock import FileLock

        path = self.d / "empty.lock"
        path.touch()
        with FileLock(path, timeout=0):
            self.assertFalse(FileLock(path, timeout=0).acquire())
        with FileLock(path, timeout=0):
            self.assertEqual(path.stat().st_size, 0)

    def test_unknown_dispatch_not_replayed(self):
        operations.claim(self.d,'unknown-1','/say',{})
        operations.recover(self.d)
        fresh, old = operations.claim(self.d,'unknown-1','/say',{})
        self.assertFalse(fresh)
        self.assertEqual(old['state'],'unknown')

    def test_reconcile_seals_only_missing_operations(self):
        present = "already-claimed"
        missing = "delayed-request"
        operations.claim(self.d, present, '/say', {'text': 'present'})
        self.assertEqual(operations.reconcile(self.d, [present, missing]), {present: 'processing'})
        self.assertEqual(operations.reconcile(self.d, [present, missing], True), {
            present: 'processing', missing: 'not_dispatched',
        })
        fresh, receipt = operations.claim(self.d, missing, '/say', {'text': 'late'})
        self.assertFalse(fresh)
        self.assertEqual((receipt['code'], receipt['response']['code']), (409, 'request_not_dispatched'))
        operations.finish(self.d, present, 200, {'ok': True})
        self.assertEqual(operations.reconcile(self.d, [present, missing], True), {
            present: 'completed', missing: 'not_dispatched',
        })

    def test_snapshot_same_basename_and_empty_original(self):
        for sub, content in [('src',''),('tests','before')]:
            p=self.d/sub/'config.json';p.parent.mkdir();p.write_text(content)
            rec=snapshot.take('write_file',str(p),sess_dir=self.d)
            p.write_text(sub)
            snapshot.seal(rec['n'],self.d)
        result=snapshot.restore(1,self.d)
        self.assertTrue(all(r['ok'] for r in result),result)
        self.assertEqual((self.d/'src/config.json').read_text(),'')
        bdir=Path(next(r['path'] for r in result if r['did']=='backup'))
        manifest=json.loads((bdir/'manifest.json').read_text())
        self.assertEqual(len({x['file'] for x in manifest}),2)
        self.assertEqual({(bdir/x['file']).read_text() for x in manifest},{'src','tests'})

    def test_snapshot_conflict_preserves_external_edit(self):
        p=self.d/'x';p.write_text('before')
        rec=snapshot.take('edit_file',str(p),sess_dir=self.d)
        p.write_text('agent');snapshot.seal(rec['n'],self.d)
        p.write_text('human')
        self.assertEqual(snapshot.restore(1,self.d)[0]['did'],'conflict')
        self.assertEqual(p.read_text(),'human')

    def test_backup_failure_aborts_restore(self):
        p=self.d/'x';p.write_text('before')
        rec=snapshot.take('edit_file',str(p),sess_dir=self.d)
        p.write_text('after');snapshot.seal(rec['n'],self.d)
        with patch.object(snapshot.shutil,'copy2',side_effect=OSError('disk full')):
            self.assertFalse(snapshot.restore(1,self.d)[0]['ok'])
        self.assertEqual(p.read_text(),'after')

    def test_lease_excludes_process_and_recovers_crash(self):
        code="from loop.lease import Lease; import sys,time; l=Lease(sys.argv[1],'child'); print(l.acquire()[0],flush=True); time.sleep(30)"
        child=subprocess.Popen([sys.executable,'-c',code,str(self.d)],cwd=ROOT,stdout=subprocess.PIPE,text=True,
                               env={**os.environ, 'HARNESS_DATA': str(self.d)})
        try:
            self.assertEqual(child.stdout.readline().strip(),'True')
            lease=Lease(self.d,'parent',ttl=0)
            self.assertFalse(lease.acquire()[0])
            self.assertIsNotNone(lease.alive())
        finally:
            child.kill();child.wait();child.stdout.close()
        self.assertTrue(lease.acquire()[0]);lease.release()

    def test_lease_binds_the_current_data_root_until_release(self):
        from loop import paths

        directory = self.d / "session"
        directory.mkdir()
        lease = Lease(directory, "owner")
        contender = Lease(directory, "contender")
        self.addCleanup(lease.release)
        self.addCleanup(contender.release)
        self.assertEqual(lease.path.parent, self.d / "runs" / "locks")
        self.assertEqual(contender.path, lease.path)

        with patch.object(paths, "data_root", return_value=self.d / "other-data"):
            self.assertEqual(Lease(directory, "new").path.parent, self.d / "other-data" / "runs" / "locks")
            self.assertTrue(lease.acquire()[0])
            self.assertEqual(contender.alive()["owner"], lease.owner)
            self.assertFalse(contender.acquire()[0])
            lease.touch()
            self.assertEqual(lease.holder()["owner"], lease.owner)
            lease.release()
            self.assertFalse(lease.path.exists())
            self.assertIsNone(contender.alive())
            self.assertTrue(contender.acquire()[0])
            self.assertFalse((self.d / "other-data").exists())

    def test_cross_process_event_sequence(self):
        code="from loop.session import Session; import sys; s=Session(sys.argv[1]); [s.emit('test') for _ in range(20)]"
        children=[subprocess.Popen([sys.executable,'-c',code,str(self.d)],cwd=ROOT) for _ in range(4)]
        self.assertTrue(all(p.wait()==0 for p in children))
        rows=Session(self.d).events()
        self.assertEqual(len(rows),80)
        self.assertEqual([r['seq'] for r in rows],list(range(1,81)))

    def test_runtime_recovery_uses_creation_identity(self):
        runtime.register(self.d,os.getpid(),policy='readonly')
        self.assertTrue(runtime.status(self.d)['active'])
        with patch.object(runtime,'identity',return_value='different-process'):
            self.assertFalse(runtime.status(self.d)['active'])

    def test_late_parent_registration_preserves_child_terminal_state(self):
        runtime.register(self.d,os.getpid())
        runtime.update_owned(self.d,state='completed',phase='finished')
        pid=os.getpid()
        with patch.object(runtime.os,'getpid',return_value=pid+1):
            record=runtime.register(self.d,pid)
        self.assertEqual(record['state'],'completed')

    def test_planner_force_cannot_overwrite_locked_contract(self):
        from types import SimpleNamespace
        spec=importlib.util.spec_from_file_location('architecture_plan',ROOT/'bin/plan.py')
        plan=importlib.util.module_from_spec(spec);spec.loader.exec_module(plan)
        (self.d/'job.json').write_text('{}')
        (self.d/'task.md').write_text('task')
        cd=self.d/'contract';cd.mkdir()
        (cd/'done.lock').write_text('locked')
        (cd/'done.json').write_text('{"original":true}')
        with patch('sys.stderr',new=io.StringIO()):
            code=plan._draft_owned(SimpleNamespace(force=True),self.d)
        self.assertEqual(code,2)
        self.assertEqual((cd/'done.json').read_text(),'{"original":true}')

    def handler(self,body=b'',length=None,authed=True):
        h=object.__new__(SV.H);h.path='/not-found';h.headers=Message()
        h.headers['Content-Length']=str(len(body) if length is None else length)
        h.rfile=io.BytesIO(body);h._authed=lambda:authed
        h._deny=lambda:401
        h._json=lambda obj,code=200:(code,obj)
        class Conn:
            def gettimeout(self):return None
            def settimeout(self,value):pass
        h.connection=Conn()
        return h

    def test_auth_before_body_and_request_bounds(self):
        h=self.handler(b'private',authed=False)
        self.assertEqual(h.do_POST(),401);self.assertEqual(h.rfile.tell(),0)
        self.assertEqual(self.handler(length=-1).do_POST()[0],400)
        self.assertEqual(self.handler(length=33*1024*1024).do_POST()[0],413)
        self.assertEqual(self.handler(b'[]').do_POST()[0],400)
        self.assertEqual(self.handler(b'{').do_POST()[0],400)

    def receipt_handler(self, path, body, request_id):
        handler = self.handler(json.dumps(body).encode())
        handler.path = path
        handler.headers['X-Harness-Client-Version'] = '2'
        handler.headers['X-Request-ID'] = request_id
        handler.wfile = io.BytesIO()
        handler.send_response = lambda code: setattr(handler, 'response_code', code)
        handler.send_header = lambda *args: None
        handler.end_headers = lambda: None
        handler._cors = lambda: None
        handler._json = SV.H._json.__get__(handler)
        return handler

    def test_http_receipt_replays_ack_without_second_dispatch(self):
        from loop import workbench

        route = '/api/v2/conversations/threads/test/send'
        body = {'text': 'hello'}
        request_id = 'request-http-1'
        with (
            patch.object(SV, 'ROOT', self.d),
            patch.dict(sys.modules, {SV.__name__: SV}),
            patch.object(workbench, 'handle', return_value=(200, {'queued': True})) as dispatch,
        ):
            first = self.receipt_handler(route, body, request_id)
            first.do_POST()
            second = self.receipt_handler(route, body, request_id)
            second.do_POST()
            self.assertEqual((first.response_code, second.response_code), (200, 200))
            self.assertEqual(json.loads(first.wfile.getvalue()), json.loads(second.wfile.getvalue()))
            changed = self.receipt_handler(route, {'text': 'different'}, request_id)
            changed.do_POST()
            self.assertEqual(changed.response_code, 409)
        dispatch.assert_called_once_with('POST', route, {}, {**body, '_request_id': request_id}, SV)

    def test_retired_session_route_replays_an_existing_receipt(self):
        from loop import workbench

        route = '/api/sessions/test/say'
        body = {'text': 'accepted before upgrade'}
        request_id = 'legacy-http-1'
        response = {'session': 'test', 'queued': True, 'request_id': request_id}
        operations.claim(self.d, request_id, route, body)
        operations.finish(self.d, request_id, 200, response)
        pending_id = 'legacy-pending-1'
        operations.claim(self.d, pending_id, route, body)
        with (
            patch.object(SV, 'ROOT', self.d),
            patch.object(SV, '_continue') as resume,
            patch.object(workbench, 'handle') as dispatch,
        ):
            replay = self.receipt_handler(route, body, request_id)
            replay.do_POST()
            self.assertEqual(replay.response_code, 200)
            self.assertEqual(json.loads(replay.wfile.getvalue()), response)
            conflict = self.receipt_handler(route, {'text': 'changed'}, request_id)
            conflict.do_POST()
            self.assertEqual(conflict.response_code, 409)
            pending = self.receipt_handler(route, body, pending_id)
            pending.do_POST()
            self.assertEqual(pending.response_code, 202)
            self.assertEqual(json.loads(pending.wfile.getvalue())['state'], 'processing')
        resume.assert_not_called()
        dispatch.assert_not_called()
        self.assertEqual(operations.get(self.d, request_id)['response'], response)

    def test_incompatible_data_blocks_interrupt_before_receipt_or_continuation(self):
        from loop import legacy_migration as migration
        from loop.filelock import atomic_json
        atomic_json(migration.format_path(),dict(schemaVersion=99,minWriter=99))
        handler=self.handler(b'{"text":"must not resume"}')
        handler.path='/api/sessions/test/interrupt'
        handler.headers['X-Request-ID']='version-block-interrupt'
        with patch.object(SV, 'ROOT', self.d), patch.object(SV, '_continue') as resume:
            result = handler.do_POST()
        resume.assert_not_called()
        self.assertEqual(result[0], 409)
        self.assertEqual(result[1]['code'], 'data_version')
        self.assertIsNone(operations.get(self.d, 'version-block-interrupt'))

    def test_durable_say_dispatch_and_claimed_recovery(self):
        sid=self.d/'runs'/'session';sid.mkdir(parents=True)
        operations.claim(self.d,'pending-1','/say',{'text':'hello'})
        operations.finish(self.d,'pending-1',200,{'queued':True})
        with patch.object(SV,'ROOT',self.d), patch.object(SV,'RUNS',self.d/'runs'), patch.object(SV,'_continue',return_value=(200,{'ok':True})) as dispatch, patch.object(SV,'_write_interrupt') as interrupt:
            self.assertTrue(SV._save_pending(sid,'say',{'text':'hello','_request_id':'pending-1'}))
            SV._run_pending(sid);SV._run_pending(sid)
            self.assertEqual(dispatch.call_count,1);interrupt.assert_not_called()
            self.assertEqual(operations.get(self.d,'pending-1')['state'],'completed')
            # Already-terminal 'unknown' receipt must NOT be overwritten by _recover_pending(),
            # while a 'processing' op with persisted claimed+result files IS recovered to 'completed'.
            operations.finish(self.d,'pending-1',202,{},'unknown')
            SV._recover_pending()
            self.assertEqual(operations.get(self.d,'pending-1')['state'],'unknown')
            operations.claim(self.d,'pending-1b','/say',{'text':'hello-rec'})
            self.assertTrue(SV._save_pending(sid,'say',{'text':'hello-rec','_request_id':'pending-1b'}))
            SV._claim_pending(sid)
            SV.atomic_json(sid / SV.PENDING_RESULT, {'ok': True, 'code': 200, 'out': {'ok': True}})
            SV._recover_pending()  # result was persisted while receipt was still processing
            self.assertEqual(operations.get(self.d,'pending-1b')['state'],'completed')
            operations.claim(self.d,'pending-2','/say',{'text':'next'})
            self.assertTrue(SV._save_pending(sid,'say',{'text':'next','_request_id':'pending-2'}))
            SV._claim_pending(sid)
            SV._recover_pending()
            self.assertEqual(operations.get(self.d,'pending-2')['state'],'unknown')
            self.assertEqual(dispatch.call_count,1)
            self.assertFalse(SV._save_pending(sid,'say',{'text':'third'}))
            self.assertEqual(SV._acknowledge_pending(sid)[0],409)
            with patch.object(SV.RT,'identity',return_value=None):
                code,out=SV._acknowledge_pending(sid)
            self.assertEqual(code,200);self.assertEqual(out['outcome'],'unknown')
            self.assertEqual(len(list(sid.glob('pending-archive-*.json'))),1)
            self.assertTrue(SV._save_pending(sid,'say',{'text':'third'}))
            self.assertEqual(dispatch.call_count,1)

    def test_retired_session_writes_preserve_the_original_history(self):
        from loop import human_actions, workbench

        runs = self.d / 'runs'
        session = runs / 'test'
        session.mkdir(parents=True)
        archive = {
            'events.jsonl': b'{"seq":1,"act":"say","text":"before"}\n',
            'title.txt': b'Original title',
            'pinned': b'',
        }
        for name, content in archive.items():
            (session / name).write_bytes(content)

        requests = [
            ('/api/sessions', {'task': 'start'}),
            ('/api/sessions/test/say', {'text': 'continue'}),
            ('/api/sessions/test/interrupt', {'text': 'steer'}),
            ('/api/sessions/test/pin', {'pinned': False}),
            ('/api/sessions/test/rename', {'title': 'new title'}),
            ('/api/sessions/test/delete', {'confirm': True}),
        ]
        with (
            patch.object(SV, 'ROOT', self.d),
            patch.object(SV, 'RUNS', runs),
            patch.object(SV, '_start') as start,
            patch.object(SV, '_continue') as resume,
            patch.object(human_actions, 'begin') as begin,
            patch.object(workbench, 'handle') as dispatch,
        ):
            for index, (route, body) in enumerate(requests):
                with self.subTest(route=route):
                    handler = self.receipt_handler(route, body, f'retired-http-{index}')
                    handler.do_POST()
                    self.assertEqual(handler.response_code, 410)
                    self.assertEqual(json.loads(handler.wfile.getvalue())['code'], 'legacy_session_write_retired')
            sessions = [entry for entry in runs.iterdir() if entry.is_dir() and SV._is_sess_dir(entry)]
            self.assertEqual(sessions, [session])
            self.assertEqual({file.name: file.read_bytes() for file in session.iterdir()}, archive)
            history = self.handler()
            history.path = '/api/sessions/test/events'
            status, reply = history.do_GET()
            self.assertEqual(status, 200)
            self.assertEqual([event['text'] for event in reply['events']], ['before'])
        start.assert_not_called()
        resume.assert_not_called()
        begin.assert_not_called()
        dispatch.assert_not_called()

    def test_server_accepts_24_connections_waiting_at_once(self):
        with (
            SV.WorkbenchHTTPServer(("127.0.0.1", 0), SV.H) as server,
            patch.object(SV.H, "log_message"),
            ExitStack() as clients,
        ):
            connections = []
            # Hold off accept() until all 24 connections have reached the listener.
            for _ in range(24):
                connection = http.client.HTTPConnection(*server.server_address, timeout=2)
                clients.callback(connection.close)
                connection.request("GET", "/api/health")
                connections.append(connection)
            serving = threading.Thread(target=server.serve_forever, daemon=True)
            serving.start()
            try:
                for connection in connections:
                    with connection.getresponse() as response:
                        self.assertEqual(response.status, 200)
                        response.read()
            finally:
                server.shutdown()
                serving.join(timeout=5)

    def test_server_reaps_exited_owned_run_and_its_capability(self):
        from loop import agent_gateway

        ident = "session-reap"
        with (
            patch.object(SV, "PROCS", {}),
            patch.object(agent_gateway, "_caps", {}),
            patch.object(agent_gateway, "origin", "http://127.0.0.1:1"),
            patch.object(agent_gateway.W, "registry", return_value={
                "threads": {ident: {"projectless": True}}
            }),
            SV.WorkbenchHTTPServer(("127.0.0.1", 0), SV.H) as server,
            subprocess.Popen(
                [sys.executable, "-c", "import sys; sys.stdin.read(); sys.exit(7)"],
                stdin=subprocess.PIPE,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            ) as process,
        ):
            token = agent_gateway.environment(ident)["HARNESS_AGENT_TOKEN"]
            SV.PROCS[ident] = process
            agent_gateway.bind(ident, process)
            serving = threading.Thread(target=server.serve_forever, daemon=True)
            serving.start()
            try:
                self.assertEqual(agent_gateway.authorize(token, SV), ident)
                process.stdin.close()
                self.assertEqual(process.wait(timeout=5), 7)
                deadline = time.monotonic() + 2
                while ident in SV.PROCS and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertNotIn(ident, SV.PROCS)
                self.assertNotIn(ident, agent_gateway._caps)
                self.assertIsNone(agent_gateway.authorize(token, SV))
            finally:
                if process.poll() is None:
                    process.kill()
                server.shutdown()
                serving.join(timeout=5)

    def test_failed_spawn_retires_grant_without_affecting_a_new_run(self):
        from loop import agent_gateway

        ident = self.d.name
        with (
            patch.object(SV, "PROCS", {}),
            patch.object(agent_gateway, "_caps", {}),
            patch.object(agent_gateway, "origin", "http://127.0.0.1:1"),
            patch.object(agent_gateway.W, "registry", return_value={
                "threads": {ident: {"projectless": True}}
            }),
            patch("loop.process_log.spawn", side_effect=OSError("could not start")),
        ):
            with self.assertRaisesRegex(OSError, "could not start"):
                SV._spawn_conversation(self.d, [], "readonly", None)
            self.assertNotIn(ident, SV.PROCS)
            self.assertNotIn(ident, agent_gateway._caps)
            first = agent_gateway.environment(ident)["HARNESS_AGENT_TOKEN"]
            second = agent_gateway.environment(ident)["HARNESS_AGENT_TOKEN"]
            agent_gateway.retire(ident, token=first)
            self.assertTrue(agent_gateway._caps[ident]["token"] == second)

    def test_event_index_partial_append_and_truncation(self):
        p=self.d/'events.jsonl'
        p.write_bytes(b'{"seq":1,"act":"x"}\n{"seq":2')
        self.assertEqual(event_index.rows(p)[1],1)
        self.assertEqual(event_index.count(p),1)

        with p.open('ab') as f: f.write(b',"act":"y"}\n')
        rows,total=event_index.rows(p,after=1)
        self.assertEqual(total,2);self.assertEqual([r['seq'] for r in rows],[2])
        self.assertEqual(event_index.count(p),2)
        p.write_bytes(b'{"seq":3,"act":"z"}\n')
        self.assertEqual([r['seq'] for r in event_index.rows(p)[0]],[3])
        self.assertEqual(event_index.count(p),1)

    def test_event_pages_disk_index_and_rebuild(self):
        p=self.d/'events.jsonl'
        p.write_text(''.join(json.dumps({'seq':i,'act':'say','text':'x'*1024})+'\n' for i in range(1,1001)))
        first,total=event_index.rows(p,limit=200)
        second,_=event_index.rows(p,after=first[-1]['seq'],limit=200)
        self.assertEqual(total,1000);self.assertEqual(len(first),200)
        self.assertEqual(second[0]['seq'],201)
        p.with_name(p.name+'.index.sqlite3').unlink()
        rebuilt,_=event_index.rows(p,after=999,limit=200)
        self.assertEqual([r['seq'] for r in rebuilt],[1000])

    def test_http_event_pages_and_direct_runtime(self):
        p=self.d/'events.jsonl'
        p.write_text(''.join(json.dumps({'seq':i,'act':'say','text':'ok'})+'\n' for i in range(1,452)))
        with patch.object(SV,'_resolve_sid',return_value=self.d), patch.object(SV.H,'_authed',return_value=True), patch.object(SV.H,'log_message'):
            server=SV.ThreadingHTTPServer(('127.0.0.1',0),SV.H)
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            try:
                def get(path):
                    conn=http.client.HTTPConnection('127.0.0.1',server.server_port,timeout=5)
                    try:
                        conn.request('GET',path);res=conn.getresponse()
                        self.assertEqual(res.status,200)
                        return json.loads(res.read())
                    finally:conn.close()
                after=0;seqs=[]
                while True:
                    page=get('/api/sessions/test/events?limit=200&after='+str(after))
                    self.assertLessEqual(len(page['events']),200)
                    seqs.extend(row['seq'] for row in page['events']);after=page['next_after']
                    if not page['has_more']:break
                self.assertEqual(seqs,list(range(1,452)))
                self.assertFalse(get('/api/sessions/test/runtime')['running'])
            finally:
                server.shutdown();server.server_close();thread.join(timeout=5)

    def test_legacy_session_routes_do_not_expose_workbench_records(self):
        from loop import workbench

        directory = self.d / "Mixed-Case"
        directory.mkdir()
        workbench.change_registry(lambda data: data["threads"].update({
            directory.name: {"projectless": True},
        }))
        alias = directory.with_name(directory.name.upper()) if os.name == "nt" else directory
        with patch.object(SV, "_resolve_sid", return_value=alias):
            for suffix in ("events", "sub/1/events", "summary", "log"):
                handler = self.handler()
                handler.path = f"/api/sessions/{alias.name}/{suffix}"
                self.assertEqual(handler.do_GET()[1]["code"], "use_workbench")
            handler = self.handler()
            handler.path = f"/api/sessions/{alias.name}/runtime"
            self.assertEqual(handler.do_GET()[0], 200)

    def test_rejected_workbench_queue_is_not_acknowledged(self):
        from loop import workbench

        thread = {'id': 'test', 'workspaceId': 'workspace', 'kind': 'implementation'}
        workspace = {'id': 'workspace', 'path': str(self.d)}
        active = object()
        with (
            patch.object(workbench, 'workspace', return_value=workspace),
            patch.object(workbench, 'registry', return_value={'threads': {'test': thread}}),
            patch.object(SV, '_resolve_sid', return_value=self.d),
            patch.object(SV, '_active_proc', return_value=active),
            patch.object(SV, '_queue_pending', return_value=False) as queue,
            patch.object(SV, '_continue') as resume,
        ):
            with self.assertRaises(workbench.Problem) as raised:
                workbench.route('POST', '/api/v2/workspaces/workspace/threads/test/send', {},
                                {'text': 'second', 'mode': 'queued'}, SV)
        self.assertEqual((raised.exception.status, raised.exception.code), (409, 'queue_full'))
        queue.assert_called_once()
        resume.assert_not_called()

    def test_timeout_waits_for_side_effect_and_does_not_start_next_tool(self):
        import time
        from loop import loop as LOOP
        from loop.provider import Reply
        from loop.tools import Registry, Tool
        def write():
            time.sleep(.25);(self.d/'effect').write_text('done');return {'ok':True}
        def second():
            (self.d/'second').write_text('bad');return {'ok':True}
        reg=Registry()
        reg.add(Tool('delayed','delayed',{'type':'object','properties':{}},write,zone='offflow',kind='meta'))
        reg.add(Tool('second','second',{'type':'object','properties':{}},second,zone='offflow',kind='meta'))
        class Provider:
            def chat(self,*args,**kwargs):
                return Reply(tool_calls=[{'id':'1','name':'delayed','args':{}},{'id':'2','name':'second','args':{}}])
        prov=Provider()
        result=LOOP.run('t',prov,reg,lambda _: {'ok':True},tool_timeout=.01,max_turns=2)
        self.assertTrue((self.d/'effect').exists(),result)
        self.assertFalse((self.d/'second').exists(),result)
        self.assertEqual(result['status'],'paused')
        actions=[r for r in result['actions'] if r['act']=='action' and r['tool']=='delayed']
        self.assertEqual([r['state'] for r in actions],['running','completed'])
        self.assertEqual(len({r['action_id'] for r in actions}),1)
        self.assertEqual(len({r['run_id'] for r in result['actions']}),1)

    def test_strict_isolation_does_not_fall_back(self):
        from loop import isolate
        with patch.object(isolate,'_cfg',return_value={'require_container':True}), patch.object(isolate,'enabled',return_value=False), patch('subprocess.Popen') as spawn:
            with self.assertRaises(PermissionError): isolate.popen(['example'])
            spawn.assert_not_called()

if __name__=='__main__':
    unittest.main()
