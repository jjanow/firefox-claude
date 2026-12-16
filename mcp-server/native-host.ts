// Native messaging host. Firefox starts this process when the extension calls
// runtime.connectNative(), and it lives exactly as long as that connection.
//
// stdin/stdout carry the native messaging framing (32-bit length + UTF-8 JSON) to the extension.
// A unix socket in a private directory accepts the MCP servers, one per Claude session.
//
// Nothing listens on the network, and the only browser that can reach this host is the one
// whose extension id is in the host manifest's allowed_extensions.

import * as fs from "fs";
import * as net from "net";
import * as crypto from "crypto";
import type { BridgeRequest, BridgeResponse, HostStatusMessage } from "@browser-control-mcp/common";
import { ensurePrivateDir, IS_WINDOWS, socketPath } from "./socket-path";

const MAX_CLIENT_LINE = 1024 * 1024; // requests are small; refuse anything absurd
const MAX_PENDING_PER_CLIENT = 64;

function log(...args: unknown[]) {
  // stderr ends up in the Browser Console; never write logs to stdout (that is the extension channel).
  console.error("[firefox-claude host]", ...args);
}

// ---- native messaging (stdout/stdin) ----

function sendToExtension(message: unknown) {
  const json = Buffer.from(JSON.stringify(message), "utf8");
  const header = Buffer.alloc(4);
  header.writeUInt32LE(json.length, 0);
  process.stdout.write(Buffer.concat([header, json]));
}

let inBuf = Buffer.alloc(0);
process.stdin.on("data", (chunk: Buffer) => {
  inBuf = Buffer.concat([inBuf, chunk]);
  while (inBuf.length >= 4) {
    const len = inBuf.readUInt32LE(0);
    if (inBuf.length < 4 + len) break;
    const body = inBuf.subarray(4, 4 + len).toString("utf8");
    inBuf = inBuf.subarray(4 + len);
    try {
      handleExtensionMessage(JSON.parse(body));
    } catch (e) {
      log("bad message from extension:", e);
    }
  }
});
process.stdin.on("end", shutdown);
process.stdin.on("close", shutdown);

// ---- request routing ----

interface Pending {
  client: net.Socket;
  clientId: string;
  createdAt: number;
}
const pending = new Map<string, Pending>();
// The MCP server gives up long before this; drop entries the extension never answered so a
// long-lived session cannot fill its in-flight quota with dead requests.
const PENDING_TTL_MS = 6 * 60 * 1000;
setInterval(() => {
  const cutoff = Date.now() - PENDING_TTL_MS;
  for (const [id, p] of pending) if (p.createdAt < cutoff) pending.delete(id);
}, 30_000).unref();

function handleExtensionMessage(msg: BridgeResponse) {
  if (!msg || typeof msg.id !== "string") return;
  const p = pending.get(msg.id);
  if (!p) return; // timed out or client gone
  pending.delete(msg.id);
  if (!p.client.destroyed) {
    p.client.write(JSON.stringify({ ...msg, id: p.clientId }) + "\n");
  }
}

function handleClient(client: net.Socket) {
  let buf = "";
  client.setEncoding("utf8");
  client.on("data", (chunk: string) => {
    buf += chunk;
    if (buf.length > MAX_CLIENT_LINE) {
      log("client sent an oversized request; dropping it");
      client.destroy();
      return;
    }
    let nl: number;
    while ((nl = buf.indexOf("\n")) >= 0) {
      const line = buf.slice(0, nl);
      buf = buf.slice(nl + 1);
      if (!line.trim()) continue;
      let req: BridgeRequest;
      try {
        req = JSON.parse(line);
      } catch {
        continue;
      }
      if (typeof req?.id !== "string" || typeof req?.cmd !== "string") continue;
      let mine = 0;
      for (const p of pending.values()) if (p.client === client) mine++;
      if (mine >= MAX_PENDING_PER_CLIENT) {
        client.write(JSON.stringify({ id: req.id, ok: false, error: "Too many requests in flight" }) + "\n");
        continue;
      }
      const hostId = crypto.randomUUID();
      pending.set(hostId, { client, clientId: req.id, createdAt: Date.now() });
      sendToExtension({ id: hostId, cmd: req.cmd, args: req.args ?? {} });
    }
  });
  const forget = () => {
    for (const [id, p] of pending) if (p.client === client) pending.delete(id);
  };
  client.on("close", forget);
  client.on("error", forget);
}

// ---- socket ownership ----

const sockPath = socketPath();
let server: net.Server | null = null;
let ownsSocket = false;

function isLive(p: string): Promise<boolean> {
  return new Promise((resolve) => {
    const s = net.connect(p);
    s.once("connect", () => {
      s.destroy();
      resolve(true);
    });
    s.once("error", () => resolve(false));
  });
}

async function start() {
  ensurePrivateDir(sockPath);
  if (await isLive(sockPath)) {
    // Another Firefox profile already serves Claude. Tell this extension instance and exit;
    // it backs off and retries, so it takes over once the other profile closes.
    const status: HostStatusMessage = {
      type: "host-status",
      error: "Another Firefox profile is already connected to Claude.",
    };
    sendToExtension(status);
    setTimeout(() => process.exit(0), 100);
    return;
  }
  // A unix socket file can outlive a crashed host; a Windows pipe disappears with its owner.
  if (!IS_WINDOWS && fs.existsSync(sockPath)) fs.unlinkSync(sockPath);
  const oldUmask = IS_WINDOWS ? 0 : process.umask(0o177);
  server = net.createServer(handleClient);
  server.listen(sockPath, () => {
    if (!IS_WINDOWS) {
      process.umask(oldUmask);
      fs.chmodSync(sockPath, 0o600);
    }
    ownsSocket = true;
    const status: HostStatusMessage = { type: "host-status", socketPath: sockPath };
    sendToExtension(status);
    log("listening on", sockPath);
  });
  server.on("error", (e) => {
    log("socket error:", e);
    shutdown();
  });
}

let shuttingDown = false;
function shutdown() {
  if (shuttingDown) return;
  shuttingDown = true;
  try {
    server?.close();
    if (ownsSocket && !IS_WINDOWS) fs.unlinkSync(sockPath);
  } catch {
    /* already gone */
  }
  process.exit(0);
}
process.on("SIGTERM", shutdown);
process.on("SIGINT", shutdown);

start().catch((e) => {
  log("failed to start:", e);
  sendToExtension({ type: "host-status", error: String(e) } satisfies HostStatusMessage);
  setTimeout(() => process.exit(1), 100);
});
