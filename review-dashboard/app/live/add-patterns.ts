import { dataVersion, fetchGzipJson, subscribeData } from "../data";
import type { PatternData } from "./builder";
import type { Rule } from "./rules-api";

export type AddPatternsData = PatternData & { rules?: Rule[] };

let cachedVersion = -1;
let cachedPromise: Promise<AddPatternsData> | null = null;
let subscribed = false;

function ensureSubscribed() {
  if (subscribed) return;
  subscribed = true;
  subscribeData(() => {
    if (dataVersion() !== cachedVersion) {
      cachedVersion = -1;
      cachedPromise = null;
    }
  });
}

export function clearAddPatternsCache() {
  cachedVersion = -1;
  cachedPromise = null;
}

export function fetchAddPatterns(): Promise<AddPatternsData> {
  ensureSubscribed();
  const version = dataVersion();
  if (cachedPromise && cachedVersion === version) return cachedPromise;
  cachedVersion = version;
  const request = fetchGzipJson<AddPatternsData>("add-patterns").catch((error) => {
    if (cachedPromise === request) {
      cachedVersion = -1;
      cachedPromise = null;
    }
    throw error;
  });
  cachedPromise = request;
  return request;
}
