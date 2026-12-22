import { spawn } from "child_process";
import * as path from "path";
import * as readline from "readline";
import type { ActionResult } from "@browser-control-mcp/common";
import type { BrowserBridge } from "./browser-bridge";

// click-password-manager-prompt: the extension finds and watches the prompt, a small helper program
// (press-prompt.py) asks the desktop about windows and does the one real click. Neither trusts the other alone:
// see SECURITY-REVIEW.md. Nothing the caller passes reaches either, except the tab id.

const HELPER = process.env.FIREFOX_CLAUDE_PROMPT_HELPER; // tests only: another program in place of press-prompt.py
const DRY_RUN = process.env.FIREFOX_CLAUDE_PROMPT_DRY_RUN === "1"; // everything except the press itself
const STEP_TIMEOUT_MS = 8_000;

interface Spot {
  from: [number, number];
  to: [number, number];
  view: { x: number; y: number; dpr: number };
}

class Helper {
  private child = spawn("python3", ["-I", HELPER || path.join(__dirname, "..", "press-prompt.py")], {
    stdio: ["pipe", "pipe", "ignore"],
  });
  private waiting: ((line: string | null) => void) | null = null;
  private ended = false;

  constructor() {
    readline.createInterface({ input: this.child.stdout }).on("line", (l) => this.answer(l));
    this.child.on("error", () => this.end());
    this.child.on("close", () => this.end());
    this.child.stdin.on("error", () => this.end());
  }

  private answer(line: string | null) {
    const w = this.waiting;
    this.waiting = null;
    w?.(line);
  }

  private end() {
    this.ended = true;
    this.answer(null);
  }

  async step(op: string, args: Record<string, unknown> = {}): Promise<void> {
    if (this.ended) throw new Error("the helper program (python3) is not running");
    const line = await new Promise<string | null>((resolve) => {
      const timer = setTimeout(() => this.child.kill("SIGKILL"), STEP_TIMEOUT_MS); // ends in "close" -> null
      this.waiting = (l) => {
        clearTimeout(timer);
        resolve(l);
      };
      this.child.stdin.write(JSON.stringify({ op, ...args }) + "\n");
    });
    if (line === null) throw new Error(`the helper program gave no answer to "${op}"`);
    const r = JSON.parse(line) as { ok?: boolean; error?: string };
    if (r.ok !== true) throw new Error(r.error ?? `the helper program refused "${op}"`);
  }

  close() {
    this.child.stdin.end(); // it removes its virtual mouse and exits
  }
}

export async function pressPrompt(bridge: BrowserBridge, tabId: number): Promise<ActionResult> {
  if (process.platform !== "linux") throw new Error("Not supported here: this tool needs Linux with KDE Plasma on Wayland.");
  const phase = <T>(name: string, more: Record<string, unknown> = {}) =>
    bridge.call<T>("press-password-prompt", { tabId, phase: name, ...more });

  const { token, marker } = await phase<{ token: string; marker: string }>("start");
  let helper: Helper | undefined;
  let pressing = false;
  const end = (outcome: string) => phase<ActionResult>("end", { token, outcome: outcome + (HELPER ? " (test helper)" : "") });
  try {
    helper = new Helper();
    await helper.step("prepare", { marker });
    const spot = await phase<Spot>("arm", { token });
    await helper.step("move", { from: spot.from, to: spot.to, view: spot.view });
    await phase("confirm", { token });
    await helper.step("check");
    // "check" made the pointer arrive a second time; the extension must see that too, last of all. The helper refuses
    // to press if this takes long.
    await phase("confirm", { token });
    if (!DRY_RUN) {
      pressing = true;
      await helper.step("press");
    }
  } catch (e) {
    const why = e instanceof Error ? e.message : String(e);
    const said = pressing ? `The press failed midway, so it may have gone through: ${why}` : `Nothing was pressed: ${why}`;
    await end(said).catch(() => {});
    throw new Error(said);
  } finally {
    helper?.close();
  }
  return end(DRY_RUN ? "dry run" : "pressed");
}
