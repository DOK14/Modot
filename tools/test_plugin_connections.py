"""Local OAuth, DPAPI and exact approval tests. No real credentials or services."""
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import json
import os
import subprocess
import sys
import threading
import time
from urllib.error import HTTPError
from urllib.parse import parse_qs,urlsplit,urlencode
from urllib.request import urlopen
import unittest
from unittest.mock import patch
from loop import plugins,plugin_runtime as R,plugin_connections as C,permissions as P,projects,workbench as W
from loop.tools import set_call,reset_call,set_stop
from tools import test_plugin_packages as fixtures


@unittest.skipUnless(sys.platform in ('win32','darwin'),'uses native Windows DPAPI or macOS Keychain')
class Connections(fixtures.ConversationFixture,unittest.TestCase):
    package=fixtures.PluginTests.package
    installed=fixtures.PluginTests.installed

    def setUp(self):
        super().setUp()
        if sys.platform=='darwin':
            account=C._darwin_account().decode('ascii')
            self.addCleanup(lambda a=account: subprocess.run(
                ['/usr/bin/security','delete-generic-password','-s','Modot.PluginVault','-a',a],
                stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,check=False))
        self.calls=[];self.exchanges=[]
        self.scopes=[];self.token_scope=None
        self.github_installations=[];self.github_repositories={};self.github_queries=[]
        owner=self
        self.secret='owned.synthetic.access.token'
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def reply(self,data,status=200):
                raw=json.dumps(data).encode();self.send_response(status)
                self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(raw)))
                self.end_headers();self.wfile.write(raw)
            def do_GET(self):
                if self.path=='/.well-known/oauth-protected-resource/mcp':
                    self.reply(dict(resource=owner.origin+'/mcp',authorization_servers=[owner.origin],scopes_supported=owner.scopes))
                elif self.path=='/.well-known/oauth-authorization-server':
                    self.reply(dict(issuer=owner.origin,authorization_endpoint=owner.origin+'/authorize',token_endpoint=owner.origin+'/token',registration_endpoint=owner.origin+'/register',code_challenge_methods_supported=['S256']))
                elif self.path.startswith('/github-api/'):
                    if self.headers.get('Authorization')!='Bearer '+owner.secret:self.reply({},401);return
                    url=urlsplit(self.path)
                    owner.github_queries.append(url.path)
                    if url.path=='/github-api/user':self.reply(dict(login='fixture-user'));return
                    params=parse_qs(url.query)
                    size=int(params['per_page'][0]);after=(int(params['page'][0])-1)*size
                    if url.path=='/github-api/user/installations':
                        rows=owner.github_installations;key='installations'
                    elif url.path.endswith('/repositories'):
                        rows=owner.github_repositories.get(int(url.path.split('/')[-2]),[]);key='repositories'
                    else:self.reply({},404);return
                    self.reply(dict(total_count=len(rows),**{key:rows[after:after+size]}))
                else:self.reply({},404)
            def do_POST(self):
                raw=self.rfile.read(int(self.headers['Content-Length']))
                if self.path.startswith('/device/'):
                    owner.exchanges.append(parse_qs(raw.decode()))
                    if self.path=='/device/code':
                        self.reply(dict(device_code='owned-device-code',user_code='MKRT-YHNU',
                                        verification_uri=owner.origin+'/device',expires_in=10,interval=1))
                    elif not getattr(owner,'github_confirmed',False):
                        self.reply(dict(error='authorization_pending'))
                    else:
                        self.reply(dict(token_type='bearer',access_token=owner.secret,expires_in=600,scope=''))
                    return
                if self.path=='/register':
                    owner.registration=json.loads(raw);self.reply(dict(client_id='owned-app'));return
                if self.path=='/token':
                    owner.exchanges.append(parse_qs(raw.decode()))
                    token=dict(token_type='Bearer',access_token=owner.secret,expires_in=600)
                    if owner.token_scope is not None:token['scope']=owner.token_scope
                    self.reply(token);return
                request=json.loads(raw)
                if self.headers.get('Authorization')!='Bearer '+owner.secret:self.reply({},401);return
                method=request['method']
                if method=='initialize':result=dict(protocolVersion='2025-06-18')
                elif method=='tools/list':result=dict(tools=[dict(name='publish',inputSchema=dict(type='object'),annotations=dict(readOnlyHint=False))])
                elif method=='tools/call':owner.calls.append(request['params']);result=dict(content=[dict(type='text',text='owned receipt')])
                else:result={}
                self.reply(dict(jsonrpc='2.0',id=request.get('id'),result=result))
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        threading.Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.server_close);self.addCleanup(server.shutdown)
        self.origin='http://127.0.0.1:'+str(server.server_port)
        self.item=self.installed(self.package(self.origin+'/mcp'));self.pid=self.item['id']

    def test_oauth_resource_pkce_callback_and_dpapi_vault(self):
        info=C.route(self.pid,'notes','oauth',dict(expectedRevision=1))
        query=parse_qs(urlsplit(info['url']).query);redirect=query['redirect_uri'][0]
        with self.assertRaises(HTTPError):urlopen(redirect+'?state=wrong&code=owned-code',timeout=5)
        self.assertEqual(self.exchanges,[])
        with urlopen(redirect+'?'+urlencode(dict(state=query['state'][0],code='owned-code',iss=self.origin)),timeout=10) as response:
            self.assertIn(b'Connected',response.read())
        exchange=self.exchanges[0]
        self.assertEqual(exchange['resource'],[self.origin+'/mcp'])
        self.assertEqual(query['code_challenge'],[base64.urlsafe_b64encode(hashlib.sha256(exchange['code_verifier'][0].encode()).digest()).decode().rstrip('=')])
        self.assertEqual(C.route(self.pid,'notes','status',dict(id=info['id']))['state'],'connected')
        value=plugins.state()['plugins'][self.pid];ref=value['connections']['notes']['ref']
        self.assertNotIn(self.secret,C.vault(ref).read_text())
        self.assertNotIn(ref,json.dumps(plugins.listing()))
        self.assertEqual(C.authorization(value,value['servers'][0]),'Bearer '+self.secret)
        C.route(self.pid,'notes','disconnect',dict(expectedRevision=2))
        self.assertFalse(C.vault(ref).exists())

    def test_github_device_login_uses_only_the_public_client_id(self):
        source=plugins.catalog_source('github')
        pkg=plugins.install(str(source),plugins.preview(str(source))['fingerprint'])
        client_id='Iv23fixtureModot'
        configured=C.route(pkg['id'],'github','github-app',dict(expectedRevision=pkg['revision'],clientId=client_id))
        self.assertTrue(configured['githubAppConfigured'])
        self.assertEqual(list((W.home()/'security'/'plugin-connections').glob('*.json')),[])

        with patch.multiple(C,GITHUB_DEVICE_CODE=self.origin+'/device/code',
                            GITHUB_DEVICE_VERIFY=self.origin+'/device',GITHUB_TOKEN=self.origin+'/device/token',create=True):
            info=C.route(pkg['id'],'github','oauth',dict(expectedRevision=configured['revision']))
            self.assertEqual(info['url'],self.origin+'/device')
            self.assertEqual(info['userCode'],'MKRT-YHNU')
            self.assertNotIn('owned-device-code',json.dumps(info))
            self.assertEqual(C.route(pkg['id'],'github','status',dict(id=info['id']))['state'],'waiting')
            self.github_confirmed=True
            deadline=time.monotonic()+5
            while time.monotonic()<deadline:
                if C.route(pkg['id'],'github','status',dict(id=info['id']))['state']=='connected':break
                time.sleep(.05)
            self.assertEqual(C.route(pkg['id'],'github','status',dict(id=info['id']))['state'],'connected')
        self.assertEqual(self.exchanges,[{'client_id':[client_id]},
            {'client_id':[client_id],'device_code':['owned-device-code'],
             'grant_type':['urn:ietf:params:oauth:grant-type:device_code']}])
        connected=next(row for row in plugins.listing()['plugins'] if row['id']==pkg['id'])
        self.assertTrue(connected['servers'][0]['connected'])
        self.assertFalse(connected['remoteEnabled'])
        self.assertTrue(connected['servers'][0]['githubAccountConnected'])
        self.assertNotIn(self.secret,json.dumps(connected))
        with patch.multiple(C,GITHUB_API=self.origin+'/github-api',GITHUB_APP_CLIENT_ID=client_id,create=True):
            group=[pkg['id'],'connections','github']
            query={'revision':[str(connected['revision'])]}
            status, account=R.route(group+['github-account'],'GET',query,{})
            self.assertEqual(status,200)
            self.assertEqual(account['login'],'fixture-user')
            self.assertEqual(account['installations'],[])
            self.assertEqual(account['installUrl'],'https://github.com/apps/modot-l/installations/new')
            self.assertNotIn(self.secret,json.dumps(account))
        with self.assertRaises(W.Problem) as denied:
            R.invoke(None,'inspect',dict(plugin_id=pkg['id'],server='github'),human=True)
        self.assertEqual(denied.exception.code,'plugin_denied')

    def allow_owned_network_review(self):
        ident = self.thread["id"]
        self.addCleanup(reset_call, set_call(dict(sessionId=ident, runId="a"*32, actionId="b"*32, tool="find_plugin_repositories")))
        for fn_name in ("rule_review", "_review"):
            review = patch.object(P, fn_name, return_value=dict(decision="allow", reason="owned network fixture"))
            review.start()
            self.addCleanup(review.stop)
        P.change_preset(dict(mode="auto",expectedRevision=P.profile(ident)["revision"]), ident)

    def test_agent_finds_live_authorized_repositories_across_pages(self):
        self.allow_owned_network_review()
        pkg = self.installed(plugins.catalog_source('github'))
        pid = pkg['id']
        ident = self.thread['id']
        args = dict(plugin_id=pid, server='github', query='delivery')
        self.github_installations = [dict(id=71, account=dict(login='first')),
                                     dict(id=72, account=dict(login='second'))]
        self.github_repositories = {
            71: [dict(full_name=f'first/tool-{n}', private=True) for n in range(20)] +
                [dict(full_name='first/Delivery', private=True)],
            72: [dict(full_name='second/delivery', private=True)],
        }
        with patch.object(C, 'GITHUB_API', self.origin+'/github-api'):
            projects.snapshot(ident)
            with self.assertRaises(W.Problem) as disabled:
                R.invoke(ident, 'github-repositories', args)
            self.assertEqual(disabled.exception.code, 'plugin_denied')
            enabled = plugins.change(pid, dict(expectedRevision=pkg['revision'], remoteEnabled=True, confirm=True))
            projects.snapshot(ident)
            with self.assertRaises(W.Problem) as disconnected:
                R.invoke(ident, 'github-repositories', args)
            self.assertEqual(disconnected.exception.code, 'plugin_auth_required')
            self.assertEqual(self.github_queries, [])
            C.attach(pid, 'github', enabled['revision'], dict(method='github-device', accessToken=self.secret))
            projects.snapshot(ident)
            first = R.invoke(ident, 'github-repositories', args)
            self.assertEqual(first['repositories'], [])
            self.assertTrue(first['next'])
            self.assertEqual(len(self.github_queries), 2)
            with self.assertRaises(W.Problem) as stale:
                R.invoke(ident, 'github-repositories', dict(args, query='different', cursor=first['next']))
            self.assertEqual(stale.exception.code, 'invalid_cursor')
            page = R.invoke(ident, 'github-repositories', dict(args, cursor=first['next']))
            self.assertEqual(page['repositories'], [dict(fullName='first/Delivery', private=True)])
            last = R.invoke(ident, 'github-repositories', dict(args, cursor=page['next']))
            self.assertEqual(last['repositories'], [dict(fullName='second/delivery', private=True)])
            self.assertIsNone(last['next'])
            qualified = R.invoke(ident, 'github-repositories', dict(args, query='SECOND/delivery'))
            self.assertEqual(qualified['repositories'], last['repositories'])
            self.assertIsNone(qualified['next'])
            self.github_repositories[72].clear()
            revoked = R.invoke(ident, 'github-repositories', dict(args, query='second/delivery'))
            self.assertEqual(revoked['repositories'], [])
            self.assertIn('添加仓库', revoked['notice'])
            self.assertNotIn(self.secret, json.dumps([first, page, last, revoked]))

    def test_repository_lookup_discards_in_flight_result_after_local_revocation(self):
        self.allow_owned_network_review()
        pkg = self.installed(plugins.catalog_source('github'))
        pid = pkg['id']
        connected = C.attach(pid, 'github', pkg['revision'], dict(method='github-device', accessToken=self.secret))
        enabled = plugins.change(pid, dict(expectedRevision=connected['revision'], remoteEnabled=True, confirm=True))
        ident = self.thread['id']
        projects.snapshot(ident)
        self.github_installations = [dict(id=71, account=dict(login='first'))]
        self.github_repositories = {71: [dict(full_name='first/delivery', private=True)]}
        read_page = C.github_repository_page

        def disable_after_fetch(*args):
            page = read_page(*args)
            plugins.change(pid, dict(expectedRevision=enabled['revision'], remoteEnabled=False))
            return page

        with patch.object(C, 'GITHUB_API', self.origin+'/github-api'), \
                patch.object(C, 'github_repository_page', side_effect=disable_after_fetch):
            with self.assertRaises(W.Problem) as denied:
                R.invoke(ident, 'github-repositories', dict(plugin_id=pid, server='github', query='delivery'))
        self.assertEqual(denied.exception.code, 'plugin_denied')

    def test_oauth_selected_scope_and_uninstall_remove_credential(self):
        self.scopes=['notes:read','notes:write']
        self.assertEqual(C.route(self.pid,'notes','scopes',dict(expectedRevision=1))['scopes'],self.scopes)
        with self.assertRaises(W.Problem):
            C.route(self.pid,'notes','oauth',dict(expectedRevision=1,scopes=['unlisted']))
        self.token_scope='notes:read notes:write'
        wider=C.route(self.pid,'notes','oauth',dict(expectedRevision=1,scopes=['notes:read']))
        wider_query=parse_qs(urlsplit(wider['url']).query)
        with urlopen(wider_query['redirect_uri'][0]+'?'+urlencode(dict(state=wider_query['state'][0],code='wider',iss=self.origin)),timeout=10) as response:
            self.assertIn(b'not saved',response.read())
        self.assertFalse(plugins.state()['plugins'][self.pid].get('connections'))
        self.token_scope='notes:read'
        info=C.route(self.pid,'notes','oauth',dict(expectedRevision=1,scopes=['notes:read']))
        query=parse_qs(urlsplit(info['url']).query)
        self.assertEqual(query['scope'],['notes:read'])
        redirect=query['redirect_uri'][0]
        with urlopen(redirect+'?'+urlencode(dict(state=query['state'][0],code='owned-code',iss=self.origin)),timeout=10) as response:
            self.assertIn(b'Connected',response.read())
        value=plugins.state()['plugins'][self.pid]
        ref=value['connections']['notes']['ref']
        self.assertTrue(C.vault(ref).exists())
        plugins.change(self.pid,dict(expectedRevision=2,remove=True))
        self.assertFalse(C.vault(ref).exists())
        self.assertEqual(plugins.state()['plugins'][self.pid]['connections'],{})

    def test_failed_uninstall_keeps_active_credential(self):
        C.route(self.pid,'notes','token',dict(expectedRevision=1,token=self.secret))
        ref=plugins.state()['plugins'][self.pid]['connections']['notes']['ref']
        with patch.object(plugins,'save',side_effect=OSError('owned disk failure')):
            with self.assertRaises(OSError):plugins.change(self.pid,dict(expectedRevision=2,remove=True))
        self.assertTrue(C.vault(ref).exists())
        value=plugins.state()['plugins'][self.pid]
        self.assertFalse(value['removed'])
        self.assertEqual(C.authorization(value,value['servers'][0]),'Bearer '+self.secret)

    def test_write_needs_separate_grant_and_human_approval_even_in_full_mode(self):
        C.route(self.pid,'notes','token',dict(expectedRevision=1,token=self.secret))
        plugins.change(self.pid,dict(expectedRevision=2,remoteEnabled=True,confirm=True))
        ident=self.thread['id'];projects.snapshot(ident)
        args=dict(plugin_id=self.pid,server='notes')
        page=R.invoke(ident,'inspect',args)
        self.assertFalse(page['tools'][0]['callable'])
        action=dict(args,tool='publish',schema_hash=page['tools'][0]['schemaHash'],arguments=dict(title='owned draft'))
        with self.assertRaises(W.Problem):R.invoke(ident,'call',action)
        self.assertEqual(self.calls,[])
        plugins.change(self.pid,dict(expectedRevision=3,writeEnabled=True,confirm=True));projects.snapshot(ident)
        with self.assertRaises(W.Problem) as stale:
            R.invoke(ident,'call',action)
        self.assertEqual(stale.exception.code,'plugin_schema_changed')
        action['schema_hash']=R.invoke(ident,'inspect',args)['tools'][0]['schemaHash']
        P.route('POST',[],dict(mode='full',confirm=True,expectedRevision=1))
        stop=threading.Event()
        def invoke(action_id='b'*32):
            token=set_call(dict(sessionId=ident,runId='a'*32,actionId=action_id,tool='call_plugin_tool'))
            previous=set_stop(stop.is_set)
            try:return R.invoke(ident,'call',action)
            finally:set_stop(previous);reset_call(token)
        with ThreadPoolExecutor(1) as executor:
            future=executor.submit(invoke)
            try:
                until=time.monotonic()+5
                while time.monotonic()<until and not P.listing():time.sleep(.02)
                row=P.listing()[0];self.assertEqual(row['state'],'pending');self.assertEqual(self.calls,[])
                P.route('POST',[row['id']],dict(decision='allow',fingerprint=row['fingerprint']))
                self.assertTrue(future.result(timeout=10)['ok'])
            finally:stop.set()
        self.assertEqual(len(self.calls),1)
        self.assertEqual(P.listing()[0]['state'],'consumed')
        stop.clear()
        with ThreadPoolExecutor(1) as executor:
            future=executor.submit(invoke,'c'*32)
            try:
                until=time.monotonic()+5
                while time.monotonic()<until and not any(row['state']=='pending' for row in P.listing()):
                    time.sleep(.02)
                self.assertTrue(any(row['state']=='pending' for row in P.listing()))
                C.route(self.pid,'notes','disconnect',dict(expectedRevision=4))
                with self.assertRaises(W.Problem):future.result(timeout=5)
            finally:stop.set()
        self.assertEqual(len(self.calls),1,'revocation during approval must prevent a second external write')
