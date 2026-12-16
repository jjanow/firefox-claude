// Isolated-world content script that tracks JavaScript dialogs (alert, confirm, prompt, "Leave page?").
//
// A dialog is browser chrome, not page content: while one is open the page's thread is blocked, so snapshots,
// scripts and actions on that tab hang until someone clicks it. dialog-main.ts (in the page's own world) wraps
// alert/confirm/prompt and tells this script about each dialog through a synchronous DOM event before it opens
// and after it closes. This script passes that on to the background page, which then refuses tab actions at
// once with "dialog open: alert ..." instead of timing out.
//
// While Claude is acting on the tab with a dialog policy (a per-call `dialog` option, handle-dialog arming the
// next dialog, or the "auto-dismiss alerts" option), this script answers the dialog instead, so it never
// shows, and reports what it did.
//
// Registered at document_start for every granted origin (all frames), and also injected on demand into tabs
// that were already open. Runs only on sites the user granted.

export {};

type Kind = "alert" | "confirm" | "prompt" | "beforeunload";

interface Armed {
  mode: "accept" | "dismiss";
  text?: string;
  until: number; // ms since epoch
  once: boolean;
}

interface Policy {
  autoDismissAlerts: boolean;
  armed: Armed | null;
}

const MAX_TEXT = 500;

const w = window as any;
if (!w.__firefoxClaudeDialogHook) {
  w.__firefoxClaudeDialogHook = true;
  install();
}

function install() {
  const policy: Policy = { autoDismissAlerts: false, armed: null };
  const topLevel = window === window.top;

  const send = (msg: Record<string, unknown>) => {
    // The message is posted synchronously, before the native dialog blocks this thread.
    browser.runtime.sendMessage({ fcDialog: msg.type, ...msg }).catch(() => {});
  };

  const text = (v: unknown) => {
    let s: string;
    try {
      s = v === undefined ? "" : String(v);
    } catch {
      s = "(unprintable)";
    }
    return s.length > MAX_TEXT ? s.slice(0, MAX_TEXT - 1) + "…" : s;
  };

  // Decides, for a dialog about to open, whether to answer it here. Returns null to let it show.
  const decide = (kind: Kind): Armed | null => {
    const a = policy.armed;
    if (a && Date.now() <= a.until) {
      if (a.once) policy.armed = null;
      return a;
    }
    if (a) policy.armed = null;
    if (kind === "alert" && policy.autoDismissAlerts) return { mode: "dismiss", until: 0, once: false };
    return null;
  };

  const answer = (kind: Kind, a: Armed, defaultValue: string | undefined): unknown => {
    if (kind === "confirm") return a.mode === "accept";
    if (kind === "prompt") return a.mode === "accept" ? (a.text ?? defaultValue ?? "") : null;
    return undefined;
  };

  // Requests from dialog-main.ts. Event names are fixed; the page could fake them, which only changes what is
  // reported about this tab.
  window.addEventListener(
    "firefox-claude-dialog",
    (e: Event) => {
      let req: any;
      try {
        req = JSON.parse(String((e as CustomEvent).detail));
      } catch {
        return;
      }
      const kind = req?.kind;
      if (kind !== "alert" && kind !== "confirm" && kind !== "prompt") return;
      if (req.phase === "closed") {
        send({ type: "closed", kind });
        return;
      }
      if (req.phase !== "open") return;
      const message = text(req.message);
      const defaultValue = kind === "prompt" ? text(req.defaultValue) : undefined;
      const a = decide(kind);
      if (a) {
        const result = answer(kind, a, defaultValue);
        const r = result === undefined ? null : result;
        // Answer synchronously: dialog-main reads this before deciding whether to show the dialog.
        window.dispatchEvent(new CustomEvent("firefox-claude-dialog-answer", { detail: JSON.stringify({ result: r }) }));
        send({ type: "handled", kind, message, action: a.mode, result: r, topLevel });
        return;
      }
      // Posted now, before the native dialog blocks the page's thread.
      send({ type: "open", kind, message, defaultValue, topLevel });
    },
    true
  );

  // Content-script world: evaluate-javascript code that calls alert() directly runs here, and those dialogs do
  // show (and block the script). Wrap this world's own functions; the page's are wrapped by dialog-main.
  for (const kind of ["alert", "confirm", "prompt"] as const) {
    const native = (window as any)[kind];
    if (typeof native !== "function") continue;
    try {
      (window as any)[kind] = (...args: unknown[]) => {
        const message = text(args[0]);
        const defaultValue = kind === "prompt" ? text(args[1]) : undefined;
        const a = decide(kind);
        if (a) {
          const result = answer(kind, a, defaultValue);
          send({ type: "handled", kind, message, action: a.mode, result: result === undefined ? null : result, topLevel });
          return result;
        }
        send({ type: "open", kind, message, defaultValue, topLevel });
        try {
          return native.apply(window, args);
        } finally {
          send({ type: "closed", kind });
        }
      };
    } catch {
      /* keep the native one */
    }
  }

  // "Leave page?" (beforeunload). The capture listener runs before the page's own listeners on window and can
  // stop them when Claude asked to leave; the bubbling listener, kept last in line, reports a dialog that is
  // about to show (Firefox only shows it after a real user interaction with the page).
  // Every navigation fires beforeunload, mostly without a prompt, so this only peeks at the armed answer (it
  // does not use up a one-shot answer meant for a confirm) and stays silent. "dismiss" lets the page ask.
  const onBeforeUnloadFirst = (e: Event) => {
    const a = policy.armed;
    if (a && a.mode === "accept" && Date.now() <= a.until) e.stopImmediatePropagation();
  };
  const onBeforeUnloadLast = (e: BeforeUnloadEvent) => {
    const wants = e.defaultPrevented || !!e.returnValue;
    const activated = (navigator as any).userActivation ? (navigator as any).userActivation.hasBeenActive : true;
    if (wants && activated) {
      send({ type: "open", kind: "beforeunload", message: "", topLevel });
      // The prompt pauses this page's timers, so this runs once it is answered. "Leave page" unloads the page
      // first (the background clears the entry when the tab starts loading); "Stay on page" lands here.
      setTimeout(() => send({ type: "closed", kind: "beforeunload" }), 0);
    }
  };
  window.addEventListener("beforeunload", onBeforeUnloadFirst, true);
  const moveLastListener = () => {
    window.removeEventListener("beforeunload", onBeforeUnloadLast);
    window.addEventListener("beforeunload", onBeforeUnloadLast);
  };
  moveLastListener();
  window.addEventListener("load", moveLastListener);

  browser.runtime.onMessage.addListener((msg: any) => {
    if (!msg || typeof msg.fcDialog !== "string") return undefined;
    if (msg.fcDialog === "policy") {
      if (typeof msg.autoDismissAlerts === "boolean") policy.autoDismissAlerts = msg.autoDismissAlerts;
      if (msg.armed !== undefined) policy.armed = msg.armed;
      if (typeof msg.disarmAfterMs === "number" && policy.armed) {
        policy.armed.until = Math.min(policy.armed.until, Date.now() + msg.disarmAfterMs);
      }
      moveLastListener();
      return Promise.resolve({ ok: true });
    }
    if (msg.fcDialog === "ping") return Promise.resolve({ pong: true });
    return undefined;
  });

  // Ask for the current policy (auto-dismiss, an armed answer) as soon as the document starts.
  browser.runtime
    .sendMessage({ fcDialog: "hello" })
    .then((p: any) => {
      if (p && typeof p.autoDismissAlerts === "boolean") policy.autoDismissAlerts = p.autoDismissAlerts;
      if (p && p.armed && !policy.armed) policy.armed = p.armed;
    })
    .catch(() => {});
}
