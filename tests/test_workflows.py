"""Isolated API checks; all records and media live in a temporary directory."""

import contextlib
import csv
import io
import json
import os
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import wave
from pathlib import Path

import server


class QuietHandler(server.Handler):
    def log_message(self, _format, *_args):
        pass


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.original = (server.DATA, server.MEDIA, server.DBPATH, server.db, server._SECRET)
        self.temp = tempfile.TemporaryDirectory(prefix='tts_test_')
        server.DATA = Path(self.temp.name)
        server.MEDIA = server.DATA / 'media'
        server.DBPATH = server.DATA / 'annotations.db'
        self.connections = []

        def tracked_db():
            conn = sqlite3.connect(server.DBPATH, timeout=20, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA foreign_keys=ON')
            conn.execute('PRAGMA busy_timeout=20000')
            self.connections.append(conn)
            return conn

        server.db = tracked_db
        self.old_password = os.environ.get('TTS_ADMIN_PASSWORD')
        os.environ['TTS_ADMIN_PASSWORD'] = 'temporary-test-password'
        with contextlib.redirect_stdout(io.StringIO()):
            server.setup()
        self.http = server.ThreadingHTTPServer(('127.0.0.1', 0), QuietHandler)
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.thread.start()
        self.base = f'http://127.0.0.1:{self.http.server_port}'
        status, _, headers = self.request('/api/login', 'POST',
                                          {'username': 'admin', 'password': 'temporary-test-password'})
        self.assertEqual(status, 200)
        self.admin = headers['Set-Cookie'].split(';')[0]

    def tearDown(self):
        self.http.shutdown()
        self.http.server_close()
        self.thread.join(timeout=3)
        for conn in self.connections:
            conn.close()
        server.DATA, server.MEDIA, server.DBPATH, server.db, server._SECRET = self.original
        if self.old_password is None:
            os.environ.pop('TTS_ADMIN_PASSWORD', None)
        else:
            os.environ['TTS_ADMIN_PASSWORD'] = self.old_password
        self.temp.cleanup()

    def request(self, path, method='GET', body=None, cookie=None):
        data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
        headers = {}
        if cookie:
            headers['Cookie'] = cookie
        if data is not None and not isinstance(body, bytes):
            headers['Content-Type'] = 'application/json'
        request = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                content = response.read()
                if response.headers.get('Content-Type', '').startswith('application/json') and content:
                    content = json.loads(content)
                return response.status, content, response.headers
        except urllib.error.HTTPError as error:
            content = error.read()
            return error.code, json.loads(content) if content else {}, error.headers

    def evaluator(self, username):
        status, _, _ = self.request('/api/admin/users', 'POST',
                                    {'username': username, 'password': 'temporary-test-password'}, self.admin)
        self.assertEqual(status, 201)
        status, data, headers = self.request('/api/login', 'POST',
                                             {'username': username, 'password': 'temporary-test-password'})
        self.assertEqual(status, 200)
        return data['user'], headers['Set-Cookie'].split(';')[0]

    def audio_url(self):
        with io.BytesIO() as buffer:
            with wave.open(buffer, 'wb') as audio:
                audio.setnchannels(1)
                audio.setsampwidth(2)
                audio.setframerate(8000)
                audio.writeframes(b'\0\0' * 800)
            content = buffer.getvalue()
        status, data, _ = self.request('/api/admin/upload?filename=sample.wav', 'POST', content, self.admin)
        self.assertEqual(status, 201)
        return data['audio_url']

    def sample(self, sample_id, audio_url):
        return self.request('/api/admin/sample', 'POST',
                            {'sample_id': sample_id, 'target_text': 'Văn bản kiểm tra.',
                             'audio_url': audio_url, 'kind': 'speech', 'model': 'test-tts',
                             'private_metadata': {'model_id': 'operator-only'}}, self.admin)

    def test_source_validation_and_media_access(self):
        status, _, _ = self.request('/api/admin/upload?filename=bad.wav', 'POST', b'not audio', self.admin)
        self.assertEqual(status, 400)
        audio_url = self.audio_url()
        self.assertEqual(self.request(audio_url)[0], 401)
        status, _, headers = self.request(audio_url, cookie=self.admin)
        self.assertEqual(status, 200)
        self.assertEqual(headers['Content-Type'], 'audio/wav')
        for payload in (
            {'sample_id': None, 'target_text': 'Text', 'audio_url': audio_url},
            {'sample_id': 'x', 'target_text': None, 'audio_url': audio_url},
            {'sample_id': 'x', 'target_text': 'Text', 'audio_url': '/media/nonexistent.wav'},
        ):
            self.assertEqual(self.request('/api/admin/sample', 'POST', payload, self.admin)[0], 400)
        self.assertEqual(self.sample('valid', audio_url)[0], 201)

    def test_only_single_audio_is_available(self):
        url = self.audio_url()
        self.assertEqual(self.sample('sample_a', url)[0], 201)
        self.assertEqual(self.sample('sample_b', url)[0], 201)
        _, cookie = self.evaluator('singleonly')
        self.assertEqual(self.request('/api/next?workflow=pair', cookie=cookie)[0], 409)
        self.assertEqual(self.request('/api/draft', 'POST',
                                      {'workflow': 'pair', 'item_token': 'x', 'content': {}}, cookie)[0], 409)
        self.assertEqual(self.request('/api/submit', 'POST',
                                      {'workflow': 'pair', 'item_token': 'x', 'status': 'completed'}, cookie)[0], 409)
        self.assertEqual(self.request('/api/admin/pair', 'POST',
                                      {'pair_id': 'old', 'sample_a_id': 'sample_a',
                                       'sample_b_id': 'sample_b',  }, self.admin)[0], 409)
        self.assertEqual(self.request('/api/admin/export?kind=pair_annotations', cookie=self.admin)[0], 400)
        self.assertNotIn('pair', self.request('/api/admin/quality', cookie=self.admin)[1])
        self.assertNotIn('pairs', self.request('/api/admin/data', cookie=self.admin)[1])

    def test_progress_flags_and_revision_preserve_ownership(self):
        audio = self.audio_url()
        self.assertEqual(self.request('/api/admin/mixing', 'POST',
                                      {'session_count': 1}, self.admin)[0], 200)
        for sample_id in ('first', 'second', 'third'):
            self.assertEqual(self.sample(sample_id, audio)[0], 201)
        self.assertEqual(self.sample('fourth', audio)[0], 201)
        _, first_cookie = self.evaluator('reviewerone')
        _, second_cookie = self.evaluator('reviewertwo')
        progress = self.request('/api/evaluator/progress', cookie=first_cookie)[1]
        self.assertEqual((progress['completed'], progress['total']), (0, 4))
        self.assertEqual([x['position'] for x in progress['items']], [1, 2, 3, 4])
        self.assertNotIn('sample_id', progress['items'][0])
        token = progress['items'][1]['item_token']
        self.assertEqual(self.request('/api/evaluator/item?token=' + token,
                                      cookie=first_cookie)[0], 200)
        opened = self.request('/api/evaluator/item?token=' + token,
                              cookie=first_cookie)[1]
        self.assertEqual(opened['position'], 2)
        self.assertNotIn('sample_id', opened['item'])
        self.assertNotIn('private_metadata', opened['item'])
        self.assertTrue({'kind','model','kind_model'}.isdisjoint(opened['item']))
        self.assertEqual(self.request('/api/evaluator/flag', 'POST',
                                      {'item_token': token, 'flagged': True},
                                      first_cookie)[0], 200)
        self.assertTrue(self.request('/api/evaluator/progress', cookie=first_cookie)[1]['items'][1]['flagged'])
        self.assertFalse(self.request('/api/evaluator/progress', cookie=second_cookie)[1]['items'][1]['flagged'])
        self.assertEqual(self.request('/api/evaluator/item?token=' + token,
                                      cookie=second_cookie)[0], 404)
        labels = {'workflow': server.ACTIVE_WORKFLOW, 'item_token': token, 'status': 'completed',
                  **{key: [] for key in server.MICRO_GROUPS},
                  **{key: 1 for key in server.SCORES}}
        self.assertEqual(self.request('/api/submit', 'POST', labels, first_cookie)[0], 200)
        self.assertEqual(self.request('/api/submit', 'POST', {**labels, 'edit': True}, first_cookie)[0], 409)
        reopened = self.request('/api/evaluator/item?token=' + token,
                                cookie=first_cookie)[1]
        self.assertEqual(reopened['submission']['status'], 'completed')
        self.assertEqual(reopened['draft']['emphasis'], 1)
        self.assertEqual(self.request('/api/submit', 'POST',
                                      {**labels, 'emphasis': 2, 'edit': True}, first_cookie)[0], 200)
        current = self.request('/api/admin/export?kind=single_annotations', cookie=self.admin)[1]
        rows = [json.loads(line) for line in current.decode().splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['emphasis'], 2)
        history = self.request('/api/admin/export?kind=submission_revisions', cookie=self.admin)[1]
        revisions = [json.loads(line) for line in history.decode().splitlines()]
        self.assertEqual(len(revisions), 1)
        self.assertEqual(revisions[0]['emphasis'], 1)
        self.assertEqual(revisions[0]['username'], 'reviewerone')
        self.assertEqual(self.request('/api/admin/export?kind=submission_revisions', cookie=second_cookie)[0], 403)
        self.assertEqual(self.request('/api/evaluator/progress', cookie=first_cookie)[1]['completed'], 1)

    def test_admin_dashboard_group_filters_and_evaluator_logs(self):
        audio = self.audio_url()
        self.assertEqual(self.request('/api/admin/mixing', 'POST',
                                      {'session_count': 1}, self.admin)[0], 200)
        for sample_id, style, model, group in [('neutral_a', 'neutral', 'model-a', 'first'),
                                               ('neutral_b', 'neutral', 'model-a', 'next'),
                                               ('fast_a', 'fast', 'model-b', 'first')]:
            status, _, _ = self.request('/api/admin/sample', 'POST',
                {'sample_id': sample_id, 'target_text': 'Văn bản thật.',
                 'audio_url': audio, 'kind': 'speech', 'model': model,
                 'private_metadata': {'style_id': style, 'script_group': group}}, self.admin)
            self.assertEqual(status, 201)
        first_user, first = self.evaluator('dashboardone')
        second_user, second = self.evaluator('dashboardtwo')
        self.assertEqual(self.request('/api/admin/dashboard', cookie=first)[0], 403)
        tokens = {name: server.task_token(first_user['id'], server.ACTIVE_WORKFLOW, name)
                  for name in ('neutral_a', 'neutral_b', 'fast_a')}
        token = tokens['neutral_a']
        self.assertEqual(self.request('/api/evaluator/item?token=' + token, cookie=first)[0], 200)
        self.assertEqual(self.request('/api/evaluator/event', 'POST',
            {'item_token': token, 'event_type': 'audio_play'}, first)[0], 200)
        self.assertEqual(self.request('/api/evaluator/event', 'POST',
            {'item_token': token, 'event_type': 'step_change', 'step': 1}, first)[0], 200)
        self.assertEqual(self.request('/api/evaluator/event', 'POST',
            {'item_token': token, 'event_type': 'made_up'}, first)[0], 400)
        self.assertEqual(self.request('/api/evaluator/event', 'POST',
            {'item_token': token, 'event_type': 'audio_play'}, second)[0], 404)
        exported_events = self.request('/api/admin/export?kind=evaluator_events', cookie=self.admin)[1]
        event_rows = [json.loads(line) for line in exported_events.decode().splitlines()]
        self.assertEqual({row['event_type'] for row in event_rows},
                         {'sample_open', 'audio_play', 'step_change'})
        self.assertEqual(self.request('/api/admin/export?kind=evaluator_events', cookie=first)[0], 403)
        labels = {'workflow': server.ACTIVE_WORKFLOW, 'status': 'completed',
                  **{key: [] for key in server.MICRO_GROUPS}}
        for name, value in [('neutral_a', 2), ('fast_a', 0)]:
            item_token = tokens[name]
            if name != 'neutral_a':
                self.assertEqual(self.request('/api/evaluator/item?token=' + item_token,
                                              cookie=first)[0], 200)
            self.assertEqual(self.request('/api/submit', 'POST',
                {**labels, 'item_token': item_token,
                 **{key: value for key in server.SCORES}}, first)[0], 200)
        invalid_token = server.task_token(second_user['id'], server.ACTIVE_WORKFLOW, 'neutral_b')
        self.assertEqual(self.request('/api/evaluator/item?token=' + invalid_token,
                                      cookie=second)[0], 200)
        self.assertEqual(self.request('/api/submit', 'POST',
            {'workflow': server.ACTIVE_WORKFLOW, 'item_token': invalid_token, 'status': 'invalid',
             'status_reason': 'Audio không phát được'}, second)[0], 200)
        status, data, _ = self.request('/api/admin/dashboard', cookie=self.admin)
        self.assertEqual(status, 200)
        self.assertEqual(data['group_by'], 'kind_model')
        self.assertEqual(data['overall']['sample_count'], 3)
        self.assertEqual(data['overall']['completed_labels'], 2)
        self.assertEqual(data['overall']['missing_labels'], 4)
        groups = {row['group']: row for row in data['groups']}
        self.assertEqual(groups['speech_model-a']['score_means']['emphasis'], 2)
        self.assertEqual(groups['speech_model-a']['status_counts']['invalid'], 1)
        self.assertEqual(groups['speech_model-b']['score_means']['emphasis'], 0)
        evaluator = self.request('/api/admin/dashboard/evaluator?username=dashboardone',
                                 cookie=self.admin)[1]
        self.assertEqual(evaluator['event_counts']['sample_open'], 2)
        self.assertEqual(evaluator['event_counts']['audio_play'], 1)
        self.assertEqual(evaluator['event_counts']['step_change'], 1)
        self.assertEqual(evaluator['summary']['status_counts']['completed'], 2)
        self.assertEqual(len(evaluator['daily']), 1)
        evaluator_by_script = self.request('/api/admin/dashboard/evaluator?'
                                           'username=dashboardone&group_by=script_group',
                                           cookie=self.admin)[1]
        self.assertEqual({row['group'] for row in evaluator_by_script['groups']}, {'first'})
        status, filtered, _ = self.request(
            '/api/admin/dashboard/group?group=speech_model-a'
            '&pattern=neutral_*&score_metric=emphasis&minimum=2&maximum=2', cookie=self.admin)
        self.assertEqual(status, 200)
        self.assertEqual([row['sample_id'] for row in filtered['samples']], ['neutral_a'])
        self.assertEqual(filtered['summary']['completed_labels'], 1)
        status, detail, _ = self.request(
            '/api/admin/dashboard/detail?group_by=style_id', cookie=self.admin)
        self.assertEqual(status, 200)
        self.assertEqual({row['group'] for row in detail['samples']}, {'neutral', 'fast'})
        self.assertEqual({row['kind_model'] for row in detail['samples']}, {'speech_model-a','speech_model-b'})
        self.assertEqual(detail['summary']['sample_count'], 3)
        status, detail = self.request(
            '/api/admin/dashboard/detail?group=speech_model-a',
            cookie=self.admin)[:2]
        self.assertEqual(status, 200)
        self.assertEqual({row['sample_id'] for row in detail['samples']}, {'neutral_a', 'neutral_b'})
        self.assertEqual(detail['summary']['sample_count'], 2)
        self.assertEqual(self.request('/api/admin/dashboard/group?group=speech_model-a'
                                      '&score_metric=emphasis&maximum=1', cookie=self.admin)[1]['samples'], [])
        self.assertEqual(self.request('/api/admin/dashboard/group?group=speech_model-a'
                                      '&minimum=1', cookie=self.admin)[0], 400)
        by_script = self.request('/api/admin/dashboard?group_by=script_group',
                                 cookie=self.admin)[1]
        self.assertEqual({row['group'] for row in by_script['groups']}, {'first', 'next'})
        self.assertEqual(self.request('/api/admin/dashboard', cookie=self.admin)[1]['overall']['sample_count'], 3)

    def test_single_validation_statuses_and_drafts(self):
        url = self.audio_url()
        self.assertEqual(self.sample('single', url)[0], 201)
        user, cookie = self.evaluator('personone')
        status, queue, _ = self.request('/api/next?workflow=' + server.ACTIVE_WORKFLOW + '', cookie=cookie)
        self.assertEqual(status, 200)
        self.assertNotIn('sample_id', queue['item'])
        self.assertNotIn('reference_audio_url', queue['item'])
        self.assertNotIn('style_instruction', queue['item'])
        token = queue['task_token']
        self.assertEqual(self.request('/api/admin/export?kind=samples', cookie=cookie)[0], 403)
        self.assertEqual(self.request('/api/draft', 'POST',
                                      {'workflow': server.ACTIVE_WORKFLOW, 'item_token': token,
                                       'content': {'reading_pronunciation': ['omission'], 'note': 'resume'}}, cookie)[0], 200)
        self.assertEqual(self.request('/api/next?workflow=' + server.ACTIVE_WORKFLOW + '', cookie=cookie)[1]['draft']['note'], 'resume')
        self.assertEqual(server.SCORES, ['pause_placement', 'rhythm_speed', 'emphasis'])
        scores = {key: 1 for key in server.SCORES}
        base = {'workflow': server.ACTIVE_WORKFLOW, 'item_token': token, 'status': 'completed',
                'reading_pronunciation': ['omission'], 'timing': [], 'signal': [], **scores}
        self.assertEqual(self.request('/api/submit', 'POST', {**base, 'timing': None}, cookie)[0], 400)
        self.assertEqual(self.request('/api/submit', 'POST', {**base, 'expressiveness': 5}, cookie)[0], 400)
        self.assertEqual(self.request('/api/submit', 'POST', {**base, 'emphasis': None}, cookie)[0], 400)
        self.assertEqual(self.request('/api/submit', 'POST', {**base, 'signal': [{}]}, cookie)[0], 400)
        self.assertEqual(self.request('/api/submit', 'POST', {**base, 'signal': ['omission']}, cookie)[0], 400)
        self.assertEqual(self.request('/api/submit', 'POST', {**base, 'emphasis': 3}, cookie)[0], 400)
        self.assertEqual(self.request('/api/submit', 'POST', {**base, 'confidence': 'high'}, cookie)[0], 200)
        self.assertEqual(self.request('/api/submit', 'POST', base, cookie)[0], 409)
        for name, status_name in [('persontwo', 'invalid'), ('personthree', 'skipped')]:
            _, other = self.evaluator(name)
            queue = self.request('/api/next?workflow=' + server.ACTIVE_WORKFLOW + '', cookie=other)[1]
            status, _, _ = self.request('/api/submit', 'POST',
                                        {'workflow': server.ACTIVE_WORKFLOW, 'item_token': queue['task_token'],
                                         'status': status_name, 'status_reason': 'test reason',
                                         'confidence': 'low'}, other)
            self.assertEqual(status, 200)
        qc = self.request('/api/admin/quality', cookie=self.admin)[1]
        self.assertEqual(qc['single']['status_counts'], {'completed': 1, 'invalid': 1, 'skipped': 1})
        raw = self.request('/api/admin/export?kind=single_annotations', cookie=self.admin)[1]
        self.assertEqual(len(raw.splitlines()), 3)
        completed = [json.loads(line) for line in raw.splitlines() if b'"status":"completed"' in line][0]
        self.assertEqual({key for key in server.SCORES if key in completed}, set(server.SCORES))
        self.assertEqual(completed['reading_pronunciation'], ['omission'])
        self.assertNotIn('expressiveness', completed)
        self.assertTrue(all(row['confidence'] == 'low' for row in
                            (json.loads(line) for line in raw.splitlines() if b'"status":"completed"' not in line)))

    def test_all_evaluators_share_one_dataset(self):
        url = self.audio_url()
        self.assertEqual(self.sample('one', url)[0], 201)
        self.assertEqual(self.sample('two', url)[0], 201)
        for number in range(4):
            _, cookie = self.evaluator(f'rater{number}')
            for _ in range(2):
                queue = self.request('/api/next', cookie=cookie)[1]
                self.assertIsNotNone(queue['item'])
                payload = {'workflow': server.ACTIVE_WORKFLOW, 'item_token': queue['task_token'],
                           'status': 'completed', **{key: [] for key in server.MICRO_GROUPS},
                           **{key: number % 3 for key in server.SCORES}}
                self.assertEqual(self.request('/api/submit', 'POST', payload, cookie)[0], 200)
            self.assertIsNone(self.request('/api/next', cookie=cookie)[1]['item'])
        qc = self.request('/api/admin/quality', cookie=self.admin)[1]
        self.assertEqual(qc['target_annotations'], 4)
        self.assertEqual(qc['single']['status_counts']['completed'], 8)
        self.assertEqual(qc['single']['completed_items'], 2)

    def test_shared_sessions_balance_duration_and_keep_private_orders(self):
        mix_url = '/api/admin/mixing'
        audio = self.audio_url()
        models = {'a': [7, 8, 9], 'b': [7, 8, 9], 'c': [1, 1, 1]}
        samples = [{'sample_id': f'{model}{i}', 'kind': 'speech', 'model': model,
                    'target_text': f'Kịch bản {i}.', 'audio_url': audio, 'duration': duration}
                   for model, durations in models.items() for i, duration in enumerate(durations)]
        self.assertEqual(self.request('/api/admin/import','POST',{'samples':samples},self.admin)[0],201)
        default = self.request(mix_url,cookie=self.admin)[1]
        self.assertEqual(default, {'session_count':10,'issued':False})
        saved = self.request('/api/admin/mixing','POST',{'session_count':3},self.admin)[1]
        self.assertEqual(saved, {'session_count':3,'issued':False})
        first_user, first = self.evaluator('mixfirst')
        second_user, second = self.evaluator('mixsecond')
        self.assertEqual(self.request(mix_url,cookie=first)[0],403)
        progress = self.request('/api/evaluator/progress',cookie=first)[1]
        self.request('/api/evaluator/progress',cookie=second)
        self.assertTrue(self.request(mix_url,cookie=self.admin)[1]['issued'])

        def stored_order(user):
            with server.db() as conn:
                return conn.execute('''SELECT m.*,o.position FROM mix_items m JOIN mix_orders o USING(sample_id)
                    JOIN mix_batches b ON b.id=m.batch_id WHERE o.user_id=?
                    ORDER BY o.position''',(user['id'],)).fetchall()

        first_map = stored_order(first_user)
        second_map = stored_order(second_user)
        for session in range(1,4):
            rows = [r for r in first_map if r['session_number']==session]
            a = [r['sample_id'] for r in rows]
            b = [r['sample_id'] for r in second_map if r['session_number']==session]
            self.assertCountEqual(a,b)
            self.assertNotEqual(a,b)
            self.assertCountEqual([r['kind_model'] for r in rows], ['speech_a','speech_b','speech_c'])
            self.assertEqual(sum(r['duration_seconds'] for r in rows),17)
        self.assertEqual([r['source_position'] for r in sorted(first_map,key=lambda x:x['sample_id'])],
                         list(range(1,10)))
        self.assertNotIn('source_position',progress['items'][0])
        future = progress['items'][3]['item_token']
        self.assertEqual(self.request('/api/evaluator/item?token='+future,cookie=first)[0],409)
        for item in progress['items'][:3]:
            opened = self.request('/api/next',cookie=first)[1]
            self.assertEqual(opened['task_token'],item['item_token'])
            self.assertEqual(self.request('/api/submit','POST',{'workflow':server.ACTIVE_WORKFLOW,
                'item_token':item['item_token'],'status':'skipped','status_reason':'Lý do kiểm tra'},first)[0],200)
        now = self.request('/api/evaluator/progress',cookie=first)[1]
        self.assertEqual((now['handled'],now['completed'],now['active_session']),(3,0,2))
        self.assertEqual(self.request('/api/next',cookie=first)[1]['task_token'],future)
        self.assertEqual(self.request('/api/admin/mixing','POST',
            {'session_count':1},self.admin)[0],200)
        self.assertEqual(self.sample('new_item',audio)[0],201)
        self.request('/api/evaluator/progress',cookie=first)
        extended = stored_order(first_user)
        self.assertEqual([(r['sample_id'],r['position']) for r in extended[:9]],
                         [(r['sample_id'],r['position']) for r in first_map])
        self.assertEqual((extended[9]['sample_id'],extended[9]['session_number'],extended[9]['position']),
                         ('new_item',4,10))
        self.assertEqual(extended[9]['duration_source'],'measured')
        self.assertEqual(self.sample('remote_item','https://example.invalid/audio.ogg')[0],201)
        self.assertEqual(self.request('/api/evaluator/progress',cookie=first)[1]['session_count'],5)
        with server.db() as conn:
            duration_source = conn.execute("SELECT duration_source FROM mix_items WHERE sample_id='remote_item'").fetchone()[0]
        self.assertEqual(duration_source,'estimated')

    def test_samples_only_transactional_import(self):
        url = self.audio_url()
        status, _, _ = self.request('/api/admin/import', 'POST',
                                    {'samples': [{'sample_id': 'sample_a', 'target_text': 'Text',
                                                  'audio_url': url}], 'pairs': []}, self.admin)
        self.assertEqual(status, 409)
        status, _, _ = self.request('/api/admin/import', 'POST',
                                    {'samples': [{'sample_id': 'transaction_test', 'target_text': 'Text',
                                                  'audio_url': url, 'duration': 0.1, 'kind': 'speech', 'model': 'tts'},
                                                 {'sample_id': 'bad', 'target_text': 'Text',
                                                  'audio_url': url, 'kind': 'speech', 'model': 'tts'}]}, self.admin)
        self.assertEqual(status, 400)
        samples = self.request('/api/admin/data', cookie=self.admin)[1]['samples']
        self.assertNotIn('transaction_test', {sample['sample_id'] for sample in samples})
        status, result, _ = self.request('/api/admin/import', 'POST',
                                         {'samples': [{'sample_id': 'good', 'target_text': 'Text',
                                                       'audio_url': url, 'duration': 0.1,
                                                       'kind': 'speech', 'model': 'tts'}]}, self.admin)
        self.assertEqual((status, result['imported_samples']), (201, 1))

    def test_manifest_template_matches_import_fields(self):
        self.assertEqual(self.request('/api/admin/manifest-template')[0], 401)
        status, manifest, headers = self.request('/api/admin/manifest-template', cookie=self.admin)
        self.assertEqual(status, 200)
        self.assertIn('attachment', headers['Content-Disposition'])
        self.assertEqual(list(manifest), ['samples'])
        self.assertEqual(len(manifest['samples']), 1)
        sample = manifest['samples'][0]
        self.assertEqual(set(sample), {'sample_id', 'target_text', 'audio_url',
                                       'kind', 'model', 'duration',
                                       'reference_audio_url', 'private_metadata'})
        self.assertEqual([sample[key] for key in ('sample_id', 'target_text', 'audio_url')],
                         ['', '', ''])
        self.assertEqual((sample['kind'],sample['model']), ('',''))
        self.assertEqual(sample['private_metadata'], {})
        self.assertEqual(self.request('/api/admin/import', 'POST', manifest, self.admin)[0], 400)
        sample.update(sample_id='template_sample', target_text='Văn bản kiểm tra.',
                      audio_url=self.audio_url(), kind='  neutral  ', model='tts-v1')
        for field in ('kind','model'):
            with self.subTest(missing=field):
                incomplete = {key:value for key,value in sample.items() if key!=field}
                incomplete.update(duration=0.1,category='old-only')
                status, error, _ = self.request('/api/admin/import', 'POST', {'samples':[incomplete]}, self.admin)
                self.assertEqual(status, 400)
                self.assertIn(field, error['error'])
        for invalid_duration in (None, 0, -1, True, '0.1', 86401):
            with self.subTest(duration=invalid_duration):
                sample['duration'] = invalid_duration
                status, error, _ = self.request('/api/admin/import', 'POST', manifest, self.admin)
                self.assertEqual(status, 400)
                self.assertIn('duration', error['error'])
        sample['duration'] = 0.1
        status, result, _ = self.request('/api/admin/import', 'POST', manifest, self.admin)
        self.assertEqual((status, result['imported_samples']), (201, 1))
        stored = self.request('/api/admin/data', cookie=self.admin)[1]['samples'][0]
        self.assertEqual((stored['kind'],stored['model'],stored['kind_model']), ('neutral','tts-v1','neutral_tts-v1'))
        self.assertNotIn('category',stored)
        self.assertEqual(stored['duration_seconds'], 0.1)
        exported = self.request('/api/admin/export?kind=samples',cookie=self.admin)[1]
        self.assertEqual(json.loads(exported.splitlines()[0]),stored)

    def test_classification_migration_preserves_issued_orders(self):
        audio = self.audio_url()
        for sample_id, metadata in [
            ('with_source', {'style_id':'whisper','tts_model':'tts','generation_model':'text-model'}),
            ('without_kind', {'model_id':'actual-source'}),
            ('with_legacy_kind', {'model_id':'tts'}),
        ]:
            self.assertEqual(self.request('/api/admin/sample', 'POST',
                {'sample_id': sample_id, 'target_text': 'Văn bản nguồn.', 'audio_url': audio,
                 'kind':'temporary','model':'temporary',
                 'private_metadata': metadata}, self.admin)[0], 201)
        _, evaluator = self.evaluator('migrationuser')
        progress_url = '/api/evaluator/progress'
        before = self.request(progress_url,cookie=evaluator)[1]
        with server.db() as conn:
            conn.execute('ALTER TABLE samples DROP COLUMN kind')
            conn.execute('ALTER TABLE samples DROP COLUMN model')
            conn.execute("ALTER TABLE samples ADD COLUMN category TEXT NOT NULL DEFAULT ''")
            conn.execute("UPDATE samples SET category='narration' WHERE sample_id='with_legacy_kind'")
            conn.execute('ALTER TABLE mix_items RENAME COLUMN kind_model TO category_key')
        with contextlib.redirect_stdout(io.StringIO()):
            server.setup()
        samples = {row['sample_id']: row for row in self.request('/api/admin/data', cookie=self.admin)[1]['samples']}
        self.assertEqual(samples['with_source']['kind_model'],'whisper_tts')
        self.assertEqual(samples['with_legacy_kind']['kind_model'],'narration_tts')
        self.assertEqual(samples['without_kind']['kind_model'],'Chưa phân loại')
        self.assertNotIn('category',samples['with_legacy_kind'])
        self.assertEqual(self.request(progress_url,cookie=evaluator)[1],before)
        with server.db() as conn:
            groups = dict(conn.execute('SELECT sample_id,kind_model FROM mix_items'))
        self.assertEqual(groups,{sample_id:row['kind_model'] for sample_id,row in samples.items()})

    def test_empty_csv_has_stable_columns(self):
        for kind, columns in [('single_annotations_csv', server.SINGLE_EXPORT_COLUMNS),
                              ('legacy_single_annotations_csv', server.LEGACY_EXPORT_COLUMNS)]:
            status, raw, _ = self.request('/api/admin/export?kind=' + kind, cookie=self.admin)
            self.assertEqual(status, 200)
            header = next(csv.reader(io.StringIO(raw.decode('utf-8-sig'))))
            self.assertEqual(header, columns)

    def test_old_phases_merge_without_losing_issued_order_or_labels(self):
        audio = self.audio_url()
        for sample_id in ('pilot_item', 'main_item'):
            self.assertEqual(self.sample(sample_id, audio)[0], 201)
        user, cookie = self.evaluator('unifieduser')
        labels = {**{key: [] for key in server.MICRO_GROUPS},
                  **{key: 2 for key in server.SCORES}}
        with server.db() as conn:
            conn.execute("DELETE FROM settings WHERE key='unified_dataset_v1'")
            conn.execute("UPDATE samples SET phase='pilot' WHERE sample_id='pilot_item'")
            conn.execute("INSERT INTO mix_batches(id,phase,seed,issued) VALUES(1,'pilot','p',1)")
            conn.execute("INSERT INTO mix_batches(id,phase,seed,issued) VALUES(2,'main','m',1)")
            for sample_id, batch_id in (('pilot_item',1),('main_item',2)):
                conn.execute('''INSERT INTO mix_items(sample_id,batch_id,session_number,source_position,
                    kind_model,script_key,duration_seconds,duration_source) VALUES(?,?,?,?,?,?,?,?)''',
                    (sample_id,batch_id,1,1,'speech_test-tts','script',1,'declared'))
                conn.execute('''INSERT INTO mix_orders(user_id,sample_id,position,session_position)
                    VALUES(?,?,1,1)''',(user['id'],sample_id))
            conn.execute('''INSERT INTO submissions(user_id,workflow,item_id,phase,status,labels_json,
                status_reason,started_at,submitted_at,duration_seconds) VALUES(?,?,?,?,?,?,?,?,?,?)''',
                (user['id'],server.ACTIVE_WORKFLOW,'pilot_item','pilot','completed',
                 server.json_dumps(labels),'',server.utcnow(),server.utcnow(),5))
        with contextlib.redirect_stdout(io.StringIO()):
            server.setup()
            server.setup()
        progress = self.request('/api/evaluator/progress',cookie=cookie)[1]
        self.assertEqual((progress['total'],progress['completed']), (2,1))
        with server.db() as conn:
            order = conn.execute('''SELECT o.sample_id,o.position,m.session_number FROM mix_orders o
                JOIN mix_items m USING(sample_id) WHERE o.user_id=? ORDER BY o.position''',
                (user['id'],)).fetchall()
            self.assertEqual([tuple(row) for row in order],
                             [('pilot_item',1,1),('main_item',2,2)])
            self.assertEqual(conn.execute("SELECT DISTINCT phase FROM submissions").fetchone()[0],
                             server.DATASET)
        exported = self.request('/api/admin/export?kind=single_annotations',cookie=self.admin)[1]
        self.assertEqual(json.loads(exported.splitlines()[0])['emphasis'],2)
        self.assertNotIn('phase',json.loads(exported.splitlines()[0]))

    def test_legacy_submission_is_preserved_but_excluded_from_new_protocol(self):
        audio = self.audio_url()
        self.assertEqual(self.sample('legacy_item', audio)[0], 201)
        user, cookie = self.evaluator('legacyuser')
        old_labels = {'text_accuracy': 'no_error', 'error_types': [],
                      'pronunciation': 4, 'intonation': 4, 'pacing': 4,
                      'audio_quality': 4, 'naturalness': 4, 'confidence': None, 'note': ''}
        with server.db() as conn:
            conn.execute('''INSERT INTO submissions(user_id,workflow,item_id,phase,status,labels_json,
                status_reason,started_at,submitted_at,duration_seconds) VALUES(?,?,?,?,?,?,?,?,?,?)''',
                (user['id'], server.LEGACY_WORKFLOW, 'legacy_item', server.DATASET, 'completed',
                 server.json_dumps(old_labels), '', server.utcnow(), server.utcnow(), 12))
        progress = self.request('/api/evaluator/progress', cookie=cookie)[1]
        self.assertEqual(progress['completed'], 0)
        self.assertEqual(progress['items'][0]['status'], None)
        self.assertEqual(self.request('/api/admin/dashboard', cookie=self.admin)[1]
                         ['overall']['completed_labels'], 0)
        legacy = self.request('/api/admin/export?kind=legacy_single_annotations', cookie=self.admin)[1]
        self.assertEqual(json.loads(legacy.splitlines()[0])['naturalness'], 4)
        self.assertEqual(self.request('/api/admin/export?kind=single_annotations', cookie=self.admin)[1], b'')
        token = progress['items'][0]['item_token']
        self.assertEqual(self.request('/api/evaluator/item?token=' + token,
                                      cookie=cookie)[0], 200)
        current = {'workflow': server.ACTIVE_WORKFLOW, 'item_token': token, 'status': 'completed',
                   **{key: [] for key in server.MICRO_GROUPS},
                   **{key: 2 for key in server.SCORES}}
        self.assertEqual(self.request('/api/submit', 'POST', current, cookie)[0], 200)
        self.assertEqual(self.request('/api/evaluator/progress', cookie=cookie)[1]['completed'], 1)
        self.assertEqual(len(self.request('/api/admin/export?kind=legacy_single_annotations',
                                          cookie=self.admin)[1].splitlines()), 1)

    def test_existing_database_requires_its_task_secret(self):
        (server.DATA / '.server_secret').unlink()
        with self.assertRaisesRegex(SystemExit, r'\.server_secret'):
            server.setup()


if __name__ == '__main__':
    unittest.main()
