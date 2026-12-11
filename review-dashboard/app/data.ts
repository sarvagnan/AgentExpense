import { hasExtension } from "../scripts/ledger-modules.mjs";
import { setCurrentAccounts } from "../scripts/account-metadata.mjs";
import { unpackDashboard } from "../scripts/dashboard-wire.mjs";
import { setMoneySettings } from "./formatting";
import { setDateLocale } from "./date-time";
import { waitForDataProgress } from "./live/api";
// Ledger data is fetched at runtime from public/data/*.json.gz, outside the JS bundle.
import type { DashboardData, ReviewData, FuelData } from "./data-types";
export type { DashboardData, ReviewData, FuelData, Provenance } from "./data-types";

const emptyReview = (): ReviewData => ({
  meta: {
    ledger: "",
    pendingTransactionCount: 0,
    pendingNetAmount: {},
    pendingAbsoluteAmount: {},
    byKind: {},
    bySource: {},
  },
  transactions: [],
});
const emptyFuel = (): FuelData => ({ meta: {}, entries: [] });

export let dashboard: DashboardData;
export let review: ReviewData = emptyReview();
export let fuel: FuelData = emptyFuel();
const listeners = new Set<() => void>();
export const subscribeData = (listener: () => void) => {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
};
let version = 0;
export const dataVersion = () => version;
export type DataStatus = {
  version: number;
  epoch?: string;
  generation: string | null;
  data_stale: boolean;
  updating: boolean;
  refresh_error?: string | null;
};
export let dataStatus: DataStatus | null = null;
let backendStatus: DataStatus | null = null,
  publishedGeneration: string | null | undefined;
const retiredEpochs = new Set<DataStatus["epoch"]>();
let departure = 0;
let saveRevision = 0,
  publishedSaveRevision = 0;
export const savedViewRevision = () => saveRevision;
export let savedViewsNote = "";
function fence(visit: number, signal: AbortSignal) {
  signal.throwIfAborted();
  if (leaving || visit !== departure)
    throw Object.assign(new Error("The page left before the read completed."), {
      name: "AbortError",
    });
}
// Bound a whole viewing-data attempt so a hung server can never keep the loading screen open.
const DATA_DEADLINE_MS = 12000;
class DataTimeout extends Error {}
async function withDataDeadline<T>(
  read: (signal: AbortSignal) => Promise<T>,
  caller?: AbortSignal,
): Promise<T> {
  const controller = new AbortController();
  const signal = caller ? AbortSignal.any([caller, controller.signal]) : controller.signal;
  signal.throwIfAborted();
  let reject!: (reason: unknown) => void;
  const cancelled = new Promise<never>((_, fail) => {
    reject = fail;
  });
  const abort = () => reject(signal.reason);
  signal.addEventListener("abort", abort, { once: true });
  const timer = setTimeout(
    () => controller.abort(new DataTimeout("Ledger data took too long to load.")),
    DATA_DEADLINE_MS,
  );
  try {
    return await Promise.race([read(signal), cancelled]);
  } finally {
    clearTimeout(timer);
    signal.removeEventListener("abort", abort);
    controller.abort();
  }
}
export async function retryDataRefresh() {
  const visit = departure,
    revision = saveRevision;
  try {
    const status = await withDataDeadline(async (signal) => {
      const response = await fetch(`${import.meta.env.BASE_URL}api/data-refresh`, {
        method: "POST",
        keepalive: true,
        signal,
      });
      fence(visit, signal);
      if (!response.ok) throw new Error("The saved views could not refresh.");
      const value: unknown = await response.json();
      fence(visit, signal);
      return value;
    });
    if (!validStatus(status)) throw new Error("The saved views could not refresh.");
    observeDataStatus(status, true, revision);
  } catch (error) {
    if (leaving || visit !== departure || revision !== saveRevision) return;
    if (dataStatus) {
      dataStatus = {
        ...dataStatus,
        data_stale: true,
        refresh_error: error instanceof Error ? error.message : String(error),
      };
      notifyStatus();
    }
  }
}
let readyTimer: ReturnType<typeof setTimeout> | undefined,
  readiness: AbortController | undefined,
  watching = "",
  statusReading = false,
  leaving = false;
const validStatus = (value: unknown): value is DataStatus =>
  !!value &&
  typeof value === "object" &&
  Number.isSafeInteger((value as DataStatus).version) &&
  typeof (value as DataStatus).data_stale === "boolean" &&
  typeof (value as DataStatus).updating === "boolean" &&
  ((value as DataStatus).generation === null ||
    typeof (value as DataStatus).generation === "string");
const notifyStatus = () => {
  version++;
  listeners.forEach((listener) => listener());
};
async function fetchDataStatus(signal: AbortSignal, visit: number, allowStatic = false) {
  const response = await fetch(`${import.meta.env.BASE_URL}api/data-status`, {
    cache: "no-store",
    keepalive: true,
    signal,
  });
  fence(visit, signal);
  if (!response.ok && !(allowStatic && response.status === 404))
    throw new Error(`data-status: HTTP ${response.status}`);
  const value: unknown = response.ok ? await response.json().catch(() => null) : null;
  fence(visit, signal);
  if (validStatus(value)) return value;
  if (!allowStatic || backendStatus)
    throw new Error("The saved views are temporarily unavailable.");
}
function pollReadiness(delay = 250) {
  const status = backendStatus,
    revision = saveRevision;
  const active = !leaving && status?.data_stale && !status.refresh_error && !document.hidden;
  const key = active && status.epoch && delay === 250 ? status.epoch + "." + status.version : "";
  if (key && watching === key + "/" + revision) return;
  clearTimeout(readyTimer);
  readiness?.abort();
  watching = "";
  if (!active) return;
  const later = () => (readyTimer = setTimeout(checkDataReady, delay));
  if (!key) return void later();
  watching = key + "/" + revision;
  const controller = (readiness = new AbortController());
  void waitForDataProgress(key, controller.signal).then((next) => {
    if (controller.signal.aborted) return;
    watching = "";
    if (validStatus(next) && observeDataStatus(next, true, revision)) return;
    later();
  });
}
/** Saves answer at commit. Keep the last complete views, visibly stale, until ready. */
export function observeDataStatus(status?: DataStatus, refresh = true, revision = saveRevision) {
  if (!status || leaving || revision !== saveRevision) return;
  if (retiredEpochs.has(status.epoch)) return;
  if (
    backendStatus &&
    backendStatus.epoch === status.epoch &&
    status.version < backendStatus.version
  )
    return;
  if (backendStatus && backendStatus.epoch !== status.epoch) retiredEpochs.add(backendStatus.epoch);
  backendStatus = status;
  const previous = dataStatus;
  dataStatus = {
    ...status,
    data_stale:
      status.data_stale ||
      saveRevision !== publishedSaveRevision ||
      (!!dashboard && publishedGeneration !== status.generation),
  };
  if (
    previous?.data_stale !== dataStatus.data_stale ||
    previous?.refresh_error !== status.refresh_error ||
    previous?.updating !== status.updating
  )
    notifyStatus();
  if (!statusReading) pollReadiness();
  if (refresh && !status.data_stale && dataStatus.data_stale) loadSavedViews(status);
  return true;
}
async function checkDataReady() {
  if (statusReading || leaving) return;
  statusReading = true;
  let failed = false;
  const visit = departure,
    revision = saveRevision;
  try {
    const next = await withDataDeadline((signal) => fetchDataStatus(signal, visit));
    observeDataStatus(next, true, revision);
  } catch {
    failed = true;
  } finally {
    statusReading = false;
    pollReadiness(failed ? 2000 : 250);
  }
}
if (typeof window !== "undefined") {
  window.addEventListener("pagehide", () => {
    leaving = true;
    departure++;
    pollReadiness();
  });
  window.addEventListener("pageshow", () => {
    leaving = false;
    if (dataStatus?.data_stale) void checkDataReady();
  });
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) pollReadiness();
    else if (dataStatus?.data_stale) void checkDataReady();
  });
}

let snapshotId = 0;
let fuelLoadedSnapshot: number | null = null;
let fuelLoadedGeneration: string | null | undefined;
let fuelInFlight: {
  snapshot: number;
  generation: string | null | undefined;
  promise: Promise<FuelData>;
} | null = null;

export const isFuelLogLoaded = () =>
  !hasExtension(dashboard?.meta?.ledger, "fuel") ||
  (fuelLoadedSnapshot === snapshotId && fuelLoadedGeneration === publishedGeneration);

export async function loadFuelLog(signal?: AbortSignal): Promise<FuelData> {
  if (!hasExtension(dashboard?.meta?.ledger, "fuel")) {
    fuel = emptyFuel();
    fuelLoadedSnapshot = snapshotId;
    fuelLoadedGeneration = publishedGeneration;
    return fuel;
  }
  if (fuelLoadedSnapshot === snapshotId && fuelLoadedGeneration === publishedGeneration) {
    return fuel;
  }
  signal?.throwIfAborted();
  const targetSnapshot = snapshotId;
  const generation = publishedGeneration;
  let shared = fuelInFlight;
  if (!shared || shared.snapshot !== targetSnapshot || shared.generation !== generation) {
    const promise = (async () => {
      const [loaded] = await Promise.all([
        fetchGzipJson<FuelData>("fuel-log", generation),
        import("./styles/fuel.css"),
      ]);
      if (targetSnapshot !== snapshotId || generation !== publishedGeneration) {
        return hasExtension(dashboard?.meta?.ledger, "fuel") && !leaving
          ? loadFuelLog()
          : emptyFuel();
      }
      fuel = loaded;
      fuelLoadedSnapshot = targetSnapshot;
      fuelLoadedGeneration = generation;
      notifyStatus();
      return loaded;
    })().finally(() => {
      if (fuelInFlight?.promise === promise) fuelInFlight = null;
    });
    shared = { snapshot: targetSnapshot, generation, promise };
    fuelInFlight = shared;
  }
  if (!signal) return shared.promise;
  return new Promise<FuelData>((resolve, reject) => {
    const abort = () => reject(signal.reason);
    if (signal.aborted) return abort();
    signal.addEventListener("abort", abort, { once: true });
    shared.promise.then(
      (value) => {
        signal.removeEventListener("abort", abort);
        resolve(value);
      },
      (error) => {
        signal.removeEventListener("abort", abort);
        reject(error);
      },
    );
  });
}

export function setData(next: { dashboard: DashboardData; review?: ReviewData; fuel?: FuelData }) {
  dashboard = unpackDashboard(next.dashboard);
  review = next.review ?? emptyReview();
  fuel = next.fuel ?? emptyFuel();
  snapshotId++;
  fuelLoadedSnapshot =
    next.fuel && (next.fuel.entries?.length || Object.keys(next.fuel.meta || {}).length)
      ? snapshotId
      : null;
  fuelLoadedGeneration = fuelLoadedSnapshot === snapshotId ? publishedGeneration : undefined;
  fuelInFlight = null;
  setCurrentAccounts(dashboard.meta?.accounts);
  setDateLocale(dashboard.meta?.ledger?.locale);
  setMoneySettings(dashboard.meta?.ledger, dashboard.meta?.currencyMinorUnits);
  version++;
  listeners.forEach((listener) => listener());
}

export async function fetchGzipJson<T>(
  name: string,
  generation: string | null | undefined = publishedGeneration,
  signal?: AbortSignal,
): Promise<T> {
  if (!signal)
    return withDataDeadline((readSignal) => fetchGzipJson<T>(name, generation, readSignal));
  const visit = departure;
  fence(visit, signal);
  const headers = name === "dashboard" ? { "X-Dashboard-Wire": "2" } : undefined;
  const response = await fetch(
    `${import.meta.env.BASE_URL}${generation ? `api/data/${generation}/` : "data/"}${name}.json.gz`,
    generation
      ? { keepalive: true, signal, ...(headers ? { headers } : {}) }
      : { cache: "no-store", keepalive: true, signal, ...(headers ? { headers } : {}) },
  );
  fence(visit, signal);
  if (!response.ok) throw new Error(`${name}: HTTP ${response.status}`);
  const buffer = await response.arrayBuffer();
  fence(visit, signal);
  const bytes = new Uint8Array(buffer);
  // Static servers send .gz as application/gzip; if the server sent Content-Encoding (br or gzip),
  // the browser already decoded the response to plain UTF-8 JSON and the gzip magic bytes are gone.
  const gzipped = bytes[0] === 0x1f && bytes[1] === 0x8b;
  // WebKit may back Blob.stream() with a document-bound blob URL. A refresh
  // finishing during navigation must decode bytes without that retired origin.
  const body = new ReadableStream<BufferSource>({
    start(controller) {
      controller.enqueue(bytes);
      controller.close();
    },
  });
  const text = await new Response(
    gzipped ? body.pipeThrough(new DecompressionStream("gzip")) : body,
  ).text();
  fence(visit, signal);
  return JSON.parse(text) as T;
}

const building = (status?: DataStatus | null) =>
  status?.data_stale && status.updating && !status.refresh_error;
function waitForInitialReady(signal: AbortSignal) {
  signal.throwIfAborted();
  return new Promise<void>((resolve, reject) => {
    const clean = () => {
      unsubscribe();
      window.removeEventListener("pageshow", check);
      signal.removeEventListener("abort", abort);
    };
    const abort = () => {
      clean();
      reject(signal.reason);
    };
    const check = () => {
      if (leaving || building(backendStatus)) return;
      clean();
      resolve();
    };
    const unsubscribe = subscribeData(check);
    window.addEventListener("pageshow", check);
    signal.addEventListener("abort", abort, { once: true });
    check();
  });
}

export async function loadData({
  signal,
  onRetry,
  status,
}: { signal?: AbortSignal; onRetry?: () => void; status?: DataStatus } = {}) {
  try {
    await withDataDeadline((readSignal) => readData(readSignal, status), signal);
  } catch (error) {
    if (!(error instanceof DataTimeout)) throw error;
    signal?.throwIfAborted();
    onRetry?.();
    await withDataDeadline(readData, signal);
  }
}

async function readData(signal: AbortSignal, known?: DataStatus) {
  for (;;) {
    const visit = departure,
      revision = saveRevision;
    try {
      fence(visit, signal);
      // oxlint-disable-next-line no-await-in-loop -- Initial loading waits for a complete generation.
      const status = known === backendStatus ? known : await fetchDataStatus(signal, visit, true);
      known = undefined;
      if (revision !== saveRevision) return;
      observeDataStatus(status, false);
      if (status?.data_stale && dashboard) return;
      if (building(status)) {
        await waitForInitialReady(signal);
        continue;
      }
      const generation = status?.generation;
      if (generation && generation === publishedGeneration && status === backendStatus) {
        publishedSaveRevision = revision;
        savedViewsNote = "";
        observeDataStatus(status, false);
        return;
      }
      // oxlint-disable-next-line no-await-in-loop -- Initial loading waits for a complete generation.
      const rawDashboard = await fetchGzipJson<DashboardData>("dashboard", generation, signal);
      fence(visit, signal);
      const loadedDashboard = unpackDashboard(rawDashboard);
      if (revision !== saveRevision) return;
      if (
        status &&
        backendStatus &&
        (backendStatus.generation !== generation ||
          (backendStatus.data_stale && (!!dashboard || building(backendStatus))))
      ) {
        if (dashboard) return;
        await waitForInitialReady(signal);
        continue;
      }
      publishedGeneration = generation;
      publishedSaveRevision = revision;
      savedViewsNote = "";
      if (backendStatus) dataStatus = { ...backendStatus };
      setData({ dashboard: loadedDashboard });
      return;
    } catch (error) {
      if (signal.aborted || (!leaving && visit === departure)) throw error;
      if (dashboard) return;
      await waitForInitialReady(signal);
    }
  }
}

// Publish only a complete snapshot. Keep the current dashboard usable if any fetch fails.
// One read runs at a time, so snapshots publish in the order they were read. A read
// begun before a write can hold the previous ledger, so every caller gets a snapshot
// whose read began after its call: callers during a read share one follow-up read.
let reading: Promise<void> | null = null,
  readingKey = "",
  following: Promise<void> | null = null;
export function reloadData(status?: DataStatus): Promise<void> {
  const key = status?.generation
    ? `${status.epoch}/${status.generation}/${saveRevision}/${departure}`
    : "";
  if (reading && key && readingKey === key) return reading;
  if (!reading) {
    readingKey = key;
    return (reading = loadData({ status }).finally(() => {
      reading = null;
    }));
  }
  following ??= reading
    .catch(() => undefined)
    .then(() => {
      following = null;
      return reading ?? reloadData(status);
    });
  return following;
}

export type SavedViews = { data_stale?: boolean; commit_id?: string; audit_id?: string };
export function refreshSavedViews(result?: SavedViews, note = "") {
  if (leaving) return;
  if ((result?.data_stale || result?.commit_id || result?.audit_id) && dataStatus) {
    saveRevision++;
    savedViewsNote = note;
    dataStatus = { ...dataStatus, data_stale: true, refresh_error: null };
    notifyStatus();
  }
  loadSavedViews();
}
function loadSavedViews(status?: DataStatus) {
  const visit = departure,
    revision = saveRevision,
    generation = publishedGeneration;
  void reloadData(status).catch(() => {
    if (
      leaving ||
      visit !== departure ||
      revision !== saveRevision ||
      generation !== publishedGeneration ||
      !dataStatus ||
      dataStatus.refresh_error
    )
      return;
    dataStatus = {
      ...dataStatus,
      data_stale: true,
      refresh_error: "The saved views could not load.",
    };
    notifyStatus();
  });
}
