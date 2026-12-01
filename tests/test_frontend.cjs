'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const {videoLayout, musicLayout, splitItem, emptyTimeline, restoreTimeline, newItem,
  pictureOpacity, applyDefaultEffects, clock} = require('../web/app.js');

const project = (clips = [], music = []) => ({clips, music, transition: 0.4});
const clip = (end, extra = {}) => ({asset_id: 'v', start: 0, end, speed: 1, blur: true, blur_strength: 'normal', volume: 1, ...extra});

// Deliberately unlike the shipping preset to catch hard-coded import or restore settings.
const preset = {id: 'default-v2', name: '默认方案', transition: 0.8, speed: 0.5, blur: false,
  blur_strength: 'light', fade_out: 1.5, video_volume: 0.65, music_volume: 0.15};
const assets = new Map([['v', {id: 'v', kind: 'video', duration: 9}], ['a', {id: 'a', kind: 'audio', duration: 6}]]);

test('new drafts and imported video and music take independent editable values from the supplied preset', () => {
  const timeline = emptyTimeline(preset);
  assert.deepEqual(timeline, {preset: 'default-v2', transition: 0.8, fade_out: 1.5, clips: [], music: []});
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
