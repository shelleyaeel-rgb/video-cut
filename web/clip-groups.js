'use strict';

(() => {
  function createClipGroups({videoLayout, dropOnTrack, trackOf, FPS}) {
    function groupIndexes(timeline, kind, id) {
      if (!id) return [];
      return timeline[kind].flatMap((item, index) => item.group_id === id ? [index] : []);
    }

    function groupItems(timeline, kind, indexes) {
      const selected = new Set(indexes);
      const items = [...selected].map(index => timeline[kind][index]);
      if (items.length < 2 || items.some(item => !item || trackOf(item) !== trackOf(items[0]))) return null;
      const oldGroups = new Set(items.map(item => item.group_id).filter(Boolean));
      if (timeline[kind].some((item, index) => oldGroups.has(item.group_id) && !selected.has(index))) return null;
      if (oldGroups.size === 1 && items.every(item => item.group_id)) return null;
      const id = globalThis.crypto.randomUUID();
      for (const item of items) item.group_id = id;
      return id;
    }

    function ungroupItems(timeline, kind, id) {
      const indexes = groupIndexes(timeline, kind, id);
      for (const index of indexes) delete timeline[kind][index].group_id;
      return indexes.length > 0;
    }

    // A drop can go on either side of an existing group. Interleaved groups
    // share one insertion boundary so neither is broken by a reorder.
    function videoBlocks(entries) {
      const last = new Map();
      entries.forEach(({item}, index) => {if (item.group_id) last.set(item.group_id, index);});
      const blocks = [];
      for (let first = 0; first < entries.length;) {
        let end = first;
        for (let i = first; i <= end; i++) end = Math.max(end, last.get(entries[i].item.group_id) ?? i);
        blocks.push({first: entries[first], last: entries[end], entries: entries.slice(first, end + 1)});
        first = end + 1;
      }
      return blocks;
    }

    function frameStart(entry) {return entry.endFrame - entry.frames;}

    function rememberGaps(entries, gaps) {
      for (let i = 1; i < entries.length; i++) {
        const left = entries[i - 1], right = entries[i];
        if (left.next !== right || right.item.offset !== undefined) {
          gaps.set(right.item, frameStart(right) - left.endFrame);
        }
      }
    }

    function applyGaps(timeline, gaps) {
      if (!gaps.size) return;
      const ends = new Map();
      for (const entry of videoLayout(timeline).entries) {
        const cursor = ends.get(entry.track) ?? 0;
        const gap = gaps.get(entry.item);
        const anchor = entry.item.offset;
        let start = Math.max(cursor, Math.round((anchor ?? 0) * FPS)) - Math.round(entry.overlap * FPS);
        if (gap !== undefined) {
          // An internal hard cut travels with the preceding picture.
          const desired = cursor + gap;
          if (anchor === undefined || start !== desired) entry.item.offset = desired / FPS;
          start = desired;
        }
        ends.set(entry.track, start + entry.frames);
      }
    }

    function captureGroupGaps(timeline) {
      if (!timeline.clips.some(item => item.group_id)) return null;
      return new Map(videoLayout(timeline).entries.map(entry => [entry.item, {
        start: frameStart(entry), end: entry.endFrame, track: entry.track, next: entry.next?.item, offset: entry.item.offset,
      }]));
    }

    function restoreGroupGaps(timeline, snapshot) {
      if (!snapshot) return;
      const tracks = new Map();
      for (const entry of videoLayout(timeline).entries) {
        if (!tracks.has(entry.track)) tracks.set(entry.track, []);
        tracks.get(entry.track).push(entry);
      }
      const gaps = new Map();
      for (const [track, entries] of tracks) {
        for (const block of videoBlocks(entries)) {
          for (let i = 1; i < block.entries.length; i++) {
            const left = snapshot.get(block.entries[i - 1].item);
            const item = block.entries[i].item, right = snapshot.get(item);
            if (left?.track !== track || right?.track !== track) continue;
            // A user may have edited this very anchor. Leave the new value in place.
            const anchored = right.offset !== undefined && item.offset === right.offset;
            const removedBetween = left.next !== item && right.start >= left.end;
            if (anchored || removedBetween) gaps.set(item, right.start - left.end);
          }
        }
      }
      applyGaps(timeline, gaps);
    }

    function removeItems(timeline, kind, indexes) {
      const rows = timeline[kind], removed = new Set([...indexes].map(i => rows[i]).filter(Boolean));
      if (!removed.size) return false;
      const groups = new Set([...removed].map(item => item.group_id).filter(Boolean));
      const before = kind === 'clips' ? captureGroupGaps(timeline) : null;
      const kept = rows.filter(item => !removed.has(item) && !groups.has(item.group_id));
      rows.splice(0, rows.length, ...kept);
      restoreGroupGaps(timeline, before);
      return true;
    }

    function placeVideos(timeline, items, number, pointer, grab, previous) {
      const members = new Set(items);
      const layout = videoLayout(timeline).entries;
      const peers = layout.filter(e => e.track === number && !members.has(e.item));
      const blocks = videoBlocks(peers);
      let before = blocks.find(b => pointer < (b.first.start + b.last.end) / 2)?.first;
      const hit = blocks.find(b => b.first.start <= pointer && pointer < b.last.end);
      let anchor = hit ? undefined : Math.max(0, Math.round((pointer - grab) * FPS) / FPS);
      const follows = previous ? blocks.findIndex(block => block.entries.some(entry => entry.item === previous)) : -1;
      if (follows >= 0) {
        before = blocks[follows + 1]?.first;
        anchor = undefined;
      }

      // Remember explicit gaps inside blocks which may ripple when the group
      // moves. A selected subset can itself have a gap left by an unselected clip.
      const gaps = new Map();
      const affectedTracks = new Set([number, trackOf(items[0])]);
      for (const track of affectedTracks) {
        const remaining = layout.filter(e => e.track === track && !members.has(e.item));
        for (const block of videoBlocks(remaining)) rememberGaps(block.entries, gaps);
      }
      const moving = layout.filter(e => members.has(e.item));
      rememberGaps(moving, gaps);

      // Removing nonconsecutive members leaves the intervening pictures on
      // their original track. Anchor the first picture after each removed run.
      for (const entry of moving) {
        if (entry.next && !members.has(entry.next.item) && !gaps.has(entry.next.item)) {
          entry.next.item.offset = entry.next.start;
        }
      }
      if (follows < 0 && hit && before && pointer >= before.start && before.item.offset !== undefined) {
        anchor = before.start;
        delete before.item.offset;
      }
      const remaining = timeline.clips.filter(item => !members.has(item));
      const insertion = before ? remaining.indexOf(before.item) : remaining.length;
      remaining.splice(insertion, 0, ...items);
      timeline.clips.splice(0, timeline.clips.length, ...remaining);
      for (const item of items) item.track = number;
      if (anchor === undefined) delete items[0].offset;
      else items[0].offset = anchor;

      applyGaps(timeline, gaps);
      return insertion;
    }

    function moveGroup(timeline, kind, id, number, pointer, grab = 0) {
      const indexes = groupIndexes(timeline, kind, id);
      const count = timeline[kind === 'clips' ? 'video_tracks' : 'audio_tracks'] ?? 1;
      if (indexes.length < 2 || !Number.isInteger(number) || number < 0 || number >= count ||
          !Number.isFinite(pointer) || !Number.isFinite(grab)) return false;
      const items = indexes.map(index => timeline[kind][index]);
      if (kind === 'music') {
        const first = Math.min(...items.map(item => item.offset));
        let start = Math.max(0, Math.round((pointer - grab) * FPS) / FPS);
        if (Math.abs(pointer - grab - first) < 0.000001) start = first;
        for (const item of items) {
          item.track = number;
          item.offset = start + (item.offset - first);
        }
      } else {
        const head = videoLayout(timeline).entries[indexes[0]];
        if (number === head.track && Math.round((pointer - grab) * FPS) === frameStart(head)) return true;
        placeVideos(timeline, items, number, pointer, grab);
      }
      return true;
    }

    function dropItem(timeline, kind, item, number, pointer, grab = 0, previous = null) {
      if (kind === 'clips' && timeline.clips.some(clip => clip.group_id &&
          (trackOf(clip) === number || trackOf(clip) === trackOf(item)))) {
        return placeVideos(timeline, [item], number, pointer, grab, previous);
      }
      return dropOnTrack(timeline, kind, item, number, pointer, grab, previous);
    }

    return {groupItems, ungroupItems, groupIndexes, moveGroup, dropItem, removeItems, captureGroupGaps, restoreGroupGaps};
  }

  const api = {createClipGroups};
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  else globalThis.ClipGroups = api;
})();
