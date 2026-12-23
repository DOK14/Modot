"""Unchanged real L0 protocol; annotate the workroom cohort and fixed references."""
import os
import json
from pathlib import Path
import sys


def main():
    if os.environ.get('MODOT_WORKROOM_VALIDATE')!='1':
        import urllib.request
        import urllib.error
        profile=next(p for p in json.loads((Path.home()/'.workbuddy/harness/models.json').read_text(encoding='utf8'))['profiles']
                     if p['name']=='DeepSeek Flash · private testing')
        url=profile['base_url'].rstrip('/')+'/chat/completions'
        request=urllib.request.Request(url,data=json.dumps(dict(model='deepseek-flash',messages=[dict(role='user',content='Reply OK.')],max_tokens=8)).encode(),
            headers={'Authorization':'Bearer '+profile['api_key'],'Content-Type':'application/json'})
        try:
            with urllib.request.urlopen(request,timeout=40) as response:
                result=json.load(response)
                check=dict(ok=True,status=response.status,requestedModel='deepseek-flash',returnedModel=result.get('model'),usage=result.get('usage'))
        except urllib.error.HTTPError as error:
            check=dict(ok=False,status=error.code,error=error.read().decode('utf8',errors='replace').replace(profile['api_key'],'<redacted>')[:600])
        out=Path(__file__).resolve().parents[1]/'.scratch/test-workroom'
        (out/'formal-preflight.json').write_text(json.dumps(check,ensure_ascii=False,indent=2),encoding='utf8')
        print('API_PREFLIGHT',json.dumps(check,ensure_ascii=False),flush=True)
        if not check['ok']:raise SystemExit('Flash preflight failed; no benchmark jobs launched')
    source=Path(__file__).with_name('run_l0_foundation_model_comparison.py')
    text=source.read_text(encoding='utf8')
    marker="    dump(RUN/'source-audit.json',dict(sourceRoot=str(REPO_PATH),frozen=frozen))"
    assert text.count(marker)==1
    addition='''
    refs=dict(previousL0='run-utfugivz',codexDjango='run-c3rt6pz0',codexSphinx='run-t28g8nsp',
        selection='Fixed before model calls; compare whole prior cases, no new Codex calls',contextLimit=131072)
    prior=json.loads((RUN.parent/refs['previousL0']/'protocol.json').read_text(encoding='utf8'))
    assert SCRIPTS == prior['scenarios'], 'real task prompts must remain unchanged'
    protocol.update(baselineRun=refs['previousL0'],testWorkroomP0P1P2=True,
        contextLimit=131072,manualContextFloor=131072,helpers=False,
        compressionTrigger='actual usage or explicit API context error')
    dump(RUN/'protocol.json',protocol)
    dump(RUN/'comparison-references.json',refs)
'''
    text=text.replace(marker,marker+addition)
    if os.environ.get('MODOT_WORKROOM_VALIDATE')=='1':
        os.environ['MODOT_L0_VALIDATE']='1'
        text=text.replace("    print('VALIDATED_NATIVE_L0_PROGRAM',flush=True)",
            "    Path(os.environ['TEMP'],'modot-workroom-formal-program.py').write_text(program,encoding='utf8')\n"
            "    print('VALIDATED_NATIVE_L0_PROGRAM',flush=True)")
    sys.argv=[str(source),'--l0-only','--context-limit','131072']
    exec(compile(text,str(source),'exec'),dict(__file__=str(source),__name__='__main__'))


if __name__=='__main__':main()
