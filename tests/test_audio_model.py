import hashlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from videocut import audio_model
from videocut.media import Cancelled


class ModelInstallTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'models' / audio_model.MODEL_NAME
        self.content = b'example model weights'
        self.enterContext(patch.multiple(
            audio_model, FROZEN=True, MODEL_PATH=self.path, MODEL_BYTES=len(self.content),
            MODEL_SHA256=hashlib.sha256(self.content).hexdigest(),
        ))
        self.enterContext(patch.object(audio_model.importlib.util, 'find_spec', return_value=object()))
        self.ctx = Mock()

    def test_installs_valid_weights_and_reuses_them_offline(self):
        with patch.object(audio_model.urllib.request, 'urlopen', return_value=io.BytesIO(self.content)) as fetch:
            self.assertTrue(audio_model.install_model(self.ctx)['ready'])
            self.assertEqual(audio_model.require_model(verify=True), self.path)
            self.assertTrue(audio_model.install_model(self.ctx)['ready'])
            self.assertEqual(fetch.call_count, 1)

    def test_rejects_damaged_weights_and_preserves_existing_file(self):
        self.path.parent.mkdir()
        self.path.write_bytes(b'X' * len(self.content))
        self.assertFalse(audio_model.status()['ready'])
        for payload in [self.content[:-1], self.content + b'!', b'Z' * len(self.content)]:
            with self.subTest(payload=payload), patch.object(audio_model.urllib.request, 'urlopen', return_value=io.BytesIO(payload)):
                with self.assertRaises(ValueError):
                    audio_model.install_model(self.ctx)
            self.assertEqual(self.path.read_bytes(), b'X' * len(self.content))
            self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_cancel_after_download_does_not_publish_partial_file(self):
        self.ctx.check.side_effect = [None, None, Cancelled('cancelled')]
        with patch.object(audio_model.urllib.request, 'urlopen', return_value=io.BytesIO(self.content)):
            with self.assertRaises(Cancelled):
                audio_model.install_model(self.ctx)
        self.assertEqual(list(self.path.parent.iterdir()), [])


if __name__ == '__main__':
    unittest.main()
