import json
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from videocut.paths import RESOURCE_ROOT
from videocut.server import App, LocalHTTPServer, handler_for


class MosaicHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = App(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.addClassCleanup(cls.app.close)
        server = cls.enterClassContext(LocalHTTPServer(('127.0.0.1', 0), handler_for(cls.app)))
        cls.url = f'http://127.0.0.1:{server.server_port}'
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(thread.join)
        cls.addClassCleanup(server.shutdown)

    def api(self, path, body=None, status=200):
        if isinstance(body, dict):
            body = json.dumps(body).encode()
        request = Request(self.url + '/api/' + path, body, {'X-Session-Token': self.app.token})
        try:
            response = urlopen(request, timeout=5)
        except HTTPError as error:
            response = error
        with response:
            result = json.load(response)
            self.assertEqual(response.status, status, result)
            return result

    def test_editor_loads_mosaic_scripts_and_styles(self):
        with urlopen(self.url + '/', timeout=5) as response:
            html = response.read().decode()
        for name in ('mosaic.js', 'mosaic.css', 'mosaic-panel.js', 'mosaic-panel.css'):
            with self.subTest(name=name):
                self.assertIn('/' + name, html)
                with urlopen(self.url + '/' + name, timeout=5) as response:
                    mime = 'text/javascript' if name.endswith('.js') else 'text/css'
                    self.assertEqual(response.headers.get_content_type(), mime)
                    self.assertEqual(response.read(), (RESOURCE_ROOT / 'web' / name).read_bytes())

    def test_mosaics_survive_draft_reload_preview_and_export(self):
        metadata = {'width': 640, 'height': 360, 'duration': 5, 'audio_tracks': []}
        with patch('videocut.project_store.probe', return_value=metadata), patch('videocut.project_store.run'):
            asset_id = self.api('assets?name=clip.mp4&type=video', b'video', 201)['id']
        regions = [
            dict(x=.1, y=.2, w=.3, h=.4, strength=40, enabled=True),
            dict(x=.6, y=.3, w=.2, h=.1, strength=95, enabled=True, start=2, end=3),
            dict(x=0, y=0, w=.2, h=.2, strength=20, enabled=False),
        ]
        clip = dict(asset_id=asset_id, start=1, end=4, speed=1.5, mosaics=regions)
        timeline = {'clips': [clip]}
        self.api('project', {'assets': [asset_id], 'timeline': timeline})
        invalid = {'clips': [dict(clip, mosaics=[dict(regions[0], strength=101)])]}
        self.api('project', {'assets': [asset_id], 'timeline': invalid}, 400)
        restored = self.api('project')['timeline']
        self.assertEqual(restored, timeline)

        for kind in ('preview', 'export'):
            with self.subTest(kind=kind), patch('videocut.server.render_timeline', return_value={}) as render:
                job_id = self.api(kind, restored, 202)['id']
                self.app.jobs[job_id]['_thread'].join(3)
                job = self.api('job?id=' + job_id)
                self.assertEqual(job['state'], 'complete', job)
                render.assert_called_once()
                self.assertEqual(render.call_args.args[0], timeline)
                self.assertEqual(render.call_args.kwargs['preview'], kind == 'preview')
