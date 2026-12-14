'use strict';

(() => {
  // Times in the inspector are relative to the current cut at its playback speed.
  // Store the source timestamps so edits to trims, placement and speed need no retiming.
  function localRange(item, region) {
    const seconds = time => (Math.min(item.end, Math.max(item.start, time)) - item.start) / item.speed;
    return {start: seconds(region.start ?? item.start), end: seconds(region.end ?? item.end)};
  }

  function sourceRange(item, start, end) {
    const duration = (item.end - item.start) / item.speed;
    if (!(start >= 0 && start < end && start < duration && end <= duration + 0.000001)) return null;
    return {start: item.start + start * item.speed, end: Math.min(item.end, item.start + end * item.speed)};
  }

  function copyTargets(region, items) {
    const {x, y, w, h, strength = 50} = region;
    const copy = {x, y, w, h, strength, enabled: true};
    const matches = other => other.enabled !== false && other.start === undefined &&
      other.x === x && other.y === y && other.w === w && other.h === h && (other.strength ?? 50) === strength;
    return items.filter(item => !item.mosaics?.some(matches)).map(item => ({item, region: {...copy}}));
  }

  function create({$, element, change, activate, refresh, entries, assets, clock, notice, fps}) {
    let clip = null, selected = -1, drawing = false, temporary = null, sourceTime = 0;
    const current = () => clip?.mosaics?.[selected];
    const editing = () => (drawing || current()) ? clip : null;
    const dialog = $('mosaic-dialog');
    const editor = Mosaic.createEditor($('mosaic-editor'), {
      select(index) {
        if (index < 0) return finish();
        selected = index;
        temporary = null;
        renderFields();
        refresh();
      },
      preview(index, rect) {
        temporary = draft(index, rect);
        refresh();
      },
      commit(index, rect) {
        const regions = draft(index, rect);
        change(() => {
          clip.mosaics = regions;
          selected = index < 0 ? regions.length - 1 : index;
          drawing = false;
          temporary = null;
        });
        showOptions();
      },
      cancel: finish,
    });

    function draft(index, patch) {
      const regions = [...(clip.mosaics || [])];
      if (index < 0) regions.push({...patch, strength: 50, enabled: true});
      else regions[index] = {...regions[index], ...patch};
      return regions;
    }
    function reset() {
      if (dialog.open) dialog.close();
      selected = -1;
      drawing = false;
      temporary = null;
      editor.update(null);
    }
    function finish() {
      if (!editing()) return;
      reset();
      renderFields();
      refresh();
    }
    function showOptions() {
      $('mosaic-options').scrollIntoView({block: 'nearest'});
    }
    function begin(index) {
      drawing = index < 0;
      selected = index;
      temporary = null;
      renderFields();
      activate(current());
      if (!drawing) showOptions();
    }
    function remove(index) {
      change(() => {
        clip.mosaics.splice(index, 1);
        if (!clip.mosaics.length) delete clip.mosaics;
        if (index === selected) reset();
        else if (index < selected) selected--;
      });
    }
    function renderFields() {
      $('mosaic-add').textContent = drawing ? '取消框选' : '＋ 添加';
      $('mosaic-add').setAttribute('aria-label', drawing ? '取消框选' : '添加马赛克');
      const list = $('mosaic-list');
      list.replaceChildren();
      (clip.mosaics || []).forEach((region, index) => {
        const row = element('div', 'mosaic-row' + (selected === index ? ' active' : ''));
        const name = '马赛克 ' + (index + 1);
        const toggle = element('input');
        toggle.type = 'checkbox';
        toggle.checked = region.enabled !== false;
        toggle.setAttribute('aria-label', '启用' + name);
        toggle.onchange = () => change(() => {region.enabled = toggle.checked;});
        const suffix = Mosaic.firstFrame(clip, region, fps) === null ? ' · 时段无画面'
          : region.start === undefined ? '' : ' · 限时';
        const edit = element('button', 'region-name', name + suffix);
        edit.setAttribute('aria-pressed', String(selected === index));
        edit.onclick = () => selected === index ? finish() : begin(index);
        const del = element('button', 'region-remove', '×');
        del.title = '删除' + name;
        del.setAttribute('aria-label', del.title);
        del.onclick = () => remove(index);
        row.append(toggle, edit, del);
        list.append(row);
      });
      const region = current();
      $('mosaic-options').hidden = !region;
      if (!region) return;
      $('mosaic-strength').value = region.strength ?? 50;
      $('mosaic-value').textContent = $('mosaic-strength').value + '%';
      const limited = region.start !== undefined;
      $('mosaic-scope').value = limited ? 'range' : 'clip';
      $('mosaic-range').hidden = !limited;
      if (limited) {
        const range = localRange(clip, region);
        for (const key of ['start', 'end']) {
          const input = $('mosaic-' + key);
          input.max = (clip.end - clip.start) / clip.speed;
          input.value = Number(range[key].toFixed(6));
        }
      }
      $('mosaic-copy').disabled = entries().length < 2;
    }
    function sync(time) {
      if (!editing()) return;
      sourceTime = time;
      const region = current();
      if (region) {
        const range = localRange(clip, region);
        $('mosaic-status').textContent = region.enabled === false ? '此区域已关闭。'
          : range.start === range.end ? '此时段已被裁掉，可重新设置。'
          : Mosaic.firstFrame(clip, region, fps) === null ? '时段内没有输出帧，请延长时段。'
          : !Mosaic.active(region, time) ? '当前画面在生效时段外。'
          : '拖动调整区域，点画面空白处完成。';
      }
      if (temporary) return;
      const {width, height} = assets.get(clip.asset_id);
      editor.update({width, height, regions: clip.mosaics || [], sourceTime, selected, drawing});
    }

    $('mosaic-add').onclick = () => drawing ? finish() : begin(-1);
    const slider = $('mosaic-strength');
    slider.oninput = () => {
      $('mosaic-value').textContent = slider.value + '%';
      temporary = draft(selected, {strength: slider.valueAsNumber});
      refresh();
    };
    slider.onchange = () => {
      temporary = null;
      change(() => {current().strength = slider.valueAsNumber;});
    };
    $('mosaic-scope').onchange = event => change(() => {
      const region = current();
      if (event.target.value === 'clip') {
        delete region.start;
        delete region.end;
      } else {
        region.start = clip.start;
        region.end = clip.end;
      }
    });
    function setRange(key, value) {
      const range = localRange(clip, current());
      range[key] = value;
      const times = sourceRange(clip, range.start, range.end);
      if (!times) {
        notice('马赛克时段需要在片段内，且开始时间要早于结束时间。');
        renderFields();
        return;
      }
      // Preserve an off-screen endpoint in case the user later extends the cut.
      const region = {...current(), [key]: times[key]};
      if (Mosaic.firstFrame(clip, region, fps) === null) {
        notice('这段时间内没有可打码的输出帧，请延长时段。');
        renderFields();
        return;
      }
      change(() => {clip.mosaics[selected] = region;});
    }
    for (const key of ['start', 'end']) {
      $('mosaic-' + key).onchange = event => setRange(key, event.target.valueAsNumber);
      $(key === 'start' ? 'mosaic-in' : 'mosaic-out').onclick = () => setRange(key, (sourceTime - clip.start) / clip.speed);
    }

    // Capture references only while the modal is open. Each target gets its own region.
    $('mosaic-copy').onclick = () => {
      const targets = $('mosaic-targets'), apply = $('mosaic-apply');
      const others = entries().filter(entry => entry.item !== clip);
      targets.replaceChildren();
      $('mosaic-copy-title').textContent = '复制马赛克 ' + (selected + 1);
      const choices = others.map(({item, track, start}) => {
        const row = element('label'), box = element('input');
        box.type = 'checkbox';
        row.append(box, element('small', '', 'V' + (track + 1) + '  ' + clock(start)),
          element('span', '', assets.get(item.asset_id).name));
        targets.append(row);
        return {item, box, track};
      });
      const checked = () => choices.filter(choice => choice.box.checked).map(choice => choice.item);
      function update() {
        const count = checked().length;
        apply.textContent = '复制到 ' + count + ' 段';
        apply.disabled = !count;
      }
      function choose(mode) {
        for (const {track, box} of choices) box.checked = mode === 'all' || (mode === 'track' && track === (clip.track ?? 0));
        update();
      }
      for (const mode of ['track', 'all', 'none']) $('mosaic-' + mode).onclick = () => choose(mode);
      targets.onchange = update;
      choose('track');
      apply.onclick = () => {
        const copies = copyTargets(current(), checked());
        dialog.close();
        if (!copies.length) return notice('所选片段已包含相同的马赛克。');
        change(() => {
          for (const {item, region} of copies) (item.mosaics ??= []).push(region);
        });
      };
      dialog.showModal();
    };
    $('mosaic-cancel').onclick = $('mosaic-close').onclick = () => dialog.close();

    return {
      setClip(item) {
        if (clip !== item) reset();
        clip = item;
        if (clip) renderFields();
      },
      regions: item => item === clip && temporary ? temporary : item.mosaics,
      editing, sync, finish,
      get drawing() {return drawing;},
      keydown(event) {
        if (!editing()) return false;
        if (event.key === 'Escape') editor.cancel();
        else if (event.key === 'Delete') {
          if (drawing) finish();
          else remove(selected);
        } else return false;
        return true;
      },
    };
  }

  const api = {create, localRange, sourceRange, copyTargets};
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else window.MosaicPanel = api;
})();
