// Wire protocol shared by the extension, the native messaging host and the MCP server.
//
//   MCP server  --(unix socket, newline-delimited JSON)-->  native host  --(native messaging)-->  extension
//
// The native host only relays: it rewrites request ids so several MCP servers (one per Claude
// session) can share one browser, and routes each response back to the session that asked.

export const NATIVE_HOST_NAME = "firefox_claude";
export const EXTENSION_ID = "firefox-claude@local";

export interface BridgeRequest {
  id: string;
  cmd: string;
  args: Record<string, unknown>;
}

export type BridgeResponse =
  | { id: string; ok: true; result: unknown }
  | { id: string; ok: false; error: string };

// Messages the host sends to the extension that are not responses to a request.
export interface HostStatusMessage {
  type: "host-status";
  socketPath?: string;
  error?: string;
}

export interface BrowserTab {
  id?: number;
  windowId?: number;
  url?: string;
  title?: string;
  active?: boolean;
  lastAccessed?: number;
}

export interface BrowserHistoryItem {
  url?: string;
  title?: string;
  lastVisitTime?: number;
}

export interface TabContent {
  tabId: number;
  fullText: string;
  isTruncated: boolean;
  totalLength: number;
  links: { url: string; text: string }[];
  // Something to tell about how it was read (a PDF's page count and range)
  note?: string;
}

export interface Screenshot {
  tabId: number;
  // Base64-encoded image, without the data-URL prefix
  imageData: string;
  mimeType: string;
}

// Result of an action on a page element (click, type, ...).
export interface ActionResult {
  ok: true;
  detail?: string;
  url: string;
  title: string;
}
