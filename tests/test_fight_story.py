import unittest

from videocut.fight_story import plan_fight_story, source_to_output


def markers(times):
    return [{'event_id': str(index), 'time': t, 'state': 'confirmed'}
            for index, t in enumerate(times)]


class FightStoryTests(unittest.TestCase):
    def test_prefers_dense_confirmed_engagement_to_disconnected_shots(self):
        events = markers([25.25, 27, 28.25, 30, 101, 103, 110, 112, 117, 120, 121])
        clips = plan_fight_story(events, 140, 90)
        self.assertEqual([c['phase'] for c in clips], ['setup', 'hold', 'action', 'aftermath'])
        self.assertEqual([e['time'] for e in clips[2]['events']], [25.25, 27, 28.25, 30])
        self.assertAlmostEqual(clips[2]['playback_rate'], 1)
        self.assertLess(clips[1]['playback_rate'], .5)
        self.assertLess(clips[3]['playback_rate'], .6)
        self.assertGreater(sum(c['duration'] for c in clips), 28)
        self.assertLessEqual(sum(c['duration'] for c in clips), 37)
        self.assertEqual(sum(bool(c.get('story_final')) for c in clips), 1)
        self.assertTrue(clips[-1]['story_final'])

    def test_maps_source_to_contiguous_frame_grid_for_picture_and_sound(self):
        clips = plan_fight_story(markers([25.25, 27, 28.25, 30]), 140, 36)
        position = 0.
        for index, clip in enumerate(clips):
            self.assertAlmostEqual(clip['duration'] * 30, round(clip['duration'] * 30))
            self.assertAlmostEqual(clip['output_start'], position)
            self.assertAlmostEqual(source_to_output(clip, clip['start']), position)
            self.assertAlmostEqual(source_to_output(clip, clip['end']), position + clip['duration'])
            self.assertAlmostEqual(clip['source_duration'], clip['end'] - clip['start'])
            if index:
                self.assertAlmostEqual(clip['start'], clips[index - 1]['end'])
            position += clip['duration']
        self.assertAlmostEqual(source_to_output(clips[2], 25.25), 13.55)

    def test_deduplicates_marker_ids_and_ranks_simultaneous_tags_as_one_moment(self):
        duplicate = [{'event_id': f'tag-{i}', 'time': 30., 'confidence': 1.} for i in range(5)]
        genuine = markers([60., 61.])
        clips = plan_fight_story(duplicate + genuine + genuine, 90., 12.)
        self.assertEqual([e['event_id'] for c in clips for e in c['events']], ['0', '1'])

    def test_source_edges_short_targets_and_zero_padding_keep_recorded_frames(self):
        for times, length, target, options in [
            ([0.], 8.2, 5., {}), ([13.02], 13.021, 5., {}),
            ([.04], .049, .08, {}), ([0.], 1e-8, .1, {}),
            ([13.264, 13.7, 16.01], 16.02, 5., {}),
            ([12.05], 25., 90., {'pre': 0., 'post': 0.}),
        ]:
            with self.subTest(times=times, duration=length):
                clips = plan_fight_story(markers(times), length, target, **options)
                self.assertTrue(clips)
                self.assertGreater(sum(len(c['events']) for c in clips), 0)
                self.assertLessEqual(sum(c['duration'] for c in clips), target + 1e-8)
                for c in clips:
                    self.assertLessEqual(0, c['start'])
                    self.assertLess(c['start'], c['end'])
                    self.assertLessEqual(c['end'], length)
        self.assertEqual(plan_fight_story(markers([10.]), 5, 90), [])
        self.assertEqual(plan_fight_story([], 50, 90), [])
        self.assertEqual(plan_fight_story(markers([10.]), 50, float('nan')), [])

    def test_beat_alignment_leaves_source_boundaries_and_total_duration_intact(self):
        events = markers([25.25, 27, 28.25, 30])
        original = plan_fight_story(events, 70, 36.)
        adjusted = plan_fight_story(events, 70, 36., beats=[13.75])
        self.assertAlmostEqual(source_to_output(adjusted[2], 25.25), 13.75)
        self.assertAlmostEqual(adjusted[2]['beat_shift'], .2)
        self.assertEqual([(c['start'], c['end']) for c in adjusted],
                         [(c['start'], c['end']) for c in original])
        self.assertAlmostEqual(sum(c['duration'] for c in original), sum(c['duration'] for c in adjusted))
        self.assertEqual(plan_fight_story(events, 70, 36., beats=['bad', float('inf'), 1.]), original)


if __name__ == '__main__':
    unittest.main()
