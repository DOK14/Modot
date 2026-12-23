"""Plugin discovery and model metadata; canonical receipts and authority stay intact."""
from copy import deepcopy
import unittest
from unittest.mock import patch

from loop import plugins, plugin_runtime as R, tool_results as T, workbench as W
from loop.tools import Registry, Tool
from tools.test_l0_core_slimming import NativeToolsFixture, CORE, exposed


class Discovery(NativeToolsFixture):
    def test_no_remote_grant_returns_an_actionable_group_receipt(self):
        with patch.object(plugins, 'grants', return_value=[]):
            _, reg = self.registry()
            self.assertEqual(exposed(reg), CORE)
            selected = reg.get('use_tool_group')({'group':'plugins'})
            self.assertEqual(selected.get('remoteTools'), 'unavailable')
            self.assertNotIn('call_plugin_tool', selected['tools'])
            self.assertNotIn('install_catalog_plugin', exposed(reg))

    def test_plugins_group_contains_discovery_and_survives_resume(self):
        with patch.object(plugins, 'grants', return_value=[dict(remoteEnabled=True)]):
            _, reg = self.registry()
            self.assertEqual(exposed(reg), CORE)
            selected = reg.get('use_tool_group')({'group':'plugins'})
            expected = {'list_plugins','inspect_plugin_tools','call_plugin_tool'}
            self.assertTrue(expected <= set(selected['tools']))
            self.assertTrue(expected <= exposed(reg))
            _, resumed = self.registry()
            self.assertTrue(expected <= exposed(resumed))
        # Workspace selection alone must not expose plugin discovery.
        self.session.executor_core.state['toolGroups'] = []
        self.session.executor_core.save()
        _, reg = self.registry()
        reg.get('use_tool_group')({'group':'workspace'})
        self.assertNotIn('list_plugins', exposed(reg))

    def test_remote_service_names_are_discoverable_in_parameter_contract(self):
        with patch.object(plugins, 'grants', return_value=[dict(remoteEnabled=True)]):
            _, reg = self.registry()
        for name in ('inspect_plugin_tools','call_plugin_tool'):
            prop = reg.get(name).parameters['properties']['server']
            self.assertIn('servers[].name', prop.get('description',''))
            self.assertIn('schema_hash', reg.get(name).description)


class ArgumentsAndServices(unittest.TestCase):
    def setUp(self):
        self.package = dict(servers=[dict(name='workroom', supported=True),
            dict(name='secondary', supported=True),
            dict(name='unsupported', supported=False, reason='only isolated Python is supported')])

    def test_authorized_service_errors_are_distinct_and_never_select_a_default(self):
        with patch.object(R.plugins, 'authorized', return_value=self.package):
            messages = []
            for name in (None, '', 'PACKAGE_NAME'):
                with self.subTest(name=name), self.assertRaises(W.Problem) as err:
                    R.selected('thread', 'package', name)
                messages.append(err.exception.message)
                self.assertIn('workroom', err.exception.message)
                self.assertIn('secondary', err.exception.message)
            with self.assertRaises(W.Problem) as err:
                R.selected('thread', 'package', 'unsupported')
            self.assertEqual(err.exception.code, 'plugin_unsupported')
            self.assertIn('only isolated Python', err.exception.message)
            self.assertNotEqual(messages[-1], err.exception.message)
            self.assertEqual(R.selected('thread', 'package', 'secondary')[1]['name'], 'secondary')

    def test_denied_packages_never_disclose_services(self):
        with patch.object(R.plugins, 'authorized', side_effect=W.Problem('plugin_denied','not enabled',403)):
            with self.assertRaises(W.Problem) as err:
                R.selected('thread','package','wrong')
        self.assertEqual(err.exception.code, 'plugin_denied')
        self.assertNotIn('workroom', err.exception.message)

    def test_wrong_fields_name_unknown_and_missing_keys_before_auth_or_network(self):
        wrong = dict(plugin_id='package',server='workroom',tool='lookup',schemaHash='PRIVATE_HASH',arguments={})
        with patch.object(R, 'selected') as auth, patch.object(R, 'connect') as network:
            with self.assertRaises(W.Problem) as err:
                R.invoke('thread','call',wrong)
            self.assertIn('schemaHash',err.exception.message)
            self.assertIn('schema_hash',err.exception.message)
            self.assertNotIn('PRIVATE_HASH',err.exception.message)
            auth.assert_not_called(); network.assert_not_called()
            for args in ({},dict(plugin_id='package'),dict(plugin_id='package',server='workroom',tool='lookup')):
                with self.subTest(args=args), self.assertRaises(W.Problem) as missing:
                    R.invoke('thread','call',args)
                self.assertEqual(missing.exception.code,'plugin_arguments')
            auth.assert_not_called(); network.assert_not_called()
        class ReachedAuthorization(Exception): pass
        correct=dict(wrong);correct['schema_hash']=correct.pop('schemaHash')
        with patch.object(R,'selected',side_effect=ReachedAuthorization):
            with self.assertRaises(ReachedAuthorization):R.invoke('thread','call',correct)


class ModelProjection(unittest.TestCase):
    def project(self,name,result):
        reg=Registry();reg.add(Tool(name,'fixture',{},lambda:None,zone='offflow'))
        T.install_native_contracts(reg)
        projection=T.project(reg.get(name),result)
        self.assertEqual(projection.metadata['state'],'rendered')
        return projection.value

    def test_catalog_pagination_and_schema_hash_project_only_host_owned_fields(self):
        spec=dict(name='lookup',inputSchema=dict(type='object',properties=dict(schemaHash=dict(type='string'))))
        raw=dict(ok=True,catalogHash='catalog',tools=[dict(schemaHash='schema',spec=spec)],
            next=20,hasMore=True,total=21)
        before=deepcopy(raw)
        view=self.project('inspect_plugin_tools',raw)
        self.assertEqual(view['catalog_hash'],'catalog')
        self.assertEqual(view['tools'][0]['schema_hash'],'schema')
        self.assertNotIn('catalogHash',view)
        self.assertNotIn('schemaHash',view['tools'][0])
        self.assertEqual(view['tools'][0]['spec'],spec)
        self.assertEqual(raw,before)

    def test_remote_business_fields_and_real_failure_are_not_rewritten_or_suppressed(self):
        business=dict(isError=True,content=[dict(type='text',text='REAL_FAILURE')],
            structuredContent=dict(schemaHash='business',catalogHash='business-catalog',
                tools=[dict(schemaHash='business-row')]))
        raw=dict(ok=False,schemaHash='host',result=business,code='remote_failed',revision=2)
        before=deepcopy(raw)
        view=self.project('call_plugin_tool',raw)
        self.assertFalse(view['ok']);self.assertEqual(view['schema_hash'],'host')
        self.assertEqual(view['result'],business)
        self.assertEqual(view['code'],'remote_failed')
        self.assertEqual(raw,before)


class OptionalSkills(unittest.TestCase):
    def test_disabling_skill_index_keeps_enabled_mcp_but_hides_skill_only_packages(self):
        remote=dict(id='remote',name='remote-package',version='1',skillsEnabled=True,
            skills=[dict(name='PRIVATE_METHOD')],remoteEnabled=True)
        skill=dict(id='skill',name='SKILL_ONLY_PACKAGE',version='1',skillsEnabled=True,
            skills=[dict(name='SKILL_ONLY_METHOD')],remoteEnabled=False)
        with patch('loop.execution_policy.binding',return_value=dict(id='thread')), \
                patch.object(plugins,'grants',return_value=[remote,skill]):
            text=plugins.prompt_block('.',include_skills=False)
            self.assertIn('remote-package',text)
            self.assertNotIn('PRIVATE_METHOD',text)
            self.assertNotIn('SKILL_ONLY',text)
            self.assertIn('schema_hash',text)
            self.assertIn('SKILL_ONLY_METHOD',plugins.prompt_block('.'))


if __name__=='__main__': unittest.main()
