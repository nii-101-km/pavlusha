import tempfile
import unittest
from pathlib import Path

from pavlusha_agent.extensions import Event, InvocationContext
from pavlusha_modules.collaboration import Collaboration, create_extension


def event(kind, **data):
    return Event(kind, 'session', 1, 0, data)


class CollaborationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        path=Path(self.tmp.name)/'messages.sqlite'
        self.a=Collaboration(path,'inkling','bonsai')
        self.b=Collaboration(path,'bonsai','inkling')
        self.a.on_event(event('session_started'));self.b.on_event(event('session_started'))

    def tearDown(self):
        self.a.on_event(event('session_stopped',reason='finished'))
        self.b.on_event(event('session_stopped',reason='finished'))
        self.tmp.cleanup()

    def test_roundtrip_close_and_reopen(self):
        first=self.a._send('message','Take tests?')
        self.assertEqual(self.b._read()['messages'][0]['text'],'Take tests?')
        self.b._send('message','I will write tests.')
        close=self.a._send('close_proposal','Agreed; start work.')
        self.b._send('message','A new issue: please review this edge case.')
        messages=self.a._read()['messages']
        self.assertEqual([x['kind'] for x in messages],['message','message','close_proposal','message'])
        self.assertEqual(self.a._read(after=close['message_id'])['messages'][0]['sender'],'bonsai')
        self.assertEqual(first['partner_status'],'running')
        self.assertIn('new issue',self.a.on_event(event('prepare_turn')).message)

    def test_wait_reports_reply_and_peer_exit(self):
        first=self.a._send('message','Question')
        self.b._send('message','Answer')
        self.assertEqual(self.a._wait(first['message_id'],1)['messages'][0]['text'],'Answer')
        self.b.on_event(event('session_stopped',reason='finished'))
        result=self.a._wait(9999,1)
        self.assertEqual(result['participants']['bonsai'],'finished')
        self.assertNotIn('timed_out',result)

    def test_settings_and_invalid_messages(self):
        with self.assertRaises(ValueError):create_extension(settings={'database':'x','participant':'same','partner':'same'},context={'config_dir':self.tmp.name})
        self.assertIn('error',self.a._send('message','   '))
        self.assertIn('error',self.a._wait(0,0))
        self.assertIn('error',self.a._read(-1))

    def test_public_action_dispatch(self):
        contribution = self.a.on_event(event('prepare_turn'))
        tool = next(t for t in contribution.tools if t.name == 'partner_send')
        ctx = InvocationContext('session', 1, 0, {})
        result = tool.invoke({'message': 'Проверь тесты'}, ctx).result
        self.assertTrue(result['sent'])
        self.assertEqual(self.b._read()['messages'][-1]['text'], 'Проверь тесты')

    def test_shared_plan_requires_partner_and_rejects_stale_changes(self):
        first = self.a._propose_plan('Inkling: tests; Bonsai: code', 0, 0)
        proposal_id = first['shared_plan']['proposal_id']
        self.assertIsNone(self.b._plan()['plan'])
        self.assertIn('error', self.a._accept_plan(proposal_id))
        self.assertIn('error', self.b._propose_plan('other', 0, 0))
        second = self.b._propose_plan('Inkling: code; Bonsai: tests', 0, proposal_id)
        self.assertIn('error', self.b._accept_plan(proposal_id))
        self.assertTrue(self.a._accept_plan(second['shared_plan']['proposal_id'])['accepted'])
        self.assertEqual(self.a._plan(), self.b._plan())
        self.assertEqual(self.a._plan()['revision'], 1)
        self.assertIn('Inkling: code', self.a._plan()['plan'])
        self.assertIn('error', self.a._propose_plan('stale', 0, 0))
        third = self.a._propose_plan('Updated shared plan', 1, 0)
        self.assertEqual(self.b._plan()['revision'], 1)
        self.assertTrue(self.b._accept_plan(third['shared_plan']['proposal_id'])['accepted'])
        self.assertEqual(self.a._plan()['plan'], 'Updated shared plan')
        self.assertEqual(self.a._plan()['revision'], 2)
        self.assertEqual(self.a._plan(), self.b._plan())
        self.assertIn('plan_accepted', [m['kind'] for m in self.a._read()['messages']])

if __name__=='__main__':unittest.main()
