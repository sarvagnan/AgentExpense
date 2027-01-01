import zoneNames from "../server/zone_aliases.json";
import { deviceZone } from "./date-time";

/** A zone's current name; some browsers still use the older ones (Asia/Calcutta). */
const currentName = (zone: string) => (zoneNames.aliases as Record<string, string>)[zone] ?? zone;

export const deviceHomeZone = () => currentName(deviceZone());

/** The zones to choose from, always with the one in use. */
export const homeZones = (current: string | null) =>
  [
    ...new Set([
      ...Intl.supportedValuesOf("timeZone").map(currentName),
      deviceHomeZone(),
      ...(current ? [current] : []),
    ]),
  ].sort();

export const zoneLabel = (zone: string) => zone.replaceAll("_", " ");
