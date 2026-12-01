"""Small offline regressions for the incident assembly path: curated records and the ones the build adds itself."""
import contextlib
import datetime as dt
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import urllib.error

import autocurate
import registry
from check_curated import validate

NOW = dt.datetime(2026, 12, 1, 12, tzinfo=dt.timezone.utc)
PROXY = {'CYBER_AI_URL': 'https://proxy.test/__ai', 'CYBER_AI_TOKEN': 'test-token'}


def cluster(title, slug, outlets=3, date='2026-12-01T08:00:00Z'):
    url = f'https://example.test/{slug}'
    rows = [{'source': f'Outlet {i}', 'url': f'{url}/{i}' if i else url, 'date': date, 'title': title} for i in range(outlets)]
    return {'title': title, 'source': 'Outlet 0', 'url': url, 'date': date, 'latest': date, 'outlets': rows, 'n_outlets': outlets}


def answer(org='Acme Rockets', **fields):
    return {'reason': 'A named company reports a breach.', 'incident': True, 'org': org,
            'title': f'{org} says attackers copied customer records', 'type': 'data breach', 'sector': 'manufacturing',
            'country': 'US', 'status': 'confirmed', 'confirmed': True,
            'summary': f'{org} said attackers copied customer names and email addresses.', 'match': [org], **fields}


def auto_record(org, first_reported):
    slug = org.lower().replace(' ', '-')
    return {'id': f'auto-{slug}-{first_reported[:10]}', 'org': org, 'title': f'{org} incident', 'first_reported': first_reported,
            'type': 'data breach', 'status': 'claimed', 'summary': f'{org} reported an incident.', 'match': [org],
            'sources': [], 'updates': [], 'auto': True}


class CuratedPipelineTest(unittest.TestCase):
    def test_registry_merge_attachment_and_triage(self):
        first = '2026-01-02'
        current = {'id': 'example', 'org': 'Example Labs', 'first_reported': first}
        older = {'id': 'other', 'org': 'Other Labs', 'first_reported': '2025-12-01'}
        with tempfile.TemporaryDirectory() as directory:
            live = Path(directory) / 'incidents.json'
            live.write_text(json.dumps({'incidents': [current]}))
            live.with_name('incidents_archive.json').write_text(json.dumps({
                'incidents': [{**current, 'org': 'Stale name'}, older],
            }))
            merged = registry.load(live)
        self.assertEqual(merged['incidents'], [current, older])

        def story(title, slug, date=first):
            return {'title': title, 'source': slug, 'url': f'https://example.test/{slug}', 'date': date}

        matching = story('Example Labs discloses incident', 'matching')
        mixed = {**story('Unrelated lead', 'lead'), 'outlets': [matching]}
        unknown = story('Unmatched report', 'unknown')
        old = story('Example Labs announces new office', 'old', '2025-12-15')
        notice = {**story('Disclosure', 'notice'), 'org': 'Example Labs'}
        now = dt.datetime(2026, 1, 3, tzinfo=dt.timezone.utc)
        attached, unmatched = registry.attach(merged, [mixed, unknown, old], [notice], now)
        self.assertEqual(attached[0]['id'], 'example')
        self.assertEqual([s['url'] for s in attached[0]['stories']], [matching['url']])
        self.assertEqual(attached[0]['n_outlets'], 1)
        self.assertEqual(attached[0]['notices'], [notice])
        self.assertEqual(unmatched, [unknown, old])
        self.assertEqual([r['url'] for r in registry.triage_queue(unmatched, now)], [unknown['url']])

    def test_invalid_data_names_file_and_row(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'incidents.json').write_text('{"incidents":[{"id":7}]}')
            with self.assertRaisesRegex(ValueError, r'incidents\.json\.incidents\[0\]\.id:'):
                validate(root)


class AutoCurateTest(unittest.TestCase):
    def build(self, directory, news, replies=None, env=PROXY, curated=()):
        """Run the registry stage once. replies maps text of a question to the model's answer, or to an exception."""
        calls, errors = [], []

        def urlopen(request, timeout=None):
            question = json.loads(request.data)['messages'][1]['content']
            calls.append(question)
            reply = next(v for k, v in (replies or {}).items() if k in question)
            if isinstance(reply, Exception):
                raise reply
            return io.BytesIO(json.dumps({'response': reply}).encode())

        with mock.patch.object(autocurate.urllib.request, 'urlopen', urlopen), contextlib.redirect_stdout(io.StringIO()):
            recs, unmatched = autocurate.attach({'incidents': list(curated)}, news, [], NOW, errors, env=env,
                                                auto_path=str(Path(directory) / 'auto_incidents.json'),
                                                cache_path=str(Path(directory) / 'auto_cache.json'))
        return recs, unmatched, errors, calls

    def test_answer_validation_rejects_malformed_and_non_incidents(self):
        texts = ['Acme Rockets confirms data breach | ']
        fields = autocurate.parse(answer(confirmed=False, country='us', summary='Acme Rockets said attackers — a known group — copied records.'), texts)
        self.assertEqual((fields['status'], fields['country'], fields['match']), ('claimed', 'US', ['Acme Rockets']))
        self.assertNotIn('—', fields['summary'])
        for bad in (answer(incident=False), answer(incident='yes'), answer(type='espionage'), answer(status='rumour'),
                    answer(org='Unknown'), answer(summary=''), answer(match='Acme Rockets'),
                    {k: v for k, v in answer().items() if k != 'org'},
                    answer(org='Hackers', match=['data breach', 'hackers']),
                    answer(org='Zeta Labs')):  # names an organisation that the story does not mention
            self.assertIsNone(autocurate.parse(bad, texts), bad)
        # On its own, a word that headlines also use in lower case would claim unrelated stories.
        self.assertIsNone(autocurate.parse(answer(org='Target'), ['Hackers hit Target stores | '], {'target'}))

    def test_curated_records_win_and_same_organisation_stories_merge(self):
        curated = {'id': 'acme-breach', 'org': 'Acme Rockets', 'title': 'Acme Rockets breach', 'first_reported': '2026-11-30',
                   'type': 'data breach', 'status': 'confirmed', 'summary': 'Curated.', 'match': ['Acme Rockets breach'],
                   'sources': [], 'updates': []}
        acme = cluster('Acme Rockets confirms cyberattack', 'acme')
        beta = cluster('Beta Bank systems hit by ransomware', 'beta', outlets=5)
        earlier = cluster('Hackers leak Beta Bank customer files', 'beta-leak', date='2026-11-29T10:00:00Z')
        replies = {'Acme': answer('Acme Rockets Inc.', match=['Acme Rockets']), 'Beta': answer('Beta Bank')}
        with tempfile.TemporaryDirectory() as directory:
            stale = auto_record('Acme Rockets', '2026-11-30T09:00:00Z')
            Path(directory, 'auto_incidents.json').write_text(json.dumps({'incidents': [stale]}))
            recs, unmatched, errors, calls = self.build(directory, [acme, beta, earlier], replies, curated=[curated])
            saved = json.loads(Path(directory, 'auto_incidents.json').read_text())['incidents']
            asked = json.loads(Path(directory, 'auto_cache.json').read_text())
        self.assertEqual((len(calls), errors), (3, []))
        self.assertEqual([r['id'] for r in saved], ['auto-beta-bank-2026-11-29'])
        auto = [r for r in recs if r.get('auto')]
        self.assertEqual([(r['id'], r['first_reported']) for r in auto], [('auto-beta-bank-2026-11-29', earlier['date'])])
        self.assertEqual({s['url'] for s in auto[0]['stories']}, {beta['url'], earlier['url']})
        self.assertEqual([n['url'] for n in unmatched], [acme['url']])
        self.assertEqual(asked[acme['url']]['id'], 'acme-breach')

    def test_answered_stories_are_not_asked_again(self):
        news = [cluster('Gamma Health confirms data breach', 'gamma'),
                cluster('Opinion: why breaches keep happening', 'opinion', outlets=4)]
        replies = {'Gamma Health': answer('Gamma Health'), 'Opinion': {**answer(), 'incident': False}}
        with tempfile.TemporaryDirectory() as directory:
            first, unmatched, _, calls = self.build(directory, news, replies)
            self.assertEqual(len(calls), 2)
            self.assertEqual([n['url'] for n in unmatched], [news[1]['url']])
            again, _, errors, calls = self.build(directory, news, replies)
        self.assertEqual((calls, errors), ([], []))
        auto = [(r['id'], [s['url'] for s in r['stories']]) for r in first if r.get('auto')]
        self.assertEqual(auto, [('auto-gamma-health-2026-12-01', [news[0]['url']])])
        self.assertEqual([(r['id'], [s['url'] for s in r['stories']]) for r in again if r.get('auto')], auto)

    def test_without_a_working_proxy_records_stay_and_the_story_is_asked_later(self):
        kept, expired = auto_record('Delta Air', '2026-11-28T00:00:00Z'), auto_record('Old Works', '2026-08-01T00:00:00Z')
        news = [cluster('Epsilon Telecom outage blamed on hackers', 'epsilon')]
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, 'auto_incidents.json').write_text(json.dumps({'incidents': [kept, expired]}))
            for env, replies, asked in (({}, None, 0), (PROXY, {'Epsilon': urllib.error.URLError('timed out')}, 1)):
                recs, unmatched, errors, calls = self.build(directory, news, replies, env=env)
                self.assertEqual(len(calls), asked)
                self.assertEqual([r['id'] for r in recs if r.get('auto')], [kept['id']])
                self.assertEqual([n['url'] for n in unmatched], [news[0]['url']])
                self.assertEqual(len(errors), 1)
                self.assertTrue(errors[0].startswith('autocurate: '), errors)
            recs, unmatched, errors, calls = self.build(directory, news, {'Epsilon': answer('Epsilon Telecom')})
        self.assertEqual((len(calls), errors, unmatched), (1, [], []))
        self.assertEqual({r['id'] for r in recs if r.get('auto')}, {kept['id'], 'auto-epsilon-telecom-2026-12-01'})


if __name__ == '__main__':
    unittest.main()
