'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const {createClipGroups} = require('../web/clip-groups.js');
const {videoLayout, dropOnTrack} = require('../web/app.js');
const {groupItems, ungroupItems, groupIndexes, moveGroup, dropItem, removeItems, captureGroupGaps, restoreGroupGaps} =
  createClipGroups({videoLayout, dropOnTrack, FPS: 30, trackOf: item => item.track ?? 0});

const video = (id, extra = {}) => ({asset_id: id, start: 0, end: 2, speed: 1, volume: 1, ...extra});
const project = clips => ({clips, music: [], transition: 0.4, video_tracks: 2, audio_tracks: 2});
const starts = timeline => Object.fromEntries(videoLayout(timeline).entries.map(e => [e.item.asset_id, e.start]));

test('grouping and ungrouping preserve the original edits and accept nonconsecutive same-track clips', () => {
  const timeline = project([video('a'), video('overlay', {track: 1}), video('b'), video('c', {offset: 6})]);
  const original = structuredClone(timeline);
  assert.equal(groupItems(timeline, 'clips', [1, 0]), null);
  const id = groupItems(timeline, 'clips', [3, 0]);
  assert.ok(id);
  assert.deepEqual(groupIndexes(JSON.parse(JSON.stringify(timeline)), 'clips', id), [0, 3]);
  assert.equal(groupItems(timeline, 'clips', [0, 3]), null);
  assert.equal(groupItems(timeline, 'clips', [0, 2]), null);
  const bigger = groupItems(timeline, 'clips', [0, 2, 3]);
  assert.ok(bigger && bigger !== id);
  assert.deepEqual(groupIndexes(timeline, 'clips', id), []);
  assert.ok(ungroupItems(timeline, 'clips', bigger));
  assert.deepEqual(timeline, original);
});

test('an audio group shifts together from its earliest time, keeping overlaps, gaps, trims and effects', () => {
  const timeline = project([]);
  const a = {...video('a'), offset: 3.025, voice_effect: {key: 'v'}};
  const b = {...video('b'), offset: 2.025, envelope: [[0, 0], [1, 1]]};
  const other = {...video('other'), offset: 2.5};
  const c = {...video('c'), offset: 8.025};
  timeline.music.push(a, other, c, b);
  const id = groupItems(timeline, 'music', [0, 2, 3]);
  const original = structuredClone(timeline.music);
  assert.ok(moveGroup(timeline, 'music', id, 1, 0.2, 0.5));
  assert.deepEqual(timeline.music, [
    {...original[0], offset: 1, track: 1}, original[1], {...original[2], offset: 6, track: 1},
    {...original[3], offset: 0, track: 1},
  ]);
});

test('moving separated video members leaves skipped clips on their track and keeps internal dissolves and gaps', () => {
  const timeline = project([video('a'), video('b'), video('skipped'), video('c'), video('d', {offset: 11})]);
  const id = groupItems(timeline, 'clips', [0, 1, 3, 4]);
  const original = starts(timeline);
  assert.ok(moveGroup(timeline, 'clips', id, 1, 6, 1));
  const moved = starts(timeline);
  assert.equal(moved.skipped, original.skipped);
  for (const index of groupIndexes(timeline, 'clips', id)) {
    const item = timeline.clips[index];
    assert.equal(item.track, 1);
    assert.equal(Math.round((moved[item.asset_id] - original[item.asset_id]) * 30), 150);
  }
  assert.deepEqual(videoLayout(timeline).entries.filter(e => e.track === 1).map(e => e.overlap), [0, 0.4, 0, 0]);
});

test('placing a video group before another group ripples its internal positioned clips as one unit', () => {
  const timeline = project([video('left', {track: 1, offset: 4}), video('right', {track: 1, offset: 10}),
    video('a'), video('b')]);
  groupItems(timeline, 'clips', [0, 1]);
  const moving = groupItems(timeline, 'clips', [2, 3]);
  assert.ok(moveGroup(timeline, 'clips', moving, 1, 4.5, 0.5));
  assert.deepEqual(timeline.clips.map(item => item.asset_id), ['a', 'b', 'left', 'right']);
  const times = starts(timeline);
  assert.equal(times.a, 4);
  assert.equal(Math.round((times.b - times.a) * 30), 48);
  assert.equal(Math.round((times.right - times.left) * 30), 180);
});

test('reordering two interleaved groups keeps timing inside both groups, including original empty space', () => {
  const timeline = project([video('a'), video('b'), video('c'), video('d', {offset: 10})]);
  const moving = groupItems(timeline, 'clips', [0, 2]);
  groupItems(timeline, 'clips', [1, 3]);
  const before = starts(timeline);
  assert.ok(moveGroup(timeline, 'clips', moving, 0, 1, 0));
  const after = starts(timeline);
  assert.deepEqual(timeline.clips.map(i => i.asset_id), ['a', 'c', 'b', 'd']);
  for (const [first, last] of [['a', 'c'], ['b', 'd']]) {
    assert.equal(Math.round((after[last] - after[first]) * 30), Math.round((before[last] - before[first]) * 30));
  }
});

test('dropping library items and repeated imports inserts beside the entire existing video group', () => {
  const timeline = project([video('a'), video('b'), video('c')]);
  groupItems(timeline, 'clips', [0, 2]);
  const first = video('new1'), second = video('new2');
  assert.equal(dropItem(timeline, 'clips', first, 0, 1.9), 0);
  assert.equal(dropItem(timeline, 'clips', second, 0, 1.9, 0, first), 1);
  assert.deepEqual(timeline.clips.map(i => i.asset_id), ['new1', 'new2', 'a', 'b', 'c']);
});

test('deleting earlier footage ripples a group with a positioned member without stretching its gap', () => {
  const timeline = {...project([video('x'), video('a'), video('b', {offset: 6})]), transition: 0};
  groupItems(timeline, 'clips', [1, 2]);
  assert.ok(removeItems(timeline, 'clips', [0]));
  assert.deepEqual(starts(timeline), {a: 0, b: 4});
  assert.ok(removeItems(timeline, 'clips', [1]));
  assert.deepEqual(timeline.clips, []);
});

test('removing a skipped video inside a group preserves the original relative starts on either side', () => {
  const timeline = project([video('a'), video('middle'), video('b')]);
  groupItems(timeline, 'clips', [0, 2]);
  const before = starts(timeline);
  assert.ok(removeItems(timeline, 'clips', [1]));
  assert.deepEqual(starts(timeline), {a: before.a, b: before.b});
});

test('an edit to the speed before a group moves its gap with it and repeated restoration is harmless', () => {
  const timeline = {...project([video('x'), video('a'), video('b', {offset: 6})]), transition: 0};
  groupItems(timeline, 'clips', [1, 2]);
  const before = captureGroupGaps(timeline);
  timeline.clips[0].speed = 2;
  restoreGroupGaps(timeline, before);
  assert.deepEqual(starts(timeline), {x: 0, a: 1, b: 5});
  const result = structuredClone(timeline);
  restoreGroupGaps(timeline, before);
  assert.deepEqual(timeline, result);
});
