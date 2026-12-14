'use strict';

(() => {
  // Track explicit removals separately from imports. Undoing an import has
  // always removed its timeline clip while leaving the asset in the library.
  class Catalog {
    constructor() {
      this.assets = new Map();
      this.removed = new Set();
    }
    visible() {
      return [...this.assets.values()].filter(asset => !this.removed.has(asset.id));
    }
    unused(timeline) {
      const used = new Set([...timeline.clips, ...timeline.music].map(item => item.asset_id));
      return this.visible().filter(asset => !used.has(asset.id));
    }
    hide(ids) {
      // History snapshots share sets until the next deletion.
      this.removed = new Set([...this.removed, ...ids]);
    }
    saveState(history) {
      const removed = [...this.removed];
      return {
        assets: this.visible().map(asset => asset.id),
        removed_assets: removed,
        retained_assets: removed.filter(id => history.some(step => !step.removed.has(id))),
      };
    }
    release(saved, history) {
      // Only forget files after the deletion has been saved and every
      // reachable state agrees. An import or undo may have run during save.
      const retained = new Set(saved.retained_assets);
      for (const id of saved.removed_assets) {
        if (retained.has(id) || !this.removed.has(id) || history.some(step => !step.removed.has(id))) continue;
        this.assets.delete(id);
        this.removed.delete(id);
        for (const step of history) step.removed.delete(id);
      }
    }
  }

  function usage(timeline, id) {
    const count = rows => rows.filter(item => item.asset_id === id).length;
    return {video: count(timeline.clips), audio: count(timeline.music)};
  }

  function removeReferences(timeline, ids, entries, selected, indexes) {
    const matches = item => ids.has(item.asset_id);
    const rows = selected && timeline[selected.track];
    const chosen = indexes.map(i => rows[i]);
    const primary = selected && rows[selected.index], anchor = selected && rows[selected.anchor];
    // Preserve the original start of the first survivor after each removed
    // run on each video track. No new dissolve should close the resulting gap.
    for (const entry of entries) {
      if (matches(entry.item) && entry.next && !matches(entry.next.item)) {
        entry.next.item.offset = entry.next.start;
      }
    }
    for (const kind of ['clips', 'music']) {
      const removed = timeline[kind].filter(matches);
      if (!removed.length) continue;
      const affected = new Set(removed.map(item => item.group_id).filter(Boolean));
      const kept = timeline[kind].filter(item => !matches(item));
      const counts = new Map();
      for (const {group_id} of kept) {
        if (affected.has(group_id)) counts.set(group_id, (counts.get(group_id) || 0) + 1);
      }
      for (const item of kept) {
        if (counts.get(item.group_id) === 1) delete item.group_id;
      }
      timeline[kind] = kept;
    }
    if (!selected || timeline[selected.track] === rows) return selected;
    const remaining = timeline[selected.track];
    const positions = new Map(remaining.map((item, i) => [item, i]));
    const picked = chosen.filter(item => positions.has(item));
    if (!picked.length) return null;
    const index = positions.get(primary) ?? positions.get(picked[0]);
    const result = {track: selected.track, index};
    if (selected.anchor !== undefined) result.anchor = positions.get(anchor) ?? index;
    const group = picked[0].group_id;
    if (picked.length > 1 && !(group && picked.every(item => item.group_id === group))) {
      result.indexes = picked.map(item => positions.get(item));
    }
    return result;
  }

  const api = {Catalog, usage, removeReferences};
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else globalThis.AssetLibrary = api;
})();
