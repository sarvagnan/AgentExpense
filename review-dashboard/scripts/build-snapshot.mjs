import { writeFile } from "node:fs/promises";
import path from "node:path";

const snapshots = new Map();
const pendingWrites = [];
let flushPromise = null;
let deferWrites = false;

export function isBuildSnapshotEnabled() {
  return process.env.EXPENSES_BUILD_SNAPSHOT === "1";
}

export function setBuildSnapshot(filePath, value, meta = null) {
  if (!isBuildSnapshotEnabled()) return;
  snapshots.set(path.resolve(filePath), { value, meta });
}

export function getBuildSnapshot(filePath) {
  if (!isBuildSnapshotEnabled()) return undefined;
  return snapshots.get(path.resolve(filePath));
}

export function enableDeferredSnapshotWrites() {
  if (isBuildSnapshotEnabled()) deferWrites = true;
}

export function writeSnapshotFile(filePath, content) {
  const promise = writeFile(filePath, content, "utf8");
  if (deferWrites && isBuildSnapshotEnabled()) {
    pendingWrites.push(promise);
    return undefined;
  }
  return promise;
}

export async function flushSnapshotWrites() {
  if (flushPromise) await flushPromise;
  if (!pendingWrites.length) return;
  const batch = pendingWrites.splice(0);
  flushPromise = Promise.all(batch);
  try {
    await flushPromise;
  } finally {
    flushPromise = null;
  }
}
