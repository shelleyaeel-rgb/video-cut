'use strict';

(() => {
  const clamp = (value, low, high) => Math.max(low, Math.min(value, high));
  // A seek to an exact boundary can round down when converted back to source time.
  const active = (region, time) => region.enabled !== false &&
    (region.start === undefined || (region.start <= time + 1e-10 && time + 1e-10 < region.end));
  const strength = region => region.strength ?? 50;

  // Use the same half-open frame interval as the FFmpeg overlay, including
  // cuts whose last frame is held slightly longer than the source duration.
  function frameTime(clip, time, fps) {
    const last = Math.max(0, Math.round((clip.end - clip.start) * fps / clip.speed) - 1);
    const frame = Math.floor((time - clip.start) * fps / clip.speed + 1e-8);
    return clip.start + clamp(frame, 0, last) * clip.speed / fps;
  }
  function firstFrame(clip, region, fps) {
    const first = Math.max(0, Math.ceil(((region.start ?? clip.start) - clip.start) * fps / clip.speed - 1e-8));
    const frames = Math.max(1, Math.round((clip.end - clip.start) * fps / clip.speed));
    const time = clip.start + first * clip.speed / fps;
    return first < frames && (region.end === undefined || time + 1e-10 < region.end) ? time : null;
  }

  // Align outwards to the same chroma boundaries as the yuv420p renderer.
  function pixelBounds(region, width, height) {
    const start = (value, size) => Math.min(size - 2, 2 * Math.floor(value * size / 2 + 1e-9));
    const end = (value, size) => Math.min(size, 2 * Math.ceil(value * size / 2 - 1e-9));
    const x = start(region.x, width), y = start(region.y, height);
    const w = Math.max(2, end(region.x + region.w, width) - x);
    const h = Math.max(2, end(region.y + region.h, height) - y);
    const block = Math.max(2, Math.round(Math.min(width, height) * (0.005 + strength(region) * 0.0005)));
    return {x, y, w, h, cols: Math.max(1, Math.round(w / block)), rows: Math.max(1, Math.round(h / block))};
  }

  const buffers = new WeakMap();
  function paint(canvas, video, regions, sourceTime, mediaTime = sourceTime) {
    const {videoWidth, videoHeight} = video;
    if (!videoWidth || !videoHeight || video.readyState < 2) return false;
    const ratio = Math.min(1, 1920 / Math.max(videoWidth, videoHeight), 1080 / Math.min(videoWidth, videoHeight));
    const width = Math.max(2, 2 * Math.floor(videoWidth * ratio / 2));
    const height = Math.max(2, 2 * Math.floor(videoHeight * ratio / 2));
    if (canvas.width !== width) canvas.width = width;
    if (canvas.height !== height) canvas.height = height;
    const ctx = canvas.getContext('2d', {alpha: false});
    if (!ctx) return false;
    // During playback cover the decoded frame even if its clock lags the playhead.
    const visible = regions.filter(region => active(region, sourceTime) || active(region, mediaTime))
      .sort((a, b) => strength(a) - strength(b));
    let pair = buffers.get(canvas);
    if (visible.length && !pair) {
      pair = [0, 1].map(() => canvas.ownerDocument.createElement('canvas').getContext('2d', {alpha: false}));
      if (pair.includes(null)) return false;
      buffers.set(canvas, pair);
    }
    ctx.imageSmoothingEnabled = true;
    ctx.drawImage(video, 0, 0, width, height);
    ctx.imageSmoothingEnabled = false;
    // Sample each region from the original video. Stronger regions win overlaps.
    for (const region of visible) {
      const {x, y, w, h, cols, rows} = pixelBounds(region, width, height);
      // A single large reduction of a video can sample just one pixel per
      // block. Reduce in stages so thin strokes contribute to the average.
      let image = video, sx = x * videoWidth / width, sy = y * videoHeight / height;
      let sw = w * videoWidth / width, sh = h * videoHeight / height;
      let index = 0;
      do {
        const small = pair[index];
        const dw = Math.max(cols, Math.floor(sw / 2)), dh = Math.max(rows, Math.floor(sh / 2));
        if (small.canvas.width < dw) small.canvas.width = dw;
        if (small.canvas.height < dh) small.canvas.height = dh;
        small.drawImage(image, sx, sy, sw, sh, 0, 0, dw, dh);
        image = small.canvas;
        sx = sy = 0;
        sw = dw;
        sh = dh;
        index = 1 - index;
      } while (sw > cols || sh > rows);
      ctx.drawImage(image, 0, 0, cols, rows, x, y, w, h);
    }
    return true;
  }

  // All edit coordinates refer to the fitted image, excluding the monitor's black bars.
  function fit(width, height, hostWidth, hostHeight) {
    const scale = Math.min(hostWidth / width, hostHeight / height);
    const w = width * scale / hostWidth, h = height * scale / hostHeight;
    return {x: (1 - w) / 2, y: (1 - h) / 2, w, h};
  }

  function dragRect({origin, initial, handle, minW, minH}, point) {
    if (!initial) {
      return {x: Math.min(origin.x, point.x), y: Math.min(origin.y, point.y),
        w: Math.abs(point.x - origin.x), h: Math.abs(point.y - origin.y)};
    }
    const {x, y, w, h} = initial;
    const dx = point.x - origin.x, dy = point.y - origin.y;
    if (!handle) return {x: clamp(x + dx, 0, 1 - w), y: clamp(y + dy, 0, 1 - h), w, h};
    const rect = {x, y, w, h};
    if (handle.includes('w')) {
      rect.x = clamp(x + dx, 0, x + w - Math.min(w, minW));
      rect.w = x + w - rect.x;
    }
    if (handle.includes('e')) rect.w = clamp(w + dx, Math.min(w, minW), 1 - x);
    if (handle.includes('n')) {
      rect.y = clamp(y + dy, 0, y + h - Math.min(h, minH));
      rect.h = y + h - rect.y;
    }
    if (handle.includes('s')) rect.h = clamp(h + dy, Math.min(h, minH), 1 - y);
    return rect;
  }

  function position(node, {x, y, w, h}) {
    Object.assign(node.style, {left: x * 100 + '%', top: y * 100 + '%', width: w * 100 + '%', height: h * 100 + '%'});
  }

  function createEditor(host, callbacks) {
    let state = null, drag = null, clearOnClick = false;
    host.classList.add('mosaic-editor');
    host.hidden = true;
    const surface = document.createElement('div'), outline = document.createElement('div');
    surface.className = 'mosaic-surface';
    outline.className = 'mosaic-outline';
    host.append(surface);
    for (const handle of ['n', 's', 'e', 'w', 'nw', 'ne', 'sw', 'se']) {
      const grip = document.createElement('i');
      grip.dataset.handle = handle;
      grip.style.cursor = handle + '-resize';
      grip.style.left = handle.includes('w') ? '0' : handle.includes('e') ? '100%' : '50%';
      grip.style.top = handle.includes('n') ? '0' : handle.includes('s') ? '100%' : '50%';
      outline.append(grip);
    }
    function resize() {
      if (!state || !host.clientWidth || !host.clientHeight) return;
      position(surface, fit(state.width, state.height, host.clientWidth, host.clientHeight));
    }
    new ResizeObserver(resize).observe(host);

    function update(next) {
      state = next;
      host.hidden = !state;
      if (!state) {drag = null; return;}
      if (drag) return;
      resize();
      const {regions, sourceTime, selected, drawing} = state;
      const current = !drawing && regions[selected];
      host.classList.toggle('editing', !!(drawing || current));
      host.classList.toggle('drawing', drawing);
      surface.replaceChildren();
      if (!drawing) regions.forEach((region, index) => {
        if (index === selected || !active(region, sourceTime)) return;
        const hit = document.createElement('div');
        hit.className = 'mosaic-hit';
        hit.dataset.index = index;
        position(hit, region);
        surface.append(hit);
      });
      outline.hidden = !current;
      if (current) {
        outline.dataset.index = selected;
        outline.classList.toggle('inactive', !active(current, sourceTime));
        position(outline, current);
      }
      surface.append(outline);
    }

    function cancel() {
      if (!state || (!drag && !state.drawing && !(state.selected >= 0))) return false;
      drag = null;
      callbacks.cancel();
      return true;
    }
    function point(event, bounds) {
      return {x: clamp((event.clientX - bounds.left) / bounds.width, 0, 1),
        y: clamp((event.clientY - bounds.top) / bounds.height, 0, 1)};
    }
    host.addEventListener('click', event => {
      event.stopPropagation();
      // Keep the host visible until the click is consumed, or the monitor can start playback.
      if (clearOnClick) callbacks.select(-1);
    });
    host.addEventListener('pointerdown', event => {
      if (!state || drag || event.button !== 0 || !event.isPrimary) return;
      event.preventDefault();
      const bounds = surface.getBoundingClientRect();
      const index = state.drawing ? -1 : Number(event.target.closest('[data-index]')?.dataset.index);
      clearOnClick = Number.isNaN(index);
      if (clearOnClick) return;
      if (state.drawing && event.target !== surface) return;
      const initial = state.regions[index];
      host.setPointerCapture(event.pointerId);
      if (initial && index !== state.selected) callbacks.select(index);
      drag = {id: event.pointerId, origin: point(event, bounds), bounds, index, initial,
        handle: event.target.dataset.handle, minW: 5 / bounds.width, minH: 5 / bounds.height};
    });
    function move(event) {
      if (event.pointerId !== drag?.id) return;
      const rect = dragRect(drag, point(event, drag.bounds));
      outline.hidden = false;
      position(outline, rect);
      if (rect.w && rect.h) callbacks.preview(drag.index, rect);
    }
    host.addEventListener('pointermove', move);
    host.addEventListener('pointerup', event => {
      if (event.pointerId !== drag?.id) return;
      const action = drag;
      drag = null;
      const rect = dragRect(action, point(event, action.bounds));
      if (!action.initial && (rect.w < action.minW || rect.h < action.minH)) callbacks.cancel();
      else if (action.initial && Object.keys(rect).every(key => Math.abs(rect[key] - action.initial[key]) < 1e-10)) {
        callbacks.select(action.index);
      } else callbacks.commit(action.index, rect);
    });
    for (const name of ['pointercancel', 'lostpointercapture']) {
      host.addEventListener(name, event => {if (event.pointerId === drag?.id) cancel();});
    }
    return {update, cancel};
  }

  const api = {active, frameTime, firstFrame, paint, createEditor, fit, dragRect, pixelBounds};
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else globalThis.Mosaic = api;
})();
