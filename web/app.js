'use strict';

const FPS = 30;
const clamp = (value, min, max) => Math.min(max, Math.max(min, value));
const sourceDuration = item => item.end - item.start;
const clock = value => {
  const cs = Math.max(0, Math.round(value * 100));
  return String(Math.floor(cs / 6000)).padStart(2, '0') + ':' +
    String(Math.floor(cs / 100) % 60).padStart(2, '0') + '.' + String(cs % 100).padStart(2, '0');
};

// Frame-based overlap and duration match the output renderer.
function videoLayout(timeline) {
  const entries = [];
  let cursor = 0;
  for (const item of timeline.clips) {
    const frames = Math.max(1, Math.round(FPS * sourceDuration(item) / item.speed));
    const previous = entries.at(-1);
    const overlap = previous ? Math.min(Math.floor(previous.frames / 2), Math.floor(frames / 2),
      Math.round((item.transition_in ?? timeline.transition) * FPS)) : 0;
    const start = cursor - overlap;
    cursor = start + frames;
    entries.push({item, frames, start: start / FPS, end: cursor / FPS, overlap: overlap / FPS});
  }
  return {entries, duration: cursor / FPS};
}

function musicLayout(music) {
  const rowEnds = [];
  const entries = music.map((item, index) => ({item, index, start: item.offset, end: item.offset + sourceDuration(item)}));
  for (const entry of [...entries].sort((a, b) => a.start - b.start)) {
    let row = rowEnds.findIndex(end => end <= entry.start + 0.000001);
    if (row === -1) row = rowEnds.length;
    entry.row = row;
    rowEnds[row] = entry.end;
  }
  return {entries, rows: Math.max(1, rowEnds.length)};
}

function splitPoint(item, entry, playhead, video, following) {
  const frame = Math.round((playhead - entry.start) * FPS);
  const offset = frame / FPS;
  const cut = item.start + offset * (video ? item.speed : 1);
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
  const point = splitPoint(item, entries[index], playhead, video, entries[index + 1]);
  if (!point) return false;
  const right = {...item, start: point.cut};
  if (video) right.transition_in = 0;
  else right.offset += point.offset;
  timeline[track].splice(index, 1, {...item, end: point.cut}, right);
  return true;
}

function emptyTimeline(preset) {
  return {preset: preset.id, transition: preset.transition, fade_out: preset.fade_out, clips: [], music: []};
}

const previousPreset = Object.freeze({speed: 0.75, blur: true, blur_strength: 'normal', transition: 0.4,
  fade_out: 0, video_volume: 1, music_volume: 0.35});

function restoreTimeline(saved, assets, preset) {
  const defaults = saved.preset === preset.id ? preset : previousPreset;
  // Drafts predating named presets rendered omitted speeds at full speed.
  const speed = saved.preset === 'default' || saved.preset === preset.id ? defaults.speed : 1;
  const bounds = item => ({start: 0, end: assets.get(item.asset_id).duration});
  return {
    transition: defaults.transition,
    fade_out: defaults.fade_out,
    ...saved,
    clips: (saved.clips || []).map(item => ({...bounds(item), speed, blur: defaults.blur,
      blur_strength: defaults.blur_strength, volume: defaults.video_volume, ...item})),
    music: (saved.music || []).map(item => ({...bounds(item), offset: 0, volume: defaults.music_volume, ...item})),
  };
}

function newItem(asset, timeline, preset) {
  const defaults = timeline.preset === preset.id ? preset : previousPreset;
  const common = {asset_id: asset.id, start: 0, end: asset.duration};
  if (asset.kind === 'video') return {...common, speed: defaults.speed, blur: defaults.blur,
    blur_strength: defaults.blur_strength, volume: defaults.video_volume};
  const offset = timeline.music.reduce((end, item) => Math.max(end, item.offset + sourceDuration(item)), 0);
  return {...common, offset, volume: defaults.music_volume};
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

function mountEditor() {
  const $ = id => document.getElementById(id);
  const token = document.querySelector('meta[name="session-token"]').content;
  const assets = new Map();
  let defaultPreset;
  let timeline = {clips: [], music: []};
  let layout = videoLayout(timeline), music = musicLayout(timeline.music);
  let selected = null, position = 0, scale = 10, ready = false, importing = false;
  let playing = false, tick = 0, epoch = 0;
  let revision = 0, savedRevision = 0, saving = null, resetting = false;
  let renderedAssetCount = -1;
  let activeJob = null, renderedRevision = -1, desktop = false, closing = false;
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
          await api('/api/project', {assets: [...assets.keys()], timeline});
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
  function release(node) {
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
    if (video) $('live-layers').append(node);
    sources.set(item, node);
    node.addEventListener('loadedmetadata', () => {if (sources.has(item)) updateMedia(true);});
    node.addEventListener('error', () => {
      if (sources.has(item) && !renderedMode()) {
        $('monitor-mode').textContent = '此素材请使用渲染效果预览';
      }
    });
    node.src = assets.get(item.asset_id).url;
    return node;
  }
  function renderedMode() {return renderedRevision === revision;}
  function updateMedia(force = false) {
    if (renderedMode()) {
      syncMedia(rendered, Math.min(position, Number.isFinite(rendered.duration) ? rendered.duration : position), 1, 1, force);
      return;
    }
    const now = clamp(position, 0, Math.max(0, layout.duration - 0.0001));
    $('live-layers').style.opacity = String(pictureOpacity(now, layout.duration, timeline.fade_out));
    const live = new Set();
    const videos = layout.entries.filter(entry => entry.start <= now && now < entry.end);
    for (const [i, entry] of videos.entries()) {
      const item = entry.item, elapsed = now - entry.start;
      const fadeIn = entry.overlap ? clamp(elapsed / entry.overlap, 0, 1) : 1;
      const next = videos[i + 1];
      const fadeOut = next ? 1 - clamp((now - next.start) / next.overlap, 0, 1) : 1;
      const node = mediaFor(item, true);
      node.style.zIndex = String(i);
      node.style.opacity = String(i === 0 ? 1 : fadeIn);
      syncMedia(node, Math.min(item.end, item.start + elapsed * item.speed), item.speed, item.volume * fadeIn * fadeOut, force);
      live.add(item);
    }
    for (const {item, start, end} of music.entries) {
      if (now < start || now >= end || !videos.length) continue;
      const node = mediaFor(item, false);
      syncMedia(node, item.start + now - start, 1, item.volume, force);
      live.add(item);
    }
    for (const [item, node] of sources) {
      if (!live.has(item)) {sources.delete(item); release(node);}
    }
  }
  function setPosition(value, force = false) {
    position = clamp(value, 0, layout.duration);
    $('current').textContent = clock(position);
    $('scrub').value = position;
    $('playhead').style.left = (position * scale) + 'px';
    const item = selection(), entry = entryForSelection();
    const video = selected?.track === 'clips';
    $('split').disabled = !item || !splitPoint(item, entry, position, video, video && layout.entries[selected.index + 1]);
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
  function invalidate() {
    pause();
    clearSources();
    if (rendered.hasAttribute('src')) {rendered.removeAttribute('src'); rendered.load();}
    renderedRevision = -1;
    rendered.hidden = true;
    $('live-layers').hidden = false;
    $('monitor-mode').textContent = '快速预览';
    $('export-result').hidden = true;
    revision++;
  }
  function snapshot() {
    return {timeline: structuredClone(timeline), selected: selected && {...selected}, position};
  }
  function finishChange() {
    layout = videoLayout(timeline);
    music = musicLayout(timeline.music);
    render();
    void save();
  }
  function change(action) {
    if (!ready || resetting) return;
    undoStack.push(snapshot());
    if (undoStack.length > 60) undoStack.shift();
    redoStack.length = 0;
    invalidate();
    action();
    finishChange();
  }
  function travelHistory(from, to) {
    if (!from.length || resetting) return;
    to.push(snapshot());
    const previous = from.pop();
    invalidate();
    timeline = previous.timeline;
    selected = previous.selected;
    position = previous.position;
    finishChange();
  }
  function renderAssets() {
    if (renderedAssetCount === assets.size) return;
    renderedAssetCount = assets.size;
    const list = $('assets');
    list.replaceChildren();
    $('asset-count').textContent = assets.size;
    if (!assets.size) list.append(element('p', 'asset-empty', '已导入的文件会保存在这里。'));
    for (const asset of assets.values()) {
      const row = element('div', 'asset');
      const thumb = element('span', 'asset-thumb ' + asset.kind, asset.kind === 'video' ? '▷' : '♫');
      if (asset.thumbnail) {
        const image = element('img');
        image.alt = ''; image.loading = 'lazy'; image.src = asset.thumbnail;
        thumb.replaceChildren(image);
      }
      const info = element('span', 'asset-info');
      info.append(element('strong', '', asset.name), element('small', '', clock(asset.duration) + ' · ' + (asset.kind === 'video' ? '视频' : 'BGM')));
      const add = element('button', 'asset-add', '+');
      add.title = '将 ' + asset.name + ' 再次加入轨道';
      add.setAttribute('aria-label', add.title);
      add.addEventListener('click', () => change(() => appendAsset(asset)));
      row.draggable = true;
      row.addEventListener('dragstart', event => writeDrag(event, {asset: asset.id}));
      row.title = asset.name;
      row.append(thumb, info, add); list.append(row);
    }
  }
  function appendAsset(asset) {
    const track = asset.kind === 'video' ? 'clips' : 'music';
    const index = timeline[track].push(newItem(asset, timeline, defaultPreset)) - 1;
    selected = {track, index};
  }
  async function importFiles(files, fixedKind) {
    if (!ready || importing || resetting || !files.length) return;
    importing = true;
    renderControls();
    const failures = [];
    try {
      for (let i = 0; i < files.length; i++) {
        const file = files[i];
        const kind = fixedKind || (file.type.startsWith('audio/') || /\.(wav|mp3|aac|flac|ogg|m4a|wma|aiff?|opus)$/i.test(file.name) ? 'audio' : 'video');
        $('import-status').textContent = '正在导入 ' + (i + 1) + '/' + files.length;
        try {
          const query = new URLSearchParams({name: file.name, type: kind});
          const asset = await api('/api/assets?' + query, file, true);
          change(() => {assets.set(asset.id, asset); appendAsset(asset);});
        } catch (error) { failures.push(file.name + '：' + error.message); }
      }
    } finally {
      importing = false;
      $('import-status').textContent = '';
      renderControls();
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
    const item = selection();
    const video = selected?.track === 'clips';
    $('unselected').hidden = Boolean(item);
    $('clip-fields').hidden = !item;
    $('selection-type').textContent = item ? (video ? '视频片段' : 'BGM') : '';
    $('transition').disabled = !ready;
    setChoice('transition', timeline.transition, '叠化 · ' + timeline.transition + ' 秒');
    setChoice('fade-out', timeline.fade_out, timeline.fade_out + ' 秒');
    $('legacy-preset').hidden = timeline.preset === defaultPreset.id;
    if (!item) return;
    const asset = assets.get(item.asset_id);
    $('selected-name').textContent = asset.name;
    $('video-fields').hidden = !video;
    $('offset-field').hidden = video;
    $('music-end-info').hidden = video;
    $('trim-start').value = item.start;
    $('trim-end').value = item.end;
    $('trim-start').max = asset.duration;
    $('trim-end').max = asset.duration;
    $('gain-label').textContent = video ? '原声音量' : 'BGM 音量';
    $('volume').value = Math.round(item.volume * 100);
    if (video) {
      setChoice('speed', item.speed, item.speed + '×');
      $('blur').checked = item.blur;
      $('blur-strength').value = item.blur_strength;
      $('blur-strength').disabled = !item.blur;
    }
    else $('offset').value = item.offset;
  }
  function editNumber(id, key, min, max, factor = 1) {
    const item = selection(), input = $(id);
    if (!item) return;
    const value = input.valueAsNumber * factor;
    const asset = assets.get(item.asset_id);
    if (!Number.isFinite(value) || value < min || value > max ||
        (key === 'start' && value >= item.end) || (key === 'end' && (value <= item.start || value > asset.duration))) {
      notice(key === 'start' || key === 'end' ? '出点必须晚于入点，且在素材时长以内。' : '请输入有效范围内的数字。');
      renderInspector();
      return;
    }
    change(() => {item[key] = value;});
  }
  function renderControls() {
    const item = selection(), video = selected?.track === 'clips';
    $('add-video').disabled = $('add-audio').disabled = !ready || importing;
    $('undo').disabled = !undoStack.length || resetting;
    $('redo').disabled = !redoStack.length || resetting;
    $('new-project').disabled = !ready || resetting || !!activeJob || importing;
    $('apply-preset').disabled = !ready || resetting || importing ||
      (timeline.preset === defaultPreset.id && timeline.transition === defaultPreset.transition &&
      timeline.fade_out === defaultPreset.fade_out && timeline.clips.every(clip =>
        clip.speed === defaultPreset.speed && clip.blur === defaultPreset.blur &&
        clip.blur_strength === defaultPreset.blur_strength && !(clip.transition_in > 0)));
    $('export').disabled = $('preview').disabled = !layout.duration || !!activeJob || importing;
    $('remove').disabled = !item;
    $('earlier').disabled = !video || selected.index === 0;
    $('later').disabled = !video || selected.index >= timeline.clips.length - 1;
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
  function selectItem(track, index, time) {
    selected = {track, index};
    if (time !== undefined) seek(time);
    renderInspector(); renderControls(); renderTracks(); setPosition(position);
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
    $('audio-name').style.height = $('audio-lane').style.height = (music.rows * 64) + 'px';
    for (const [track, entries, lane, label] of [
      ['clips', layout.entries, $('video-lane'), '＋ 导入视频片段'],
      ['music', music.entries, $('audio-lane'), '＋ 添加背景音乐']
    ]) {
      if (!entries.length) {
        lane.replaceChildren();
        const placeholder = element('button', 'lane-placeholder', label);
        placeholder.disabled = !ready || importing;
        placeholder.addEventListener('click', () => $(track === 'clips' ? 'video-files' : 'audio-files').click());
        lane.append(placeholder);
        continue;
      }
      lane.querySelector('.lane-placeholder')?.remove();
      while (lane.children.length > entries.length) lane.lastElementChild.remove();
      entries.forEach((entry, index) => {
        const item = entry.item, video = track === 'clips', asset = assets.get(item.asset_id);
        const chosen = selected?.track === track && selected.index === index;
        // Keep the button under the pointer when an inspector edit commits on blur.
        const clip = lane.children[index] || element('button');
        clip.className = 'clip ' + (video ? 'video' : 'audio') + (chosen ? ' selected' : '');
        clip.replaceChildren();
        clip.setAttribute('aria-pressed', String(chosen));
        clip.title = asset.name + ' · ' + clock(entry.start) + ' — ' + clock(entry.end);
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
        text.append(element('strong', '', asset.name), element('small', '', (video ? item.speed + '×  ' : '') + clock(entry.end - entry.start)));
        clip.append(text);
        clip.draggable = true;
        clip.ondragstart = event => writeDrag(event, {track, index, grab: atLane(event) - entry.start});
        clip.onclick = event => {
          event.stopPropagation();
          selectItem(track, index, event.detail ? atLane(event) : entry.start);
        };
        if (!clip.parentElement) lane.append(clip);
      });
    }
    $('playhead').style.left = position * scale + 'px';
  }
  function render() {
    renderAssets(); renderTracks(); renderInspector(); renderControls();
    $('screen-empty').hidden = !!layout.duration;
    const first = layout.entries[0], asset = first && assets.get(first.item.asset_id);
    $('screen').style.setProperty('--aspect', asset?.width && asset?.height ? asset.width / asset.height : 16 / 9);
    $('total').textContent = clock(layout.duration);
    $('scrub').max = layout.duration;
    setPosition(position, true);
  }
  function moveSelected(step) {
    if (selected?.track !== 'clips') return;
    const target = selected.index + step;
    if (target < 0 || target >= timeline.clips.length) return;
    change(() => {
      const [item] = timeline.clips.splice(selected.index, 1);
      timeline.clips.splice(target, 0, item);
      selected.index = target;
    });
    seek(layout.entries[target].start);
  }
  function removeSelected() {
    if (!selection()) return;
    change(() => {
      const track = timeline[selected.track];
      track.splice(selected.index, 1);
      if (!track.length) selected = null;
      else selected.index = Math.min(track.length - 1, selected.index);
    });
  }
  function splitSelected() {
    if ($('split').disabled) return;
    change(() => {if (splitItem(timeline, selected.track, selected.index, position)) selected.index++;});
  }
  function handleDrop(event, track) {
    event.preventDefault();
    if (!ready) return;
    const files = [...event.dataTransfer.files];
    if (files.length) return importFiles(files, track === 'clips' ? 'video' : 'audio');
    const payload = event.dataTransfer.getData('application/x-montage');
    if (!payload) return;
    const drag = JSON.parse(payload);
    const asset = drag.asset && assets.get(drag.asset);
    if (asset ? ((asset.kind === 'video') !== (track === 'clips')) : drag.track !== track) return;
    let targetTime = atLane(event);
    if (track === 'music') {
      targetTime = Math.max(0, Math.round((targetTime - (drag.grab || 0)) * 100) / 100);
      change(() => {
        if (asset) appendAsset(asset);
        else selected = {track, index: drag.index};
        selection().offset = targetTime;
      });
    } else {
      let dest = layout.entries.findIndex(entry => targetTime < (entry.start + entry.end) / 2);
      if (dest < 0) dest = timeline.clips.length;
      if (!asset && drag.index < dest) dest--;
      change(() => {
        const item = asset ? newItem(asset, timeline, defaultPreset) : timeline.clips.splice(drag.index, 1)[0];
        timeline.clips.splice(dest, 0, item);
        selected = {track, index: dest};
      });
      seek(layout.entries[dest].start);
    }
  }
  function showJob(job, kind) {
    $('job-bar').hidden = false;
    const percent = Number(job.progress) || 0;
    $('job-label').textContent = (kind === 'preview' ? '渲染效果预览' : '导出成片') + ' · ' + (job.stage || '准备中') + ' ' + Math.round(percent) + '%';
    $('job-progress').value = percent;
  }
  function useRendered(result) {
    pause(); clearSources();
    $('live-layers').hidden = true;
    renderedRevision = revision;
    rendered.hidden = false;
    rendered.src = result.url;
    $('monitor-mode').textContent = '渲染效果';
    rendered.addEventListener('loadedmetadata', () => {if (renderedMode()) seek(position);}, {once: true});
  }
  async function pollJob(id, kind, jobRevision) {
    while (activeJob === id && !closing) {
      let job;
      try {job = await api('/api/job?id=' + encodeURIComponent(id));}
      catch (error) {
        if (!(error instanceof TypeError)) throw error;
        $('job-label').textContent = '正在重新连接本机任务…';
        await new Promise(resolve => setTimeout(resolve, 1000)); continue;
      }
      kind = job.kind === 'preview' ? 'preview' : (kind || 'export');
      showJob(job, kind);
      if (job.state === 'complete') {
        if (kind === 'export') {
          $('output-path').textContent = job.result.output;
          $('download').href = job.result.download_url || job.result.url;
          $('export-result').hidden = false;
        }
        if (revision === jobRevision) useRendered(job.result);
        else if (kind === 'preview') notice('预览生成期间轨道已修改，请重新渲染当前时间线。');
        return;
      }
      if (job.state === 'cancelled') return;
      if (job.state === 'failed' || job.state === 'error') throw new Error(job.error || '渲染失败，请重试。');
      await new Promise(resolve => setTimeout(resolve, 450));
    }
  }
  async function beginJob(kind, resumed) {
    if (activeJob || resetting || (!resumed && !layout.duration)) return;
    pause();
    activeJob = resumed || 'pending';
    // After a reload the current draft may already have newer edits than the job.
    const jobRevision = resumed ? -1 : revision;
    renderControls();
    $('cancel').disabled = !resumed;
    showJob({}, kind);
    try {
      const id = resumed || (await api('/api/' + kind, timeline)).id;
      activeJob = id;
      $('cancel').disabled = false;
      await pollJob(id, kind, jobRevision);
    } finally {
      activeJob = null; $('job-bar').hidden = true; renderControls();
    }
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
      timeline = emptyTimeline(defaultPreset);
      layout = videoLayout(timeline); music = musicLayout(timeline.music);
      selected = null; position = 0;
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
  for (const id of ['import-zone', 'video-lane', 'audio-lane']) {
    const node = $(id);
    node.addEventListener('dragover', event => {event.preventDefault(); node.classList.add('drag-over');});
    node.addEventListener('dragleave', event => {if (!node.contains(event.relatedTarget)) node.classList.remove('drag-over');});
    on(id, 'drop', event => {
      event.preventDefault(); node.classList.remove('drag-over');
      if (id === 'import-zone') return importFiles([...event.dataTransfer.files]);
      return handleDrop(event, id === 'video-lane' ? 'clips' : 'music');
    });
  }
  window.addEventListener('dragover', event => {if (event.dataTransfer.types.includes('Files')) event.preventDefault();});
  window.addEventListener('drop', event => {if (event.dataTransfer.types.includes('Files')) event.preventDefault();});
  on('dismiss', 'click', () => {$('notice').hidden = true;});
  on('play', 'click', togglePlay);
  on('scrub', 'input', () => seek(Number($('scrub').value)));
  on('monitor-stage', 'click', togglePlay);
  on('ruler', 'pointerdown', event => {
    event.currentTarget.setPointerCapture(event.pointerId);
    seek(atLane(event));
  });
  on('ruler', 'pointermove', event => {
    if (event.currentTarget.hasPointerCapture(event.pointerId)) seek(atLane(event));
  });
  for (const id of ['video-lane', 'audio-lane']) {
    on(id, 'click', event => {if (event.target === $(id)) seek(atLane(event));});
  }
  on('zoom', 'input', renderTracks);
  on('undo', 'click', () => travelHistory(undoStack, redoStack));
  on('redo', 'click', () => travelHistory(redoStack, undoStack));
  on('earlier', 'click', () => moveSelected(-1));
  on('later', 'click', () => moveSelected(1));
  on('remove', 'click', removeSelected);
  on('split', 'click', splitSelected);
  on('trim-start', 'change', () => editNumber('trim-start', 'start', 0, Infinity));
  on('trim-end', 'change', () => editNumber('trim-end', 'end', 0, Infinity));
  on('offset', 'change', () => editNumber('offset', 'offset', 0, Infinity));
  on('volume', 'change', () => editNumber('volume', 'volume', 0, 2, 0.01));
  on('speed', 'change', () => change(() => {selection().speed = Number($('speed').value);}));
  on('blur', 'change', () => change(() => {selection().blur = $('blur').checked;}));
  on('blur-strength', 'change', () => change(() => {selection().blur_strength = $('blur-strength').value;}));
  on('transition', 'change', () => change(() => {timeline.transition = Number($('transition').value);}));
  on('fade-out', 'change', () => change(() => {timeline.fade_out = Number($('fade-out').value);}));
  on('apply-preset', 'click', () => change(() => applyDefaultEffects(timeline, defaultPreset)));
  on('preview', 'click', () => beginJob('preview'));
  on('export', 'click', () => beginJob('export'));
  on('cancel', 'click', async () => {
    if (!activeJob || activeJob === 'pending') return;
    await api('/api/cancel', {id: activeJob}); $('cancel').disabled = true;
  });
  on('open-output', 'click', () => api('/api/open-output', {}));
  on('settings', 'click', async () => {$('settings-dialog').showModal(); await readUpdate();});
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
    ready = true;
    desktop = state.desktop;
    $('quit').hidden = !desktop;
    $('version').textContent = 'v' + state.version;
    layout = videoLayout(timeline); music = musicLayout(timeline.music);
    if (timeline.clips.length) selected = {track: 'clips', index: 0};
    else if (timeline.music.length) selected = {track: 'music', index: 0};
    render();
    saveLabel('本机草稿', true);
    if (state.active) await beginJob(state.active_kind, state.active).catch(notice);
  }
  load().catch(error => {saveLabel('工作台载入失败'); notice(error);});
}
if (typeof document !== 'undefined') mountEditor();
if (typeof module !== 'undefined' && module.exports) module.exports = {
  videoLayout, musicLayout, splitItem, emptyTimeline, restoreTimeline, newItem, applyDefaultEffects, pictureOpacity, clock,
};
