import { lstatSync, readdirSync, readFileSync, writeFileSync } from "node:fs";
import path from "node:path";
import { brotliCompressSync, constants, gzipSync } from "node:zlib";

export const COMPRESSIBLE_EXTENSIONS = new Set([".js", ".css", ".html", ".svg", ".json"]);
export const MIN_COMPRESS_BYTES = 256;

/**
 * Emit `.br` (quality 11) and `.gz` (level 9) sidecars for a single build file
 * when it has a compressible extension, is at least 256 bytes, and compresses smaller.
 * @param {string} filePath
 */
export function precompressFile(filePath) {
  if (!COMPRESSIBLE_EXTENSIONS.has(path.extname(filePath).toLowerCase())) return null;
  const raw = readFileSync(filePath);
  if (raw.length < MIN_COMPRESS_BYTES) return null;
  const br = brotliCompressSync(raw, {
    params: {
      [constants.BROTLI_PARAM_QUALITY]: 11,
      [constants.BROTLI_PARAM_SIZE_HINT]: raw.length,
    },
  });
  const gz = gzipSync(raw, { level: 9 });
  const brWritten = br.length < raw.length;
  const gzWritten = gz.length < raw.length;
  if (brWritten) writeFileSync(`${filePath}.br`, br);
  if (gzWritten) writeFileSync(`${filePath}.gz`, gz);
  return {
    raw: raw.length,
    br: brWritten ? br.length : null,
    gz: gzWritten ? gz.length : null,
  };
}

/**
 * Recursively pre-compress build outputs under `rootDir`, skipping symlinks.
 * @param {string} rootDir
 */
export function precompressDirectory(rootDir) {
  const summary = { files: 0, brFiles: 0, gzFiles: 0, rawBytes: 0, brBytes: 0, gzBytes: 0 };
  /** @param {string} directory */
  function walk(directory) {
    for (const entry of readdirSync(directory, { withFileTypes: true })) {
      if (entry.isSymbolicLink()) continue;
      const fullPath = path.join(directory, entry.name);
      if (entry.isDirectory()) {
        walk(fullPath);
      } else if (entry.isFile()) {
        const result = precompressFile(fullPath);
        if (!result) continue;
        summary.files += 1;
        summary.rawBytes += result.raw;
        if (result.br !== null) {
          summary.brFiles += 1;
          summary.brBytes += result.br;
        }
        if (result.gz !== null) {
          summary.gzFiles += 1;
          summary.gzBytes += result.gz;
        }
      }
    }
  }
  walk(rootDir);
  return summary;
}

/**
 * Pre-compress either a single file or a directory tree, skipping symlinks.
 * @param {string} targetPath
 */
export function precompressPath(targetPath) {
  const stat = lstatSync(targetPath);
  if (stat.isSymbolicLink()) return null;
  if (stat.isDirectory()) return precompressDirectory(targetPath);
  if (stat.isFile()) return precompressFile(targetPath);
  return null;
}
