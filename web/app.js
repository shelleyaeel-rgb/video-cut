'use strict';

const FPS = 30;
const clamp = (value, min, max) => Math.min(max, Math.max(min, value));
const sourceDuration = item => item.end - item.start;
const clipFrames = item => Math.max(1, Math.round(FPS * sourceDuration(item) / (item.speed ?? 1)));
const trackOf = item => item.track ?? 0;
const trackField = kind => kind === 'clips' ? 'video_tracks' : 'audio_tracks';
const trackCount = (timeline, kind) => timeline[trackField(kind)] ?? 1;
const trackName = (kind, number) => (kind === 'clips' ? 'V' : 'A') + (number + 1);
const audioLength = item => sourceDuration(item) / (item.speed ?? 1);
const hasTracks = timeline => timeline.video_tracks !== undefined || timeline.audio_tracks !== undefined;
function enableTracks(timeline) {
  if (!hasTracks(timeline)) {
    for (const audio of timeline.music) audio.follow_video_end = true;
  }
  timeline.video_tracks ??= 1;
  timeline.audio_tracks ??= 1;
}
const clock = value => {
  const cs = Math.max(0, Math.round(value * 100));
  return String(Math.floor(cs / 6000)).padStart(2, '0') + ':' +
    String(Math.floor(cs / 100) % 60).padStart(2, '0') + '.' + String(cs % 100).padStart(2, '0');
};

// Frame-based overlap and duration match the output renderer.
function videoLayout(timeline) {
  const entries = [];
  const lastOnTrack = new Map();
  let total = 0;
  for (const [index, item] of timeline.clips.entries()) {
    const track = trackOf(item);
    const frames = clipFrames(item);
    const previous = lastOnTrack.get(track);
    const overlap = previous && item.offset === undefined ? Math.min(Math.floor(previous.frames / 2), Math.floor(frames / 2),
      Math.round((item.transition_in ?? timeline.transition) * FPS)) : 0;
    const start = Math.max(previous?.endFrame ?? 0, Math.round((item.offset ?? 0) * FPS)) - overlap;
    const endFrame = start + frames;
    const entry = {item, index, track, frames, start: start / FPS, end: endFrame / FPS, endFrame, overlap: overlap / FPS};
    if (previous) previous.next = entry;
    lastOnTrack.set(track, entry);
    entries.push(entry);
    total = Math.max(total, endFrame);
  }
  const pictureDuration = total / FPS;
  if (hasTracks(timeline)) {
    for (const item of timeline.music) {
      if (item.follow_video_end) continue;
      total = Math.max(total, Math.round(item.offset * FPS) + 1, Math.round((item.offset + audioLength(item)) * FPS));
    }
  }
  return {entries, duration: total / FPS, pictureDuration};
}

// Remember the original cut even if the picture is later moved or deleted.
function audioOrigin(entry) {
  const start = entry.endFrame - entry.frames;
  return {track: entry.track, source_start: entry.item.start, start_frame: start,
    join_frame: start + Math.round(entry.overlap * FPS), end_frame: entry.endFrame};
}

function renumberAudioOrigins(music, removedTrack) {
  // Keep sounds from a deleted video track together under an unused track ID.
  const retired = music.reduce((min, audio) => Math.min(min, audio.video_origin?.track ?? 0), 0) - 1;
  for (const audio of music) {
    const origin = audio.video_origin;
    if (origin && origin.track >= removedTrack) {
      audio.video_origin = {...origin, track: origin.track === removedTrack ? retired : origin.track - 1};
    }
  }
}

function displacementFrames(audio) {
  const origin = audio.video_origin;
  const trimmed = (audio.start - origin.source_start) / (audio.speed ?? 1);
  return Math.round((audio.offset - trimmed) * FPS) - origin.start_frame;
}

function audioConflict(first, second) {
  if (first.offset + audioLength(first) <= second.offset + 0.000001 ||
      second.offset + audioLength(second) <= first.offset + 0.000001) return false;
  if (!first.video_origin || !second.video_origin || first.offset === second.offset) return true;
  if (first.video_origin.start_frame > second.video_origin.start_frame) [first, second] = [second, first];
  const left = first.video_origin, right = second.video_origin;
  if (left.track !== right.track || left.start_frame === right.start_frame ||
      (left.end_frame !== right.join_frame && left.end_frame !== right.start_frame)) return true;
  // A split keeps its source position within the dissolve. Moving either sound
  // independently or extending it past the original cut creates a real overlap.
  const shift = displacementFrames(first);
  if (shift !== displacementFrames(second)) return true;
  return Math.round(first.offset * FPS) + clipFrames(first) > left.end_frame + shift ||
    Math.round(second.offset * FPS) < right.start_frame + shift;
}

function musicLayout(music, pictureDuration = Infinity) {
  const tracks = new Map();
  const entries = music.map((item, index) => ({item, index, track: trackOf(item), start: item.offset, end: item.offset + audioLength(item)}));
  for (const entry of [...entries].sort((a, b) => a.start - b.start)) {
    entry.audibleEnd = entry.item.follow_video_end ? Math.min(pictureDuration, entry.end) : entry.end;
    if (!tracks.has(entry.track)) tracks.set(entry.track, []);
    const rows = tracks.get(entry.track);
    let row = rows.findIndex(active => active.every(other => !audioConflict(other.item, entry.item)));
    if (row === -1) row = rows.length;
    entry.row = row;
    rows[row] = (rows[row] || []).filter(other => other.end > entry.start);
    rows[row].push(entry);
  }
  const rowsByTrack = new Map([...tracks].map(([track, rows]) => [track, rows.length]));
  return {entries, rowsByTrack, rows: Math.max(1, ...rowsByTrack.values())};
}

function splitPoint(item, entry, playhead, video, following) {
  const frame = Math.round((playhead - entry.start) * FPS);
  const offset = frame / FPS;
  const cut = item.start + offset * (item.speed ?? 1);
  if (offset <= 0 || cut >= item.end - 0.000001) return null;
  if (video) {
    // Keep the existing dissolves and total output duration intact on both sides.
    const incoming = Math.round(entry.overlap * FPS);
    const outgoing = Math.round((following?.overlap || 0) * FPS);
    if (frame < Math.max(1, incoming * 2) || entry.frames - frame < Math.max(1, outgoing * 2)) return null;
  }
  return {cut, offset};
}

function splitItem(timeline, track, index, playhead) {
  const item = timeline[track][index];
  if (!item) return false;
  const video = track === 'clips';
  const entries = video ? videoLayout(timeline).entries : musicLayout(timeline.music).entries;
  const point = splitPoint(item, entries[index], playhead, video, entries[index].next);
  if (!point) return false;
  const right = {...item, start: point.cut};
  if (video) {
    right.transition_in = 0;
    delete right.offset;
    if (item.mosaics) right.mosaics = structuredClone(item.mosaics);
  }
  else right.offset += point.offset;
  timeline[track].splice(index, 1, {...item, end: point.cut}, right);
  return true;
}

function emptyTimeline(preset) {
  return {preset: preset.id, transition: preset.transition, fade_out: preset.fade_out, video_tracks: 1, audio_tracks: 1, clips: [], music: []};
}

const previousPreset = Object.freeze({speed: 0.75, blur: true, blur_strength: 'normal', transition: 0.4,
  fade_out: 0, video_volume: 1, music_volume: 0.35});

function restoreTimeline(saved, assets, preset) {
  const defaults = saved.preset === preset.id ? preset : previousPreset;
  // Drafts predating named presets rendered omitted speeds at full speed.
  const speed = saved.preset === 'default' || saved.preset === preset.id ? defaults.speed : 1;
  const bounds = item => ({start: 0, end: assets.get(item.asset_id).duration});
  const timeline = {
    transition: defaults.transition,
    fade_out: defaults.fade_out,
    ...saved,
    clips: (saved.clips || []).map(item => ({...bounds(item), speed, blur: defaults.blur,
      blur_strength: defaults.blur_strength, volume: defaults.video_volume, ...item})),
    music: (saved.music || []).map(item => ({...bounds(item), offset: 0, volume: defaults.music_volume, ...item})),
  };
  const legacyAudio = timeline.music.filter(audio => !audio.video_origin && assets.get(audio.asset_id).kind === 'video');
  if (legacyAudio.length) {
    const detached = videoLayout(timeline).entries.filter(entry => entry.item.audio_detached);
    for (const audio of legacyAudio) {
      const matches = detached.filter(({item, start}) => item.asset_id === audio.asset_id && start === audio.offset &&
        item.start === audio.start && item.end === audio.end && item.speed === (audio.speed ?? 1));
      if (matches.length === 1) audio.video_origin = audioOrigin(matches[0]);
    }
  }
  return timeline;
}

function newItem(asset, timeline, preset, track = 0) {
  const defaults = timeline.preset === preset.id ? preset : previousPreset;
  const common = {asset_id: asset.id, start: 0, end: asset.duration};
  if (track) common.track = track;
  if (asset.kind === 'video') return {...common, speed: defaults.speed, blur: defaults.blur,
    blur_strength: defaults.blur_strength, volume: defaults.video_volume};
  const offset = timeline.music.reduce((end, item) => trackOf(item) === track ? Math.max(end, item.offset + audioLength(item)) : end, 0);
  return {...common, offset, volume: defaults.music_volume};
}

function detachAudio(timeline, index, preferredTrack = 0) {
  const entry = videoLayout(timeline).entries[index];
  if (!entry || entry.item.audio_detached) return null;
  const {item, start, end} = entry;
  enableTracks(timeline);
  const audio = {asset_id: item.asset_id, start: item.start, end: item.end, speed: item.speed,
    volume: item.volume, offset: start, video_origin: audioOrigin(entry)};
  const occupied = new Set(timeline.music.filter(other => audioConflict(other, audio)).map(trackOf));
  let track = preferredTrack;
  if (occupied.has(track)) {
    track = 0;
    while (occupied.has(track)) track++;
  }
  timeline.audio_tracks = Math.max(timeline.audio_tracks, track + 1);
  audio.track = track;
  const incoming = entry.overlap, outgoing = entry.next?.overlap ?? 0;
  if (incoming || outgoing) {
    const points = [];
    const add = (source, gain) => {
      const t = clamp(source, item.start, item.end);
      if (points.length && t <= points.at(-1)[0]) return;
      points.push([t, gain]);
    };
    if (incoming) {add(item.start, 0); add(item.start + incoming * item.speed, 1);}
    if (outgoing) {
      add(item.start + (end - start - outgoing) * item.speed, 1);
      add(item.end, 0);
    }
    audio.envelope = points;
  }
  item.audio_detached = true;
  return timeline.music.push(audio) - 1;
}

function applyDefaultEffects(timeline, preset) {
  timeline.preset = preset.id;
  timeline.transition = preset.transition;
  timeline.fade_out = preset.fade_out;
  for (const clip of timeline.clips) {
    clip.speed = preset.speed;
    clip.blur = preset.blur;
    clip.blur_strength = preset.blur_strength;
    // Splits generate a zero-width boundary to keep the source continuous.
    if (clip.transition_in > 0) delete clip.transition_in;
  }
}

function pictureOpacity(time, duration, fadeSeconds) {
  const total = Math.round(duration * FPS);
  if (!fadeSeconds || !total) return 1;
  const length = Math.min(total, Math.max(1, Math.round(fadeSeconds * FPS)));
  const frame = clamp(Math.floor(time * FPS + 1e-8), 0, total - 1);
  if (frame < total - length) return 1;
  return length === 1 ? 0 : (total - 1 - frame) / (length - 1);
}

function envelopeGain(points, sourceTime) {
  if (!points?.length) return 1;
  if (sourceTime <= points[0][0]) return points[0][1];
  for (let i = 1; i < points.length; i++) {
    const [end, to] = points[i];
    if (sourceTime <= end) {
      const [start, from] = points[i - 1];
      return from + (to - from) * (sourceTime - start) / (end - start);
    }
  }
  return points.at(-1)[1];
}

// Each processed WAV starts at zero, while cuts and fades use original source time.
function voiceTargets(items, trim = {}) {
  return items.map(item => ({item, from: item.start, to: item.end, track: trackOf(item),
    asset_id: item.asset_id, start: trim.start ?? item.start, end: trim.end ?? item.end}));
}

function coveringEffect(effects, target) {
  return effects.find(effect => effect.asset_id === target.asset_id && effect.key &&
    effect.start <= target.start && effect.end >= target.end);
}

function resolveVoiceTargets(targets, music, effects) {
  if (!targets?.length || !targets.every(({item, from, to, track}) =>
    music.includes(item) && item.start === from && item.end === to && trackOf(item) === track)) return null;
  const matches = targets.map(target => coveringEffect(effects, target));
  return matches.every(Boolean) ? matches : null;
}

function previewSources(videoEntries, musicEntries, time) {
  const active = entry => entry.start <= time && time < entry.end;
  const videos = videoEntries.filter(active).sort((a, b) => a.track - b.track);
  const sources = [];
  for (const [index, entry] of videos.entries()) {
    const {item} = entry;
    const elapsed = time - entry.start;
    // A dissolve blends two clips on the same track. Lower tracks keep their own sound.
    const incoming = entry.overlap ? clamp(elapsed / entry.overlap, 0, 1) : 1;
    const next = videos[index + 1];
    const outgoing = next && next.track === entry.track && next.overlap
      ? 1 - clamp((time - next.start) / next.overlap, 0, 1) : 1;
    sources.push({item, video: true, layer: index, opacity: incoming, speed: item.speed,
      sourceTime: Math.min(item.end, item.start + elapsed * item.speed),
      gain: item.audio_detached ? 0 : item.volume * incoming * outgoing});
  }
  for (const entry of musicEntries) {
    if (time < entry.start || time >= (entry.audibleEnd ?? entry.end)) continue;
    const {item} = entry;
    const speed = item.speed ?? 1;
    const sourceTime = Math.min(item.end, item.start + (time - entry.start) * speed);
    sources.push({item, video: false, speed, sourceTime: sourceTime - (item.voice_effect?.start ?? 0),
      gain: item.volume * envelopeGain(item.envelope, sourceTime)});
  }
  return sources;
}

function placeVideo(clips, item, number, before, offset) {
  const original = clips.indexOf(item);
  if (original >= 0) clips.splice(original, 1);
  const index = before ? clips.indexOf(before.item) : clips.length;
  item.track = number;
  if (offset === undefined) delete item.offset;
  else item.offset = offset;
  clips.splice(index, 0, item);
  return index;
}

function dropOnTrack(timeline, kind, item, number, pointer, grab = 0, previous = null) {
  const rows = timeline[kind];
  const placed = previous && trackOf(previous) === number && rows.includes(previous);
  const start = Math.max(0, Math.round((pointer - grab) * FPS) / FPS);
  if (kind === 'music') {
    item.track = number;
    item.offset = placed ? previous.offset + audioLength(previous) : start;
    const index = rows.indexOf(item);
    return index >= 0 ? index : rows.push(item) - 1;
  }
  const peers = videoLayout(timeline).entries.filter(e => e.track === number && e.item !== item);
  if (placed) {
    const previousIndex = peers.findIndex(e => e.item === previous);
    return placeVideo(rows, item, number, peers[previousIndex + 1]);
  }
  const before = peers.find(e => pointer < (e.start + e.end) / 2);
  const overClip = peers.some(e => e.start <= pointer && pointer < e.end);
  let offset = overClip ? undefined : start;
  if (overClip && before && pointer >= before.start && before.item.offset !== undefined) {
    // Inserting before a positioned clip transfers its start to the inserted group.
    offset = before.start;
    delete before.item.offset;
  }
  return placeVideo(rows, item, number, before, offset);
}

function mountEditor() {
  const $ = id => document.getElementById(id);
  const {groupItems, ungroupItems, groupIndexes, moveGroup, dropItem, removeItems, captureGroupGaps, restoreGroupGaps} =
    ClipGroups.createClipGroups({videoLayout, dropOnTrack, trackOf, FPS});
  const token = document.querySelector('meta[name="session-token"]').content;
  const library = new AssetLibrary.Catalog();
  const assets = library.assets;
  let defaultPreset;
  let timeline = {clips: [], music: []};
  let layout = videoLayout(timeline), music = musicLayout(timeline.music, layout.pictureDuration);
  let selected = null, position = 0, scale = 10, ready = false, importing = false;
  let targets = {clips: 0, music: 0};
  let playing = false, tick = 0, epoch = 0;
  let revision = 0, savedRevision = 0, saving = null, resetting = false;
  let renderedAssets;
  let activeJob = null, renderedRevision = -1, desktop = false, closing = false;
  let focusedTrack = null, model = {}, installTargets = null;
  const processed = new Map();
  let updateTimer, updateState = {};
  const sources = new Map();
  const undoStack = [], redoStack = [];
  const rendered = $('rendered');
  const element = (tag, cls, content) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (content !== undefined) node.textContent = content;
    return node;
  };
  const reported = new WeakSet(), queueKey = 'videocut-pending-errors-v1';
  let pendingErrors = [], sendingErrors = false, logWriteError = false, queueStored = true, sessionExpired = false;
  function scrub(value) {
    return String(value || '').split(token).join('[REDACTED]')
      .replace(/(Bearer\s+)\S+/gi, '$1[REDACTED]')
      .replace(/((?:token|password|passwd|secret|api[_-]?key|authorization|cookie)["']?\s*[:=]\s*["']?)[^\s&"'<>;,}\]]+/gi, '$1[REDACTED]');
  }
  function cleanReport(item) {
    const limits = {message:2000,stack:6000,source:300,task_id:64,client_id:64,client_time:64};
    return Object.fromEntries(Object.entries(limits).map(([key,limit]) => [key,scrub(item?.[key]).slice(0,limit)]));
  }
  try {
    const saved = JSON.parse(sessionStorage.getItem(queueKey) || '[]');
    if (Array.isArray(saved)) pendingErrors = saved.slice(-20).map(cleanReport);
  } catch (_) { /* Storage can be disabled; the current page keeps an in-memory queue. */ }
  function logStatus() {
    const node = $('log-status'); if (!node) return;
    node.textContent = logWriteError ? '日志写入失败，请检查磁盘空间和文件夹权限。' : pendingErrors.length ? `有 ${pendingErrors.length} 条页面错误待写入日志；${sessionExpired ? '服务会话已失效，请刷新页面后补交。' : '连接恢复后自动补交。'}${queueStored ? '关闭此标签页前请保持服务运行。' : '暂存不可用，刷新或关闭页面会丢失待交记录。'}` : '日志保存在本机，报错时可提供错误编号。';
  }
  function savePending() {
    try {sessionStorage.setItem(queueKey, JSON.stringify(pendingErrors));queueStored=true;} catch (_) {queueStored=false;}
    logStatus();
  }
  async function flushErrors() {
    if (closing || sendingErrors || sessionExpired || !pendingErrors.length) return;
    sendingErrors = true;
    try {
      while (pendingErrors.length) {
        const item = pendingErrors[0];
        const response = await fetch('/api/client-error', {method:'POST',headers:{'X-Session-Token':token,'Content-Type':'application/json'},body:JSON.stringify(item),signal:AbortSignal.timeout(5000)});
        const result = await response.json();
        sessionExpired = response.status === 403;
        if (result.logs) logWriteError = result.logs.write_error;
        if (!response.ok || !result.ok) break;
        pendingErrors = pendingErrors.filter(entry => entry.client_id !== item.client_id);savePending();
      }
    } catch (_) { /* Reporting must never recursively report its own network failure. */ }
    finally {sendingErrors=false;logStatus();}
  }
  function reportError(error, source='ui') {
    if (closing) return;
    if (error?.requestId || error?.taskId) return;
    if (error && typeof error === 'object') {
      if (reported.has(error)) return;
      reported.add(error);
    }
    const clientId = crypto.randomUUID();
    if (error && typeof error === 'object') {try {error.clientId=clientId;} catch (_) {}}
    pendingErrors.push(cleanReport({client_id:clientId,client_time:new Date().toISOString(),message:error?.message || String(error),stack:error?.stack || '',source,task_id:activeJob || ''}));
    pendingErrors = pendingErrors.slice(-20);savePending();void flushErrors();
  }
  window.addEventListener('error', event => reportError(event.error || new Error(event.message || `资源载入失败：${event.target?.tagName || 'unknown'}`), 'window.error'), true);
  window.addEventListener('unhandledrejection', event => reportError(event.reason, 'unhandledrejection'));
  window.addEventListener('online', () => void flushErrors());
  setInterval(() => void flushErrors(), 15000);
  function notice(error) {
    if (error instanceof Error) reportError(error);
    const ref = error.requestId || error.taskId || error.clientId;
    $('notice-text').textContent = (error.message || String(error)) + (ref ? '（编号 ' + ref + '）' : '');
    $('notice').hidden = false;
  }
  async function api(path, body, raw = false) {
    const headers = {'X-Session-Token': token};
    if (body !== undefined) headers['Content-Type'] = raw ? 'application/octet-stream' : 'application/json';
    const response = await fetch(path, {method: body === undefined ? 'GET' : 'POST', headers,
      body: body === undefined || raw ? body : JSON.stringify(body)});
    const data = await response.json();
    if (data.logs) {logWriteError = data.logs.write_error; logStatus();}
    if (!response.ok) {
      const error = new Error(data.error || '本机服务请求失败（' + response.status + '）');
      error.requestId = data.request_id;
      throw error;
    }
    void flushErrors();
    return data;
  }
  function run(action) { return async event => {try { await action(event); } catch (error) {notice(error);} }; }
  function on(id, event, action) { $(id).addEventListener(event, run(action)); }
  const mosaicPanel = MosaicPanel.create({
    $, element, assets, clock, notice, fps: FPS, entries: () => layout.entries,
    change: action => change(action, true), refresh: () => updateMedia(),
    activate(region) {
      pause();
      leaveRendered();
      const {item, start, end} = entryForSelection();
      const sourceTime = Mosaic.frameTime(item, item.start + (position - start) * item.speed, FPS);
      if (position < start || position >= end ||
          (region?.start !== undefined && (sourceTime < region.start || sourceTime >= region.end))) {
        const first = region && Mosaic.firstFrame(item, region, FPS);
        seek(start + ((first ?? item.start) - item.start) / item.speed);
      } else updateMedia(true);
    },
  });
  function saveLabel(text, saved = false) {
    $('save-state').textContent = text;
    $('save-state').classList.toggle('saved', saved);
  }
  function save() {
    if (saving) return saving;
    saving = (async () => {
      try {
        while (savedRevision < revision) {
          const current = revision;
          saveLabel('正在保存');
          const draft = library.saveState([...undoStack, ...redoStack]);
          await api('/api/project', {...draft, timeline});
          library.release(draft, [...undoStack, ...redoStack]);
          savedRevision = current;
        }
        saveLabel('草稿已保存', true);
      } catch (error) {
        saveLabel('保存失败');
        notice('草稿保存失败：' + error.message);
      } finally { saving = null; }
    })();
    return saving;
  }
  function selection() {return selected && timeline[selected.track][selected.index];}
  function singleSelection() {
    const item = selection();
    return selected?.indexes || item?.group_id ? null : item;
  }
  function trackEntries(track, number) {
    const entries = (track === 'clips' ? layout : music).entries;
    return entries.filter(entry => entry.track === number).sort((a, b) => a.start - b.start);
  }
  function selectedIndexes() {
    if (!selected) return [];
    if (selected.indexes) return selected.indexes;
    const id = selection().group_id;
    return id ? groupIndexes(timeline, selected.track, id) : [selected.index];
  }
  function groupingSelection() {
    const track = selected?.track ?? focusedTrack;
    if (!track) return {indexes: []};
    const number = selected ? trackOf(selection()) : targets[track];
    const indexes = selected ? selectedIndexes() : trackEntries(track, number).map(entry => entry.index);
    const items = timeline[track], id = items[indexes[0]]?.group_id;
    const group = id && indexes.every(index => items[index].group_id === id) ? id : null;
    return {track, number, indexes, group};
  }
  function groupStart(track, id) {
    const entries = track === 'clips' ? layout.entries : music.entries;
    return Math.min(...groupIndexes(timeline, track, id).map(index => entries[index].start));
  }
  function entryForSelection() {
    return selected && (selected.track === 'clips' ? layout : music).entries[selected.index];
  }
  function safePlay(node) {
    if (node.paused && !node.error && node.readyState >= 1 && !node.dataset.playPending) {
      node.dataset.playPending = '1';
      node.play().catch(() => {}).finally(() => {delete node.dataset.playPending;});
    }
  }
  function syncMedia(node, time, speed, gain, force) {
    // HTMLMediaElement volume is capped at unity. Rendered previews include gains above 100%.
    node.volume = Math.min(1, gain);
    node.playbackRate = speed;
    if (node.readyState >= 1 && (force || Math.abs(node.currentTime - time) > (playing ? 0.18 : 0.012))) {
      if (Math.abs(node.currentTime - time) > 0.006) node.currentTime = Math.max(0, time);
    }
    if (playing) safePlay(node);
    else if (!node.paused) node.pause();
  }
  const mosaicFrames = new WeakMap();
  function release(node) {
    mosaicFrames.get(node)?.remove();
    node.pause();
    node.removeAttribute('src');
    node.load();
    node.remove();
  }
  function clearSources() {
    for (const node of sources.values()) release(node);
    sources.clear();
  }
  function mediaFor(item, video) {
    let node = sources.get(item);
    if (node) return node;
    node = element(video ? 'video' : 'audio');
    node.preload = 'auto';
    node.playsInline = true;
    if (video) {
      $('live-layers').append(node);
      // A paused seek finishes asynchronously, after the last animation frame.
      const redraw = () => {
        if (!playing && sources.get(item) === node && !renderedMode() && mosaicFrames.has(node)) updateMedia();
      };
      node.addEventListener('loadeddata', redraw);
      node.addEventListener('seeked', redraw);
    }
    sources.set(item, node);
    node.addEventListener('loadedmetadata', () => {if (sources.get(item) === node) updateMedia(true);});
    node.addEventListener('error', () => {
      if (sources.get(item) === node && !renderedMode()) {
        $('monitor-mode').textContent = '此素材请使用渲染效果预览';
      }
    });
    node.src = !video && item.voice_effect
      ? '/voice/' + encodeURIComponent(item.voice_effect.key) + '.wav?token=' + encodeURIComponent(token)
      : assets.get(item.asset_id).url;
    return node;
  }
  function renderedMode() {return renderedRevision === revision;}
  function previewLayer(node, source, solo) {
    const regions = mosaicPanel.regions(source.item);
    const time = Mosaic.frameTime(source.item, source.sourceTime, FPS);
    let frame = mosaicFrames.get(node);
    if (regions?.some(region => region.enabled !== false)) {
      if (!frame) {
        frame = element('canvas', 'mosaic-frame');
        mosaicFrames.set(node, frame);
        node.after(frame);
      }
      node.hidden = true;
      if (!node.seeking) Mosaic.paint(frame, node, regions, time, playing ? node.currentTime : time);
    } else if (frame) {
      frame.remove();
      mosaicFrames.delete(node);
      node.hidden = false;
    }
    const layer = mosaicFrames.get(node) || node;
    layer.style.zIndex = String(source.layer);
    layer.style.opacity = String(solo ? Number(source.item === solo) : source.opacity);
    if (source.item === solo) mosaicPanel.sync(time);
  }
  function updateMedia(force = false) {
    if (renderedMode()) {
      syncMedia(rendered, Math.min(position, Number.isFinite(rendered.duration) ? rendered.duration : position), 1, 1, force);
      return;
    }
    const now = clamp(position, 0, Math.max(0, layout.duration - 0.0001));
    const visible = previewSources(layout.entries, music.entries, now);
    const solo = mosaicPanel.editing();
    if (solo && !visible.some(source => source.item === solo)) return mosaicPanel.finish();
    let mode = solo ? (mosaicPanel.drawing ? '拖动框选区域 · Esc 取消' : '单段打码 · Esc 完成') : '快速预览';
    $('live-layers').style.opacity = solo ? '1' : String(pictureOpacity(now, layout.duration, timeline.fade_out));
    const live = new Set();
    for (const source of visible) {
      const node = mediaFor(source.item, source.video);
      syncMedia(node, source.sourceTime, source.speed, source.gain, force);
      if (source.video) previewLayer(node, source, solo);
      if (source.video && node.error) mode = '此素材请使用渲染效果预览';
      live.add(source.item);
    }
    if ($('monitor-mode').textContent !== mode) $('monitor-mode').textContent = mode;
    for (const [item, node] of sources) {
      if (!live.has(item)) {sources.delete(item); release(node);}
    }
  }
  function setPosition(value, force = false) {
    position = clamp(value, 0, layout.duration);
    $('current').textContent = clock(position);
    $('scrub').value = position;
    $('playhead').style.left = (position * scale) + 'px';
    const item = singleSelection(), entry = entryForSelection();
    const video = selected?.track === 'clips';
    $('split').disabled = !item || !splitPoint(item, entry, position, video, entry.next);
    $('split').title = $('split').disabled ? '将播放头移到所选片段内，并为两端的转场留出空间' : '在播放头处分割（S）';
    updateMedia(force);
  }
  function pause() {
    playing = false;
    cancelAnimationFrame(tick);
    for (const node of sources.values()) node.pause();
    rendered.pause();
    $('play').textContent = '▶';
    $('play').setAttribute('aria-label', '播放');
  }
  function seek(value) {
    setPosition(value, true);
    epoch = performance.now() - position * 1000;
  }
  function togglePlay() {
    if (!layout.duration) return;
    if (playing) {pause(); return;}
    mosaicPanel.finish();
    if (position >= layout.duration - 0.001) seek(0);
    playing = true;
    epoch = performance.now() - position * 1000;
    $('play').textContent = 'Ⅱ';
    $('play').setAttribute('aria-label', '暂停');
    updateMedia(true);
    function frame(now) {
      if (!playing) return;
      // A rendered MP4 supplies its own playback clock, including buffering and audio sync.
      const time = renderedMode() ? rendered.currentTime : (now - epoch) / 1000;
      if (renderedMode() ? rendered.ended : time >= layout.duration) {
        pause();
        setPosition(layout.duration);
        return;
      }
      setPosition(time);
      tick = requestAnimationFrame(frame);
    }
    tick = requestAnimationFrame(frame);
  }
  function leaveRendered() {
    if (rendered.hasAttribute('src')) {rendered.removeAttribute('src'); rendered.load();}
    renderedRevision = -1;
    rendered.hidden = true;
    $('live-layers').hidden = false;
    $('monitor-mode').textContent = '快速预览';
  }
  function invalidate(keepSources = false) {
    pause();
    if (!keepSources) clearSources();
    leaveRendered();
    $('export-result').hidden = true;
    revision++;
  }
  function snapshot() {
    return {timeline: structuredClone(timeline), selected: structuredClone(selected), targets: {...targets},
      focusedTrack, position, removed: library.removed};
  }
  function finishChange() {
    layout = videoLayout(timeline);
    music = musicLayout(timeline.music, layout.pictureDuration);
    render();
    void save();
  }
  function change(action, keepSources = false) {
    if (!ready || resetting) return;
    undoStack.push(snapshot());
    if (undoStack.length > 60) undoStack.shift();
    redoStack.length = 0;
    invalidate(keepSources);
    action();
    finishChange();
  }
  function editVideoTiming(action) {
    change(() => {
      const gaps = captureGroupGaps(timeline);
      action();
      restoreGroupGaps(timeline, gaps);
    });
  }
  function travelHistory(from, to) {
    if (!from.length || resetting) return;
    to.push(snapshot());
    const previous = from.pop();
    invalidate();
    timeline = previous.timeline;
    library.removed = previous.removed;
    selected = previous.selected;
    targets = previous.targets;
    focusedTrack = previous.focusedTrack;
    position = previous.position;
    finishChange();
  }
  function renderAssets() {
    const list = $('assets');
    const visible = library.visible();
    if (visible.length === renderedAssets?.length && visible.every((asset, i) => asset === renderedAssets[i])) return;
    renderedAssets = visible;
    list.replaceChildren();
    $('asset-count').textContent = visible.length;
    if (!visible.length) list.append(element('p', 'asset-empty', '已导入的文件会保存在这里。'));
    for (const asset of visible) {
      const row = element('div', 'asset');
      const thumb = element('span', 'asset-thumb ' + asset.kind, asset.kind === 'video' ? '▷' : '♫');
      if (asset.thumbnail) {
        const image = element('img');
        image.alt = ''; image.loading = 'lazy'; image.src = asset.thumbnail;
        thumb.replaceChildren(image);
      }
      const info = element('span', 'asset-info');
      info.append(element('strong', '', asset.name), element('small', '', clock(asset.duration) + ' · ' + (asset.kind === 'video' ? '视频' : '音频')));
      const add = element('button', 'asset-add', '+');
      add.title = '将 ' + asset.name + ' 再次加入轨道';
      add.setAttribute('aria-label', add.title);
      add.addEventListener('click', () => change(() => appendAsset(asset)));
      const remove = $('asset-delete-template').content.firstElementChild.cloneNode(true);
      remove.title = '删除素材 ' + asset.name;
      remove.setAttribute('aria-label', remove.title);
      remove.onclick = () => confirmAssetRemoval(asset);
      row.draggable = true;
      row.addEventListener('dragstart', event => writeDrag(event, {asset: asset.id}));
      row.title = asset.name;
      row.append(thumb, info, add, remove); list.append(row);
    }
  }
  function assetRemovalBusy() {
    return !ready || importing || resetting || !!activeJob || closing;
  }
  function confirmAssetRemoval(asset) {
    if (assetRemovalBusy()) return;
    const items = asset ? [asset] : library.unused(timeline);
    if (!items.length) return;
    const {video, audio} = asset ? AssetLibrary.usage(timeline, asset.id) : {video: 0, audio: 0};
    const used = video + audio > 0;
    const dialog = $('asset-delete-dialog'), confirm = $('asset-delete-confirm');
    $('asset-delete-title').textContent = !asset ? '清理未使用的素材？' : used ? '删除素材和关联片段？' : '删除素材？';
    const counts = [];
    if (video) counts.push(video + ' 个视频片段');
    if (audio) counts.push(audio + (asset.kind === 'video' ? ' 个已分离的音频片段' : ' 个音频片段'));
    $('asset-delete-note').textContent = used
      ? '同时移除时间线上的 ' + counts.join('和 ') + '。其他片段保留原位。'
      : asset ? '这份素材未在时间线上使用，将从当前草稿中删除。'
      : '以下 ' + items.length + ' 份素材未在时间线上使用，将从当前草稿中删除。';
    $('asset-delete-list').replaceChildren(...items.map(item => element('li', '', item.name)));
    confirm.textContent = used ? '确认全部移除' : asset ? '确认删除' : '清理 ' + items.length + ' 份素材';
    confirm.onclick = () => {
      dialog.close();
      if (assetRemovalBusy()) return;
      const ids = new Set(items.map(item => item.id));
      change(() => {
        if (used) selected = AssetLibrary.removeReferences(timeline, ids, layout.entries, selected, selectedIndexes());
        library.hide(ids);
      }, !used);
    };
    pause();
    dialog.showModal();
  }
  function appendAsset(asset, number, pointer, previous) {
    const track = asset.kind === 'video' ? 'clips' : 'music';
    number = clamp(number ?? targets[track], 0, trackCount(timeline, track) - 1);
    const item = newItem(asset, timeline, defaultPreset, number);
    const index = pointer === undefined ? timeline[track].push(item) - 1
      : dropItem(timeline, track, item, number, pointer, 0, previous);
    targets[track] = number;
    selected = {track, index};
    return item;
  }
  async function importFiles(files, fixedKind, number, pointer) {
    if (!ready || importing || resetting || !files.length) return;
    importing = true;
    renderControls();
    const failures = [];
    let previous = null;
    try {
      for (let i = 0; i < files.length; i++) {
        const file = files[i];
        const kind = fixedKind || (file.type.startsWith('audio/') || /\.(wav|mp3|aac|flac|ogg|m4a|wma|aiff?|opus)$/i.test(file.name) ? 'audio' : 'video');
        $('import-status').textContent = '正在导入 ' + (i + 1) + '/' + files.length;
        try {
          const query = new URLSearchParams({name: file.name, type: kind});
          const asset = await api('/api/assets?' + query, file, true);
          change(() => {
            assets.set(asset.id, asset);
            previous = appendAsset(asset, number, pointer, previous);
          });
        } catch (error) { failures.push(file.name + '：' + error.message); }
      }
    } finally {
      importing = false;
      $('import-status').textContent = '';
      renderTracks(); renderControls();
    }
    if (failures.length) notice(failures.join(' / '));
  }
  function setChoice(id, value, label) {
    const select = $(id), number = Number(value);
    let option = [...select.options].find(item => Number(item.value) === number);
    if (!option) {option = new Option(label, String(number)); select.add(option);}
    select.value = option.value;
  }
  function renderInspector() {
    const item = singleSelection();
    const {track, number, indexes, group} = groupingSelection();
    const video = selected?.track === 'clips';
    mosaicPanel.setClip(video ? item : null);
    const summary = $('group-selection');
    summary.hidden = !!item || !track;
    if (!summary.hidden) {
      const name = trackName(track, number), count = indexes.length;
      if (group) summary.textContent = name + ' · 已编组 ' + count + ' 段。拖动任一段可移动整组，解组后可分别修改。';
      else if (!selected) summary.textContent = name + ' 共有 ' + count + ' 段。' + (count > 1 ? '点“编组”可将整条轨道的片段编为一组。' : '');
      else summary.textContent = name + ' · 已选 ' + count + ' 段。点“编组”后可一起移动。';
    }
    $('unselected').hidden = !!track;
    $('clip-fields').hidden = !item;
    $('selection-type').textContent = item ? (video ? (item.audio_detached ? '原声已分离' : '视频片段') : '音频片段')
      : group ? '片段组' : selected ? '多选' : '';
    $('clip-track-field').hidden = !selected || (!item && !group);
    if (!$('clip-track-field').hidden) {
      const choices = $('clip-track');
      choices.replaceChildren();
      for (let i = 0; i < trackCount(timeline, track); i++) choices.add(new Option(trackName(track, i), String(i)));
      choices.value = String(number);
    }
    $('transition').disabled = !ready;
    setChoice('transition', timeline.transition, '叠化 · ' + timeline.transition + ' 秒');
    setChoice('fade-out', timeline.fade_out, timeline.fade_out + ' 秒');
    $('legacy-preset').hidden = timeline.preset === defaultPreset.id;
    if (!item) return;
    const asset = assets.get(item.asset_id);
    $('selected-name').textContent = asset.name;
    $('video-fields').hidden = !video;
    $('offset').value = Number(entryForSelection().start.toFixed(6));
    $('offset').title = video ? '指定起点后，该片段直接切入。清空可恢复自动衔接。' : '音频在时间线上的开始位置';
    $('music-end-option').hidden = video;
    $('follow-video-end').checked = !hasTracks(timeline) || !!item.follow_video_end;
    $('trim-start').value = item.start;
    $('trim-end').value = item.end;
    $('trim-start').max = asset.duration;
    $('trim-end').max = asset.duration;
    $('gain-field').hidden = video && (item.audio_detached || !asset.has_audio);
    $('gain-label').textContent = video ? '原声音量' : '音量';
    $('volume').value = Math.round(item.volume * 100);
    setChoice('speed', item.speed ?? 1, (item.speed ?? 1) + '×');
    if (video) {
      $('blur').checked = item.blur;
      $('blur-strength').value = item.blur_strength;
      $('blur-strength').disabled = !item.blur;
    }
  }
  function changeSound(action) {
    const resume = playing;
    change(action);
    if (resume && position < layout.duration) togglePlay();
  }
  function rememberEffect(assetId, effect) {
    processed.set(effect.key, {...effect, asset_id: assetId});
  }
  function restoreOriginals(items) {
    changeSound(() => {
      for (const item of items) {
        rememberEffect(item.asset_id, item.voice_effect);
        delete item.voice_effect;
      }
    });
  }
  function applyVoice(targets, results) {
    const effects = resolveVoiceTargets(targets, timeline.music, results);
    if (!effects) {
      notice('片段已变动，去人声结果未应用。请在当前片段上重新开启。');
      return;
    }
    changeSound(() => targets.forEach((target, i) => {
      const {key, start, end} = effects[i];
      target.item.start = target.start;
      target.item.end = target.end;
      target.item.voice_effect = {key, start, end};
    }));
  }
  async function startVoice(targets) {
    if (activeJob || resetting || !targets.length) return;
    const cached = [...processed.values()];
    if (targets.every(target => coveringEffect(cached, target))) {
      applyVoice(targets, cached);
      return;
    }
    if (!model.ready) {
      installTargets = targets;
      await openSettings();
      if (!model.ready) return;
      $('settings-dialog').close();
      installTargets = null;
    }
    await beginJob('voice', null, targets);
  }
  function inspectedAudioTrack() {
    if (selected) return selected.track === 'music' ? trackOf(selection()) : null;
    return focusedTrack === 'music' ? targets.music : null;
  }
  function trackVoiceItems() {
    const track = inspectedAudioTrack();
    return timeline.music.filter(item => trackOf(item) === track && assets.get(item.asset_id)?.has_audio);
  }
  function toggleTrackVoice() {
    const items = trackVoiceItems();
    const pending = items.filter(item => !item.voice_effect);
    if (pending.length) return startVoice(voiceTargets(pending));
    if (items.length) restoreOriginals(items);
  }
  function editNumber(id, key, min, max, factor = 1) {
    const item = singleSelection(), input = $(id);
    if (!item) return;
    const value = input.valueAsNumber * factor;
    const asset = assets.get(item.asset_id);
    if (!Number.isFinite(value) || value < min || value > max ||
        (key === 'start' && value >= item.end) || (key === 'end' && (value <= item.start || value > asset.duration))) {
      notice(key === 'start' || key === 'end' ? '出点必须晚于入点，且在素材时长以内。' : '请输入有效范围内的数字。');
      renderInspector();
      return;
    }
    if (item.voice_effect && ((key === 'start' && value < item.voice_effect.start) ||
        (key === 'end' && value > item.voice_effect.end))) {
      renderInspector();
      if (activeJob) {notice('请等待当前任务完成后再延长已去人声的片段。'); return;}
      return startVoice(voiceTargets([item], {[key]: value}));
    }
    const edit = selected.track === 'clips' && (key === 'start' || key === 'end') ? editVideoTiming : change;
    edit(() => {item[key] = value;});
  }
  function renderControls() {
    const item = singleSelection(), video = item && selected.track === 'clips';
    const {indexes, group} = groupingSelection();
    $('group-clips').disabled = !ready || resetting || indexes.length < 2 || !!group;
    $('ungroup-clips').disabled = !ready || resetting || !group;
    const audioSelected = item && !video && assets.get(item.asset_id)?.has_audio;
    $('voice-field').hidden = !audioSelected;
    $('voice-toggle').checked = !!item?.voice_effect;
    $('voice-toggle').disabled = !audioSelected || !!activeJob || importing || resetting;
    const track = inspectedAudioTrack(), items = trackVoiceItems();
    $('voice-track-field').hidden = track === null || !items.length;
    const restore = items.length && items.every(clip => clip.voice_effect);
    $('voice-track').textContent = restore ? '恢复 A' + (track + 1) + ' 已有片段原声' : '为 A' + (track + 1) + ' 已有片段去人声';
    $('voice-track').disabled = !ready || !!activeJob || importing || resetting;
    $('install-voice-model').disabled = !!activeJob || resetting || !model.runtime_installed;
    $('add-video').disabled = $('add-audio').disabled = !ready || importing;
    const busy = assetRemovalBusy(), unused = library.unused(timeline).length;
    $('clean-assets').hidden = importing;
    $('clean-assets').disabled = busy || !unused;
    $('clean-assets').title = unused ? '清理 ' + unused + ' 份未使用的素材' : '没有未使用的素材';
    for (const button of $('assets').querySelectorAll('.asset-delete')) button.disabled = busy;
    $('add-video-track').disabled = $('add-audio-track').disabled = !ready || resetting;
    $('undo').disabled = !undoStack.length || resetting;
    $('redo').disabled = !redoStack.length || resetting;
    $('new-project').disabled = !ready || resetting || !!activeJob || importing;
    $('apply-preset').disabled = !ready || resetting || importing ||
      (timeline.preset === defaultPreset.id && timeline.transition === defaultPreset.transition &&
      timeline.fade_out === defaultPreset.fade_out && timeline.clips.every(clip =>
        clip.speed === defaultPreset.speed && clip.blur === defaultPreset.blur &&
        clip.blur_strength === defaultPreset.blur_strength && !(clip.transition_in > 0)));
    $('export').disabled = $('preview').disabled = !layout.duration || !!activeJob || importing;
    $('remove').disabled = !selected;
    $('detach-audio').disabled = !video || !item || item.audio_detached || !assets.get(item.asset_id).has_audio;
    $('earlier').disabled = !video || !layout.entries.some(e => e.index < selected.index && e.track === trackOf(item));
    $('later').disabled = !video || !entryForSelection().next;
    $('play').disabled = $('scrub').disabled = !layout.duration;
    $('quit').disabled = $('install-update').disabled = !!activeJob || importing || closing;
  }
  function writeDrag(event, payload) {
    event.dataTransfer.setData('application/x-montage', JSON.stringify(payload));
    event.dataTransfer.effectAllowed = payload.asset ? 'copy' : 'move';
  }
  function atLane(event) {
    return Math.max(0, (event.clientX - $('track-content').getBoundingClientRect().left) / scale);
  }
  function selectItem(track, index, time, event) {
    const items = timeline[track], number = trackOf(items[index]);
    const toggle = event.ctrlKey || event.metaKey;
    if ((toggle || event.shiftKey) && selected?.track === track && trackOf(selection()) === number) {
      const members = i => items[i].group_id ? groupIndexes(timeline, track, items[i].group_id) : [i];
      let anchor = selected.anchor ?? selected.index;
      let indexes;
      if (event.shiftKey) {
        const order = trackEntries(track, number).map(entry => entry.index);
        const a = order.indexOf(anchor), b = order.indexOf(index);
        indexes = new Set(toggle ? selectedIndexes() : []);
        for (const i of order.slice(Math.min(a, b), Math.max(a, b) + 1)) {
          for (const member of members(i)) indexes.add(member);
        }
      } else {
        indexes = new Set(selectedIndexes());
        const remove = indexes.has(index);
        for (const i of members(index)) {
          if (remove) indexes.delete(i);
          else indexes.add(i);
        }
        anchor = indexes.has(index) ? index : [...indexes][0];
      }
      const picked = [...indexes];
      selected = picked.length ? {track, index: indexes.has(index) ? index : picked[0], anchor} : null;
      const group = picked.length && items[picked[0]].group_id;
      if (picked.length > 1 && !(group && picked.every(i => items[i].group_id === group))) selected.indexes = picked;
    } else selected = {track, index};
    focusedTrack = null;
    targets[track] = number;
    if (!toggle && !event.shiftKey && time !== undefined) seek(time);
    renderInspector(); renderControls(); renderTracks(); setPosition(position);
  }
  function changeGroup(ungroup) {
    const {track, indexes, group} = groupingSelection();
    if (ungroup ? !group : indexes.length < 2 || !!group) return;
    change(() => {
      const index = selected?.index ?? indexes[0];
      if (ungroup) ungroupItems(timeline, track, group);
      else groupItems(timeline, track, indexes);
      selected = {track, index};
      focusedTrack = null;
    });
  }
  function focusTrack(track, number) {
    if (!ready || resetting) return;
    targets[track] = number;
    focusedTrack = track;
    selected = null;
    render();
  }
  function addTrack(track) {
    change(() => {
      enableTracks(timeline);
      focusedTrack = track;
      targets[track] = timeline[trackField(track)]++;
      selected = null;
    });
  }
  function removeEmptyTrack(track, number) {
    if (trackCount(timeline, track) <= 1 || timeline[track].some(item => trackOf(item) === number)) return;
    change(() => {
      timeline[trackField(track)]--;
      for (const item of timeline[track]) {
        if (trackOf(item) > number) item.track--;
      }
      if (track === 'clips') renumberAudioOrigins(timeline.music, number);
      if (targets[track] >= number) targets[track] = Math.max(0, targets[track] - 1);
    });
  }
  function laneFor(track, number, order, entries) {
    const video = track === 'clips', name = trackName(track, number);
    const height = (video ? 1 : music.rowsByTrack.get(number) || 1) * 64 + 'px';
    const label = element('div', 'track-name ' + (video ? 'video-name' : 'audio-name'));
    label.style.height = height;
    const choose = element('button', 'track-select');
    choose.disabled = !ready || resetting;
    choose.title = '选择 ' + name + '，新导入的' + (video ? '视频' : '音频') + '会放到这条轨道';
    choose.setAttribute('aria-label', '选择轨道 ' + name);
    choose.setAttribute('aria-pressed', String(targets[track] === number));
    choose.append(element('b', '', name), element('span', '', video ? '视频' : '音频'));
    choose.onclick = () => focusTrack(track, number);
    label.append(choose);
    if (!entries.length && trackCount(timeline, track) > 1) {
      const remove = element('button', 'delete-track', '×');
      remove.title = '移除空轨道 ' + name;
      remove.setAttribute('aria-label', remove.title);
      remove.onclick = () => removeEmptyTrack(track, number);
      label.append(remove);
    }
    $('track-labels').append(label);
    const parent = $('lanes');
    const lane = $('lane-' + name) || element('div', 'lane ' + (video ? 'video-lane' : 'audio-lane'));
    lane.id = 'lane-' + name;
    lane.dataset.track = track;
    lane.dataset.number = number;
    lane.setAttribute('aria-label', (video ? '视频轨 ' : '音轨 ') + name);
    lane.style.height = height;
    if (parent.children[order] !== lane) parent.insertBefore(lane, parent.children[order] || null);
    return lane;
  }
  function renderTracks() {
    const viewport = Math.max(200, $('track-scroll').clientWidth);
    const longest = Math.max(12, layout.duration, ...music.entries.map(entry => entry.end));
    scale = (viewport - 14) / longest * Math.pow(2, (Number($('zoom').value) - 36) / 18);
    const width = Math.max(viewport, Math.ceil(longest * scale + 12));
    $('track-content').style.width = width + 'px';
    const ideal = Math.max(0.1, 72 / scale);
    const magnitude = 10 ** Math.floor(Math.log10(ideal));
    const step = [1, 2, 5, 10].find(n => n * magnitude >= ideal) * magnitude;
    $('track-content').style.setProperty('--tick', (step * scale / 5) + 'px');
    $('track-content').style.setProperty('--grid', (step * scale) + 'px');
    const ruler = $('ruler');
    ruler.replaceChildren();
    for (let i = 0; i * step * scale < width; i++) {
      const second = i * step;
      const label = element('span', '', second < 60 ? Number(second.toFixed(2)) + 's' : clock(second).slice(0, -3));
      label.style.left = second * scale + 'px'; ruler.append(label);
    }
    $('track-labels').replaceChildren();
    const marked = new Set(selectedIndexes());
    let order = 0;
    for (const track of ['clips', 'music']) {
      const video = track === 'clips', count = trackCount(timeline, track);
      const groups = Array.from({length: count}, () => []);
      for (const entry of (video ? layout : music).entries) groups[entry.track].push(entry);
      for (let i = 0; i < count; i++) {
        const number = video ? count - i - 1 : i;
        const entries = groups[number];
        // Paint the incoming sound on top of its dissolve, in either detach order.
        if (!video) entries.sort((a, b) => a.start - b.start);
        const lane = laneFor(track, number, order++, entries);
        drawLane(lane, entries, track, number, marked);
      }
    }
    while ($('lanes').children.length > order) $('lanes').lastElementChild.remove();
    $('playhead').style.left = position * scale + 'px';
  }
  function drawLane(lane, entries, track, number, marked) {
    const video = track === 'clips';
    if (!entries.length) {
      lane.replaceChildren();
      const placeholder = element('button', 'lane-placeholder', video ? '＋ 导入视频' : '＋ 导入音频');
      placeholder.disabled = !ready || importing;
      placeholder.addEventListener('click', () => {
        targets[track] = number;
        renderTracks();
        $(video ? 'video-files' : 'audio-files').click();
      });
      lane.append(placeholder);
      return;
    }
    lane.querySelector('.lane-placeholder')?.remove();
    while (lane.children.length > entries.length) lane.lastElementChild.remove();
    entries.forEach((entry, slot) => {
      const {item, index} = entry, asset = assets.get(item.asset_id);
      const chosen = selected?.track === track && marked.has(index);
      // Keep the button under the pointer when an inspector edit commits on blur.
      const clip = lane.children[slot] || element('button');
      clip.className = 'clip ' + (video ? 'video' : 'audio') + (item.group_id ? ' grouped' : '')
        + (chosen ? (selected.indexes ? ' multi-selected' : ' selected') : '');
      clip.replaceChildren();
      clip.setAttribute('aria-pressed', String(chosen));
      clip.title = asset.name + ' · ' + clock(entry.start) + ' — ' + clock(entry.end) + (item.group_id ? ' · 已编组' : '');
      clip.style.left = entry.start * scale + 'px';
      clip.style.width = Math.max(2, (entry.end - entry.start) * scale) + 'px';
      if (!video) clip.style.top = (7 + entry.row * 64) + 'px';
      if (entry.overlap) {
        const band = element('span', 'transition-band');
        band.style.width = entry.overlap * scale + 'px';
        clip.append(band);
      }
      const text = element('span', 'clip-text');
      if (entry.overlap) text.style.marginLeft = entry.overlap * scale + 'px';
      const details = (video || item.speed ? (item.speed ?? 1) + '×  ' : '') + clock(entry.end - entry.start)
        + (video && item.mosaics?.some(region => region.enabled !== false) ? ' · 马赛克' : '')
        + (video && item.audio_detached ? ' · 原声已分离' : '') + (!video && item.voice_effect ? ' · 已去人声' : '');
      text.append(element('strong', '', asset.name), element('small', '', details));
      clip.append(text);
      clip.draggable = true;
      clip.ondragstart = event => {
        if (chosen && selected.indexes) {
          event.preventDefault(); notice('点“编组”后可以一起拖动所选片段。'); return;
        }
        const start = item.group_id ? groupStart(track, item.group_id) : entry.start;
        writeDrag(event, {track, index, grab: atLane(event) - start});
      };
      clip.onclick = event => {
        event.stopPropagation();
        selectItem(track, index, event.detail ? atLane(event) : entry.start, event);
      };
      if (!clip.parentElement) lane.append(clip);
    });
  }
  function render() {
    renderAssets(); renderTracks(); renderInspector(); renderControls();
    $('screen-empty').hidden = !!layout.duration;
    const first = layout.entries.reduce((base, entry) => !base || entry.track < base.track ? entry : base, null);
    const asset = first && assets.get(first.item.asset_id);
    $('screen').style.setProperty('--aspect', asset?.width && asset?.height ? asset.width / asset.height : 16 / 9);
    $('total').textContent = clock(layout.duration);
    $('scrub').max = layout.duration;
    setPosition(position, true);
  }
  function moveSelected(step) {
    if (selected?.track !== 'clips' || !singleSelection()) return;
    const index = selected.index, item = selection();
    const onTrack = layout.entries.filter(entry => entry.track === trackOf(item));
    const neighbor = onTrack[onTrack.indexOf(entryForSelection()) + step];
    if (!neighbor) return;
    const target = neighbor.index;
    if (onTrack.some(entry => entry.item.group_id)) {
      const members = neighbor.item.group_id ? onTrack.filter(entry => entry.item.group_id === neighbor.item.group_id) : [neighbor];
      const pointer = step < 0 ? members[0].start : members.at(-1).end - 0.5 / FPS;
      change(() => {selected = {track: 'clips', index: dropItem(timeline, 'clips', item, neighbor.track, pointer)};});
      seek(entryForSelection().start);
      return;
    }
    change(() => {
      // Explicit starts belong to the editing slots when changing the clip order.
      const offset = item.offset;
      if (neighbor.item.offset === undefined) delete item.offset;
      else item.offset = neighbor.item.offset;
      if (offset === undefined) delete neighbor.item.offset;
      else neighbor.item.offset = offset;
      [timeline.clips[index], timeline.clips[target]] = [timeline.clips[target], item];
      selected = {track: 'clips', index: target};
    });
    seek(layout.entries[target].start);
  }
  function removeSelected() {
    if (!selection()) return;
    change(() => {
      const track = timeline[selected.track];
      const indexes = [...selectedIndexes()].sort((a, b) => b - a);
      removeItems(timeline, selected.track, indexes);
      const remaining = track.map((item, index) => ({item, index})).filter(e => trackOf(e.item) === targets[selected.track]);
      const next = remaining.find(e => e.index >= indexes.at(-1)) || remaining.at(-1);
      selected = next ? {track: selected.track, index: next.index} : null;
    });
  }
  function splitSelected() {
    if ($('split').disabled) return;
    change(() => {
      const {track, index} = selected;
      if (splitItem(timeline, track, index, position)) selected = {track, index: index + 1};
    });
  }
  function separateSelected() {
    if ($('detach-audio').disabled) return;
    change(() => {
      const index = detachAudio(timeline, selected.index, targets.music);
      targets.music = trackOf(timeline.music[index]);
      selected = {track: 'music', index};
    });
  }
  function setClipTrack(number) {
    if (!selected || selected.indexes) return;
    const item = selection(), {track} = selected, start = entryForSelection().start;
    if (trackOf(item) === number) return;
    change(() => {
      if (item.group_id) {
        moveGroup(timeline, track, item.group_id, number, groupStart(track, item.group_id), 0);
        selected = {track, index: timeline[track].indexOf(item)};
      } else if (track === 'music') {
        item.track = number;
      } else if (timeline.clips.some(clip => clip.group_id && (trackOf(clip) === number || trackOf(clip) === trackOf(item)))) {
        selected = {track, index: dropItem(timeline, track, item, number, start)};
      } else {
        const before = layout.entries.find(e => e.track === number && e.start >= start);
        selected = {track, index: placeVideo(timeline.clips, item, number, before, start)};
      }
      targets[track] = number;
    });
    seek(entryForSelection().start);
  }
  function setOffset() {
    const item = selection();
    if (selected?.track !== 'clips') return editNumber('offset', 'offset', 0, Infinity);
    if (!$('offset').value && !$('offset').validity.badInput) {
      editVideoTiming(() => {delete item.offset;});
      return;
    }
    const value = $('offset').valueAsNumber;
    const previous = layout.entries.find(e => e.next === entryForSelection());
    if (!Number.isFinite(value) || value < 0 || (previous && Math.round(value * FPS) < previous.endFrame)) {
      notice(previous ? '同轨片段按顺序衔接，起点最早为 ' + clock(previous.end) + '。需要重叠画面时可移到另一条视频轨。' : '轨道起点需要填写大于等于零的秒数。');
      renderInspector();
      return;
    }
    editVideoTiming(() => {item.offset = value;});
    seek(entryForSelection().start);
  }
  function handleDrop(event, track, number) {
    event.preventDefault();
    if (!ready) return;
    const pointer = atLane(event);
    const files = [...event.dataTransfer.files];
    if (files.length) return importFiles(files, track === 'clips' ? 'video' : 'audio', number, pointer);
    const payload = event.dataTransfer.getData('application/x-montage');
    if (!payload) return;
    const drag = JSON.parse(payload);
    if (drag.asset && library.removed.has(drag.asset)) return;
    const asset = drag.asset && assets.get(drag.asset);
    if (asset ? ((asset.kind === 'video') !== (track === 'clips')) : drag.track !== track) return;
    if (!asset && !timeline[track][drag.index]) return;
    change(() => {
      const item = asset ? newItem(asset, timeline, defaultPreset, number) : timeline[track][drag.index];
      if (item.group_id) {
        moveGroup(timeline, track, item.group_id, number, pointer, drag.grab);
        selected = {track, index: timeline[track].indexOf(item)};
      } else selected = {track, index: dropItem(timeline, track, item, number, pointer, drag.grab)};
      targets[track] = number;
      focusedTrack = null;
    });
    seek(entryForSelection().start);
  }
  function showJob(job, kind) {
    $('job-bar').hidden = false;
    const percent = Number(job.progress) || 0;
    const names = {preview: '渲染效果预览', export: '导出成片', voice: '去人声', 'voice-model': '下载去人声模型'};
    $('job-label').textContent = names[kind] + ' · ' + (job.stage || '准备中') + ' ' + Math.round(percent) + '%';
    $('job-progress').value = percent;
  }
  function useRendered(result) {
    mosaicPanel.finish();
    pause(); clearSources();
    $('live-layers').hidden = true;
    renderedRevision = revision;
    rendered.hidden = false;
    rendered.src = result.url;
    $('monitor-mode').textContent = '渲染效果';
    rendered.addEventListener('loadedmetadata', () => {if (renderedMode()) seek(position);}, {once: true});
  }
  // A page refresh can lose the JS object references while the local job keeps running.
  // Reconnect only to the requested slots if their source, cut and placement still match.
  const pendingVoiceKey = 'videocut-pending-voice';
  function stashVoice(id, kind, targets) {
    const slots = targets.map(({item, start, end}) => ({index: timeline.music.indexOf(item),
      source: item.asset_id, from: item.start, to: item.end, track: trackOf(item), offset: item.offset, start, end}));
    try {sessionStorage.setItem(pendingVoiceKey, JSON.stringify({id, kind, instance: token.slice(-12), slots}));} catch (_) {}
  }
  function savedVoice() {
    try {
      const record = JSON.parse(sessionStorage.getItem(pendingVoiceKey));
      return record?.instance === token.slice(-12) ? record : null;
    } catch (_) {return null;}
  }
  function reconnectVoice(record) {
    return record?.slots?.flatMap(slot => {
      const item = timeline.music[slot.index];
      return item && item.asset_id === slot.source && item.offset === slot.offset &&
        item.start === slot.from && item.end === slot.to && trackOf(item) === slot.track
        ? voiceTargets([item], slot) : [null];
    });
  }
  async function pollJob(id, kind, jobRevision, requested) {
    while (activeJob === id && !closing) {
      let job;
      try {job = await api('/api/job?id=' + encodeURIComponent(id));}
      catch (error) {
        if (!(error instanceof TypeError)) throw error;
        $('job-label').textContent = '正在重新连接本机任务…';
        await new Promise(resolve => setTimeout(resolve, 1000)); continue;
      }
      kind = job.kind || kind;
      showJob(job, kind);
      if (job.state === 'complete') {
        if (kind === 'voice') {
          const results = job.result?.voice_results ?? job.voice_results;
          if (!Array.isArray(results) || !results.length) throw new Error('未收到去人声结果，请重试。');
          for (const result of results) rememberEffect(result.asset_id, result);
          if (requested?.length && requested.every(Boolean)) applyVoice(requested, results);
          else notice('去人声处理完成。请在需要的片段上开启效果以使用处理结果。');
          return true;
        }
        if (kind === 'voice-model') {
          model = job.result.voice_model;
          renderModel();
          return true;
        }
        if (kind === 'export' && revision === jobRevision) {
          $('output-path').textContent = job.result.output;
          $('download').href = job.result.download_url || job.result.url;
          $('export-result').hidden = false;
        }
        if (revision !== jobRevision) {
          notice(kind === 'preview' ? '预览生成期间轨道已修改，请重新渲染当前时间线。'
            : '已导出的文件可能未包含最新的马赛克或剪辑修改，请以当前草稿重新导出。');
        } else if (!mosaicPanel.editing()) useRendered(job.result);
        return;
      }
      if (job.state === 'cancelled') return;
      if (job.state === 'failed' || job.state === 'error') throw new Error(job.error || '任务失败，请重试。');
      await new Promise(resolve => setTimeout(resolve, 450));
    }
  }
  async function beginJob(kind, resumed, requested) {
    const rendering = kind === 'preview' || kind === 'export';
    if (activeJob || resetting || (!resumed && rendering && !layout.duration)) return;
    if (rendering) {mosaicPanel.finish(); pause();}
    activeJob = resumed || 'pending';
    // After a reload the current draft may already have newer edits than the job.
    const jobRevision = resumed ? -1 : revision;
    renderControls();
    $('cancel').disabled = !resumed;
    showJob({}, kind);
    try {
      let id = resumed;
      if (!id) {
        if (kind === 'voice-model') id = (await api('/api/voice-model/install', {})).id;
        else if (kind === 'voice') {
          const items = requested.map(({asset_id, start, end}) => ({asset_id, start, end}));
          id = (await api('/api/voice', {items})).id;
        } else id = (await api('/api/' + kind, timeline)).id;
        if (requested) stashVoice(id, kind, requested);
      }
      activeJob = id;
      $('cancel').disabled = false;
      return await pollJob(id, kind, jobRevision, requested);
    } finally {
      if (kind === 'voice' || kind === 'voice-model') {try {sessionStorage.removeItem(pendingVoiceKey);} catch (_) {}}
      activeJob = null; $('job-bar').hidden = true; renderControls();
    }
  }
  async function installModel(resumed, requested) {
    if (await beginJob('voice-model', resumed, requested) && requested?.length && requested.every(Boolean)) {
      await startVoice(requested);
    }
  }
  function renderModel() {
    let message;
    if (model.ready) message = '模型已就绪，去人声在本机运行。';
    else if (model.runtime_installed === false) message = '缺少运行组件。' + (model.setup_command || '请重新安装完整应用。');
    else message = '首次使用需从模型发布页下载约 64 MiB，下载后可离线处理。';
    $('voice-model-status').textContent = message;
    $('install-voice-model').hidden = model.ready || model.runtime_installed === false;
    $('manual-voice-model').hidden = model.ready || !model.model_url || !model.model_path;
    $('voice-model-url').textContent = model.model_url || '';
    $('voice-model-path').textContent = model.model_path || '';
  }
  async function openSettings() {
    if (!$('settings-dialog').open) $('settings-dialog').showModal();
    renderModel();
    await Promise.all([readUpdate(), api('/api/state').then(state => {
      model = state.voice_model || {};
      renderModel();
      renderControls();
    })]);
  }
  async function readUpdate() {
    if (closing) return;
    updateState = await api('/api/update');
    const busy = ['checking', 'downloading', 'installing'].includes(updateState.state);
    $('update-info').textContent = updateState.error || updateState.message || '可手动检查新版本。';
    $('check-update').disabled = busy;
    $('download-update').hidden = !updateState.supported || updateState.state !== 'available';
    $('install-update').hidden = !desktop || updateState.state !== 'ready';
    clearTimeout(updateTimer);
    if (busy) updateTimer = setTimeout(() => {readUpdate().catch(notice);}, 900);
    renderControls();
  }
  async function flushDraft() {
    if (savedRevision < revision) await save();
    if (savedRevision < revision) throw new Error('请先保存本次修改，再退出或更新。');
  }
  async function newProject() {
    if (!ready || activeJob || importing || resetting) return;
    if (assets.size && !window.confirm('新建草稿会清空当前时间线、素材库和此草稿的本机素材副本。原始文件和已导出的成片会保留。确定新建？')) return;
    resetting = true;
    $('close-settings').disabled = true;
    renderControls();
    try {
      if (saving) await saving;
      pause(); clearSources();
      await api('/api/project/reset', {});
      invalidate();
      assets.clear();
      library.removed.clear();
      processed.clear();
      focusedTrack = null;
      installTargets = null;
      timeline = emptyTimeline(defaultPreset);
      layout = videoLayout(timeline); music = musicLayout(timeline.music, layout.pictureDuration);
      selected = null; position = 0;
      targets = {clips: 0, music: 0};
      undoStack.length = 0; redoStack.length = 0;
      savedRevision = revision;
      $('download').removeAttribute('href');
      $('output-path').textContent = '';
      $('notice').hidden = true;
      $('zoom').value = 36;
      $('settings-dialog').close();
      saveLabel('本机草稿', true);
    } finally {resetting = false; $('close-settings').disabled = false; render();}
  }
  for (const kind of ['video', 'audio']) {
    on('add-' + kind, 'click', () => $(kind + '-files').click());
    on(kind + '-files', 'change', event => {
      const files = [...event.target.files]; event.target.value = '';
      return importFiles(files, kind);
    });
  }
  for (const id of ['import-zone', 'lanes']) {
    const node = $(id);
    const dropTarget = event => id === 'import-zone' ? node : event.target.closest('.lane');
    node.addEventListener('dragover', event => {event.preventDefault(); dropTarget(event)?.classList.add('drag-over');});
    node.addEventListener('dragleave', event => {
      const target = dropTarget(event);
      if (target && !target.contains(event.relatedTarget)) target.classList.remove('drag-over');
    });
    on(id, 'drop', event => {
      event.preventDefault();
      const target = dropTarget(event);
      if (!target) return;
      target.classList.remove('drag-over');
      if (id === 'import-zone') return importFiles([...event.dataTransfer.files]);
      return handleDrop(event, target.dataset.track, Number(target.dataset.number));
    });
  }
  window.addEventListener('dragover', event => {if (event.dataTransfer.types.includes('Files')) event.preventDefault();});
  window.addEventListener('drop', event => {if (event.dataTransfer.types.includes('Files')) event.preventDefault();});
  on('dismiss', 'click', () => {$('notice').hidden = true;});
  on('clean-assets', 'click', () => confirmAssetRemoval());
  on('asset-delete-cancel', 'click', () => $('asset-delete-dialog').close());
  on('play', 'click', togglePlay);
  on('scrub', 'input', () => seek(Number($('scrub').value)));
  on('monitor-stage', 'click', () => mosaicPanel.editing() ? mosaicPanel.finish() : togglePlay());
  on('ruler', 'pointerdown', event => {
    event.currentTarget.setPointerCapture(event.pointerId);
    seek(atLane(event));
  });
  on('ruler', 'pointermove', event => {
    if (event.currentTarget.hasPointerCapture(event.pointerId)) seek(atLane(event));
  });
  on('lanes', 'click', event => {
    if (!event.target.matches('.lane')) return;
    focusTrack(event.target.dataset.track, Number(event.target.dataset.number));
    seek(atLane(event));
  });
  on('zoom', 'input', renderTracks);
  on('undo', 'click', () => travelHistory(undoStack, redoStack));
  on('redo', 'click', () => travelHistory(redoStack, undoStack));
  on('earlier', 'click', () => moveSelected(-1));
  on('later', 'click', () => moveSelected(1));
  on('remove', 'click', removeSelected);
  on('split', 'click', splitSelected);
  on('detach-audio', 'click', separateSelected);
  on('group-clips', 'click', () => changeGroup(false));
  on('ungroup-clips', 'click', () => changeGroup(true));
  on('add-video-track', 'click', () => addTrack('clips'));
  on('add-audio-track', 'click', () => addTrack('music'));
  on('clip-track', 'change', () => setClipTrack(Number($('clip-track').value)));
  on('trim-start', 'change', () => editNumber('trim-start', 'start', 0, Infinity));
  on('trim-end', 'change', () => editNumber('trim-end', 'end', 0, Infinity));
  on('offset', 'change', setOffset);
  on('volume', 'change', () => editNumber('volume', 'volume', 0, 2, 0.01));
  on('voice-toggle', 'change', () => {
    const item = selection();
    if (!item || selected.track !== 'music' || activeJob) return;
    $('voice-toggle').checked = !!item.voice_effect;
    if (item.voice_effect) restoreOriginals([item]);
    else return startVoice(voiceTargets([item]));
  });
  on('voice-track', 'click', toggleTrackVoice);
  on('follow-video-end', 'change', () => change(() => {
    enableTracks(timeline);
    selection().follow_video_end = $('follow-video-end').checked;
  }));
  on('speed', 'change', () => {
    const edit = selected.track === 'clips' ? editVideoTiming : change;
    edit(() => {selection().speed = Number($('speed').value);});
  });
  on('blur', 'change', () => change(() => {selection().blur = $('blur').checked;}));
  on('blur-strength', 'change', () => change(() => {selection().blur_strength = $('blur-strength').value;}));
  on('transition', 'change', () => editVideoTiming(() => {timeline.transition = Number($('transition').value);}));
  on('fade-out', 'change', () => change(() => {timeline.fade_out = Number($('fade-out').value);}));
  on('apply-preset', 'click', () => editVideoTiming(() => applyDefaultEffects(timeline, defaultPreset)));
  on('preview', 'click', () => beginJob('preview'));
  on('export', 'click', () => beginJob('export'));
  on('cancel', 'click', async () => {
    if (!activeJob || activeJob === 'pending') return;
    await api('/api/cancel', {id: activeJob}); $('cancel').disabled = true;
  });
  on('open-output', 'click', () => api('/api/open-output', {}));
  on('settings', 'click', () => {installTargets = null; return openSettings();});
  on('install-voice-model', 'click', async () => {
    const requested = installTargets;
    installTargets = null;
    $('settings-dialog').close();
    await installModel(null, requested);
  });
  $('settings-dialog').addEventListener('cancel', event => {if (resetting) event.preventDefault();});
  on('close-settings', 'click', () => $('settings-dialog').close());
  on('new-project', 'click', newProject);
  $('logs').href = '/api/logs.zip?token=' + encodeURIComponent(token);
  for (const action of ['check', 'download', 'install']) {
    on(action + '-update', 'click', async () => {
      if (action === 'install') await flushDraft();
      const result = await api('/api/update/' + action, {});
      if (result.state === 'installing') {
        closing = true; clearTimeout(updateTimer);
        $('update-info').textContent = '正在安装更新，应用即将重启。';
        return;
      }
      await readUpdate();
    });
  }
  on('quit', 'click', async () => {
    await flushDraft();
    await api('/api/quit', {}); closing = true;
    $('update-info').textContent = '应用正在退出。';
  });
  window.addEventListener('keydown', event => {
    if ($('mosaic-dialog').open || $('asset-delete-dialog').open) return;
    if (event.key === 'Delete' && event.repeat) return;
    if (!$('settings-dialog').open && (event.key === 'Escape' || !event.target.closest('input,select,textarea')) &&
        mosaicPanel.keydown(event)) {event.preventDefault(); return;}
    if (event.altKey || $('settings-dialog').open ||
        event.target.closest('input,select,textarea,[contenteditable="true"]')) return;
    if (event.ctrlKey || event.metaKey) {
      const key = event.key.toLowerCase();
      if (key === 'z' || key === 'y') {
        event.preventDefault();
        if (event.shiftKey || key === 'y') travelHistory(redoStack, undoStack);
        else travelHistory(undoStack, redoStack);
      }
      return;
    }
    if (event.code === 'Space' && !event.target.closest('button,a')) {event.preventDefault(); togglePlay();}
    if (event.key === 'Delete') {event.preventDefault(); removeSelected();}
    if (event.key.toLowerCase() === 's') {event.preventDefault(); splitSelected();}
  });
  window.addEventListener('beforeunload', event => {
    if (savedRevision < revision || importing) {event.preventDefault(); event.returnValue = '';}
  });
  window.addEventListener('online', () => {if (savedRevision < revision) void save();});
  rendered.addEventListener('error', () => {
    if (renderedMode()) {pause(); notice('浏览器无法播放渲染结果，可导出 MP4 后在本地播放器中查看。');}
  });
  new ResizeObserver(() => {renderTracks();}).observe($('track-scroll'));
  async function load() {
    const [project, state] = await Promise.all([api('/api/project'), api('/api/state')]);
    model = state.voice_model || {};
    defaultPreset = state.default_preset;
    if (!defaultPreset) throw new Error('无法读取内置剪辑方案，请重新打开工作台。');
    $('preset-name').textContent = defaultPreset.name;
    $('preset-transition').textContent = defaultPreset.transition ? '叠化 ' + defaultPreset.transition + ' 秒' : '直接切换';
    $('preset-speed').textContent = defaultPreset.speed + '×';
    $('preset-blur').textContent = defaultPreset.blur ? (defaultPreset.blur_strength === 'light' ? '轻度' : '标准') : '关闭';
    $('preset-fade').textContent = defaultPreset.fade_out ? defaultPreset.fade_out + ' 秒' : '关闭';
    $('preset-video-volume').textContent = Math.round(defaultPreset.video_volume * 100) + '%';
    $('preset-music-volume').textContent = Math.round(defaultPreset.music_volume * 100) + '%';
    for (const asset of project.assets) assets.set(asset.id, asset);
    timeline = restoreTimeline(project.timeline, assets, defaultPreset);
    const missing = new Set(project.unavailable_voice_keys || []);
    let repaired = false;
    for (const item of timeline.music) {
      if (!item.voice_effect) continue;
      if (missing.has(item.voice_effect.key)) {delete item.voice_effect; repaired = true;}
      else rememberEffect(item.asset_id, item.voice_effect);
    }
    ready = true;
    desktop = state.desktop;
    $('quit').hidden = !desktop;
    $('version').textContent = 'v' + state.version;
    layout = videoLayout(timeline); music = musicLayout(timeline.music, layout.pictureDuration);
    if (timeline.clips.length) selected = {track: 'clips', index: 0};
    else if (timeline.music.length) selected = {track: 'music', index: 0};
    if (selected) targets[selected.track] = trackOf(selection());
    render();
    saveLabel('本机草稿', true);
    if (repaired) {
      notice('去人声文件不完整，受影响的片段已恢复原声。可重新开启去人声。');
      revision++;
      await save();
    }
    const record = savedVoice();
    const id = state.active || record?.id;
    if (id) {
      const requested = id === record?.id ? reconnectVoice(record) : null;
      const kind = state.active ? state.active_kind : record.kind;
      if (kind === 'voice-model') await installModel(id, requested).catch(notice);
      else await beginJob(kind, id, requested).catch(notice);
    }
  }
  load().catch(error => {saveLabel('工作台载入失败'); notice(error);});
}
if (typeof document !== 'undefined') mountEditor();
if (typeof module !== 'undefined' && module.exports) module.exports = {
  previewSources, detachAudio, dropOnTrack, voiceTargets, resolveVoiceTargets,
  videoLayout, musicLayout, splitItem, emptyTimeline, restoreTimeline, newItem, applyDefaultEffects, pictureOpacity, clock,
};
