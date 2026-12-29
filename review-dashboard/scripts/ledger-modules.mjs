// Used by the browser views. The Rust core reads the same settings for its files. No optional-file inference.
export function moduleSettings(manifest) {
  return manifest?.modules ?? {};
}
/** Whether ledger.json lists an extension; fuel's screens switch on with the fuel extension. */
export function hasExtension(manifest, name) {
  return Object.hasOwn(manifest?.extensions || {}, name);
}
