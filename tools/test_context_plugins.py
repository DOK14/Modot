"""Adapter contract tests using real registries, sessions and atomic files."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from loop.context_plugins import ContextHost, declarations, install
from loop.context_registry import ScopedRegistry
from loop.runtime_facts import RuntimeFacts, append_snapshot
from loop.session import Session
from loop.tools import Registry, Tool
from loop import workbench as W

PID = 'a' * 32


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.session = Session(Path(self.temp.name) / 'session')
        self.session.task_input = dict(id='task-one')
        self.tools = Registry()
        self.host = ContextHost(self.session, self.tools)
        self.addCleanup(self.host.close)
        self.revoked = False

    def validate(self):
        if self.revoked:
            raise W.Problem('revoked', 'revoked', 403)

    def mount(self, setup, host=None):
        return (host or self.host).mount(PID, setup, source=dict(fingerprint='package-v1'), validate=self.validate)

    def facts(self, host=None):
        facts = RuntimeFacts().register('host.permissions', lambda: dict(mode='ask'), source='host')
        (host or self.host).contribute(facts)
        return facts.collect({'task': 'task-one'})

    def test_disposer_reveals_parent_and_does_not_remove_later_registration(self):
        r = ScopedRegistry().register('x', 'parent')
        value = object()
        close = r.effect('x', value, scope=('child',))
        with self.assertRaises(ValueError):
            r.effect('x', object(), scope=('child',))
        self.assertIs(r.resolve(('child',))['x'], value)
        close()
        self.assertEqual(r.resolve(('child',))['x'], 'parent')
        replacement = object()
        r.effect('x', replacement, scope=('child',))
        close()
        self.assertIs(r.resolve(('child',))['x'], replacement)
        none = r.effect('none', None)
        none(); none()
        self.assertNotIn('none', r.resolve())

    def test_unmount_removes_fact_and_tool_and_denies_retained_handle(self):
        kept = {}
        def setup(m):
            kept['m'] = m
            kept['tool'] = Tool('ctx_' + PID + '_read', 'read', {}, lambda: dict(ok=True),
                                zone='offflow', kind='read', readonly=True)
            m.tool(kept['tool'])
            m.context('notes', lambda: dict(observation='fact'))
        close = self.mount(setup)
        kept['tool'] = self.tools.get(kept['tool'].name)
        self.assertIn('plugin.' + PID + '.context.notes', self.facts()['facts'])
        close(); close()
        self.assertIsNone(self.tools.get(kept['tool'].name))
        self.assertEqual(list(self.facts()['facts']), ['host.permissions'])
        with self.assertRaises(W.Problem):
            kept['tool']({})

    def test_failed_mount_rolls_back_all_registrations(self):
        def setup(m):
            m.context('notes', lambda: 1)
            m.tool(Tool('ctx_' + PID + '_read', 'read', {}, lambda: 1, zone='offflow', kind='read'))
            m.context('notes', lambda: 2)
        with self.assertRaises(ValueError):
            self.mount(setup)
        self.assertEqual(self.tools.names(), [])
        self.assertEqual(list(self.facts()['facts']), ['host.permissions'])
        self.assertEqual(self.host.modules, {})

    def test_duplicate_tool_registration_does_not_break_the_existing_tool(self):
        name = 'ctx_' + PID + '_read'
        existing = Tool(name, 'existing', {}, lambda: 'still works', zone='offflow', kind='read')
        self.tools.add(existing)
        with self.assertRaises(ValueError):self.mount(lambda m: m.tool(existing))
        self.assertEqual(self.tools.get(name)({}), 'still works')

    def test_read_corrupt_state_never_resets_or_overwrites_it(self):
        store = self.store();store.write({'observed': 'retained'}, 0)
        store.path.write_text('{broken-json', encoding='utf8')
        with self.assertRaises(ValueError):store.read()
        with self.assertRaises(ValueError):store.write({}, 1)
        self.assertEqual(store.path.read_text('utf8'), '{broken-json')

    def test_old_worker_cannot_publish_after_run_ownership_changes(self):
        store = self.store()
        self.session.run_id = 'former-run'
        with patch.object(self.session, 'owned_run_id', return_value=None):
            with self.assertRaises(W.Problem):store.write({'not': 'published'}, 0)
        self.assertFalse(store.path.exists())

    def store(self, host=None):
        state = []
        self.mount(lambda m: state.append(m.state('notes', {'observations': []})), host)
        return state[0]

    def test_write_recovery_and_failed_atomic_publication(self):
        store = self.store()
        value = dict(observations=['public entry returns a pair'], choice='not a user requirement')
        self.assertEqual(store.write(value, 0)['revision'], 1)
        before = store.path.read_bytes()
        with patch('loop.context_plugins.atomic_json', side_effect=OSError('disk failure')):
            with self.assertRaises(OSError): store.write({'observations': ['lost']}, 1)
        self.assertEqual(store.path.read_bytes(), before)
        restored = Session(self.session.dir);restored.task_input = self.session.task_input
        host = ContextHost(restored, Registry());self.addCleanup(host.close)
        self.assertEqual(self.store(host).read(), dict(revision=1, value=value))
        self.assertEqual(len(self.session.events()), 1)

    def test_concurrent_writers_cannot_silently_overwrite(self):
        store = self.store()
        def write(n):
            try:return store.write({'n': n}, 0)['revision']
            except W.Problem as e:return e.code
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(write, (1, 2)))
        self.assertCountEqual(results, [1, 'context_conflict'])
        self.assertEqual(store.read()['revision'], 1)

    def test_task_role_session_and_package_states_are_isolated(self):
        store = self.store();store.write({'secret': 'original-session'}, 0)
        for role, task, directory in [('tester','task-one',self.session.dir),
                                     ('executor','task-two',self.session.dir),
                                     ('executor','task-one',Path(self.temp.name)/'other')]:
            session = Session(directory);session.task_input = dict(id=task)
            host = ContextHost(session, Registry(), role=role);self.addCleanup(host.close)
            self.assertEqual(self.store(host).read(), dict(revision=0, value={'observations': []}))
        self.session.task_input = dict(id='task-two')
        with self.assertRaises(W.Problem):store.read()

    def test_revocation_clears_provider_and_denies_old_tool(self):
        pkg = dict(id=PID, fingerprint='v1', contextEnabled=True,
                   contextStores=[dict(name='notes', description='facts', initial=[])])
        with patch('loop.plugins.authorized', side_effect=lambda *a: self.validate()):
            host = install(self.session, self.tools, [pkg]);self.addCleanup(host.close)
            tool = self.tools.get('ctx_' + PID + '_notes_write')
            self.assertTrue(tool(dict(value=['observed'], expected_revision=0))['ok'])
            self.revoked = True
            with self.assertRaises(W.Problem):tool(dict(value=[], expected_revision=1))
            self.assertEqual(list(self.facts(host)['facts']), ['host.permissions'])
            self.assertIsNone(self.tools.get(tool.name))

    def test_invalid_inputs_cannot_choose_paths_or_expand_state(self):
        store = self.store()
        with self.assertRaises(ValueError):declarations([dict(name='../escape', description='', initial={})])
        with self.assertRaises(W.Problem):store.write('x' * 9000, 0)
        with self.assertRaises(W.Problem):store.write(float('nan'), 0)
        with self.assertRaises(W.Problem):store.write({}, True)
        self.assertFalse(store.path.exists())

    def test_actual_snapshot_deduplicates_and_restores_current_state_after_pruning(self):
        state = {}
        def setup(m):
            state['store'] = m.state('notes', {})
            m.context('notes', state['store'].read)
        self.mount(setup)
        from loop.provider import Msg
        messages = [Msg('system','KEEP_PROTECTION'), Msg('user','ORIGINAL_REQUIREMENT')]
        initial = deepcopy([m.to_dict() for m in messages])
        self.assertTrue(append_snapshot(messages, self.facts()))
        self.assertFalse(append_snapshot(messages, self.facts()))
        state['store'].write({'choice': 'historical choice', 'failure': 'REAL_FAILURE'}, 0)
        self.assertTrue(append_snapshot(messages, self.facts()))
        self.assertEqual([m.to_dict() for m in messages[:2]], initial)
        from loop.runtime_facts import ensure_projected
        self.session.runtime_facts = self.facts()
        body = initial[:];parts = {}
        ensure_projected(self.session, body, parts)
        self.assertIn('REAL_FAILURE', body[-1]['content'])
        self.assertIn('plugin-data', body[-1]['content'])
        self.assertNotIn('completed', body[-1]['content'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
