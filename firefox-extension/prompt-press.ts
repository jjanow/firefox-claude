// Background half of click-password-manager-prompt: one press at a time, through the phases start, arm, confirm
// (twice) and end. The MCP server runs the phases and the program that moves the mouse; this side decides whether
// the prompt is real, in front and under the pointer. Every phase but "end" has passed checkPageAccess first.
import { addAuditLogEntry, COMMAND_TO_TOOL_ID } from "./extension-config";
import type { ActionResult } from "@browser-control-mcp/common";

const COMMAND = "press-password-prompt";
const LIFETIME_MS = 45_000;
const PAUSE_MS = 5_000; // between two presses, so a prompt that comes back cannot be pressed in a loop

export type Driver = (tab: browser.tabs.Tab, args: { phase: string; tabId: number }) => Promise<any>;

interface Session {
  token: string;
  marker: string;
  tabId: number;
  windowId: number;
  url: string;
  frame: string;
  confirmed: boolean;
  timer: ReturnType<typeof setTimeout>;
}

const withoutHash = (url: string) => url.split("#")[0];

export class PromptPress {
  private session: Session | null = null;
  private lastPress = 0;

  constructor() {
    // A mark left in a window title when the add-on was reloaded in the middle of a press.
    browser.windows.getAll().then((all) => {
      for (const w of all) if (/^\[fc-[0-9a-f]{16}\] /.test(w.title ?? "")) browser.windows.update(w.id!, { titlePreface: "" });
    }).catch(() => {});
  }

  async step(tab: browser.tabs.Tab, args: Record<string, any>, driver: Driver): Promise<unknown> {
    if (args.phase === "start") return this.start(tab, driver);
    const s = this.session;
    if (!s || s.token !== args.token || s.tabId !== tab.id) throw new Error("This press has ended.");
    if (args.phase !== "arm" && args.phase !== "confirm") throw new Error("Unknown phase");
    if (args.phase === "confirm") return this.confirm(tab, s, driver);
    const found = await driver(tab, { phase: "arm", tabId: s.tabId });
    await this.checkFront(s, found);
    return { from: found.from, to: found.to, view: found.view };
  }

  private async start(tab: browser.tabs.Tab, driver: Driver) {
    if (this.session) throw new Error("Another press of a sign-in prompt is still running.");
    if (Date.now() - this.lastPress < PAUSE_MS) throw new Error("A sign-in prompt was pressed a moment ago. Look at the page first.");
    const hex = Array.from(crypto.getRandomValues(new Uint8Array(8)), (b) => b.toString(16).padStart(2, "0")).join("");
    const s: Session = {
      token: crypto.randomUUID(),
      marker: `fc-${hex}`,
      tabId: tab.id!,
      windowId: tab.windowId!,
      url: tab.url ?? "",
      frame: "",
      confirmed: false,
      timer: setTimeout(() => {
        if (s.confirmed) this.lastPress = Date.now(); // never heard how it ended, so it may have been pressed
        this.clear(s);
      }, LIFETIME_MS),
    };
    this.session = s;
    try {
      // Background tabs draw and time things loosely, so the tab comes to the front before the prompt is measured.
      await browser.tabs.update(s.tabId, { active: true });
      const found = await driver(tab, { phase: "start", tabId: s.tabId });
      s.frame = withoutHash(String(found.url));
      await this.checkFrame(s, found);
      // The mark tells the desktop side which Firefox window this is; page titles could be made to look alike.
      await browser.windows.update(s.windowId, { focused: true, titlePreface: `[${s.marker}] ` });
      return { token: s.token, marker: s.marker };
    } catch (e) {
      await this.clear(s);
      throw e;
    }
  }

  private async confirm(tab: browser.tabs.Tab, s: Session, driver: Driver) {
    await this.checkFront(s);
    const found = await driver(tab, { phase: "confirm", tabId: s.tabId });
    await this.checkFrame(s, found);
    s.confirmed = true;
    return {};
  }

  // The prompt's frame really shows the page its address names: a made-up add-on address leaves an error page.
  private async checkFrame(s: Session, found: { frameId: number; url: string }) {
    const frames = await browser.webNavigation.getAllFrames({ tabId: s.tabId });
    const f = frames.find((x) => x.frameId === found.frameId);
    if (!f || f.parentFrameId !== 0 || (f as any).errorOccurred || withoutHash(f.url) !== s.frame || withoutHash(String(found.url)) !== s.frame) {
      throw new Error("The sign-in prompt on this page is not the password manager's own (its frame did not load).");
    }
  }

  private async checkFront(s: Session, found?: { frameId: number; url: string }) {
    if (found) await this.checkFrame(s, found);
    const [tab, win] = await Promise.all([browser.tabs.get(s.tabId), browser.windows.get(s.windowId)]);
    if (tab.url !== s.url || tab.windowId !== s.windowId) throw new Error("The tab navigated or moved.");
    if (!tab.active || !win.focused) throw new Error("The tab is not in front.");
  }

  async end(args: Record<string, any>, driver: Driver): Promise<ActionResult> {
    const s = this.session;
    if (!s || s.token !== args.token) throw new Error("This press has ended.");
    const outcome = String(args.outcome ?? "").slice(0, 300);
    const pressed = outcome.startsWith("pressed");
    if (pressed || outcome.startsWith("The press failed")) this.lastPress = Date.now();
    try {
      await addAuditLogEntry({ toolId: COMMAND_TO_TOOL_ID[COMMAND], command: COMMAND, timestamp: Date.now(), url: s.url, detail: outcome });
      if (pressed) await new Promise((r) => setTimeout(r, 700));
      const tab = await browser.tabs.get(s.tabId);
      let after: { strayed?: boolean; shown?: boolean } | undefined;
      if (tab.url === s.url) after = await driver(tab, { phase: "end", tabId: s.tabId }).catch(() => undefined);
      if (pressed && after?.strayed) throw new Error("The press landed on the page, not on the sign-in prompt. Look at the page before going on.");
      const detail = !pressed
        ? "Dry run: every check passed and the pointer is on the sign-in prompt; nothing was pressed."
        : "Pressed the password manager's sign-in prompt. " +
          (!after ? "The page has navigated since." : after.shown ? "The prompt is still showing (it may be signing in, or waiting for the user to unlock it)." : "The prompt has closed.") +
          " Whether the sign-in worked shows on the page.";
      return { ok: true, detail, url: tab.url ?? "", title: tab.title ?? "" };
    } finally {
      await this.clear(s);
    }
  }

  private async clear(s: Session) {
    clearTimeout(s.timer);
    if (this.session !== s) return;
    this.session = null;
    await browser.windows.update(s.windowId, { titlePreface: "" }).catch(() => {});
  }
}
