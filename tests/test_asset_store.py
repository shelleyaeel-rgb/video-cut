import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from videocut.project_store import ProjectStore, empty_timeline
from videocut.voice_effect import voice_key


class AssetRemovalTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = ProjectStore(self.root / 'montage')

    def video(self):
        metadata = {'duration': 2, 'width': 320, 'height': 180, 'audio_tracks': [{}]}
        with patch('videocut.project_store.probe', return_value=metadata), \
                patch('videocut.project_store.ffmpeg_args', return_value=[]), patch('videocut.project_store.run'):
            asset = self.store.import_stream(io.BytesIO(b'video'), 5, 'source.mp4', 'video')
        ident = asset['id']
        thumb = self.store.directory / (ident + '.jpg')
        thumb.write_bytes(b'image')
        return ident, Path(asset['path']), thumb

    def test_removal_undo_redo_and_history_release_are_idempotent(self):
        ident, copy, thumb = self.video()
        timeline = {'clips': [{'asset_id': ident}], 'music': [{'asset_id': ident}]}
        self.store.save([ident], timeline)
        self.store.save([], empty_timeline(), removed_assets=[ident, ident], retained_assets=[ident])
        self.assertEqual(self.store.load(), ([], empty_timeline()))
        self.store.cleanup_removed({ident})
        self.assertEqual(copy.read_bytes(), b'video')
        self.assertTrue(thumb.exists())

        self.store.save([ident], timeline)
        self.store.cleanup_removed()
        self.assertEqual(self.store.load()[1], timeline)
        self.assertTrue(copy.exists())
        self.assertTrue(thumb.exists())

        for _ in range(2):
            self.store.save([], empty_timeline(), removed_assets=[ident])
            self.store.cleanup_removed()
            self.assertIsNone(self.store.asset(ident))
            self.assertFalse(copy.exists())
            self.assertFalse(thumb.exists())

    def test_omitting_an_asset_and_imports_in_progress_are_not_removals(self):
        original, output = self.root / 'source.mp4', self.root / 'export.mp4'
        original.write_bytes(b'video')
        output.write_bytes(b'finished')
        a, removed, _ = self.video()
        b, omitted, _ = self.video()
        _, pending, _ = self.video()
        self.store.save([a, b], empty_timeline())
        self.store.save([], empty_timeline(), removed_assets=[a], retained_assets=[a])
        reopened = ProjectStore(self.store.directory)
        reopened.cleanup_removed()
        self.assertFalse(removed.exists())
        self.assertTrue(omitted.exists())
        self.assertTrue(pending.exists())
        self.assertEqual(original.read_bytes(), b'video')
        self.assertEqual(output.read_bytes(), b'finished')

    def test_invalid_deletions_preserve_last_saved_project_and_files(self):
        ident, copy, _ = self.video()
        self.store.save([ident], empty_timeline())
        for field in (None, ident, ['../source.mp4'], [False], ['x' * 32], {}):
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.store.save([], empty_timeline(), removed_assets=field)
        with self.assertRaises(ValueError):
            self.store.save([ident], empty_timeline(), removed_assets=[ident])
        with self.assertRaises(ValueError):
            self.store.save([], empty_timeline(), retained_assets=[ident])
        with self.assertRaises(ValueError):
            self.store.save([], empty_timeline(), removed_assets=[ident], retained_assets=[None])
        for track in ('clips', 'music'):
            with self.subTest(track=track), self.assertRaises(ValueError):
                self.store.save([], {track: [{'asset_id': ident}]}, removed_assets=[ident])
        self.store.cleanup_removed()
        self.assertEqual(self.store.load()[0][0]['id'], ident)
        self.assertTrue(copy.exists())

    def test_busy_copy_retries_on_restart_without_blocking_other_removals(self):
        first, busy, _ = self.video()
        second, free, _ = self.video()
        self.store.save([], empty_timeline(), removed_assets=[first, second])
        unlink = Path.unlink

        def release(path, **options):
            if path == busy:
                raise PermissionError('in use')
            unlink(path, **options)

        with patch.object(Path, 'unlink', release):
            self.store.cleanup_removed()
        self.assertTrue(busy.exists())
        self.assertFalse(free.exists())
        reopened = ProjectStore(self.store.directory)
        reopened.cleanup_removed()
        self.assertIsNone(reopened.asset(first))
        self.assertFalse(busy.exists())

    def test_cleanup_rechecks_draft_and_never_follows_a_corrupt_filename(self):
        a, visible, _ = self.video()
        b, _, _ = self.video()
        original = self.root / (b + '.mp4')
        original.write_bytes(b'original')
        self.store.save([a], empty_timeline(), removed_assets=[b])
        with self.store.connection() as db:
            db.execute('INSERT INTO removed_assets VALUES (?)', (a,))
            db.execute('UPDATE assets SET filename=? WHERE id=?', (str(original), b))
        self.store.cleanup_removed()
        self.assertTrue(visible.exists())
        self.assertEqual(original.read_bytes(), b'original')

    def test_remove_only_owned_voice_caches_including_pre_index_drafts(self):
        a, removed, _ = self.video()
        b, saved, _ = self.video()
        c, unrelated, _ = self.video()
        self.store.voice_directory.mkdir()
        keys = [voice_key(ident, 0, 1) for ident in (a, b, c)]
        files = [self.store.voice_directory / (key + '.wav') for key in keys]
        for path in files:
            path.write_bytes(b'cached audio')
        self.store.register_voice(b, 0, 1)
        self.store.save([a, b], empty_timeline())
        # Simulate a previous release. An unrelated key copied into the draft
        # must not make another asset's cache eligible for removal.
        timeline = {'music': [{'asset_id': a, 'end': 1, 'voice_effect': {'key': key, 'start': 0, 'end': 1}}
                              for key in (keys[0], keys[2])]}
        with self.store.connection() as db:
            db.execute('UPDATE project SET timeline=? WHERE id=1', (json.dumps(timeline),))
        reopened = ProjectStore(self.store.directory)
        reopened.save([b], empty_timeline(), removed_assets=[a])
        reopened.cleanup_removed()
        self.assertFalse(removed.exists())
        self.assertTrue(saved.exists())
        self.assertTrue(unrelated.exists())
        self.assertEqual([p.exists() for p in files], [False, True, True])
        reopened.save([], empty_timeline(), removed_assets=[b])
        reopened.cleanup_removed()
        self.assertEqual([p.exists() for p in files], [False, False, True])

    def test_reset_releases_pending_and_saved_assets_and_legacy_voice_cache(self):
        a, removed, _ = self.video()
        b, saved, _ = self.video()
        self.store.voice_directory.mkdir()
        legacy = self.store.voice_directory / ('a' * 64 + '.wav')
        other = self.store.voice_directory / 'other.wav'
        legacy.write_bytes(b'legacy')
        other.write_bytes(b'keep')
        self.store.save([b], empty_timeline(), removed_assets=[a], retained_assets=[a])
        self.store.reset()
        self.assertFalse(removed.exists())
        self.assertFalse(saved.exists())
        self.assertFalse(legacy.exists())
        self.assertTrue(other.exists())
        self.assertEqual(self.store.load(), ([], empty_timeline()))
