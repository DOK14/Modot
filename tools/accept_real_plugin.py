"""Opt-in public-package + actual anonymous MCP acceptance, without a model."""
import argparse
import json
import os
from pathlib import Path
import sys
import time
import uuid


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--package',required=True);parser.add_argument('--output',required=True);args=parser.parse_args()
    app=Path(__file__).resolve().parents[1];out=Path(args.output).resolve()
    if out.exists() or not out.is_relative_to((app.parent/'acceptance').resolve()):raise RuntimeError('Use a new isolated acceptance output')
    out.mkdir();os.environ.update(HARNESS_DATA=str(out/'data'),HARNESS_APP=str(app),HARNESS_MODELS=str(out/'no-models.json'),HARNESS_CREDS=str(out/'no-credentials'),HARNESS_HOOKS=str(out/'no-hooks.json'))
    sys.path.insert(0,str(app))
    from loop import workbench as W,plugins,plugin_runtime,projects
    class Server:
        APP=app;POLICY='readonly';RUNS=out/'data/runs'
        def _start(self,text,cwd,blank):
            ident='plugin-'+uuid.uuid4().hex;d=self.RUNS/ident;d.mkdir(parents=True);(d/'cwd.txt').write_text(cwd,encoding='utf8');return 200,dict(session=ident)
        def _resolve_sid(self,ident):
            path=self.RUNS/ident;return path if path.is_dir() else None
    server=Server()
    def request(method,path,body=None):
        code,value=W.handle(method,path,{},body or {},server)
        if code!=200:raise RuntimeError('Acceptance operation failed: '+str(value))
        return value
    started=time.time();passed=[];report=dict(kind='actual-public-plugin-anonymous-http',providerCalls=0,passed=passed,error=None)
    try:
        preview=request('POST','/api/v2/plugins/preview',dict(path=str(Path(args.package).resolve())))
        plugin=request('POST','/api/v2/plugins/install',dict(path=str(Path(args.package).resolve()),fingerprint=preview['fingerprint']))
        pid=plugin['id'];report.update(name=plugin['name'],version=plugin['version'],format=plugin['format'],fingerprint=plugin['fingerprint'],unsupported=plugin['unsupported'])
        assert not plugin['skillsEnabled'] and not plugin['remoteEnabled'];passed.append('Actual public package installed as immutable default-disabled version; no bundled code executed')
        plugin=request('POST','/api/v2/plugins/'+pid,dict(expectedRevision=plugin['revision'],skillsEnabled=True,remoteEnabled=True,confirm=True))
        thread=request('POST','/api/v2/conversations/threads',dict(title='Public plugin compatibility acceptance'));projects.snapshot(thread['id'])
        selected=plugin['skills'][0];page=plugins.skill(thread['id'],pid,selected['name']);assert page['text'] and page['hash']==selected['hash']
        passed.append('Actual retained skill body read using frozen per-turn grant and content hash')
        server_name=next(s['name'] for s in plugin['servers'] if s['supported'])
        tools=plugin_runtime.invoke(thread['id'],'inspect',dict(plugin_id=pid,server=server_name))
        search=next(t for t in tools['tools'] if t['spec']['name']=='search_openai_docs');assert search['callable']
        report['protocol']=tools['protocol'];report['toolNames']=[t['spec']['name'] for t in tools['tools']]
        properties=search['spec']['inputSchema'].get('properties',{})
        arguments=dict(query='Codex plugin manifest skills MCP')
        if 'limit' in properties:arguments['limit']=2
        result=plugin_runtime.invoke(thread['id'],'call',dict(plugin_id=pid,server=server_name,tool='search_openai_docs',schema_hash=search['schemaHash'],arguments=arguments))
        assert result['ok']
        text='\n'.join(c.get('text','') for c in result['result'].get('content',[]) if c.get('type')=='text')
        assert text and 'plugin' in text.lower();report['responseCharacters']=len(text);report['schemaHash']=search['schemaHash']
        (out/'mcp-result.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf8')
        passed.append('Real public OpenAI Docs MCP search returned source data through exact schema-bound read-only call')
        request('POST','/api/v2/plugins/'+pid,dict(expectedRevision=plugin['revision'],remove=True))
        try:plugins.skill(thread['id'],pid,selected['name'])
        except W.Problem as denied:assert denied.code=='plugin_denied'
        else:raise AssertionError('Uninstalled plugin remained readable')
        assert plugins.listing()['plugins']==[];assert Path(args.package).is_dir()
        passed.append('Uninstall revokes retained per-turn access without deleting the source package')
    except Exception as error:
        report['error']=type(error).__name__+': '+str(error)
    report['seconds']=round(time.time()-started,3);report['limitations']=['Public OpenAI Developers Cursor adaptation tested for common skill/HTTP components, not a claim of Cursor host integration or universal Codex-plugin compatibility','No provider/model, API-platform action, secret credential, local MCP process, hook, OAuth or write-tool execution','Separate hidden Electron replay checks cover UI/IPC; this script uses backend routes and the real external MCP endpoint']
    (out/'result.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf8');print(json.dumps(dict(out=str(out),**report),ensure_ascii=False))
    return bool(report['error'])


if __name__=='__main__':raise SystemExit(main())
