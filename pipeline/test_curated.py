"""Small offline regressions for what the build assembles: curated records and X signals, and the ones it adds itself."""
import contextlib
import datetime as dt
import io
import json
import re
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import urllib.error

import autocurate
import registry
import xcurate
import xfetch
import xscore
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

    def test_attach_finds_every_story_its_patterns_match(self):
        """attach looks up candidate stories by word; it must still find each story that the record's pattern matches,
        including letters that re.I matches across scripts and terms matched without word boundaries."""
        records = [{'id': f'r{i}', 'org': org, 'first_reported': '2026-01-01', **extra} for i, (org, extra) in enumerate([
            ('Kaspersky', {}), ('Istanbul Airport', {}), ('Sushi Co', {}), ('AT&T', {}), ('Asahi Group', {}),
            ('Children’s Aid', {}), ('スノーピーク', {}), ('Σωτήρης Bank', {}), ('µSoft', {}),
            ('Nordic Bank', {'match': ['Nordic Bank', 'NB-Pay']}), ('Plain', {'exclude': ['Plain sailing']})])]
        titles = ['\u212aaspersky confirms breach', 'İstanbul Airport hit by attack', 'ſushi Co leaks orders',
                  'AT&T outage after hack', 'Asahi production halted', 'Group Asahi recovers', 'The Asahi Group says',
                  'Highland Children’s Aid breach', 'スノーピーク 個人情報流出', 'ΣΩΤΉΡΗΣ BANK breach', 'μSoft hacked',
                  'nb-pay wallet drained', 'Plain sailing for Plain Inc', 'Plainly a hack', 'Kasperskyish news']
        news = [{'title': t, 'source': f's{i}', 'url': f'https://example.test/{i}', 'date': '2026-01-02T00:00:00Z'}
                for i, t in enumerate(titles)]
        news[5]['outlets'] = [{**news[5], 'title': 'Other lead'}, {**news[6], 'url': 'https://example.test/6b'}]
        attached, _ = registry.attach({'incidents': records}, news, [], dt.datetime(2026, 1, 3, tzinfo=dt.timezone.utc))
        for r in attached:
            rx, ex = registry.pattern(r), registry._rx(r.get('exclude') or [])
            ok = lambda t: bool(rx.search(t)) and not (ex and ex.search(t))
            # a story matched only through an outlet is listed under that outlet's address
            hits = [n['url'] if ok(n['title'] + ' | ') else next((o['url'] for o in n.get('outlets', []) if ok(o['title'] + ' | ')), None)
                    for n in news]
            expected = {u for u in hits if u}
            self.assertEqual({s['url'] for s in r['stories']}, expected, r['org'])
            self.assertTrue(expected or r['org'] == 'Plain', r['org'])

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


# ---------------------------------------------------------------- X signals
X_EPOCH_MS = 1288834974657  # X status ids hold their creation time in milliseconds after this moment
NOT_INCIDENT = {'reason': 'Not about an incident.', 'incident': False, 'project': '', 'aliases': [], 'category': '',
                'subject': '', 'claim': '', 'amount_usd_claimed': 0, 'stance': '', 'evidence': '', 'note': ''}


def status_id(hours_ago):
    """The id of an X post written hours_ago hours before NOW."""
    return str((int((NOW - dt.timedelta(hours=hours_ago)).timestamp() * 1000) - X_EPOCH_MS) << 22)


def tweet_entry(pid, text, author='PeckShieldAlert', urls=(), note=None, note_urls=()):
    """A timeline entry in the shape of X's logged-out profile page, trimmed to the fields that matter here."""
    links = lambda pairs: [{'__typename': 'UrlsEntity', 'display_url': e[8:30], 'expanded_url': e, 'url': u} for u, e in pairs]
    result = {'__isTweetResult': 'Tweet', '__typename': 'Tweet', 'rest_id': pid,
              'core': {'user_results': {'result': {'__typename': 'User', 'core': {'name': author, 'screen_name': author}}}},
              'counts': {'favorite_count': 44, 'reply_count': 18, 'retweet_count': 6},
              'details': {'created_at_ms': (int(pid) >> 22) + X_EPOCH_MS, 'full_text': text},
              'legacy': {'lang': 'en'}, 'url_entities': links(urls)}
    if note:
        result['note_tweet'] = {'is_expandable': True, 'note_tweet_results': {'result': {
            '__typename': 'NoteTweet', 'text': note, 'entity_set': {'urls': links(note_urls)}}}}
    return {'content': {'__typename': 'TimelineTimelineItem', 'client_event_info': {'component': 'organic_tweets', 'element': 'tweet'},
                        'content': {'__typename': 'TimelineTweet', 'display_type': 'Tweet',
                                    'tweet_results': {'rest_id': pid, 'result': result}}},
            'entry_id': f'tweet-{pid}', 'sort_index': pid}


def profile_page(handle, entries, pinned=None):
    """A logged-out profile page. X embeds the result of each GraphQL query it built the page from, as a JavaScript
    string of JSON; the second one here is the timeline (UserOriginalsTimeline)."""
    instructions = [{'__typename': 'TimelineClearCache'}]
    if pinned:
        instructions.append({'__typename': 'TimelinePinEntry', 'entry': pinned})
    instructions += [{'__typename': 'TimelineAddEntries', 'entries': entries},
                     {'__typename': 'TimelineTerminateTimeline', 'direction': 'TopAndBottom'}]
    results = [{'data': {'user_result_by_screen_name': {'result': {'__typename': 'User', 'core': {'screen_name': handle}}}}},
               {'data': {'user_result_by_screen_name': {'result': {'__typename': 'User', 'profile_user_originals_timeline': {
                   'timeline': {'id': 'ProfileOriginalsProduct-Timeline', 'instructions': instructions}}}}}}]
    scripts = ''.join('<script nonce="t">($R=>$R[25].next($R[%d]={kind:1,requestId:%d,key:"q%d",result:$R[%d]={kind:0,'
                      'value:%s},name:"Q%d"}))($R["tsr"]);document.currentScript.remove()</script>' % (2 * n, n, n, 2 * n + 1, json.dumps(json.dumps(r)), n)
                      for n, r in enumerate(results))
    return f'<!DOCTYPE html><html lang="en"><head><title>{handle} / X</title></head><body>{scripts}</body></html>'


def xpost(handle, role, hours_ago, text):
    """A post as xfetch.collect returns it."""
    pid = status_id(hours_ago)
    url = f'https://x.com/{handle}/status/{pid}'
    return {'id': pid, 'handle': handle, 'role': role, 'created_at': xscore.post_time({'url': url}), 'text': text, 'url': url}


def incident(project, **fields):
    return {'reason': 'A named project was attacked.', 'incident': True, 'project': project, 'aliases': [], 'category': 'crypto',
            'subject': f'{project} was exploited', 'claim': f'The post says that {project} was exploited and funds were taken.',
            'amount_usd_claimed': 0, 'stance': 'report', 'evidence': 'none', 'note': f'Reports the {project} exploit.', **fields}


def x_signal(project, hours_ago, **fields):
    url = f'https://x.com/CertiKAlert/status/{status_id(hours_ago)}'
    return {'project': project, 'subject': f'{project} reports an incident', 'aliases': [], 'category': 'crypto',
            'claim': f'{project} reported an incident.', 'amount_usd_claimed': None,
            'posts': [{'url': url, 'role': 'security', 'stance': 'report', 'evidence': 'none', 'note': 'Reports it.'}],
            'postmortem': None, 'outcome': None, 'links': [], **fields}


class XFetchTest(unittest.TestCase):
    def fetch(self, directory, pages, state=None, **settings):
        """Run xfetch.collect over test accounts. pages maps a handle to its page or an exception, or to a list of
        those for successive requests."""
        root, calls, errors = Path(directory), [], []
        (root / 'x_accounts.json').write_text(json.dumps({'_doc': 'Test accounts.', 'MediaOne': 'media', 'Victim': 'official',
                                                           'InvOne': 'investigator', 'Agg': 'aggregator', 'SecOne': 'security',
                                                           'secone': 'security'}))
        if state is not None:
            (root / 'x_fetch_state.json').write_text(json.dumps(state))

        def get(url, timeout):
            handle = url.rsplit('/', 1)[1]
            calls.append(handle)
            reply = pages[handle].pop(0) if isinstance(pages[handle], list) else pages[handle]
            if isinstance(reply, Exception):
                raise reply
            return reply.encode()

        with mock.patch.multiple(xfetch, PACE=0, BACKOFF=0, **settings), contextlib.redirect_stdout(io.StringIO()):
            posts = xfetch.collect(NOW, get, errors, accounts_path=str(root / 'x_accounts.json'),
                                   state_path=str(root / 'x_fetch_state.json'))
        return posts, errors, calls, json.loads((root / 'x_fetch_state.json').read_text())['accounts']

    def test_profile_page_gives_the_accounts_recent_posts(self):
        recent, long, other, old, pinned = status_id(2), status_id(30), status_id(5), status_id(24 * 8), status_id(24 * 400)
        page = profile_page('PeckShieldAlert', [
            tweet_entry(recent, '#PeckShieldAlert @AcmeSwapFi was exploited for ~$1.2M &amp; funds moved https://t.co/a1',
                        urls=[('https://t.co/a1', 'https://bscscan.com/tx/0xabc')]),
            tweet_entry(other, 'A post by another account', author='SomeoneElse'),
            tweet_entry(long, '#PeckShieldAlert Beta Bridge timeline https://t.co/n0',
                        note='#PeckShieldAlert Beta Bridge timeline, all of it https://t.co/n1',
                        note_urls=[('https://t.co/n1', 'https://beta.example/postmortem')]),
            tweet_entry(old, '#PeckShieldAlert An older alert'),
        ], pinned=tweet_entry(pinned, 'Pinned introduction'))
        posts, ids = xfetch.parse(page, 'peckshieldalert', 'security', NOW)
        self.assertEqual(posts, [
            {'id': recent, 'handle': 'PeckShieldAlert', 'role': 'security', 'created_at': '2026-12-01T10:00:00Z',
             'text': '#PeckShieldAlert @AcmeSwapFi was exploited for ~$1.2M & funds moved https://bscscan.com/tx/0xabc',
             'url': f'https://x.com/PeckShieldAlert/status/{recent}'},
            {'id': long, 'handle': 'PeckShieldAlert', 'role': 'security', 'created_at': '2026-11-30T06:00:00Z',
             'text': '#PeckShieldAlert Beta Bridge timeline, all of it https://beta.example/postmortem',
             'url': f'https://x.com/PeckShieldAlert/status/{long}'}])
        # The newest-post bookkeeping uses all of the account's own unpinned posts, also those older than 7 days.
        self.assertEqual(ids, [recent, long, old])

    def test_fetch_retries_once_after_429_and_records_missed_posts(self):
        seen, sec, inv = status_id(48), [status_id(1), status_id(3)], status_id(6)
        limited = urllib.error.HTTPError('https://x.com/SecOne', 429, 'Too Many Requests', {}, None)
        pages = {'SecOne': [limited, profile_page('SecOne', [tweet_entry(i, f'Alert {i}', author='SecOne') for i in sec])],
                 'InvOne': profile_page('InvOne', [tweet_entry(inv, 'Funds moved', author='InvOne')]),
                 'MediaOne': '<!DOCTYPE html><html><body>Something went wrong. Try reloading.</body></html>'}
        with tempfile.TemporaryDirectory() as directory:
            posts, errors, calls, state = self.fetch(directory, pages, {'accounts': {'SecOne': {'newest': seen, 'gaps': 0, 'empty': 0}}})
        # Security firms first, then investigators, then media; official accounts, aggregators and repeats are not read.
        self.assertEqual(calls, ['SecOne', 'SecOne', 'InvOne', 'MediaOne'])
        self.assertEqual([(p['id'], p['role']) for p in posts], [(sec[0], 'security'), (sec[1], 'security'), (inv, 'investigator')])
        self.assertEqual(errors, [])  # one account in three without posts does not look like a block
        # All posts on SecOne's page are newer than the newest one seen before, so posts in between were missed.
        self.assertEqual(state, {'SecOne': {'newest': sec[0], 'gaps': 1, 'empty': 0}, 'InvOne': {'newest': inv, 'empty': 0},
                                 'MediaOne': {'empty': 1}})

    def test_failing_fetch_stops_with_one_error_line(self):
        down = urllib.error.URLError('timed out')
        with tempfile.TemporaryDirectory() as directory:
            posts, errors, calls, _ = self.fetch(directory, {'SecOne': down, 'InvOne': down, 'MediaOne': down}, MAX_EMPTY=2)
        self.assertEqual((posts, calls, len(errors)), ([], ['SecOne', 'InvOne'], 1))
        self.assertRegex(errors[0], r'^xfetch: 2 of 2 X accounts read gave no posts \(last: URLError.*\), 1 not read; X may block')


class XCurateTest(unittest.TestCase):
    def curate(self, directory, curated, posts, replies=None, env=PROXY):
        """Run the X signal stage once. replies maps text of a post to the model's answer about that post (the default
        answer is "not an incident"), or is an exception that every question raises."""
        calls, errors = [], []

        def urlopen(request, timeout=None):
            self.assertLess(len(request.data), 24 * 1024)  # the most that /__ai takes
            question = json.loads(request.data)['messages'][1]['content']
            calls.append(question)
            if isinstance(replies, Exception):
                raise replies
            reply = next((v for k, v in (replies or {}).items() if k in question), NOT_INCIDENT)
            return io.BytesIO(json.dumps({'response': reply}).encode())

        with mock.patch.object(autocurate.urllib.request, 'urlopen', urlopen), contextlib.redirect_stdout(io.StringIO()):
            out = xcurate.signals(curated, posts, NOW, errors, env=env, auto_path=str(Path(directory) / 'x_auto_signals.json'),
                                  cache_path=str(Path(directory) / 'x_cache.json'))
        return out, errors, calls

    def test_answer_validation_rejects_malformed_and_non_incidents(self):
        post = xpost('PeckShieldAlert', 'security', 2, '#PeckShieldAlert @AcmeSwapFi on #BNBChain was exploited, ~$1.2M lost')
        good = incident('Acme Swap', aliases=['AcmeSwapFi', 'acme swap', 'Unknown'], category='Crypto', amount_usd_claimed=1.2e6,
                        claim='PeckShield says Acme Swap was exploited on BNB Chain — about $1.2M was lost.')
        f = xcurate.parse(good, post)
        self.assertEqual((f['project'], f['aliases'], f['category'], f['amount_usd_claimed']), ('Acme Swap', ['AcmeSwapFi'], 'crypto', 1200000))
        self.assertNotIn('—', f['claim'])
        self.assertIsNone(xcurate.parse({**good, 'amount_usd_claimed': 0}, post)['amount_usd_claimed'])
        for bad in (NOT_INCIDENT, {**good, 'incident': 'yes'}, {**good, 'category': 'espionage'}, {**good, 'stance': 'retweet'},
                    {**good, 'evidence': 'video'}, {**good, 'project': 'Unknown'}, {**good, 'claim': ''},
                    {**good, 'aliases': 'AcmeSwapFi'}, {**good, 'amount_usd_claimed': 'lots'}, {**good, 'amount_usd_claimed': True},
                    {k: v for k, v in good.items() if k != 'project'}, None, 'incident',
                    {**good, 'project': 'Zeta Labs', 'aliases': ['Zeta']}):  # names a project that the post does not mention
            self.assertIsNone(xcurate.parse(bad, post), bad)

    def test_posts_join_curated_and_automatic_signals_and_are_asked_once(self):
        acme, gamma = x_signal('Acme Swap', 48), x_signal('Gamma Bank', 24 * 120)
        p_acme = xpost('PeckShieldAlert', 'security', 3, '#PeckShieldAlert @AcmeSwapFi was exploited for $1.2M')
        p_beta = xpost('zachxbt', 'investigator', 4, 'Beta Bridge was drained of $5M; the attacker is moving funds')
        p_more = xpost('TheBlock__', 'media', 2, '$BETA bridge exploit confirmed by the team')
        p_gamma = xpost('TheRecord_Media', 'media', 5, 'Gamma Bank hit by ransomware, systems offline')
        p_news = xpost('Reuters', 'media', 1, 'Ford to end car production in Germany')
        p_tip = xpost('piyokango', 'investigator', 6, 'フィッシング詐欺に注意してください。' + '不正アクセスの手口。' * 400)
        replies = {'AcmeSwapFi': incident('Acme Swap', aliases=['AcmeSwapFi']),
                   'Beta Bridge was drained': incident('Beta Bridge', aliases=['BETA'], amount_usd_claimed=5e6, evidence='onchain'),
                   '$BETA': incident('BETA', stance='confirm'),
                   'Gamma Bank': incident('Gamma Bank', category='ransomware', subject='Gamma Bank hit by ransomware')}
        posts = [p_news, p_acme, p_beta, p_more, p_gamma, p_tip]
        with tempfile.TemporaryDirectory() as directory:
            out, errors, calls = self.curate(directory, [acme, gamma], posts, replies)
            saved = json.loads(Path(directory, 'x_auto_signals.json').read_text())['signals']
            asked = json.loads(Path(directory, 'x_cache.json').read_text())
            again, errors_again, calls_again = self.curate(directory, [acme, gamma], posts, replies)
        self.assertEqual((len(calls), errors), (5, []))  # 5 posts name an attack; one question each
        self.assertNotIn(p_news['id'], asked)
        self.assertEqual((asked[p_tip['id']]['signal'], asked[p_acme['id']]['signal']), (None, 'Acme Swap'))
        # The curated signal gets the new post for scoring; the curated data itself does not change.
        self.assertEqual([p['url'] for p in out[0]['posts']], [acme['posts'][0]['url'], p_acme['url']])
        self.assertEqual(len(acme['posts']), 1)
        self.assertIs(out[1], gamma)  # its last post is 120 days old, so a new post starts a new signal
        auto = {s['project']: s for s in out[2:]}
        self.assertEqual((sorted(auto), [s.get('auto') for s in out]), (['Beta Bridge', 'Gamma Bank'], [None, None, True, True]))
        beta = auto['Beta Bridge']
        self.assertEqual([(p['url'], p['role'], p['stance'], p['evidence']) for p in beta['posts']],
                         [(p_beta['url'], 'investigator', 'report', 'onchain'), (p_more['url'], 'media', 'confirm', 'none')])
        self.assertEqual((beta['aliases'], beta['amount_usd_claimed']), (['BETA'], 5000000))
        self.assertEqual(sorted((s['project'], len(s['posts'])) for s in saved), [('Acme Swap', 1), ('Beta Bridge', 2), ('Gamma Bank', 1)])
        self.assertEqual((calls_again, errors_again, again), ([], [], out))
        # Scoring keeps the mark, so the site can show it.
        scored = xscore.score_signals(again, [], [], [], [], str(Path(__file__).with_name('x_accounts.json')), NOW)
        self.assertEqual(sorted(s['project'] for s in scored if s.get('auto')), ['Beta Bridge', 'Gamma Bank'])

    def test_failed_question_waits_for_the_next_build(self):
        post = xpost('CyversAlerts', 'security', 3, 'Delta Vault exploited: about $300K drained')
        replies = {'Delta Vault': incident('Delta Vault')}
        with tempfile.TemporaryDirectory() as directory:
            out, errors, calls = self.curate(directory, [], [post], urllib.error.URLError('timed out'))
            self.assertEqual((out, len(calls), len(errors)), ([], 1, 1))
            self.assertTrue(errors[0].startswith('xcurate: 1 of 1 questions failed, 1 X posts left for the next build'), errors)
            # By the next build the post has left the account's page, but it still waits for its answer.
            out, errors, calls = self.curate(directory, [], [], replies)
            self.assertEqual(([s['project'] for s in out], len(calls), errors), (['Delta Vault'], 1, []))
            out, errors, calls = self.curate(directory, [], [], replies)
        self.assertEqual(([s['project'] for s in out], calls, errors), (['Delta Vault'], [], []))

    def test_without_a_proxy_signals_stay_and_nothing_is_asked(self):
        kept, expired = x_signal('Epsilon Pay', 30, auto=True), x_signal('Old Works', 24 * 100, auto=True)
        post = xpost('zachxbt', 'investigator', 2, 'Zeta Exchange hot wallet drained')
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, 'x_auto_signals.json').write_text(json.dumps({'signals': [kept, expired, {'project': 7}]}))
            out, errors, calls = self.curate(directory, [], [post], env={})
        self.assertEqual(([s['project'] for s in out], calls), (['Epsilon Pay'], []))
        self.assertEqual(errors, ['xcurate: CYBER_AI_URL and CYBER_AI_TOKEN are not set; 1 X posts not checked'])


if __name__ == '__main__':
    unittest.main()
