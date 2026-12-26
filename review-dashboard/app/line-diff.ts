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
  // The longest run of kept lines between the first and last difference.
  const kept = Array.from({ length: oldEnd - start + 1 }, () =>
    Array.from({ length: nextEnd - start + 1 }, () => 0),
  );
  for (let i = oldEnd - start - 1; i >= 0; i--)
    for (let j = nextEnd - start - 1; j >= 0; j--)
      kept[i][j] =
        old[start + i] === next[start + j]
          ? kept[i + 1][j + 1] + 1
          : Math.max(kept[i + 1][j], kept[i][j + 1]);
  const changes: LineChange[] = [];
  let i = start,
    j = start;
  while (i < oldEnd || j < nextEnd) {
    if (i < oldEnd && j < nextEnd && old[i] === next[j]) {
      i++;
      j++;
    } else if (
      j >= nextEnd ||
      (i < oldEnd && kept[i - start + 1][j - start] >= kept[i - start][j - start + 1])
    )
      changes.push({ kind: "removed", text: old[i++], line: i });
    else changes.push({ kind: "added", text: next[j++], line: j });
  }
  return changes;
}
