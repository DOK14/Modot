"""Tool presentation is pure and cannot replace execution facts with success."""
from copy import deepcopy
import json
import unittest

from loop.tools import Tool, Registry
from loop.tool_results import project, install_native_contracts, check_receipt


class ToolProjectionTests(unittest.TestCase):
    def tool(self, name='run_project_check', renderer=None):
        return Tool(name,'same schema',{'type':'object','properties':{}},lambda:None,
            zone='offflow',kind='read',readonly=True,result_renderer=renderer)

    def test_native_contract_keeps_schema_and_declares_page_policy(self):
        reg=Registry()
        for name in ('inspect_code','read_task_requirements','run_project_check','plugin_custom'):
            reg.add(self.tool(name))
        before=deepcopy(reg.schemas());install_native_contracts(reg)
        self.assertEqual(reg.schemas(),before)
        self.assertEqual(reg.get('inspect_code').result_page,'code')
        self.assertEqual(reg.get('read_task_requirements').result_page,'requirements')
        self.assertIs(reg.get('run_project_check').result_renderer,check_receipt)
        self.assertEqual(project(reg.get('plugin_custom'),{'ok':False,'error':'real failure'}).value,
            {'ok':False,'error':'real failure'})

    def test_failure_diagnostics_versions_and_raw_receipt_remain(self):
        raw=dict(ok=False,error='real assertion failure',operationId='op',revision='v2',
            verification={'status':'failed','revision':'v2'},
            diagnostics={'failedCases':[{'text':'test_public_input'}]},
            process={'id':'p','state':'failed','exitCode':1,'pid':123,'argv':['python','tests.py']},
            operationCosts={'gitProcesses':0},timingsMs={'launch':2})
        before=deepcopy(raw)
        result=project(self.tool(renderer=check_receipt),raw,{'resource_id':'code'})
        self.assertEqual(raw,before)
        self.assertEqual(result.metadata['state'],'rendered')
        for key in ('ok','error','revision','operationId','diagnostics'):
            self.assertEqual(result.value[key],raw[key])
        self.assertNotIn('verification',result.value)
        self.assertEqual(result.value['execution']['sourceRevision'],'v2')
        self.assertEqual(result.value['execution']['recordedState'],'failed')
        self.assertEqual(result.value['process']['exitCode'],1)
        self.assertEqual(result.value['readOutput'],{'tool':'read_check_output','process_id':'p','resource_id':'code'})
        self.assertNotIn('pid',result.value['process'])
        self.assertNotIn('operationCosts',result.value)

    def test_projection_failure_keeps_execution_success_and_does_not_reexecute(self):
        calls=[]
        def execute():calls.append('executed');return dict(ok=True,revision='new',operationId='write')
        def broken(value,args):raise RuntimeError('renderer failed')
        tool=self.tool(renderer=broken);tool.fn=execute
        raw=tool({});result=project(tool,raw)
        self.assertEqual(calls,['executed'])
        self.assertTrue(result.value['ok']);self.assertEqual(result.value['revision'],'new')
        self.assertEqual(result.metadata['state'],'fallback')
        self.assertNotIn('_harnessProjection',raw)

    def test_invalid_projection_cannot_hide_failure_unknown_or_human_wait(self):
        for raw in (dict(ok=False,error='failure'),dict(ok=False,execution_state='unknown'),
                    dict(ok=False,needs_human=True,question='approval')):
            value=project(self.tool(renderer=lambda value,args:{'ok':True}),raw)
            for key in raw:self.assertEqual(value.value[key],raw[key])
            self.assertEqual(value.metadata['state'],'fallback')

    def test_renderer_mutation_and_bad_serialization_are_local(self):
        raw={'ok':True,'rows':[1]};before=deepcopy(raw)
        def mutate(value,args):value['rows'].append(2);return value
        self.assertEqual(project(self.tool(renderer=mutate),raw).value['rows'],[1,2])
        self.assertEqual(raw,before)
        result=project(self.tool(renderer=lambda value,args:{'value':object()}),raw)
        self.assertEqual(result.metadata['state'],'fallback')
        json.dumps(result.value)

    def test_opaque_or_circular_legacy_result_does_not_invent_execution_failure(self):
        from loop.tool_results import legacy_json
        for circular in (False,True):
            raw=dict(ok=True,operationId='executed',opaque=object())
            if circular:raw['cycle']=raw
            rendered=project(self.tool(renderer=legacy_json),raw)
            self.assertEqual(rendered.metadata['state'],'fallback')
            self.assertTrue(rendered.value['ok'])
            self.assertEqual(rendered.value['operationId'],'executed')
            json.dumps(rendered.value)


if __name__=='__main__':unittest.main()
