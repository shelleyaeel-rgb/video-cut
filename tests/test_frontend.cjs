'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const {videoLayout, musicLayout, splitItem, emptyTimeline, restoreTimeline, newItem,
  pictureOpacity, previewSources, detachAudio, dropOnTrack, applyDefaultEffects, clock,
  voiceTargets, resolveVoiceTargets} = require('../web/app.js');

const project = (clips = [], music = []) => ({clips, music, transition: 0.4});
const clip = (end, extra = {}) => ({asset_id: 'v', start: 0, end, speed: 1, blur: true, blur_strength: 'normal', volume: 1, ...extra});

// Deliberately unlike the shipping preset to catch hard-coded import or restore settings.
const preset = {id: 'default-v2', name: '默认方案', transition: 0.8, speed: 0.5, blur: false,
  blur_strength: 'light', fade_out: 1.5, video_volume: 0.65, music_volume: 0.15};
const assets = new Map([['v', {id: 'v', kind: 'video', duration: 9}], ['a', {id: 'a', kind: 'audio', duration: 6}]]);

test('new drafts and imported video and music take independent editable values from the supplied preset', () => {
  const timeline = emptyTimeline(preset);
  assert.deepEqual(timeline, {preset: 'default-v2', transition: 0.8, fade_out: 1.5, video_tracks: 1, audio_tracks: 1, clips: [], music: []});
  assert.deepEqual(newItem(assets.get('v'), timeline, preset), clip(9, {speed: 0.5, blur: false, blur_strength: 'light', volume: 0.65}));
  const audio = {id: 'a', kind: 'audio', duration: 6};
  timeline.music.push(newItem(audio, timeline, preset));
  timeline.music[0].start = 1;
  timeline.music[0].offset = 2;
  timeline.music[0].volume = 0;
  assert.equal(newItem(audio, timeline, preset).offset, 7);
  assert.equal(newItem(audio, timeline, preset).volume, 0.15);
});

test('old drafts use legacy defaults without changing persisted data; explicit zeroes and manual trims survive', () => {
  const saved = {clips: [{asset_id: 'v'}, {asset_id: 'v', start: 2, end: 5, speed: 2, blur: false, volume: 0, transition_in: 0}],
    transition: 0, music: [{asset_id: 'a'}]};
  const original = structuredClone(saved);
  const timeline = restoreTimeline(saved, assets, preset);
  assert.deepEqual(timeline.clips[0], clip(9));
  assert.deepEqual(timeline.clips[1], {blur_strength: 'normal', ...original.clips[1]});
  assert.equal(timeline.fade_out, 0);
  assert.deepEqual(timeline.music[0], {asset_id: 'a', start: 0, end: 6, offset: 0, volume: 0.35});
  assert.equal(timeline.transition, 0);
  assert.ok(!('preset' in timeline));
  timeline.clips.push(newItem(assets.get('v'), timeline, preset));
  assert.equal(timeline.clips[2].speed, 0.75);
  assert.deepEqual(saved, original);
  assert.deepEqual(restoreTimeline({}, assets, preset), {...project(), fade_out: 0});
});

test('restoring a preset draft fills omitted fields and retains manually adjusted values across split', () => {
  const saved = {preset: 'default-v2', fade_out: 0, clips: [{asset_id: 'v', speed: 0.25, volume: 0, transition_in: 0, blur_strength: 'normal'}],
    music: [{asset_id: 'a', offset: 1, volume: 0}, {asset_id: 'a'}]};
  const timeline = restoreTimeline(saved, assets, preset);
  assert.equal(timeline.transition, 0.8);
  assert.equal(timeline.fade_out, 0);
  assert.deepEqual(timeline.music.map(i => [i.offset, i.volume]), [[1, 0], [0, 0.15]]);
  assert.equal(restoreTimeline({preset: 'default-v2', clips: [{asset_id: 'v'}]}, assets, preset).clips[0].speed, 0.5);
  assert.equal(splitItem(timeline, 'clips', 0, 4), true);
  assert.deepEqual(timeline.clips, [clip(1, {speed: 0.25, volume: 0, blur: false, transition_in: 0}),
    clip(9, {start: 1, speed: 0.25, volume: 0, blur: false, transition_in: 0})]);
});

test('opening and extending a v1 draft keeps its original slow speed, temporal blur and zero end fade', () => {
  const timeline = restoreTimeline({preset: 'default', clips: [{asset_id: 'v'}]}, assets, preset);
  const previousVideo = clip(9, {speed: 0.75});
  assert.equal(timeline.transition, 0.4);
  assert.equal(timeline.fade_out, 0);
  assert.deepEqual(timeline.clips[0], previousVideo);
  assert.deepEqual(newItem(assets.get('v'), timeline, preset), previousVideo);
  assert.equal(newItem(assets.get('a'), timeline, preset).volume, 0.35);
});

test('applying the current default replaces picture effects and preserves trims, split boundaries, original gains and BGM', () => {
  const sound = [{asset_id: 'a', start: 0.25, end: 2.75, volume: 0.2, offset: 1}];
  const timeline = project([clip(4, {start: 2, transition_in: 0.1, volume: 0}), clip(9, {start: 4, transition_in: 0})], structuredClone(sound));
  const snapshot = structuredClone(timeline);
  applyDefaultEffects(timeline, preset);
  assert.equal(timeline.preset, 'default-v2');
  assert.equal(timeline.fade_out, 1.5);
  assert.equal(timeline.transition, 0.8);
  assert.deepEqual(timeline.clips[0], clip(4, {start: 2, volume: 0, speed: 0.5, blur: false, blur_strength: 'light'}));
  assert.deepEqual(timeline.clips[1], clip(9, {start: 4, transition_in: 0, speed: 0.5, blur: false, blur_strength: 'light'}));
  assert.deepEqual(timeline.music, sound);
  assert.equal(snapshot.clips[0].volume, timeline.clips[0].volume);
  assert.equal(newItem(assets.get('v'), timeline, preset).speed, 0.5);
});

test('fast preview fades only the final output frames, with black on the last frame even on a one-frame timeline', () => {
  assert.equal(pictureOpacity(0.5, 1, 0), 1);
  assert.equal(pictureOpacity(1, 1, 0), 1);
  assert.equal(pictureOpacity(5 / 30, 1, 0.8), 1);
  assert.equal(pictureOpacity(6 / 30, 1, 0.8), 1);
  assert.equal(pictureOpacity(17 / 30, 1, 0.8), 12 / 23);
  assert.equal(pictureOpacity(29 / 30, 1, 0.8), 0);
  assert.equal(pictureOpacity(2, 1, 0.8), 0);
  assert.equal(pictureOpacity(0, 1 / 30, 0.8), 0);
  assert.equal(pictureOpacity(1 / 30, 3 / 30, 0.8), 0.5);
  assert.equal(pictureOpacity(28 / 30, 1, 0.001), 1);
  assert.equal(pictureOpacity(29 / 30, 1, 0.001), 0);
});

test('each boundary is bounded by half of the shorter adjacent clip, in whole output frames', () => {
  const timeline = project([clip(1), clip(0.2), clip(1.5, {speed: 0.5})]);
  const {entries, duration} = videoLayout(timeline);
  assert.deepEqual(entries.map(e => e.frames), [30, 6, 90]);
  assert.deepEqual(entries.map(e => e.overlap), [0, 0.1, 0.1]);
  assert.deepEqual(entries.map(e => e.start), [0, 0.9, 1]);
  assert.equal(duration, 4);
  timeline.transition = 0;
  assert.equal(videoLayout(timeline).duration, 4.2);
});

test('splitting a trimmed slow clip translates the playhead to source time and keeps duration and effects', () => {
  const timeline = project([clip(2), clip(9, {start: 3, speed: 0.5, volume: 0.6}), clip(2)]);
  const original = videoLayout(timeline);
  const playhead = original.entries[1].start + 4;
  assert.equal(splitItem(timeline, 'clips', 1, playhead), true);
  assert.deepEqual(timeline.clips[1], clip(5, {start: 3, speed: 0.5, volume: 0.6}));
  assert.deepEqual(timeline.clips[2], clip(9, {start: 5, speed: 0.5, volume: 0.6, transition_in: 0}));
  assert.equal(videoLayout(timeline).duration, original.duration);
  assert.equal(videoLayout(timeline).entries[2].start, playhead);
});

test('splitting at an endpoint, into an existing dissolve, or outside the selection keeps the original track', () => {
  const timeline = project([clip(2), clip(2)]);
  const snapshot = JSON.stringify(timeline);
  for (const time of [-0.1, 0, 1.9, 2, 5]) assert.equal(splitItem(timeline, 'clips', 0, time), false);
  assert.equal(splitItem(timeline, 'clips', 1, 1.7), false);
  assert.equal(JSON.stringify(timeline), snapshot);
});

test('splitting BGM preserves both source trim and placement, and stacked music lanes keep original indexes', () => {
  const music = [
    {asset_id: 'a', start: 2, end: 7, offset: 4, volume: 0.55},
    {asset_id: 'b', start: 0, end: 6, offset: 0, volume: 0.8}
  ];
  const timeline = project([], music);
  assert.equal(splitItem(timeline, 'music', 0, 6), true);
  assert.deepEqual(music[1], {asset_id: 'a', start: 4, end: 7, offset: 6, volume: 0.55});
  const tracks = musicLayout(music);
  assert.equal(tracks.rows, 2);
  assert.deepEqual(tracks.entries.map(e => [e.index, e.start, e.end, e.row]), [[0, 4, 6, 1], [1, 6, 9, 0], [2, 0, 6, 0]]);
});

test('fractional and long durations display consistently at minute boundaries', () => {
  assert.equal(clock(59.999), '01:00.00');
  assert.equal(clock(100 * 60.0 + 0.25), '100:00.25');
  assert.equal(videoLayout(project()).duration, 0);
});

test('dropping before a positioned video keeps its start for the whole inserted group', () => {
  const moved = clip(2), imported = clip(2), anchor = clip(2, {offset: 10, track: 1});
  const timeline = {...project([moved, anchor]), video_tracks: 2, audio_tracks: 1};
  assert.equal(dropOnTrack(timeline, 'clips', moved, 1, 10.2, 0.2), 0);
  assert.equal(dropOnTrack(timeline, 'clips', imported, 1, 10.2, 0, moved), 1);
  const entries = videoLayout(timeline).entries;
  assert.deepEqual(entries.map(e => e.item), [moved, imported, anchor]);
  assert.deepEqual(entries.map(e => [e.start, e.overlap]), [[10, 0], [11.6, 0.4], [13.2, 0.4]]);

  const nextAnchor = clip(2, {track: 1, offset: 20}), after = clip(1);
  timeline.clips.push(nextAnchor);
  dropOnTrack(timeline, 'clips', after, 1, 15);
  assert.deepEqual(videoLayout(timeline).entries.map(e => e.start), [10, 11.6, 13.2, 14.8, 20]);
  assert.equal(nextAnchor.offset, 20);
});

test('dropping in a gap leaves later anchors in place and multiple imports stay in order', () => {
  const later = clip(1, {offset: 10}), first = clip(2), next = clip(2);
  const timeline = project([later]); // Existing single-track drafts also support positioned clips.
  dropOnTrack(timeline, 'clips', first, 0, 4.21);
  dropOnTrack(timeline, 'clips', next, 0, 4.21, 0, first);
  assert.deepEqual(videoLayout(timeline).entries.map(e => e.start), [4.2, 5.8, 10]);
  assert.equal(later.offset, 10);

  timeline.audio_tracks = 2;
  const firstAudio = {start: 1, end: 5, speed: 2, volume: 1}, nextAudio = {start: 0, end: 2, volume: 1};
  dropOnTrack(timeline, 'music', firstAudio, 1, 5);
  dropOnTrack(timeline, 'music', nextAudio, 1, 5, 0, firstAudio);
  assert.deepEqual(timeline.music.map(item => [item.track, item.offset]), [[1, 5], [1, 7]]);
});

test('video tracks have independent cuts and dissolves, and a timed clip stays put when split', () => {
  const timeline = {...project([clip(2), clip(3, {track: 1, offset: 2}), clip(2)]), video_tracks: 2, audio_tracks: 1};
  const {entries} = videoLayout(timeline);
  assert.deepEqual(entries.map(e => [e.track, e.start, e.end, e.overlap]), [[0, 0, 2, 0], [1, 2, 5, 0], [0, 1.6, 3.6, 0.4]]);
  assert.equal(splitItem(timeline, 'clips', 0, 1.9), false);
  assert.equal(splitItem(timeline, 'clips', 1, 3), true);
  assert.deepEqual(videoLayout(timeline).entries.map(e => [e.start, e.end]), [[0, 2], [2, 3], [3, 5], [1.6, 3.6]]);
});

test('separating a trimmed speed-adjusted clip preserves the mix and creates only one independent audio item', () => {
  const score = {asset_id: 'a', start: 0, end: 8, offset: 0, volume: 0.2};
  const original = clip(6, {start: 2, speed: 2, volume: 0.7});
  const timeline = {...project([clip(3), original, clip(2)], [score]), video_tracks: 1, audio_tracks: 1};
  const {entries, duration} = videoLayout(timeline);
  const start = entries[1].start, sampleTimes = [start, start + 0.2, start + 1, start + 1.8];
  const gain = time => previewSources(videoLayout(timeline).entries, musicLayout(timeline.music).entries, time)
    .reduce((mix, source) => mix + source.gain, 0);
  const before = sampleTimes.map(gain);
  const index = detachAudio(timeline, 1);
  assert.equal(index, 1);
  assert.equal(detachAudio(timeline, 1), null);
  assert.equal(timeline.music.length, 2);
  assert.equal(timeline.audio_tracks, 2);
  assert.equal(original.audio_detached, true);
  const audio = timeline.music[index];
  assert.deepEqual([audio.track, audio.start, audio.end, audio.offset, audio.speed, audio.volume], [1, 2, 6, start, 2, 0.7]);
  sampleTimes.forEach((time, i) => assert.ok(Math.abs(gain(time) - before[i]) < 1e-10));
  assert.equal(videoLayout(timeline).duration, duration);
  audio.offset = 8;
  assert.equal(splitItem(timeline, 'music', index, 8.5), true);
  assert.equal(timeline.music[index + 1].start, 3);
  assert.equal(timeline.music[index + 1].offset, 8.5);
  assert.equal(videoLayout(timeline).duration, 10);
  assert.equal(original.start, 2);
  assert.equal(videoLayout(timeline).entries[1].start, start);
});

test('audio tails extend new drafts, legacy music stays capped, and fractional-speed detach preserves the final frame', () => {
  const music = [{asset_id: 'a', start: 0, end: 1, speed: 0.5, offset: 3, volume: 1, track: 0}];
  assert.equal(videoLayout(project([clip(1)], music)).duration, 1);
  assert.equal(videoLayout({...emptyTimeline(preset), music}).duration, 5);
  const timeline = {...emptyTimeline(preset), clips: [clip(1, {speed: 1.15})]};
  const original = videoLayout(timeline).duration;
  detachAudio(timeline, 0);
  assert.equal(videoLayout(timeline).duration, original);
});

test('detaching three consecutive clips in either order keeps their dissolves on one visible audio lane', () => {
  for (const order of [[0, 1, 2], [2, 1, 0]]) {
    const clips = [0.3, 0.6, 0.9].map(volume => clip(2.3, {speed: 1.15, volume}));
    const timeline = {...project(clips), video_tracks: 1, audio_tracks: 1};
    const pictures = videoLayout(timeline);
    const mix = time => previewSources(pictures.entries, musicLayout(timeline.music).entries, time)
      .reduce((sum, source) => sum + source.gain, 0);
    const midpoints = pictures.entries.slice(1).map(e => e.start + e.overlap / 2);
    const original = midpoints.map(mix);
    for (const index of order) detachAudio(timeline, index);
    assert.equal(timeline.audio_tracks, 1);
    const sound = musicLayout(timeline.music);
    assert.deepEqual(sound.entries.map(e => [e.track, e.row]), [[0, 0], [0, 0], [0, 0]]);
    assert.deepEqual(sound.entries.map(e => e.start), order.map(index => pictures.entries[index].start));
    midpoints.forEach((time, i) => assert.ok(Math.abs(mix(time) - original[i]) < 1e-10));
  }
});

test('hard cuts at fractional playback speeds share a lane despite subframe source audio tails', () => {
  const timeline = {...project([clip(2, {speed: 1.15}), clip(2, {speed: 1.15})]), transition: 0};
  const pictures = videoLayout(timeline).entries;
  assert.equal(pictures[1].start, pictures[0].end);
  for (const index of [1, 0]) detachAudio(timeline, index);
  const sound = musicLayout(timeline.music);
  assert.deepEqual(sound.entries.map(e => [e.track, e.row]), [[0, 0], [0, 0]]);
  assert.deepEqual(timeline.music.map(item => [item.start, item.end, item.speed]), [[0, 2, 1.15], [0, 2, 1.15]]);
  assert.equal(timeline.audio_tracks, 1);
});

test('a half-frame source duration rounds the same way for the dissolve and its detached sound', () => {
  const timeline = project([clip(1.15), clip(2)]);
  assert.equal(videoLayout(timeline).entries[0].frames, 35);
  for (const index of [1, 0]) detachAudio(timeline, index);
  assert.equal(timeline.audio_tracks, 1);
  assert.equal(musicLayout(timeline.music).rows, 1);
});

test('moving a pair and splitting inside its original dissolve keeps all three sounds on one row', () => {
  const timeline = project([clip(2), clip(2)]);
  for (const index of [0, 1]) detachAudio(timeline, index);
  for (const audio of timeline.music) audio.offset += 3;
  assert.ok(splitItem(timeline, 'music', 0, 4.8));
  assert.deepEqual(musicLayout(timeline.music).entries.map(entry => entry.row), [0, 0, 0]);
});

test('when music occupies A1 each detached neighbor reuses A2, while overlapping music stays stacked', () => {
  const score = {asset_id: 'a', start: 0, end: 8, offset: 0, volume: 0.2};
  const overlay = {...score, offset: 1};
  const timeline = {...project([clip(2), clip(2), clip(2)], [score, overlay]), video_tracks: 1, audio_tracks: 1};
  for (const index of [1, 0, 2]) detachAudio(timeline, index);
  assert.equal(timeline.audio_tracks, 2);
  assert.deepEqual(musicLayout(timeline.music).entries.map(e => [e.track, e.row]),
    [[0, 0], [0, 1], [1, 0], [1, 0], [1, 0]]);
});

test('overlapping sound from another video track or a manually shifted clip still needs its own lane', () => {
  const timeline = {...project([clip(2), clip(2), clip(2, {track: 1, offset: 1.6})]), video_tracks: 2, audio_tracks: 1};
  const first = detachAudio(timeline, 0);
  const upper = detachAudio(timeline, 2);
  assert.equal(timeline.music[upper].track, 1);
  dropOnTrack(timeline, 'music', timeline.music[first], 0, 0.2);
  const second = detachAudio(timeline, 1);
  assert.equal(timeline.music[second].track, 2);
  timeline.music[second].track = 0;
  assert.equal(musicLayout(timeline.music).rowsByTrack.get(0), 2);
});

test('restored detached sounds keep their existing tracks and voice effects and can share a row when moved together', () => {
  const clips = [clip(2, {audio_detached: true}), clip(2, {audio_detached: true})];
  const score = {asset_id: 'a', start: 0, end: 6, offset: 0, volume: 0.35};
  const voice_effect = {key: 'processed', start: 0, end: 2};
  const sound = {asset_id: 'v', start: 0, end: 2, speed: 1, volume: 1, voice_effect};
  const saved = {...project(clips, [score,
    {...sound, track: 1, offset: 0, envelope: [[1.6, 1], [2, 0]]},
    {...sound, track: 2, offset: 1.6, envelope: [[0, 0], [0.4, 1]]}]), video_tracks: 1, audio_tracks: 3};
  const timeline = restoreTimeline(saved, assets, preset);
  assert.deepEqual(timeline.music.slice(1).map(item => item.track), [1, 2]);
  timeline.music[2].track = 1;
  assert.deepEqual(musicLayout(timeline.music).entries.map(e => [e.track, e.row]), [[0, 0], [1, 0], [1, 0]]);
  assert.deepEqual(timeline.music.slice(1).map(item => item.voice_effect), [voice_effect, voice_effect]);
  assert.deepEqual(timeline.music.slice(1).map(item => item.envelope), saved.music.slice(1).map(item => item.envelope));
});

test('separating legacy video leaves a long backing track capped even after new audio extends the project', () => {
  const bgm = {asset_id: 'a', start: 0, end: 60, offset: 0, volume: 0.35};
  const timeline = project([clip(2)], [bgm]);
  const index = detachAudio(timeline, 0);
  assert.equal(videoLayout(timeline).duration, 2);
  assert.equal(bgm.follow_video_end, true);
  timeline.music[index].offset = 3;
  const layout = videoLayout(timeline);
  const music = musicLayout(timeline.music, layout.pictureDuration);
  assert.equal(layout.duration, 5);
  assert.equal(bgm.end, 60);
  assert.deepEqual(previewSources(layout.entries, music.entries, 3.5).map(s => s.item), [timeline.music[index]]);
  bgm.follow_video_end = false;
  assert.equal(videoLayout(timeline).duration, 60);
});

test('a dissolve on the upper video track preserves lower-track sound and follows picture priority', () => {
  const first = clip(3);
  const incoming = clip(4, {volume: 0.8, speed: 0.5, start: 1});
  const base = clip(8, {volume: 0.6});
  const upper = {item: first, track: 1, start: 0, end: 3, overlap: 0};
  const lower = {item: base, track: 0, start: 0, end: 8, overlap: 0};
  const next = {item: incoming, track: 1, start: 2, end: 8, overlap: 1};
  const state = previewSources([upper, lower, next], [], 2.5);
  assert.deepEqual(state.map(source => [source.item, source.layer, source.opacity, source.gain, source.sourceTime]),
    [[base, 0, 1, 0.6, 2.5], [first, 1, 1, 0.5, 2.5], [incoming, 2, 0.5, 0.4, 1.25]]);
  assert.deepEqual(previewSources([upper, lower, next], [], 3).map(source => source.item), [base, incoming]);
});

test('detached audio stays in sync at the clip speed and plays alongside music across a picture gap', () => {
  const picture = clip(5, {start: 1, speed: 2, audio_detached: true});
  const detached = {asset_id: 'v', start: 1, end: 5, speed: 2, volume: 0.8, envelope: [[1, 0], [3, 1]]};
  const bgm = {asset_id: 'a', start: 0, end: 6, volume: 0.4};
  const video = [{item: picture, track: 0, start: 0, end: 2, overlap: 0}];
  const sound = [{item: detached, track: 1, start: 0, end: 2}, {item: bgm, track: 0, start: 0, end: 6}];
  const concurrent = previewSources(video, sound, 0.5);
  assert.deepEqual(concurrent.map(source => [source.sourceTime, source.speed, source.gain]),
    [[2, 2, 0], [2, 2, 0.4], [0.5, 1, 0.4]]);
  sound[0] = {...sound[0], start: 2, end: 4};
  const gap = previewSources(video, sound, 3.5);
  assert.deepEqual(gap.map(source => [source.video, source.item, source.sourceTime, source.gain]),
    [[false, detached, 4, 0.8], [false, bgm, 3.5, 0.4]]);
  assert.equal(previewSources(video, sound, 4).length, 1);
});

test('processed audio uses WAV-relative time but keeps fades, speed and split points in source time', () => {
  const voice_effect = {key: 'result', start: 2, end: 9};
  const saved = project([], [{asset_id: 'a', start: 3, end: 6, offset: 4, volume: 1, speed: 2,
    envelope: [[3, 0], [5, 1]], voice_effect}]);
  const timeline = restoreTimeline(saved, assets, preset);
  const sample = () => previewSources([], musicLayout(timeline.music).entries, 4.5)[0];
  assert.equal(sample().sourceTime, 2);
  assert.equal(sample().gain, 0.5);
  assert.ok(splitItem(timeline, 'music', 0, 4.5));
  assert.equal(sample().sourceTime, 2);
  assert.deepEqual(timeline.music[1].voice_effect, voice_effect);
  delete timeline.music[1].voice_effect;
  assert.equal(sample().sourceTime, 4);
  assert.equal(sample().gain, 0.5);
  assert.equal(timeline.music[0].voice_effect.key, 'result');
});

test('batch voice processing affects only original clips and rejects partial, stale or incomplete results', () => {
  const original = {asset_id: 'a', start: 2, end: 6, offset: 0, volume: 1};
  const other = {...original, asset_id: 'b'}, added = {...original};
  const items = [original, other], pending = voiceTargets(items);
  items.push(added);
  const a = {asset_id: 'a', key: 'a-result', start: 2, end: 6};
  const b = {asset_id: 'b', key: 'b-result', start: 1, end: 8};
  assert.deepEqual(resolveVoiceTargets(pending, items, [b, a]), [a, b]);
  assert.equal(resolveVoiceTargets(pending, items, [b]), null);
  assert.equal(resolveVoiceTargets(pending, [added, other], [a, b]), null);
  const extended = voiceTargets([original], {start: 1});
  assert.equal(resolveVoiceTargets(extended, items, [a]), null);
  assert.equal(original.start, 2);
  assert.deepEqual(resolveVoiceTargets(extended, items, [{...a, start: 1}]), [{...a, start: 1}]);
  other.end = 5;
  assert.equal(resolveVoiceTargets(pending, items, [a, b]), null);
});
