import { dataVersion, fetchGzipJson } from "../data";
import type { PatternData } from "./builder";
import type { Rule } from "./rules-api";

export type AddPatternsData = PatternData & { rules?: Rule[] };

let cachedVersion = -1;
let cachedPromise: Promise<AddPatternsData> | null = null;

export function fetchAddPatterns(): Promise<AddPatternsData> {
  const version = dataVersion();
  if (cachedPromise && cachedVersion === version) return cachedPromise;
  cachedVersion = version;
  const request = fetchGzipJson<AddPatternsData>("add-patterns").catch((error) => {
    if (cachedPromise === request) cachedPromise = null;
    throw error;
  });
  cachedPromise = request;
  return request;
}
