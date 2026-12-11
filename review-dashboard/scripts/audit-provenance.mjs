import { readdir, readFile } from "node:fs/promises";
import path from "node:path";
import { ledgerRoot } from "../../scripts/project-paths.mjs";
const snapshotAuditRecords = new Map();

async function readAuditRecords(root) {
  const directory = path.join(root, "data/additions"),
    result = [],
    ids = new Set();
  let files;
  try {
    files = await readdir(directory);
  } catch (error) {
    if (error.code === "ENOENT") return result;
    throw error;
  }
  const sorted = files.sort();
  for (const file of sorted) {
    if (!/^\d{4}\.jsonl$/.test(file)) throw Error(`Invalid audit file: ${file}`);
  }
  const contents = await Promise.all(
    sorted.map((file) => readFile(path.join(directory, file), "utf8")),
  );
  for (let f = 0; f < contents.length; f++) {
    const lines = contents[f].split("\n");
    for (let i = 0; i < lines.length; i++) {
      const line = lines[i];
      if (!line) continue;
      const record = JSON.parse(line);
      if (record.version !== 1 || !/^[a-f0-9]{32}$/.test(record.id) || ids.has(record.id))
        throw Error("Invalid or duplicate audit record");
      ids.add(record.id);
      result.push(record);
    }
  }
  return result;
}

/** Publish the compact evidence of creation, leaving runs/tool payloads in the log. */
export function auditRecords(root = ledgerRoot()) {
  if (process.env.EXPENSES_BUILD_SNAPSHOT !== "1") return readAuditRecords(root);
  const key = path.resolve(root);
  let pending = snapshotAuditRecords.get(key);
  if (!pending) {
    pending = readAuditRecords(root).catch((error) => {
      snapshotAuditRecords.delete(key);
      throw error;
    });
    snapshotAuditRecords.set(key, pending);
  }
  return pending;
}

export async function auditProvenance(root = ledgerRoot()) {
  const result = new Map();
  for (const record of await auditRecords(root))
    if (record.kind === "draft" && record.outcome === "added" && record.entry_id)
      result.set(record.entry_id, {
        auditId: record.id,
        text: record.text,
        time: record.time,
        savedAt: record.client_time || record.saved_at,
        questions: record.questions.map((q) => ({ question: q.question, answer: q.answer })),
        doubts: record.doubts,
        models: [...new Set(record.runs.map((r) => `${r.model} · ${r.effort}`))],
      });
  return result;
}
