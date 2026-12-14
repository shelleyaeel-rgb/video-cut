import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from videocut.server import App, LocalHTTPServer, handler_for


class AssetHttpTests(unittest.TestCase):
    def setUp(self):
        self.app = App(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(self.app.close)
        server = self.enterContext(LocalHTTPServer(('127.0.0.1', 0), handler_for(self.app)))
        self.url = f'http://127.0.0.1:{server.server_port}'
        thread = threading.Thread(target=server.serve_forever, args=(.05,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

    def api(self, route, body=None, status=200):
        if isinstance(body, dict):
            body = json.dumps(body).encode()
        request = Request(self.url + '/api/' + route, body, {'X-Session-Token': self.app.token})
        with urlopen(request, timeout=5) as response:
            self.assertEqual(response.status, status)
            return json.load(response)

    def upload(self, name):
        metadata = {'width': 320, 'height': 180, 'duration': 2, 'audio_tracks': []}
        with patch('videocut.project_store.probe', return_value=metadata), patch('videocut.project_store.run'):
            return self.api(f'assets?name={name}.mp4&type=video', name.encode(), 201)

    def test_editor_loads_library_and_restores_only_surviving_assets_after_exit(self):
        with urlopen(self.url + '/', timeout=5) as page:
            self.assertIn(b'/asset-library.js', page.read())
        with urlopen(self.url + '/asset-library.js', timeout=5) as script:
            self.assertEqual(script.headers.get_content_type(), 'text/javascript')
        keep, deleted = self.upload('keep'), self.upload('deleted')
        ident = deleted['id']
        clip = {'asset_id': keep['id'], 'offset': .9}
        self.api('project', {'assets': [ident, keep['id']], 'timeline': {'clips': [{'asset_id': ident}, clip]}})
        self.api('project', {'assets': [keep['id']], 'timeline': {'clips': [clip]},
                             'removed_assets': [ident], 'retained_assets': [ident]})
        self.assertIsNotNone(self.app.project.asset(ident))
        self.app.close()
        reopened = App(self.app.root)
        self.addCleanup(reopened.close)
        draft = reopened.project_view()
        self.assertEqual([asset['id'] for asset in draft['assets']], [keep['id']])
        self.assertEqual(draft['timeline']['clips'], [clip])
        self.assertIsNone(reopened.project.asset(ident))

    def test_delete_undo_redo_and_release_when_history_expires(self):
        used, spare = self.upload('used'), self.upload('spare')
        timeline = {'clips': [{'asset_id': used['id'], 'start': 0, 'end': 2}]}
        original = {'assets': [spare['id'], used['id']], 'timeline': timeline}
        removed = {'assets': [used['id']], 'timeline': timeline, 'removed_assets': [spare['id']]}
        retained = {**removed, 'retained_assets': [spare['id']]}
        path = Path(self.app.project.asset(spare['id'])['path'])
        self.api('project', original)
        for draft, visible in [(retained, [used]), (original, [spare, used]), (retained, [used])]:
            self.api('project', draft)
            self.assertEqual(self.api('project'), {'assets': visible, 'timeline': timeline})
            with urlopen(self.url + spare['url'], timeout=5) as media:
                self.assertEqual(media.read(), b'spare')

        self.api('project', {**removed, 'retained_assets': []})
        self.assertFalse(path.exists())
        with self.assertRaises(HTTPError) as missing:
            urlopen(self.url + spare['url'], timeout=5)
        self.assertEqual(missing.exception.code, 404)
        missing.exception.close()
        self.assertEqual(self.api('project')['assets'], [used])

    def test_active_preview_keeps_removed_media_until_an_idle_save(self):
        asset = self.upload('preview')
        path = Path(self.app.project.asset(asset['id'])['path'])
        timeline = {'clips': [{'asset_id': asset['id'], 'start': 0, 'end': 2}]}
        self.api('project', {'assets': [asset['id']], 'timeline': timeline})
        removed = {'assets': [], 'timeline': {'clips': []}, 'removed_assets': [asset['id']]}
        release = threading.Event()

        def render(*args, **kwargs):
            self.assertTrue(release.wait(5))
            self.assertEqual(path.read_bytes(), b'preview')
            return {}

        with patch('videocut.server.render_timeline', side_effect=render):
            job = self.api('preview', timeline, 202)['id']
            try:
                self.api('project', removed)
                self.assertEqual(self.api('project')['assets'], [])
                self.assertTrue(path.is_file())
            finally:
                release.set()
                self.app.jobs[job]['_thread'].join(3)
        self.assertEqual(self.api('job?id=' + job)['state'], 'complete')
        self.api('project', removed)
        self.assertFalse(path.exists())
