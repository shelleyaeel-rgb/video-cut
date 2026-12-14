'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const {active, fit, dragRect, pixelBounds, paint, createEditor, frameTime, firstFrame} = require('../web/mosaic.js');

test('only enabled mosaics within their half-open source time range are active', () => {
  const region = {start: 2, end: 3};
  assert.equal(active({}, 9), true);
  assert.equal(active(region, 1.99), false);
  assert.equal(active(region, 2), true);
  assert.equal(active(region, 2.99), true);
  assert.equal(active(region, 3), false);
  assert.equal(active({...region, enabled: false}, 2), false);
  assert.equal(active({start: .1 + .2, end: 1}, .3), true);
});

test('subframe and held-frame selection agrees with the output frame grid', () => {
  const clip = {start: 1, end: 3.04, speed: 2};
  assert.equal(firstFrame(clip, {start: 1.01, end: 1.02}, 30), null);
  assert.equal(firstFrame(clip, {start: 1.1, end: 2.1}, 30), 1 + 2 / 15);
  assert.equal(frameTime(clip, 1.1, 30), 1 + 1 / 15);
  assert.equal(frameTime(clip, 3.04, 30), 3);
  assert.equal(firstFrame(clip, {start: 3.01, end: 3.04}, 30), null);
  assert.equal(firstFrame(clip, {start: .5, end: 1.01}, 30), 1);
});

test('the editor fits the visible video and excludes black bars on either axis', () => {
  assert.deepEqual(fit(1080, 1920, 640, 360), {x: 0.341796875, y: 0, w: 0.31640625, h: 1});
  assert.deepEqual(fit(1920, 1080, 360, 640), {x: 0, y: 0.341796875, w: 1, h: 0.31640625});
  assert.deepEqual(fit(1920, 1080, 640, 360), {x: 0, y: 0, w: 1, h: 1});
});

const initial = Object.freeze({x: .25, y: .25, w: .5, h: .5, strength: 50});
const drag = {initial, origin: {x: .5, y: .5}, minW: .125, minH: .125};

test('reverse drawing and moving to an edge preserve the full selection', () => {
  assert.deepEqual(dragRect({origin: {x: .75, y: .25}}, {x: 0, y: 1}), {x: 0, y: .25, w: .75, h: .75});
  assert.deepEqual(dragRect(drag, {x: 0, y: 1}), {x: 0, y: .5, w: .5, h: .5});
  assert.deepEqual(dragRect(drag, {x: 1, y: 0}), {x: .5, y: 0, w: .5, h: .5});
});

test('all eight handles anchor their opposite edges; crossing the anchor keeps a positive area', () => {
  for (const handle of ['n', 's', 'e', 'w', 'nw', 'ne', 'sw', 'se']) {
    const {x, y, w, h} = dragRect({...drag, handle}, {x: .625, y: .625});
    assert.equal(x, handle.includes('w') ? .375 : .25);
    assert.equal(y, handle.includes('n') ? .375 : .25);
    assert.equal(x + w, handle.includes('e') ? .875 : .75);
    assert.equal(y + h, handle.includes('s') ? .875 : .75);
  }
  assert.deepEqual(dragRect({...drag, handle: 'nw'}, {x: 1, y: 1}), {x: .625, y: .625, w: .125, h: .125});
  assert.deepEqual(dragRect({...drag, handle: 'se'}, {x: 1, y: 1}), {x: .25, y: .25, w: .75, h: .75});
});

test('outward chroma rounding matches the renderer without expanding exact decimal edges', () => {
  assert.deepEqual(pixelBounds({x: .1, y: .1, w: .2, h: .2}, 320, 240),
    {x: 32, y: 24, w: 64, h: 48, cols: 9, rows: 7});
  assert.deepEqual(pixelBounds({x: .99, y: .99, w: .01, h: .01}, 320, 240),
    {x: 316, y: 236, w: 4, h: 4, cols: 1, rows: 1});
  assert.deepEqual(pixelBounds(initial, 1920, 1080), {x: 480, y: 270, w: 960, h: 540, cols: 30, rows: 17});
});

test('quick preview draws the frame once, pixelates each visible region and keeps the strongest on top', () => {
  const video = {videoWidth: 3840, videoHeight: 2160, readyState: 1};
  const draws = [], samples = [];
  const ctx = {drawImage(...args) {draws.push([this.imageSmoothingEnabled, ...args]);}};
  const small = {canvas: {width: 0, height: 0}, drawImage: (...args) => samples.push(args)};
  const canvas = {getContext: () => ctx, ownerDocument: {createElement: () => ({getContext: () => small})}};
  const regions = [initial, {...initial, strength: 1}, {...initial, enabled: false}, {...initial, start: 1, end: 2}];
  assert.equal(paint(canvas, video, regions, 0), false);
  assert.equal(draws.length, 0);
  video.readyState = 2;
  assert.equal(paint(canvas, video, regions, 0), true);
  assert.deepEqual(draws, [
    [true, video, 0, 0, 1920, 1080],
    [false, small.canvas, 0, 0, 160, 90, 480, 270, 960, 540],
    [false, small.canvas, 0, 0, 30, 17, 480, 270, 960, 540],
  ]);
  assert.deepEqual(samples.filter(draw => draw[0] === video), Array(2).fill([video, 960, 540, 1920, 1080, 0, 0, 960, 540]));
  assert.deepEqual(samples.at(-1).slice(-2), [30, 17]);
  assert.equal(regions[0], initial);
  assert.equal(paint(canvas, video, [], 0), true);
  assert.equal(draws.length, 4);
  assert.equal(draws[3][0], true);
});

test('pointer drags preview without committing until release; cancellation and black bars add no regions', t => {
  const node = () => ({
    children: [], style: {}, dataset: {}, classList: {add() {}, toggle() {}},
    append(child) {this.children.push(child);}, replaceChildren() {this.children = [];},
  });
  global.document = {createElement: node};
  global.ResizeObserver = class {observe() {}};
  t.after(() => {delete global.document; delete global.ResizeObserver;});
  const listeners = {}, previews = [], commits = [];
  let cancellations = 0;
  const host = {...node(), clientWidth: 320, clientHeight: 240, setPointerCapture() {},
    addEventListener(type, listener) {listeners[type] = listener;}};
  const editor = createEditor(host, {
    preview: (index, rect) => previews.push({index, rect}),
    commit: (index, rect) => commits.push({index, rect}),
    cancel: () => cancellations++,
  });
  editor.update({width: 240, height: 240, sourceTime: 1, drawing: true, selected: -1, regions: []});
  const [surface] = host.children;
  assert.equal(surface.style.left, '12.5%');
  surface.getBoundingClientRect = () => ({left: 40, top: 0, width: 240, height: 240});
  const pointer = (clientX, clientY, target = surface) => ({
    clientX, clientY, target, pointerId: 1, isPrimary: true, button: 0, preventDefault() {},
  });
  listeners.pointerdown(pointer(10, 60, host));
  listeners.pointerup(pointer(220, 180));
  listeners.pointerdown(pointer(100, 60));
  listeners.pointermove(pointer(220, 180));
  assert.deepEqual(previews, [{index: -1, rect: {x: .25, y: .25, w: .5, h: .5}}]);
  assert.equal(commits.length, 0);
  listeners.pointerup(pointer(350, 180));
  assert.deepEqual(commits, [{index: -1, rect: {x: .25, y: .25, w: .75, h: .5}}]);
  listeners.pointerdown(pointer(100, 60));
  listeners.pointercancel(pointer(180, 100));
  listeners.pointerup(pointer(220, 180));
  assert.equal(cancellations, 1);
  assert.equal(commits.length, 1);
});
