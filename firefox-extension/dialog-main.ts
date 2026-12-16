// Runs in the page's own JavaScript world (registered with world: "MAIN"), on granted sites only.
//
// Wraps alert/confirm/prompt so that, before a dialog opens, the extension's isolated content script
// (dialog-hook.ts) hears about it through a synchronous DOM event and can either let it show (and report it
// as open, so tab actions fail fast instead of hanging) or answer it without showing it.
//
// It lives in the page's world because a first version, an exportFunction wrapper defined in the content-script
// world that called the page's own alert, returned at once and never showed the dialog (Firefox 162). Page-world
// code calling the native function behaves exactly like the page's own call.
//
// No privileges here: it only dispatches events on window. The page can see and fake these events, which can
// only affect what Claude is told about this one tab.

export {};

const REQUEST = "firefox-claude-dialog";
const ANSWER = "firefox-claude-dialog-answer";

const w = window as any;
if (!w.__firefoxClaudeDialogMain) {
  Object.defineProperty(w, "__firefoxClaudeDialogMain", { value: true });
  install();
}

function install() {
  // Keep our own references: the page may replace these later.
  const dispatch = EventTarget.prototype.dispatchEvent;
  const listen = EventTarget.prototype.addEventListener;
  const Custom = CustomEvent;
  const stringify = JSON.stringify;
  const parse = JSON.parse;
  const apply = Reflect.apply;

  let answer: { result: unknown } | null = null;
  apply(listen, window, [
    ANSWER,
    (e: Event) => {
      try {
        answer = parse(String((e as CustomEvent).detail));
      } catch {
        answer = null;
      }
    },
    true,
  ]);

  const tell = (detail: unknown) => apply(dispatch, window, [new Custom(REQUEST, { detail: stringify(detail) })]);

  for (const kind of ["alert", "confirm", "prompt"] as const) {
    const original = w[kind];
    if (typeof original !== "function") continue;
    const wrapper = {
      // A method-shorthand function has no prototype and the right name, like the native one.
      [kind](this: unknown, ...args: unknown[]) {
        let message = "";
        let defaultValue: string | undefined;
        try {
          message = args.length ? String(args[0]) : "";
          if (kind === "prompt") defaultValue = args.length > 1 ? String(args[1]) : "";
        } catch {
          /* unprintable */
        }
        answer = null;
        tell({ phase: "open", kind, message, defaultValue });
        const a = answer as { result: unknown } | null;
        answer = null;
        if (a) return a.result;
        let result: unknown = null;
        try {
          result = apply(original, this ?? window, args);
          return result;
        } finally {
          tell({ phase: "closed", kind, result: result === undefined ? null : result });
        }
      },
    }[kind];
    try {
      Object.defineProperty(w, kind, { value: wrapper, writable: true, configurable: true, enumerable: true });
    } catch {
      /* the page made it unwritable */
    }
  }
}
