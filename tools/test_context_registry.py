"""Scoped resolution and model-surface contracts, independent of model behavior."""
from copy import copy, deepcopy
import json
import unittest
from unittest.mock import patch

from loop.context_registry import ScopedRegistry
from loop.context_surface import ContextSurface
from loop.context_manager import RequestBody, validate_pairs
from loop.prompt_fragments import PromptFragments
from loop.tools import Registry, Tool


class RegistryTests(unittest.TestCase):
    def test_local_provenance_does_not_reduce_legacy_inspection_capacity(self):
        from tools.test_context_checkpoints import CheckpointTests
        from loop import context_inspection as CI
        fixture=CheckpointTests();fixture.setUp();self.addCleanup(fixture.doCleanups)
        session=fixture.session
        session.context_sources=[dict(name='existing',kind='system',text='',status='not_loaded',origin='host',note='')]
        body=fixture.body(1)
        body.context_assembly=dict(scope=('session',),contributors=('selected-memory','working-view'))
        captured=[]
        with CI.request_owner(session,'executor'), patch.object(CI,'atomic_json',side_effect=lambda p,row:captured.append(deepcopy(row))):
            CI.capture(fixture.provider,body)
            base=deepcopy(captured[-1]);base.pop('assembly')
            session.context_sources[0]['note']='x'*(128*1024-len(json.dumps(base).encode())-20)
            CI.capture(fixture.provider,body)
        self.assertNotIn('assembly',captured[-1])
        self.assertLessEqual(len(json.dumps(captured[-1]).encode()),128*1024)
        self.assertEqual(captured[-1]['requestVersion'],captured[0]['requestVersion'])

    def test_shadowing_order_duplicates_and_sibling_isolation(self):
        registry = ScopedRegistry().register('identity', 'global').register('tools', 'base')
        registry.register('identity', 'project', scope=('project',))
        registry.register('identity', 'task', scope=('project','task'))
        registry.register('local', 'task-only', scope=('project','task'))
        self.assertEqual(list(registry.resolve(('project','task')).items()),
            [('identity','task'),('tools','base'),('local','task-only')])
        self.assertEqual(registry.resolve(('sibling',)), {'identity':'global','tools':'base'})
        with self.assertRaises(ValueError):
            registry.register('identity', 'duplicate', scope=('project',))
        clone = registry.copy().register('identity','replacement',scope=('project',),replace=True)
        self.assertEqual(registry.resolve(('project',))['identity'],'project')
        self.assertEqual(clone.resolve(('project',))['identity'],'replacement')
        with self.assertRaises(ValueError):
            registry.resolve('project/task')

    def test_prompt_scope_keeps_legacy_format_and_metadata(self):
        f = PromptFragments(scope=('project','task'))
        f.add('identity','ROOT',10,scope=()).add('identity','TASK',10)
        f.add('execution','EXECUTE',20,category='rules').add('hidden','SIBLING',0,scope=('other',))
        self.assertEqual(f.render(),'TASK\n\nEXECUTE')
        self.assertEqual(f.parts(),(('system','TASK'),('rules','EXECUTE')))
        self.assertEqual(f.copy().render(),f.render())

    def test_tool_scope_preserves_schema_order_filter_and_legacy_root_copy(self):
        def tool(name, text):
            return Tool(name,text,{'type':'object','properties':{}},lambda: text,
                zone='offflow',kind='read',readonly=True)
        root = Registry().add(tool('read','base')).add(tool('edit','edit'))
        root_schemas = deepcopy(root.schemas())
        child = root.scoped('task').add(tool('read','task')).add(tool('local','local'))
        child.select({'read','local'})
        self.assertEqual([t['name'] for t in child.schemas()],['read','local'])
        self.assertEqual(child.get('read')({}),'task')
        self.assertEqual(root.schemas(),root_schemas)
        self.assertIsNone(root.scoped('other').get('local'))
        with self.assertRaises(ValueError): child.add(tool('read','duplicate'),replace=False)
        # Existing non-L0 role adapters still clone/mutate the root dictionary.
        root._tools = dict(root._tools)
        root._tools.pop('edit')
        self.assertEqual(root.names(),['read'])

    def test_legacy_role_copy_keeps_scoped_replacements_local(self):
        def tool(text):
            return Tool('read',text,{'type':'object','properties':{}},lambda: text,
                zone='offflow',kind='read',readonly=True)
        original=Registry().scoped('task').add(tool('original'))
        role=copy(original)
        role._tools=dict(role._tools)
        role.add(tool('role-copy'))
        self.assertEqual(original.get('read').description,'original')
        self.assertEqual(role.get('read').description,'role-copy')
        original.add(tool('new-original'))
        self.assertEqual(role.get('read').description,'role-copy')

    def test_surface_reorders_only_explicit_contributions_and_preserves_pairs(self):
        messages=[dict(role='system',content='POLICY'),dict(role='user',content='TASK'),
            dict(role='assistant',content='LOOK',tool_calls=[dict(id='call',type='function',
                function=dict(name='read',arguments='{}'))]),
            dict(role='tool',content='ACTUAL_FAILURE',tool_call_id='call')]
        original = RequestBody(dict(model='fixture',messages=messages,tools=[]),{0:(('system','POLICY'),)})
        frozen=deepcopy(original)
        surface=ContextSurface(original,scope=('task',),empty=True)
        for i in range(len(messages)):surface.append_source(i)
        surface.insert(2,[('workspace',dict(role='user',content='RULE'),(('rules','RULE'),))])
        result=surface.build()
        self.assertEqual(result['messages'][3:],messages[2:])
        self.assertEqual(result.source_positions,{0:0,1:1,3:2,4:3})
        self.assertEqual(original,frozen)
        validate_pairs(result['messages'])
        self.assertNotIn('context_surface',json.dumps(result))
        self.assertNotIn('scope',json.dumps(result))


if __name__ == '__main__':
    unittest.main()
