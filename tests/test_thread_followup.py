import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from cratefit.cli import SAMPLES
from cratefit.desk import CrateDesk
from cratefit.schema import ContractError, encode

CLOCK = 20000
FULL_FACTS = {'pickup_depot': 'gallery-east', 'sculpture_cm': [58, 42, 36], 'handling_mode': 'upright',
              'required_crates': 2.0, 'haul_distance_cap': 24.0, 'sculpture_weight': 60.0}


def turn(query, at, facts, thread='session-1', actor='operator', scope='desk'):
    return {'query': query, 'at': at, 'actor': actor, 'scope': scope, 'limit': 5,
            'facts': facts, 'thread': thread}


def normalized(response):
    return json.loads(encode(response))


class TestThreadFollowup(TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.filename = Path(root.name) / 'counter.sqlite'
        self.engine = CrateDesk(self.filename)
        self.sample = json.loads(SAMPLES.read_text(encoding='utf-8'))
        self.engine.publish(self.sample['seed'])

    def refs(self, response):
        return [row['ref'] for row in response['result']]

    def lookup_count(self, thread='session-1'):
        with self.engine.journal.transaction() as db:
            return db.execute('SELECT count(*) FROM lookups WHERE thread=?', (thread,)).fetchone()[0]

    def test_followup_inherits_unstated_facts(self):
        first = self.engine.lookup(turn('石雕 防震箱 竖放', CLOCK, dict(FULL_FACTS)))
        self.assertEqual(self.refs(first), ['replacement-a'])
        followup = self.engine.lookup(turn('送东馆', CLOCK + 1, {}))
        self.assertCountEqual(self.refs(followup), self.refs(first))
        self.assertTrue(all('loading_instructions' in row for row in followup['result']))
        context = followup['context']['thread_context']
        self.assertEqual(sorted(FULL_FACTS), context['inherited'])
        self.assertEqual(context['overridden'], [])
        self.assertIn('送东馆', followup['context']['rewritten'])
        self.assertIn('石雕', followup['context']['rewritten'])

    def test_followup_overrides_restated_facts(self):
        first = self.engine.lookup(turn('石雕 防震箱 竖放', CLOCK, dict(FULL_FACTS, required_crates=3.0)))
        self.assertEqual(first['result'], [])
        followup = self.engine.lookup(turn('送东馆', CLOCK + 1, {'required_crates': 2.0}))
        self.assertEqual(self.refs(followup), ['replacement-a'])
        context = followup['context']['thread_context']
        self.assertEqual(context['overridden'], ['required_crates'])
        self.assertIn('sculpture_cm', context['inherited'])

    def test_query_measurement_in_followup_overrides_carried_value(self):
        facts = {name: value for name, value in FULL_FACTS.items() if name != 'required_crates'}
        first = self.engine.lookup(turn('石雕 防震箱 竖放 required_crates=3件', CLOCK, facts))
        self.assertEqual(first['result'], [])
        followup = self.engine.lookup(turn('送东馆 required_crates=2件', CLOCK + 1, {}))
        self.assertEqual(self.refs(followup), ['replacement-a'])
        self.assertEqual(followup['context']['quantities'], {'required_crates': 2.0})

    def test_retried_followup_replays_receipt(self):
        self.engine.lookup(turn('石雕 防震箱 竖放', CLOCK, dict(FULL_FACTS)))
        followup = turn('送东馆', CLOCK + 1, {})
        answer = self.engine.lookup(followup)
        retry = self.engine.lookup(followup)
        self.assertFalse(answer['replayed'])
        self.assertTrue(retry['replayed'])
        self.assertEqual(retry['request'], answer['request'])
        self.assertEqual(normalized(retry['result']), normalized(answer['result']))
        self.assertEqual(self.lookup_count(), 2)

    def test_withdrawn_crate_does_not_return_in_followup(self):
        first = self.engine.lookup(turn('石雕 防震箱 竖放', CLOCK, dict(FULL_FACTS)))
        self.assertIn('replacement-a', self.refs(first))
        sealed = self.engine.publish({'command': 'seal-damaged', 'expected': 1, 'reason': '封存损伤库箱',
                                      'withdrawals': {'replacement-a': True}})
        followup = self.engine.lookup(turn('送东馆', CLOCK + 1, {}))
        self.assertEqual(followup['revision'], sealed['revision'])
        self.assertNotIn('replacement-a', self.refs(followup))

    def test_quarantined_crate_does_not_return_in_followup(self):
        first = self.engine.lookup(turn('石雕 防震箱 竖放', CLOCK, dict(FULL_FACTS)))
        self.assertIn('replacement-a', self.refs(first))
        self.engine.publish({'command': 'hold-a', 'expected': 1, 'reason': '待复检禁止租配',
                             'operations': {'crate_hold': [
                                 {'ref': 'hold-a', 'starts': CLOCK + 1, 'target': 'replacement-a',
                                  'mode': 'deny', 'why': 'damage_hold'}]}})
        followup = self.engine.lookup(turn('送东馆', CLOCK + 2, {}))
        self.assertNotIn('replacement-a', self.refs(followup))
        self.assertEqual(followup['reasons'].get('crate_quarantined'), 1)

    def test_deleted_listing_does_not_return_in_followup(self):
        first = self.engine.lookup(turn('石雕 防震箱 竖放', CLOCK, dict(FULL_FACTS)))
        self.assertIn('replacement-a', self.refs(first))
        self.engine.publish({'command': 'retire-a', 'expected': 1, 'reason': '目录换版下架',
                             'operations': {'crate_stock': [{'ref': 'replacement-a', 'delete': True}]}})
        followup = self.engine.lookup(turn('送东馆', CLOCK + 1, {}))
        self.assertNotIn('replacement-a', self.refs(followup))

    def test_missing_dimensions_without_history_still_interrupts(self):
        facts = {name: value for name, value in FULL_FACTS.items() if name != 'sculpture_cm'}
        with self.assertRaises(ContractError) as seen:
            self.engine.lookup(turn('送东馆', CLOCK, facts, thread=None))
        self.assertEqual(seen.exception.code, 'invalid_dimensions')

    def test_thread_state_is_not_shared_across_actors(self):
        self.engine.lookup(turn('石雕 防震箱 竖放', CLOCK, dict(FULL_FACTS)))
        with self.assertRaises(ContractError) as seen:
            self.engine.lookup(turn('送东馆', CLOCK + 1, {}, actor='reviewer'))
        self.assertEqual(seen.exception.code, 'invalid_dimensions')
