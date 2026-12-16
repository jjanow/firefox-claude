import type { BridgeRequest, BridgeResponse, HostStatusMessage } from "@browser-control-mcp/common";
import { NATIVE_HOST_NAME } from "@browser-control-mcp/common";

const MIN_BACKOFF_MS = 2_000;
const MAX_BACKOFF_MS = 60_000;

export interface BridgeStatus {
  connected: boolean;
  socketPath?: string;
  error?: string;
}

// Keeps a native messaging port to the host open. Firefox starts the host process for us and
// kills it when the port closes, so the host never outlives the browser.
export class NativeClient {
  private port: browser.runtime.Port | null = null;
  private backoff = MIN_BACKOFF_MS;
  private handler: ((req: BridgeRequest) => Promise<unknown>) | null = null;
  status: BridgeStatus = { connected: false };

  onRequest(handler: (req: BridgeRequest) => Promise<unknown>) {
    this.handler = handler;
  }

  connect() {
    let port: browser.runtime.Port;
    try {
      port = browser.runtime.connectNative(NATIVE_HOST_NAME);
    } catch (e) {
      this.status = { connected: false, error: String(e) };
      this.scheduleReconnect();
      return;
    }
    this.port = port;
    port.onMessage.addListener((msg: unknown) => this.onMessage(msg as BridgeRequest | HostStatusMessage));
    port.onDisconnect.addListener((p) => {
      const err = (p as any).error?.message;
      this.port = null;
      this.status = {
        connected: false,
        error: err ? `Native host: ${err}` : this.status.error ?? "Native host exited",
      };
      this.scheduleReconnect();
    });
  }

  private scheduleReconnect() {
    setTimeout(() => this.connect(), this.backoff);
    this.backoff = Math.min(this.backoff * 2, MAX_BACKOFF_MS);
  }

  private async onMessage(msg: BridgeRequest | HostStatusMessage) {
    if ((msg as HostStatusMessage).type === "host-status") {
      const s = msg as HostStatusMessage;
      this.status = s.error ? { connected: false, error: s.error } : { connected: true, socketPath: s.socketPath };
      if (!s.error) this.backoff = MIN_BACKOFF_MS;
      return;
    }
    const req = msg as BridgeRequest;
    if (typeof req?.id !== "string" || typeof req?.cmd !== "string" || !this.handler) return;
    let res: BridgeResponse;
    try {
      res = { id: req.id, ok: true, result: await this.handler(req) };
    } catch (e) {
      res = { id: req.id, ok: false, error: e instanceof Error ? e.message : String(e) };
    }
    try {
      this.port?.postMessage(res);
    } catch (e) {
      console.error("Failed to post response", e);
    }
  }
}
