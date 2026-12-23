"""Host-selected check settings through the real code API and Windows job."""
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from tools.test_conversations import ConversationFixture
from tools import test_light_file_editing as fixtures
from loop import workbench as W, code_service as C


JOB_PROBE = '''import ctypes, json, os, sys
from ctypes import wintypes as T
class Basic(ctypes.Structure):
 _fields_=[('processTime',ctypes.c_longlong),('jobTime',ctypes.c_longlong),('flags',T.DWORD),('minWs',ctypes.c_size_t),('maxWs',ctypes.c_size_t),('processes',T.DWORD),('affinity',ctypes.c_size_t),('priority',T.DWORD),('scheduling',T.DWORD)]
class Io(ctypes.Structure):
 _fields_=[('values',ctypes.c_ulonglong*6)]
class Limits(ctypes.Structure):
 _fields_=[('basic',Basic),('io',Io),('processMemory',ctypes.c_size_t),('jobMemory',ctypes.c_size_t),('peakProcessMemory',ctypes.c_size_t),('peakJobMemory',ctypes.c_size_t)]
k=ctypes.WinDLL('kernel32',use_last_error=True)
k.QueryInformationJobObject.argtypes=[T.HANDLE,ctypes.c_int,ctypes.c_void_p,T.DWORD,ctypes.c_void_p]
k.QueryInformationJobObject.restype=T.BOOL
limits=Limits()
assert k.QueryInformationJobObject(None,9,ctypes.byref(limits),ctypes.sizeof(limits),None),ctypes.get_last_error()
assert limits.basic.flags & 0x200
assert 'HARNESS_CHECK_MEMORY_MIB' not in os.environ
assert 'HARNESS_CHECK_PYTHON_UTF8' not in os.environ
print(json.dumps({'memoryLimitBytes':limits.jobMemory,'utf8':sys.flags.utf8_mode}))
'''


@unittest.skipUnless(os.name == 'nt', 'requires the actual Windows isolation seam')
class RuntimeAdaptation(ConversationFixture, unittest.TestCase):
    setup_code = fixtures.LightFileTests.setup_code
    grant = fixtures.LightFileTests.grant
    actor = fixtures.LightFileTests.actor

    def setUp(self):
        super().setUp(cleanup_verification=True)
        self.code = self.setup_code()
        W.safe_git(self.ws, ['switch', '-c', 'agent/runtime-adaptation'])
        runtime = patch.dict(os.environ, HARNESS_SANDBOX_PYTHON_ROOT=str(Path(sys.executable).parent))
        runtime.start(); self.addCleanup(runtime.stop)
        self.n = 0

    def check(self, **body):
        self.n += 1
        with self.actor(self.n):
            return C.invoke(self.execution_root, 'check', self.r['id'], timeout=20,
                            purpose='exploration', scope_reason=f'Runtime adaptation {self.n}', **body)

    def output(self, result):
        return (W.home() / 'processes' / (result['process']['id'] + '.log')).read_text(encoding='utf8')

    def test_utf8_profile_reaches_generated_script(self):
        text = '中文 café 🧪'
        (self.code / 'sample.json').write_text(json.dumps(text, ensure_ascii=False), encoding='utf8')
        with patch.dict(os.environ, HARNESS_CHECK_PYTHON_UTF8='1'):
            result = self.check(script="import json; from pathlib import Path; print(json.loads(Path('sample.json').read_text()))")
        self.assertTrue(result.get('ok'), result)
        self.assertIn(text, self.output(result))

    def test_memory_profile_reaches_real_job_and_receipt(self):
        with patch.dict(os.environ, HARNESS_CHECK_MEMORY_MIB='4096'):
            result = self.check(script=JOB_PROBE)
        self.assertTrue(result.get('ok'), result)
        value = json.loads(self.output(result).strip())
        self.assertEqual(value['memoryLimitBytes'], 4 * 1024**3)
        self.assertEqual(result['executionEnvironment']['memoryLimitBytes'], value['memoryLimitBytes'])

    def test_unconfigured_check_preserves_one_gib_and_windows_mode(self):
        with patch.dict(os.environ, HARNESS_CHECK_MEMORY_MIB='', HARNESS_CHECK_PYTHON_UTF8=''):
            result = self.check(script=JOB_PROBE)
        self.assertTrue(result.get('ok'), result)
        value = json.loads(self.output(result).strip())
        self.assertEqual(value, dict(memoryLimitBytes=1024**3, utf8=0))

    def test_utf8_profile_reaches_argv_and_keeps_explicit_file_encodings(self):
        (self.code / 'legacy.txt').write_bytes('café'.encode('cp1252'))
        with patch.dict(os.environ, HARNESS_CHECK_PYTHON_UTF8='1'):
            result = self.check(argv=['python', '-c',
                "import sys;from pathlib import Path;assert sys.flags.utf8_mode==1;print(Path('legacy.txt').read_text(encoding='cp1252'))"])
        self.assertTrue(result.get('ok'), result)
        self.assertEqual(self.output(result).strip(), 'café')

    def test_profile_does_not_reinterpret_windows_native_output(self):
        with patch.dict(os.environ, HARNESS_CHECK_PYTHON_UTF8='1'):
            result = self.check(script="import subprocess;raw=subprocess.run(['cmd.exe','/d','/c','echo 中文'],capture_output=True,check=True).stdout;print(raw.decode('gbk').strip())")
        self.assertTrue(result.get('ok'), result)
        self.assertEqual(self.output(result).strip(), '中文')

    def test_native_powershell_does_not_receive_python_flags(self):
        for enabled in ['0','1']:
            with self.subTest(profile=enabled),patch.dict(os.environ,HARNESS_CHECK_PYTHON_UTF8=enabled):
                result=self.check(argv=['powershell.exe','-NoProfile','-NonInteractive','-Command',
                    '[Console]::OutputEncoding.CodePage; Write-Output "原生 Shell"'])
                self.assertTrue(result.get('ok'),result)
                self.assertIn('原生 Shell',self.output(result))
                self.assertNotIn('pythonUtf8Default',result['executionEnvironment'])

    def test_model_cannot_select_a_host_memory_limit(self):
        result = self.check(script='print(1)', memory=8 * 1024**3)
        self.assertFalse(result.get('ok'), result)
        self.assertEqual(result['code'], 'invalid_arguments')
        self.assertNotIn('process', result)

    def test_invalid_host_profile_fails_before_launch(self):
        for key, value in [('HARNESS_CHECK_MEMORY_MIB','0'), ('HARNESS_CHECK_MEMORY_MIB','-1'),
                           ('HARNESS_CHECK_MEMORY_MIB','4096.0'), ('HARNESS_CHECK_PYTHON_UTF8','maybe')]:
            with self.subTest(key=key,value=value), patch.dict(os.environ,{key:value}):
                result = self.check(script='print(1)')
            self.assertFalse(result.get('ok'), result)
            self.assertEqual(result['code'], 'sandbox_configuration')
            self.assertNotIn('process', result)

    def test_runtime_fingerprint_binds_host_options(self):
        with patch.dict(os.environ,HARNESS_CHECK_MEMORY_MIB='',HARNESS_CHECK_PYTHON_UTF8=''):
            original=C.check_environment()
            with patch.dict(os.environ,HARNESS_CHECK_MEMORY_MIB='4096'):
                self.assertNotEqual(C.check_environment(),original)
            with patch.dict(os.environ,HARNESS_CHECK_PYTHON_UTF8='1'):
                self.assertNotEqual(C.check_environment(),original)
            self.assertEqual(C.check_environment(),original)

    def test_configured_verifier_and_agent_apply_same_job_limit(self):
        import importlib.util
        folder=self.root/'verifier-artifact';(folder/'evalbench').mkdir(parents=True);(folder/'model').mkdir()
        script=('import argparse,contextlib,io,json\nfrom pathlib import Path\n'
                'p=argparse.ArgumentParser();p.add_argument("--data");p.add_argument("--out");a,_=p.parse_known_args()\n'
                'captured=io.StringIO()\nwith contextlib.redirect_stdout(captured):\n'
                f' exec({JOB_PROBE!r})\n'
                'observed=json.loads(captured.getvalue());observed["input"]=json.loads(Path(a.data).read_text())\n'
                'Path(a.out).write_text(json.dumps(observed,ensure_ascii=False),encoding="utf8")\n')
        (folder/'evalbench/evaluate.py').write_text(script,encoding='utf8')
        data=self.root/'input.jsonl';data.write_text(json.dumps('中文 café 🧪',ensure_ascii=False),encoding='utf8')
        worker_path=Path(__file__).with_name('terminal_bench_windows_worker.py')
        spec=importlib.util.spec_from_file_location('runtime_adapter_fixture',worker_path)
        worker=importlib.util.module_from_spec(spec);spec.loader.exec_module(worker)
        manifest=self.root/'task.toml'
        manifest.write_text('[environment]\nmemory_mb=4096\n[verifier.environment]\nmemory_mb=4096\n',encoding='utf8')
        selected=worker.runtime_environment(manifest)
        self.assertEqual(selected,dict(HARNESS_CHECK_MEMORY_MIB='4096',HARNESS_CHECK_PYTHON_UTF8='1'))
        with patch.dict(os.environ,dict(selected,MODOT_TERMINAL_ARTIFACT=str(folder),
                                       MODOT_TERMINAL_WORKER_LOG=str(self.root/'worker.jsonl'))):
            agent=self.check(script=JOB_PROBE)
            self.assertTrue(agent.get('ok'),agent)
            verifier=worker.run_evaluator(data,self.root/'observed.json',1,'right','padded')
        self.assertEqual(verifier['memoryLimitBytes'],agent['executionEnvironment']['memoryLimitBytes'])
        self.assertEqual(verifier['memoryLimitBytes'],4*1024**3)
        self.assertEqual(verifier['input'],'中文 café 🧪')
        self.assertEqual(verifier['utf8'],1)


if __name__ == '__main__':
    unittest.main()
