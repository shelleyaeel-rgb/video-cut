'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const {Catalog, usage, removeReferences} = require('../web/asset-library.js');
const {videoLayout} = require('../web/app.js');

function catalog(...ids) {
  const library = new Catalog();
  for (const id of ids) library.assets.set(id, {id, name: 'repeat.mp4'});
  return library;
}
const clip = (asset_id, extra = {}) => ({asset_id, start: 0, end: 2, speed: 1, ...extra});
const starts = timeline => videoLayout(timeline).entries.map(entry => entry.start);

test('unused detection counts every track, repeated cuts and detached audio even when the picture is gone', () => {
  const library = catalog('video', 'detached', 'unused', 'audio');
  const timeline = {
    clips: [clip('video'), clip('video', {track: 2})],
    music: [clip('detached', {track: 1, volume: 0}), clip('audio'), clip('video')],
  };
  assert.deepEqual(usage(timeline, 'video'), {video: 2, audio: 1});
  assert.deepEqual(usage(timeline, 'detached'), {video: 0, audio: 1});
  assert.deepEqual(library.unused(timeline).map(item => item.id), ['unused']);
  library.hide(['unused']);
  assert.deepEqual(library.unused(timeline), []);
});

test('removing one source preserves neighbors, independent groups, edits and original absolute times', () => {
  const timeline = {transition: .4, clips: [
    clip('a', {group_id: 'g'}), clip('x', {track: 1, offset: 1}),
    clip('x', {group_id: 'g', start: 1}), clip('x', {end: 1}),
    clip('b', {track: 1, offset: 1.5}), clip('c', {group_id: 'g', mosaics: [{x: .3}]}),
    clip('d', {transition_in: .2}),
  ], music: [
    clip('x', {group_id: 'audio', offset: 2}),
    clip('song', {group_id: 'audio', offset: 2.519, voice_effect: {key: 'voice'}, envelope: [[0, 1]]}),
  ]};
  const before = starts(timeline);
  const selected = removeReferences(timeline, new Set(['x']), videoLayout(timeline).entries,
    {track: 'clips', index: 2}, [0, 2, 5]);
  assert.deepEqual(timeline.clips.map(i => i.asset_id), ['a', 'b', 'c', 'd']);
  assert.deepEqual(starts(timeline), [before[0], before[4], before[5], before[6]]);
  assert.deepEqual(timeline.clips.map(i => i.group_id), ['g', undefined, 'g', undefined]);
  assert.deepEqual(timeline.clips[2].mosaics, [{x: .3}]);
  assert.deepEqual(selected, {track: 'clips', index: 0});
  assert.deepEqual(timeline.music, [clip('song', {offset: 2.519, voice_effect: {key: 'voice'}, envelope: [[0, 1]]})]);
});

test('selection follows survivors and singletons become independently editable', () => {
  const timeline = {transition: .4, clips: [
    clip('x'), clip('a'), clip('b', {group_id: 'g'}), clip('x', {group_id: 'g'}),
  ], music: []};
  function remove(id, selection, indexes) {
    return removeReferences(timeline, new Set([id]), videoLayout(timeline).entries, selection, indexes);
  }
  const sel = remove('x', {track: 'clips', index: 0, anchor: 3, indexes: [0, 1, 2, 3]}, [0, 1, 2, 3]);
  assert.deepEqual(sel, {track: 'clips', index: 0, anchor: 0, indexes: [0, 1]});
  assert.equal(timeline.clips[1].group_id, undefined);
  const next = remove('a', sel, sel.indexes);
  assert.deepEqual(next, {track: 'clips', index: 0, anchor: 0});
  assert.equal(remove('b', next, [0]), null);
  assert.deepEqual(timeline.clips, []);
});

test('undo restores library order without hiding later imports, redo protects files until history expires', () => {
  const library = catalog('a', 'b', 'c');
  const before = {removed: library.removed};
  library.hide(['a', 'c']);
  const after = {removed: library.removed};
  library.assets.set('later', {id: 'later'});
  assert.deepEqual(library.saveState([before, after]), {
    assets: ['b', 'later'], removed_assets: ['a', 'c'], retained_assets: ['a', 'c'],
  });
  library.removed = before.removed;
  assert.deepEqual(library.saveState([after]).assets, ['a', 'b', 'c', 'later']);
  library.removed = after.removed;
  library.hide(['b']);
  const saved = library.saveState([after]);
  assert.deepEqual(saved.retained_assets, ['b']);
  library.release(saved, [after]);
  assert.deepEqual([...library.assets.keys()], ['b', 'later']);
  library.removed = after.removed;
  assert.deepEqual(library.saveState([]), {assets: ['b', 'later'], removed_assets: [], retained_assets: []});
});
