// Staging area for upload-file. The MCP server sends each file as a series of "upload-chunk" commands (a native
// message to the extension is limited to 1 MB), then one "upload-file" command that names the staged uploads.
// Staged data lives only in this background page's memory, is bounded in size and count, and expires.

const TTL_MS = 2 * 60 * 1000;
const MAX_UPLOADS = 40;
const MAX_TOTAL_BYTES = 64 * 1024 * 1024; // whatever FIREFOX_CLAUDE_UPLOAD_MAX_BYTES says on the server side
const MAX_CHUNK_CHARS = 1024 * 1024;

interface Staged {
  parts: Uint8Array[];
  bytes: number;
  done: boolean;
  createdAt: number;
}

const staged = new Map<string, Staged>();

function stagedBytes(): number {
  let n = 0;
  for (const s of staged.values()) n += s.bytes;
  return n;
}

function prune() {
  const cutoff = Date.now() - TTL_MS;
  for (const [id, s] of staged) if (s.createdAt < cutoff) staged.delete(id);
}

function decodeBase64(b64: string): Uint8Array {
  const bin = atob(b64);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

export function stageChunk(args: Record<string, any>): { received: number } {
  prune();
  const id = args.uploadId;
  if (typeof id !== "string" || !/^[0-9a-f-]{8,64}$/i.test(id)) throw new Error("Bad upload id");
  if (typeof args.data !== "string" || args.data.length > MAX_CHUNK_CHARS) throw new Error("Bad upload chunk");
  const seq = Number(args.seq);
  let s = staged.get(id);
  if (!s) {
    if (seq !== 0) throw new Error("Upload chunk out of order (the upload expired?)");
    if (staged.size >= MAX_UPLOADS) throw new Error("Too many uploads in progress");
    s = { parts: [], bytes: 0, done: false, createdAt: Date.now() };
    staged.set(id, s);
  }
  if (s.done || seq !== s.parts.length) {
    staged.delete(id);
    throw new Error("Upload chunk out of order");
  }
  let bytes: Uint8Array;
  try {
    bytes = decodeBase64(args.data);
  } catch {
    staged.delete(id);
    throw new Error("Upload chunk is not valid base64");
  }
  if (stagedBytes() + bytes.length > MAX_TOTAL_BYTES) {
    staged.delete(id);
    throw new Error(`Uploads are limited to ${MAX_TOTAL_BYTES / (1024 * 1024)} MB in the extension`);
  }
  s.parts.push(bytes);
  s.bytes += bytes.length;
  if (args.last) s.done = true;
  return { received: s.bytes };
}

export interface UploadFile {
  name: string;
  type: string;
  data: Uint8Array;
}

function cleanName(v: unknown): string {
  // Only a base name: the page must not learn local folder names.
  const name = String(v ?? "").split(/[\\/]/).pop()!.replace(/[\u0000-\u001f]/g, "").slice(0, 255);
  return name || "file";
}

function cleanType(v: unknown): string {
  const t = String(v ?? "");
  return /^[\w.+-]+\/[\w.+-]+$/.test(t) ? t : "application/octet-stream";
}

// Removes the named uploads from the staging area and returns them assembled. Throws if one is missing or incomplete.
export function takeFiles(list: unknown): UploadFile[] {
  prune();
  if (!Array.isArray(list) || list.length === 0) throw new Error("No files given");
  try {
    return list.map((f: any) => {
      const s = staged.get(String(f?.uploadId));
      if (!s || !s.done) throw new Error("The file data did not arrive completely (the upload expired?); try again");
      if (s.bytes !== Number(f.size)) throw new Error("The file data arrived with the wrong size; try again");
      const data = new Uint8Array(s.bytes);
      let off = 0;
      for (const p of s.parts) {
        data.set(p, off);
        off += p.length;
      }
      return { name: cleanName(f.name), type: cleanType(f.type), data };
    });
  } finally {
    discardFiles(list);
  }
}

export function discardFiles(list: unknown) {
  if (Array.isArray(list)) for (const f of list) staged.delete(String((f as any)?.uploadId));
}

// For the audit log: names and sizes only, never the content.
export function describeUpload(args: Record<string, any>): string {
  const list = Array.isArray(args.files) ? args.files : [];
  return list.map((f: any) => `${cleanName(f?.name)} (${Number(f?.size) || 0} bytes)`).join(", ");
}
