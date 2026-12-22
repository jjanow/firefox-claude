// In-page half of click-password-manager-prompt, part of the driver content script: finds the password manager's
// sign-in prompt and proves that the real mouse pointer is on it. It only measures; what the prompt shows is
// inside another add-on's frame and stays unreadable.

// The prompt: this element (a page can create one too), whose closed shadow root holds one iframe showing that
// add-on's own page.
const HOST = "com-1password-uso";
const FRAME_PATH = "/inline/universal-sign-on/universal-sign-on.html";
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

// Its sign-in button is a 64 px high row, 16 px from the edge the prompt hangs on, across the prompt's width (the
// close button is at the right end). Taller than MAX_HEIGHT means the user opened its list of logins.
const BUTTON_FROM_EDGE = 48;
const MIN_WIDTH = 280;
const MAX_WIDTH = 440;
const MIN_HEIGHT = 90;
const MAX_HEIGHT = 180;
const BESIDE = 14; // the pointer first goes this far outside the prompt, so its arrival is a fresh event
const AIM_TOLERANCE = 2;
const STILL_MS = 600;
const FIND_TIMEOUT_MS = 2_500;
const ARRIVE_TIMEOUT_MS = 1_500;

interface Prompt {
  frame: HTMLIFrameElement;
  frameId: number;
  url: string;
  to: [number, number];
  from: [number, number];
  place: string; // everything that must stay the same until the press
}

class NotReal extends Error {}

let armed: { prompt: Prompt; arrived: MouseEvent | null; strayed: boolean; stop: () => void } | null = null;

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

function findPrompt(tabId: number): Prompt {
  const hosts = document.getElementsByTagName(HOST);
  if (!hosts.length) throw new Error("The password manager shows no sign-in prompt on this page.");
  if (hosts.length > 1) throw new Error("There is more than one sign-in prompt on this page.");
  const host = hosts[0];
  const root = (host as any).openOrClosedShadowRoot as ShadowRoot | null;
  const frames = root?.querySelectorAll("iframe");
  const notReal = (why: string) => new NotReal(`The sign-in prompt on this page is not the password manager's own (${why}).`);
  if (!root || root.mode !== "closed" || frames?.length !== 1) throw notReal("different structure");
  const frame = frames[0];
  let u: URL;
  try {
    u = new URL(frame.src);
  } catch {
    throw notReal("no frame address");
  }
  if (u.protocol !== "moz-extension:" || !UUID.test(u.host) || u.pathname !== FRAME_PATH) throw notReal("not an add-on's frame");
  if (u.searchParams.get("tabId") !== String(tabId)) throw notReal("made for another tab");
  const edge = u.searchParams.get("position");
  if (edge !== "top" && edge !== "bottom") throw notReal("unknown position");

  const r = frame.getBoundingClientRect();
  if (r.height > MAX_HEIGHT) throw new Error("The sign-in prompt's list of logins is open. Close it, or let the user pick.");
  if (r.width < MIN_WIDTH || r.width > MAX_WIDTH || r.height < MIN_HEIGHT) throw new Error("The sign-in prompt does not have its usual size.");
  if ((window.visualViewport?.scale ?? 1) !== 1) throw new Error("The page is pinch-zoomed.");
  if (!(frame as any).checkVisibility({ opacityProperty: true, visibilityProperty: true })) throw new Error("The sign-in prompt is not visible.");
  const x = Math.round(r.left + r.width / 2);
  const y = Math.round(edge === "top" ? r.top + BUTTON_FROM_EDGE : r.bottom - BUTTON_FROM_EDGE);
  const beside = Math.round(edge === "top" ? r.bottom + BESIDE : r.top - BESIDE);
  if (beside < 1 || beside > window.innerHeight - 2) throw new Error("The window is too small.");
  for (const [dx, dy] of [[0, 0], [-20, -12], [20, -12], [-20, 12], [20, 12]]) {
    if (document.elementFromPoint(x + dx, y + dy) !== host || root.elementFromPoint(x + dx, y + dy) !== frame) {
      throw new Error("Something on the page covers the sign-in prompt.");
    }
  }
  const frameId = (browser.runtime as any).getFrameId(frame) as number;
  const place = [frameId, frame.src.split("#")[0], r.left, r.top, r.width, r.height, window.devicePixelRatio, window.innerWidth, window.innerHeight].join(" ");
  return { frame, frameId, url: frame.src, to: [x, y], from: [x, beside], place };
}

// The prompt once it has stopped moving (it slides in).
async function settled(tabId: number): Promise<Prompt> {
  const deadline = Date.now() + FIND_TIMEOUT_MS;
  let last: Prompt | null = null;
  let since = 0;
  for (;;) {
    let error: unknown;
    let p: Prompt | null = null;
    try {
      p = findPrompt(tabId);
    } catch (e) {
      if (e instanceof NotReal) throw e;
      error = e;
    }
    if (!p || !last || p.frame !== last.frame || p.place !== last.place) since = Date.now();
    last = p;
    if (p && Date.now() - since >= STILL_MS) return p;
    if (Date.now() > deadline) throw error ?? new Error("The sign-in prompt keeps moving.");
    await sleep(100);
  }
}

function disarm() {
  armed?.stop();
  armed = null;
}

function requireFocus() {
  if (document.visibilityState !== "visible" || !document.hasFocus()) throw new Error("The page is not in front with the keyboard focus.");
}

function arm(prompt: Prompt) {
  disarm();
  const { frame } = prompt;
  const over = (e: MouseEvent) => {
    if (armed && e.isTrusted) armed.arrived = e;
  };
  const out = (e: MouseEvent) => {
    if (armed && e.isTrusted) armed.arrived = null;
  };
  // A press that lands in the prompt is not seen here; one that is seen went to the page instead.
  const down = (e: MouseEvent) => {
    if (armed && e.isTrusted) armed.strayed = true;
  };
  frame.addEventListener("mouseover", over);
  frame.addEventListener("mouseout", out);
  window.addEventListener("mousedown", down, true);
  const stop = () => {
    frame.removeEventListener("mouseover", over);
    frame.removeEventListener("mouseout", out);
    window.removeEventListener("mousedown", down, true);
  };
  armed = { prompt, arrived: null, strayed: false, stop };
}

async function confirm(tabId: number): Promise<Prompt> {
  if (!armed) throw new Error("The page changed.");
  const deadline = Date.now() + ARRIVE_TIMEOUT_MS;
  while (armed && !armed.arrived && Date.now() < deadline) await sleep(20);
  if (!armed) throw new Error("The page changed.");
  const e = armed.arrived;
  if (!e) throw new Error("Firefox did not see the mouse pointer arrive on the sign-in prompt (is something in front of it?).");
  requireFocus();
  const now = findPrompt(tabId);
  if (now.frame !== armed.prompt.frame || now.place !== armed.prompt.place) throw new Error("The sign-in prompt moved or changed.");
  if (Math.abs(e.clientX - now.to[0]) > AIM_TOLERANCE || Math.abs(e.clientY - now.to[1]) > AIM_TOLERANCE) {
    throw new Error("The mouse pointer is not where it should be on the sign-in prompt.");
  }
  if (e.buttons || e.ctrlKey || e.shiftKey || e.altKey || e.metaKey) throw new Error("A mouse button or modifier key is held down.");
  if (!now.frame.matches(":hover")) throw new Error("The mouse pointer left the sign-in prompt.");
  armed.arrived = null; // each confirmation needs an arrival of its own
  return now;
}

export async function promptCommand(phase: string, tabId: number): Promise<unknown> {
  switch (phase) {
    case "start": {
      const p = await settled(tabId);
      return { frameId: p.frameId, url: p.url };
    }
    case "arm": {
      const p = await settled(tabId);
      requireFocus();
      arm(p);
      const w = window as any;
      const view = { x: w.mozInnerScreenX - w.screenX, y: w.mozInnerScreenY - w.screenY, dpr: w.devicePixelRatio };
      return { frameId: p.frameId, url: p.url, to: p.to, from: p.from, view };
    }
    case "confirm": {
      const p = await confirm(tabId);
      return { frameId: p.frameId, url: p.url };
    }
    case "end": {
      const strayed = !!armed?.strayed;
      disarm();
      return { strayed, shown: document.getElementsByTagName(HOST).length > 0 };
    }
  }
  throw new Error("Unknown phase");
}
