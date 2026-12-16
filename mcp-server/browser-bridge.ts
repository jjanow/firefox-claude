import * as net from "net";
import * as crypto from "crypto";
import type { BridgeResponse } from "@browser-control-mcp/common";
import { socketPath } from "./socket-path";

const DEFAULT_TIMEOUT_MS = 15_000;
const MAX_RESPONSE_LINE = 64 * 1024 * 1024; // screenshots can be large

interface Waiter {
  resolve: (v: unknown) => void;
  reject: (e: Error) => void;
  timer: NodeJS.Timeout;
}

// Client side of the native host's unix socket. Connects lazily and reconnects on the next
// call after Firefox restarts, so the MCP server can start before the browser does.
export class BrowserBridge {
  private sock: net.Socket | null = null;
  private connecting: Promise<net.Socket> | null = null;
  private buf = "";
  private waiters = new Map<string, Waiter>();

  async call<T = unknown>(cmd: string, args: Record<string, unknown> = {}, timeoutMs = DEFAULT_TIMEOUT_MS): Promise<T> {
    const sock = await this.connect();
    const id = crypto.randomUUID();
    return new Promise<T>((resolve, reject) => {
      const timer = setTimeout(() => {
        this.waiters.delete(id);
        reject(new Error(`Firefox did not answer '${cmd}' within ${Math.round(timeoutMs / 1000)}s`));
      }, timeoutMs);
      this.waiters.set(id, { resolve: resolve as (v: unknown) => void, reject, timer });
      sock.write(JSON.stringify({ id, cmd, args }) + "\n");
    });
  }

  private connect(): Promise<net.Socket> {
    if (this.sock && !this.sock.destroyed) return Promise.resolve(this.sock);
    if (this.connecting) return this.connecting;
    const p = socketPath();
    this.connecting = new Promise<net.Socket>((resolve, reject) => {
      const s = net.connect(p);
      s.setEncoding("utf8");
      s.once("connect", () => {
        this.sock = s;
        this.connecting = null;
        resolve(s);
      });
      s.once("error", (e: NodeJS.ErrnoException) => {
        this.connecting = null;
        if (e.code === "ENOENT" || e.code === "ECONNREFUSED") {
          reject(
            new Error(
              "Firefox is not connected. Make sure Firefox is running with the Firefox Claude extension enabled " +
                "(the extension starts the bridge automatically)."
            )
          );
        } else {
          reject(e);
        }
      });
      s.on("data", (chunk: string) => this.onData(chunk));
      s.on("close", () => {
        if (this.sock === s) this.sock = null;
        this.buf = "";
        for (const [id, w] of this.waiters) {
          clearTimeout(w.timer);
          w.reject(new Error("Lost the connection to Firefox (was the browser closed?)"));
          this.waiters.delete(id);
        }
      });
    });
    return this.connecting;
  }

  private onData(chunk: string) {
    this.buf += chunk;
    if (this.buf.length > MAX_RESPONSE_LINE) {
      this.sock?.destroy();
      return;
    }
    let nl: number;
    while ((nl = this.buf.indexOf("\n")) >= 0) {
      const line = this.buf.slice(0, nl);
      this.buf = this.buf.slice(nl + 1);
      let msg: BridgeResponse;
      try {
        msg = JSON.parse(line);
      } catch {
        continue;
      }
      const w = this.waiters.get(msg?.id);
      if (!w) continue;
      this.waiters.delete(msg.id);
      clearTimeout(w.timer);
      if (msg.ok) w.resolve(msg.result);
      else w.reject(new Error(msg.error));
    }
  }

  close() {
    this.sock?.destroy();
  }
}
