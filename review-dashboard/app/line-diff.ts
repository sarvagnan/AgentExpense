export type LineChange = { kind: "removed" | "added"; text: string; line: number };

/** The lines that differ between two texts, in order; `line` counts from 1 in its own text. */
export function lineChanges(before: string, after: string): LineChange[] {
  const old = before.split("\n"),
    next = after.split("\n");
  let start = 0,
    oldEnd = old.length,
    nextEnd = next.length;
  while (start < oldEnd && start < nextEnd && old[start] === next[start]) start++;
  while (oldEnd > start && nextEnd > start && old[oldEnd - 1] === next[nextEnd - 1]) {
    oldEnd--;
    nextEnd--;
  }
  const kept = keptLines(old, next, start, oldEnd, nextEnd);
  const changes: LineChange[] = [];
  let i = start,
    j = start;
  while (i < oldEnd || j < nextEnd) {
    if (i < oldEnd && j < nextEnd && old[i] === next[j]) {
      i++;
      j++;
    } else if (j >= nextEnd || (i < oldEnd && kept(i + 1, j) >= kept(i, j + 1)))
      changes.push({ kind: "removed", text: old[i++], line: i });
    else changes.push({ kind: "added", text: next[j++], line: j });
  }
  return changes;
}

// Count the longest common subsequence of each pair of remaining ranges.
// A few edits far apart need only a narrow band around the diagonal.
function keptLines(old: string[], next: string[], start: number, oldEnd: number, nextEnd: number) {
  for (let band = Math.max(4, Math.abs(oldEnd - nextEnd)); ; band *= 2) {
    const rows: Uint32Array[] = [];
    const first = (i: number) => Math.max(start, i - band);
    const kept = (i: number, j: number) => rows[i]?.[j - first(i)] ?? 0;
    for (let i = oldEnd - 1; i >= start; i--) {
      const from = first(i),
        end = Math.min(nextEnd, i + band + 1);
      const row = new Uint32Array(end - from);
      rows[i] = row;
      for (let j = end - 1; j >= from; j--)
        row[j - from] =
          old[i] === next[j] ? kept(i + 1, j + 1) + 1 : Math.max(kept(i + 1, j), kept(i, j + 1));
    }
    // A path keeping k lines removes oldEnd - start - k and adds nextEnd - start - k.
    // If both fit the band, every equally good or better path stays inside it,
    // including the one that prefers removal on ties.
    if (Math.max(oldEnd, nextEnd) - start - kept(start, start) <= band) return kept;
  }
}
