// upload-file: reads local files for an <input type="file"> on a page. The MCP server reads the file itself,
// after checking the path against an allow-list, and streams it to the extension in chunks small enough for
// the native host's 1 MB line limit and Firefox's 1 MB limit on native messages to the extension.
//
// Environment:
//   FIREFOX_CLAUDE_UPLOAD_ROOTS     directories files may come from, separated by ":" (";" on Windows).
//                                   Default: the user's home directory.
//   FIREFOX_CLAUDE_UPLOAD_MAX_BYTES total size of the files in one call. Default 10 MB.
// Below a root, no path component may start with "." (~/.ssh, ~/.config, ~/.bash_history, ...). On Windows, AppData
// (browser profiles, tokens) is refused the same way.

import * as crypto from "crypto";
import * as fs from "fs";
import * as os from "os";
import * as path from "path";

export const DEFAULT_MAX_BYTES = 10 * 1024 * 1024;
// The extension refuses staged uploads above this, whatever the env var says.
export const EXTENSION_HARD_CAP_BYTES = 64 * 1024 * 1024;
export const MAX_FILES = 20;
// Raw bytes per chunk. A multiple of 3, so each chunk's base64 has no padding and the pieces concatenate into
// valid base64. 576 KiB raw is 768 KiB of base64, which leaves room for the JSON envelope under 1 MB.
export const CHUNK_BYTES = 576 * 1024;

const MIME: Record<string, string> = {
  ".txt": "text/plain", ".md": "text/markdown", ".csv": "text/csv", ".tsv": "text/tab-separated-values",
  ".html": "text/html", ".htm": "text/html", ".css": "text/css", ".js": "text/javascript", ".mjs": "text/javascript",
  ".json": "application/json", ".xml": "application/xml", ".yaml": "application/yaml", ".yml": "application/yaml",
  ".pdf": "application/pdf", ".zip": "application/zip", ".gz": "application/gzip", ".tar": "application/x-tar",
  ".7z": "application/x-7z-compressed", ".rtf": "application/rtf",
  ".doc": "application/msword", ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  ".xls": "application/vnd.ms-excel", ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
  ".ppt": "application/vnd.ms-powerpoint", ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
  ".odt": "application/vnd.oasis.opendocument.text", ".ods": "application/vnd.oasis.opendocument.spreadsheet",
  ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp",
  ".svg": "image/svg+xml", ".bmp": "image/bmp", ".ico": "image/vnd.microsoft.icon", ".avif": "image/avif",
  ".tif": "image/tiff", ".tiff": "image/tiff",
  ".mp3": "audio/mpeg", ".wav": "audio/wav", ".ogg": "audio/ogg", ".flac": "audio/flac", ".m4a": "audio/mp4",
  ".mp4": "video/mp4", ".webm": "video/webm", ".mkv": "video/x-matroska", ".mov": "video/quicktime",
};

export function guessMime(name: string): string {
  return MIME[path.extname(name).toLowerCase()] ?? "application/octet-stream";
}

export function maxBytes(): number {
  const v = Number(process.env.FIREFOX_CLAUDE_UPLOAD_MAX_BYTES);
  return Number.isFinite(v) && v > 0 ? Math.floor(v) : DEFAULT_MAX_BYTES;
}

const IS_WINDOWS = process.platform === "win32";

// On Windows the native variant also expands 8.3 short names (APPDAT~1) and fixes the case, which the checks need.
function realPath(p: string): string {
  return IS_WINDOWS ? fs.realpathSync.native(p) : fs.realpathSync(p);
}

function isPrivateComponent(c: string): boolean {
  return c.startsWith(".") || (IS_WINDOWS && c.toLowerCase() === "appdata");
}

function allowedRoots(): string[] {
  const env = process.env.FIREFOX_CLAUDE_UPLOAD_ROOTS;
  const listed = env ? env.split(path.delimiter).map((s) => s.trim()).filter(Boolean) : [os.homedir()];
  const roots: string[] = [];
  for (const r of listed) {
    if (!path.isAbsolute(r)) continue; // a relative root would depend on the server's working directory
    try {
      roots.push(realPath(r));
    } catch {
      /* a root that does not exist allows nothing */
    }
  }
  return roots;
}

// Returns the resolved path, or throws with the reason the path is refused.
export function checkPath(p: string): string {
  if (!path.isAbsolute(p)) throw new Error(`Upload path must be absolute: ${p}`);
  let real: string;
  try {
    real = realPath(p);
  } catch {
    throw new Error(`No such file: ${p}`);
  }
  const roots = allowedRoots();
  for (const root of roots) {
    const rel = path.relative(root, real);
    if (!rel || rel.startsWith("..") || path.isAbsolute(rel)) continue;
    if (rel.split(path.sep).some(isPrivateComponent)) {
      throw new Error(
        `Refused: ${p} is inside a hidden (dot) directory or is a dot file` +
          `${IS_WINDOWS ? ", or is inside AppData" : ""}. Uploads from ~/.ssh, ~/.config and the like are not allowed.`
      );
    }
    return real;
  }
  throw new Error(
    `Refused: ${p} is outside the allowed upload folders (${roots.join(", ") || "none"}). ` +
      "The user can change them with FIREFOX_CLAUDE_UPLOAD_ROOTS in the MCP server's environment."
  );
}

export interface LoadedFile {
  name: string;
  type: string;
  data: Buffer;
}

// Checks and reads every path. The size is checked on the opened file descriptor, so what is read is what was checked.
export function loadFiles(paths: string[]): LoadedFile[] {
  if (paths.length === 0) throw new Error("Give at least one path");
  if (paths.length > MAX_FILES) throw new Error(`At most ${MAX_FILES} files per call`);
  const cap = maxBytes();
  const out: LoadedFile[] = [];
  let total = 0;
  for (const p of paths) {
    const real = checkPath(p);
    const fd = fs.openSync(real, "r");
    try {
      const st = fs.fstatSync(fd);
      if (!st.isFile()) throw new Error(`Not a regular file: ${p}`);
      total += st.size;
      if (total > cap) {
        throw new Error(
          `Refused: the files add up to more than ${cap} bytes (${p} is ${st.size} bytes). ` +
            "The user can raise the limit with FIREFOX_CLAUDE_UPLOAD_MAX_BYTES."
        );
      }
      const data = Buffer.alloc(st.size);
      let off = 0;
      while (off < st.size) {
        const n = fs.readSync(fd, data, off, st.size - off, off);
        if (n === 0) break;
        off += n;
      }
      const name = path.basename(p);
      out.push({ name, type: guessMime(name), data: data.subarray(0, off) });
    } finally {
      fs.closeSync(fd);
    }
  }
  return out;
}

export interface StagedFile {
  uploadId: string;
  name: string;
  type: string;
  size: number;
}

// Sends each file to the extension in chunks, one call at a time (the host drops a client whose unread
// input passes 1 MB), and returns the descriptors to pass to the upload-file command.
export async function stageFiles(
  call: (cmd: string, args: Record<string, unknown>) => Promise<unknown>,
  files: LoadedFile[]
): Promise<StagedFile[]> {
  const staged: StagedFile[] = [];
  for (const f of files) {
    const uploadId = crypto.randomUUID();
    const chunks = Math.max(1, Math.ceil(f.data.length / CHUNK_BYTES));
    for (let i = 0; i < chunks; i++) {
      const data = f.data.subarray(i * CHUNK_BYTES, (i + 1) * CHUNK_BYTES).toString("base64");
      await call("upload-chunk", { uploadId, seq: i, data, last: i === chunks - 1 });
    }
    staged.push({ uploadId, name: f.name, type: f.type, size: f.data.length });
  }
  return staged;
}
