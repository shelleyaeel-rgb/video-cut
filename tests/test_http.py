import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import wave
from pathlib import Path
from urllib.parse import urlencode
from unittest.mock import patch

from videocut.server import App, LocalHTTPServer, handler_for
from videocut.voice_effect import voice_key


class HttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.app = App(cls.directory.name)
        cls.server = LocalHTTPServer(('127.0.0.1', 0), handler_for(cls.app))
        cls.url = f'http://127.0.0.1:{cls.server.server_port}'
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.app.close()
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()
        cls.directory.cleanup()

    def request(self, path, data=None, headers=None, auth=True):
        headers = {**({'X-Session-Token': self.app.token} if auth else {}), **(headers or {})}
        if isinstance(data, dict):
            data = json.dumps(data).encode()
        request = urllib.request.Request(self.url + path, data=data, headers=headers)
        try:
            return urllib.request.urlopen(request, timeout=5)
        except urllib.error.HTTPError as exc:
            return exc

    def test_local_access(self):
        with self.request('/', auth=False) as response:
            self.assertIn(self.app.token.encode(), response.read())
            self.assertEqual(response.headers['X-Frame-Options'], 'DENY')
        for path in ('/api/state', '/api/project', '/api/update'):
            with self.request(path, auth=False) as response:
                self.assertEqual(response.status, 403)
        with self.request('/', headers={'Host': 'example.com'}) as response:
            self.assertEqual(response.status, 403)
        with self.request('/api/assets?name=x.mp4&type=video', b'video', {'Origin': 'https://example.com'}) as response:
            self.assertEqual(response.status, 403)

    def test_editor_receives_the_built_in_preset(self):
        with self.request('/api/state') as response:
            preset = json.load(response)['default_preset']
        self.assertEqual(preset, {'id': 'default-v2', 'name': '默认方案', 'transition': .4, 'fade_out': .8,
                                  'speed': 1.15, 'blur': True, 'blur_strength': 'light',
                                  'video_volume': 1., 'music_volume': .35})

    def test_removed_workflows_are_unavailable(self):
        for path, body in [('/recording.js', None), ('/api/recording', None), ('/api/recording/start', {}), ('/api/generate', {})]:
            with self.request(path, body) as response:
                self.assertEqual(response.status, 404)

    def test_draft_render_download_and_range(self):
        metadata = {'width': 320, 'height': 180, 'duration': 2, 'audio_tracks': [{'index': 1}]}
        query = urlencode({'name': '片段 1.mp4', 'type': 'video'})
        with patch('videocut.project_store.probe', return_value=metadata), patch('videocut.project_store.run'):
            with self.request('/api/assets?' + query, b'0123456789') as response:
                self.assertEqual(response.status, 201)
                asset = json.load(response)
        self.assertNotIn('path', asset)
        self.assertEqual(asset['name'], '片段 1.mp4')
        with self.request(asset['url'], headers={'Range': 'bytes=2-5'}, auth=False) as response:
            self.assertEqual(response.status, 206)
            self.assertEqual(response.read(), b'2345')
        with self.request(asset['url'], headers={'Range': 'bytes=100-'}) as response:
            self.assertEqual(response.status, 416)
        timeline = {'clips': [{'asset_id': asset['id'], 'start': .1, 'end': 1, 'speed': .75, 'blur': True}],
                    'music': [], 'transition': .4}
        with self.request('/api/project', {'timeline': timeline, 'assets': [asset['id']]}) as response:
            self.assertEqual(response.status, 200)
        with self.request('/api/project') as response:
            self.assertEqual(json.load(response), {'timeline': timeline, 'assets': [asset]})

        with patch('videocut.project_store.probe', return_value=metadata), patch('videocut.project_store.run'):
            with self.request('/api/assets?name=overlay.mp4&type=video', b'overlay') as response:
                overlay = json.load(response)
        self.assertTrue(overlay['has_audio'])
        timeline.update(video_tracks=2, audio_tracks=3)
        timeline['clips'].append({'asset_id': overlay['id'], 'track': 1, 'offset': .5, 'speed': 1.5,
                                  'start': .2, 'end': 1.7, 'audio_detached': True})
        timeline['music'].append({'asset_id': overlay['id'], 'track': 2, 'offset': .3, 'speed': 1.5,
                                  'start': .2, 'end': 1.7, 'volume': .6})
        project = {'timeline': timeline, 'assets': [asset['id'], overlay['id']]}
        with self.request('/api/project', project) as response:
            self.assertEqual(response.status, 200)
        with self.request('/api/project', {**project, 'assets': [asset['id']]}) as response:
            self.assertEqual(response.status, 400)
        with self.request('/api/project') as response:
            self.assertEqual(json.load(response), {'timeline': timeline, 'assets': [asset, overlay]})

        def encode(spec, assets, destination, ctx, *, preview=False, voice_directory=None):
            self.assertEqual(spec, timeline)
            self.assertEqual(voice_directory, self.app.project.voice_directory)
            self.assertEqual(Path(assets[asset['id']]['path']).read_bytes(), b'0123456789')
            self.assertEqual(Path(assets[overlay['id']]['path']).read_bytes(), b'overlay')
            destination.write_bytes(b'test mp4')
            return {'duration': 1.2}

        with patch('videocut.server.render_timeline', side_effect=encode):
            for kind in ('export', 'preview'):
                with self.request('/api/' + kind, timeline) as response:
                    self.assertEqual(response.status, 202)
                    ident = json.load(response)['id']
                self.app.jobs[ident]['_thread'].join(3)
                with self.request('/api/job?id=' + ident) as response:
                    job = json.load(response)
                self.assertEqual(job['state'], 'complete', job)
                with self.request(job['result']['download_url'], auth=False) as response:
                    self.assertEqual(response.read(), b'test mp4')
                    self.assertIn('attachment', response.headers['Content-Disposition'])

    def test_invalid_edits_fail_before_job(self):
        with self.request('/api/export', {'clips': [{'asset_id': '../example', 'end': 2}]}) as response:
            self.assertEqual(response.status, 400)
        self.assertIsNone(self.app.active)

    def test_voice_result_can_be_played_saved_and_restored(self):
        metadata = {'width': 0, 'height': 0, 'duration': 2, 'audio_tracks': [{}]}
        with patch('videocut.project_store.probe', return_value=metadata):
            with self.request('/api/assets?name=track.wav&type=audio', b'audio') as response:
                asset = json.load(response)['id']
        item = {'asset_id': asset, 'start': .5, 'end': 1.5}
        key = voice_key(asset, .5, 1.5)
        cache = self.app.project.voice_directory
        cache.mkdir(exist_ok=True)
        path = cache / (key + '.wav')
        with wave.open(str(path), 'wb') as wav:
            wav.setparams((2, 2, 44100, 0, 'NONE', 'not compressed'))
            wav.writeframes(bytes(44100 * 4))
        with self.request('/api/voice', {'items': [item, item]}) as response:
            self.assertEqual(response.status, 202)
            job_id = json.load(response)['id']
        self.app.jobs[job_id]['_thread'].join(3)
        result = self.app.snapshot(job_id)
        self.assertEqual(result['state'], 'complete', result)
        self.assertEqual(result['result']['voice_results'], [dict(item, key=key)])
        url = '/voice/' + key + '.wav'
        with self.request(url, auth=False) as response:
            self.assertEqual(response.status, 403)
        with self.request(url, headers={'Range': 'bytes=0-3'}) as response:
            self.assertEqual((response.status, response.read()), (206, b'RIFF'))
        effect = {'key': key, 'start': .5, 'end': 1.5}
        timeline = {'audio_tracks': 1, 'music': [dict(item, start=.75, voice_effect=effect)]}
        body = {'assets': [asset], 'timeline': timeline}
        with self.request('/api/project', body) as response:
            self.assertEqual(response.status, 200)
        self.assertEqual(self.app.project_view()['timeline'], timeline)
        timeline['music'][0]['start'] = 0
        with self.request('/api/project', body) as response:
            self.assertEqual(response.status, 400)
        path.unlink()
        self.assertEqual(self.app.project_view()['unavailable_voice_keys'], [key])

    def test_update_check_and_desktop_exit(self):
        with patch.object(self.app.updater, 'check', return_value={'state': 'checking'}):
            with self.request('/api/update/check', {}) as response:
                self.assertEqual(response.status, 202)
        with self.request('/api/quit', {}) as response:
            self.assertEqual(response.status, 400)
        self.assertFalse(self.app.closing)
