'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const {copyTargets, localRange, sourceRange} = require('../web/mosaic-panel.js');
const {splitItem, previewSources, videoLayout, restoreTimeline} = require('../web/app.js');
const {active} = require('../web/mosaic.js');

const region = {x: .1, y: .2, w: .3, h: .4, enabled: true, strength: 70, start: 3, end: 5};
const clip = {asset_id: 'v', start: 2, end: 8, speed: 2, offset: 4, volume: 1};

test('time fields use clip playback seconds and keep the same source interval after retiming', () => {
  assert.deepEqual(sourceRange(clip, .5, 1.5), {start: 3, end: 5});
  assert.deepEqual(localRange(clip, region), {start: .5, end: 1.5});
  assert.deepEqual(localRange({...clip, speed: .5, start: 4}, region), {start: 0, end: 2});
  assert.deepEqual(localRange({...clip, start: 6}, region), {start: 0, end: 0});
  assert.deepEqual(localRange(clip, {}), {start: 0, end: 3});
  const sources = videoLayout({clips: [{...clip, mosaics: [region]}], music: []}).entries;
  const visible = time => active(region, previewSources(sources, [], time)[0].sourceTime);
  assert.equal(visible(4.49), false);
  assert.equal(visible(4.5), true);
  assert.equal(visible(5.5), false);
  for (const range of [[-1, 2], [2, 1], [1, 1], [0, 4], [NaN, 2], [1, Infinity]]) {
    assert.equal(sourceRange(clip, ...range), null);
  }
});

test('splitting and restoring a masked clip preserves source bounds and independent regions', () => {
  const timeline = {clips: [{...clip, mosaics: [{...region}]}], music: [], transition: 0};
  assert.equal(splitItem(timeline, 'clips', 0, 5), true);
  const [left, right] = timeline.clips;
  assert.deepEqual(localRange(left, left.mosaics[0]), {start: .5, end: 1});
  assert.deepEqual(localRange(right, right.mosaics[0]), {start: 0, end: .5});
  right.mosaics[0].strength = 10;
  assert.equal(left.mosaics[0].strength, 70);
  const restored = restoreTimeline(JSON.parse(JSON.stringify(timeline)), new Map([['v', {duration: 8}]]), {id: 'test'});
  assert.deepEqual(restored.clips.map(item => item.mosaics), [[region], [{...region, strength: 10}]]);
});

test('batch copies are enabled, independent and whole-clip, without replacing or duplicating existing areas', () => {
  const a = {mosaics: [{...region}]}, b = {};
  const copies = copyTargets({...region, enabled: false}, [a, b]);
  assert.equal(copies.length, 2);
  for (const {item, region} of copies) (item.mosaics ??= []).push(region);
  assert.deepEqual(a.mosaics[0], region);
  assert.deepEqual(b.mosaics[0], {x: .1, y: .2, w: .3, h: .4, enabled: true, strength: 70});
  assert.deepEqual(copyTargets(region, [a, b]), []);
  a.mosaics[1].x = .3;
  assert.equal(b.mosaics[0].x, .1);
  assert.equal(copyTargets(region, [a, b]).length, 1);
});
