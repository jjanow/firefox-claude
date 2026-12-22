// Content script injected on demand (tabs.executeScript) into tabs Claude acts on. It reads the
// page into a compact element list with refs, and performs clicks, typing and the like on
// those refs. It only runs in tabs whose origin the user has granted to the extension.
//
// Events it dispatches are script-generated (isTrusted = false). Most sites accept them; a few
// sensitive widgets deliberately ignore them.

import { promptCommand } from "./prompt-driver";

interface DriverRequest {
  fc: string;
  args: Record<string, any>;
}

const w = window as any;
if (!w.__firefoxClaudeDriver) {
  w.__firefoxClaudeDriver = true;
  browser.runtime.onMessage.addListener((msg: DriverRequest) => {
    if (!msg || typeof msg.fc !== "string") return undefined;
    return handle(msg).catch((e) => ({ __error: e instanceof Error ? e.message : String(e) }));
  });
}

// ---------- refs ----------

const refOf = new WeakMap<Element, string>();
const byRef = new Map<string, WeakRef<Element>>();
let nextRef = 1;

function refFor(el: Element): string {
  let r = refOf.get(el);
  if (!r) {
    r = `e${nextRef++}`;
    refOf.set(el, r);
    byRef.set(r, new WeakRef(el));
  }
  return r;
}

function resolveTarget(args: Record<string, any>): Element {
  if (args.ref) {
    const ref = String(args.ref).replace(/^\[|\]$/g, "");
    const el = byRef.get(ref)?.deref();
    if (!el || !el.isConnected) {
      throw new Error(`Ref ${ref} is unknown or stale (the page changed or navigated). Take a new get-page-snapshot.`);
    }
    return el;
  }
  if (args.selector) {
    let el: Element | null;
    try {
      el = document.querySelector(String(args.selector));
    } catch {
      throw new Error(`Invalid CSS selector: ${args.selector}`);
    }
    if (!el) throw new Error(`No element matches selector ${args.selector}`);
    return el;
  }
  throw new Error("Give a ref (from get-page-snapshot) or a selector");
}

// ---------- reading ----------

const INTERACTIVE =
  'a[href], button, input:not([type="hidden"]), select, textarea, summary, [contenteditable=""], [contenteditable="true"], ' +
  '[role="button"], [role="link"], [role="checkbox"], [role="radio"], [role="switch"], [role="tab"], [role="menuitem"], ' +
  '[role="menuitemcheckbox"], [role="menuitemradio"], [role="option"], [role="combobox"], [role="textbox"], ' +
  '[role="searchbox"], [role="slider"], [role="spinbutton"], [role="treeitem"], [onclick], [tabindex]:not([tabindex="-1"])';
const HEADINGS = "h1, h2, h3, h4, h5, h6";
const FRAMES = "iframe, frame";
const IS_TOP = window === window.top;

// The frame id the extension uses for an <iframe>'s document (-1 when it has none yet).
function frameIdOf(el: Element): number {
  try {
    return browser.runtime.getFrameId(el);
  } catch {
    return -1;
  }
}

function clean(s: string | null | undefined, max = 80): string {
  const t = (s ?? "").replace(/\s+/g, " ").trim();
  return t.length > max ? t.slice(0, max - 1) + "…" : t;
}

function roleOf(el: Element): string {
  const explicit = el.getAttribute("role");
  if (explicit) return explicit.split(" ")[0];
  const tag = el.tagName.toLowerCase();
  if (/^h[1-6]$/.test(tag)) return "heading";
  if (tag === "iframe" || tag === "frame") return "iframe";
  switch (tag) {
    case "a":
      return "link";
    case "button":
    case "summary":
      return "button";
    case "select":
      return (el as HTMLSelectElement).multiple ? "listbox" : "combobox";
    case "textarea":
      return "textbox";
    case "input": {
      const t = ((el as HTMLInputElement).type || "text").toLowerCase();
      if (["button", "submit", "reset", "image"].includes(t)) return "button";
      if (t === "checkbox") return "checkbox";
      if (t === "radio") return "radio";
      if (t === "range") return "slider";
      if (t === "number") return "spinbutton";
      if (t === "search") return "searchbox";
      if (t === "file") return "file-input";
      if (["date", "time", "datetime-local", "month", "week", "color"].includes(t)) return `${t}-input`;
      return "textbox";
    }
  }
  if ((el as HTMLElement).isContentEditable) return "textbox";
  return "clickable";
}

function nameOf(el: Element): string {
  if (el.matches(FRAMES)) return clean(el.getAttribute("title") || el.getAttribute("aria-label") || el.getAttribute("name") || "");
  const labelledBy = el.getAttribute("aria-labelledby");
  if (labelledBy) {
    const t = labelledBy
      .split(/\s+/)
      .map((id) => document.getElementById(id)?.textContent ?? "")
      .join(" ");
    if (clean(t)) return clean(t);
  }
  const aria = el.getAttribute("aria-label");
  if (clean(aria)) return clean(aria);
  if (el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement || el instanceof HTMLSelectElement) {
    const labels = Array.from(el.labels ?? [])
      .map((l) => l.innerText)
      .join(" ");
    if (clean(labels)) return clean(labels);
    if (el instanceof HTMLInputElement && ["button", "submit", "reset"].includes(el.type) && el.value) return clean(el.value);
    const ph = el.getAttribute("placeholder");
    if (clean(ph)) return clean(ph);
  }
  if (el instanceof HTMLImageElement || (el instanceof HTMLInputElement && el.type === "image")) {
    if (clean(el.getAttribute("alt"))) return clean(el.getAttribute("alt"));
  }
  const inner = clean((el as HTMLElement).innerText);
  if (inner) return inner;
  const img = el.querySelector("img[alt], svg[aria-label], [aria-label]");
  const imgName = img?.getAttribute("alt") || img?.getAttribute("aria-label");
  if (clean(imgName)) return clean(imgName);
  return clean(el.getAttribute("title") || el.getAttribute("name") || "");
}

function isVisible(el: Element): boolean {
  const he = el as any;
  if (typeof he.checkVisibility === "function" && !he.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true })) {
    return false;
  }
  const r = el.getBoundingClientRect();
  return r.width > 0 && r.height > 0;
}

function inViewport(el: Element): boolean {
  const r = el.getBoundingClientRect();
  return r.bottom > 0 && r.right > 0 && r.top < innerHeight && r.left < innerWidth;
}

function describe(el: Element): string {
  const role = roleOf(el);
  const parts: string[] = [];
  const name = nameOf(el);
  parts.push(`${role}${name ? ` "${name.replace(/"/g, "'")}"` : ""}`);
  if (el instanceof HTMLInputElement) {
    if (el.type === "password") {
      if (el.value) parts.push("value=<hidden>");
    } else if (["checkbox", "radio"].includes(el.type)) {
      parts.push(el.checked ? "(checked)" : "(unchecked)");
    } else if (el.value && !["button", "submit", "reset", "image"].includes(el.type)) {
      parts.push(`value="${clean(el.value, 60)}"`);
    }
    if (el.required) parts.push("(required)");
  } else if (el instanceof HTMLTextAreaElement) {
    if (el.value) parts.push(`value="${clean(el.value, 60)}"`);
  } else if (el instanceof HTMLSelectElement) {
    const sel = Array.from(el.selectedOptions).map((o) => clean(o.text, 40));
    parts.push(`selected="${sel.join(", ")}"`);
    const opts = Array.from(el.options)
      .slice(0, 15)
      .map((o) => clean(o.text, 30));
    parts.push(`options=[${opts.join(" | ")}${el.options.length > 15 ? ` | …${el.options.length - 15} more` : ""}]`);
  } else if (el instanceof HTMLAnchorElement && el.href) {
    parts.push(`<${clean(el.href, 120)}>`);
  }
  const checked = el.getAttribute("aria-checked");
  if (checked && !(el instanceof HTMLInputElement)) parts.push(checked === "true" ? "(checked)" : "(unchecked)");
  const expanded = el.getAttribute("aria-expanded");
  if (expanded) parts.push(expanded === "true" ? "(expanded)" : "(collapsed)");
  if (el.getAttribute("aria-selected") === "true") parts.push("(selected)");
  if ((el as any).disabled || el.getAttribute("aria-disabled") === "true") parts.push("(disabled)");
  if (document.activeElement === el) parts.push("(focused)");
  return parts.join(" ");
}

// Collects elements in document order, descending into open shadow roots.
function collect(root: Document | ShadowRoot | Element, out: Element[], seen: Set<Element>) {
  const all = root instanceof Element ? [root, ...Array.from(root.querySelectorAll("*"))] : root.querySelectorAll("*");
  // The cursor:pointer heuristic costs a style lookup per element; skip it on huge pages.
  const checkPointer = all.length < 15000;
  for (const el of Array.from(all)) {
    if (el === indicatorHost) continue;
    if (el.matches(INTERACTIVE) || el.matches(HEADINGS) || el.matches(FRAMES) || (checkPointer && isPointerOnly(el))) {
      if (!seen.has(el)) {
        seen.add(el);
        out.push(el);
      }
    }
    if (el.shadowRoot) collect(el.shadowRoot, out, seen);
  }
}

// Divs and spans used as buttons: cursor:pointer, with a parent that is not also pointer.
// Only checked on small elements so the computed-style cost stays bounded.
function isPointerOnly(el: Element): boolean {
  if (!(el instanceof HTMLElement) || !["DIV", "SPAN", "LI", "IMG", "SVG", "I"].includes(el.tagName)) return false;
  if (el.childElementCount > 6) return false;
  const cs = getComputedStyle(el);
  if (cs.cursor !== "pointer") return false;
  const parent = el.parentElement;
  return !parent || getComputedStyle(parent).cursor !== "pointer";
}

// Lists this document's elements. The background page puts the lists of several frames together: refs get the
// frame's prefix ("f1."), and each listed <iframe> carries a {{frame:ID}} placeholder it fills in.
function snapshot(args: Record<string, any>) {
  const max = Math.max(0, Number(args.maxElements) || 400);
  const viewportOnly = !!args.viewportOnly;
  const prefix = typeof args.refPrefix === "string" ? args.refPrefix : "";
  const scope = args.scopeRef || args.scopeSelector ? resolveTarget({ ref: args.scopeRef, selector: args.scopeSelector }) : null;
  const els: Element[] = [];
  collect(scope ?? document, els, new Set());
  const lines: string[] = [];
  const frames: { frameId: number; ref: string }[] = [];
  let shown = 0;
  let skipped = 0;
  for (const el of els) {
    if (!isVisible(el)) continue;
    const onScreen = inViewport(el);
    const hidden = isVisuallyHidden(el);
    if (viewportOnly && (!onScreen || hidden)) continue;
    if (shown >= max) {
      skipped++;
      continue;
    }
    const ref = prefix + refFor(el);
    const role = roleOf(el);
    const headingPrefix = role === "heading" ? `${"#".repeat(Number(el.tagName[1]) || 2)} ` : "";
    let line = `${headingPrefix}[${ref}] ${describe(el)}`;
    if (role === "iframe") {
      const frameId = frameIdOf(el);
      line += ` {{frame:${frameId}}}`;
      if (frameId > 0) frames.push({ frameId, ref });
    }
    if (hidden) line += " (visually hidden)";
    lines.push(`${line}${onScreen ? "" : " (offscreen)"}`);
    shown++;
  }
  const se = document.scrollingElement;
  const header = [
    `Page: ${clean(document.title, 120)} <${location.href}>`,
    se ? `Scroll: y=${Math.round(se.scrollTop)} of ${se.scrollHeight - se.clientHeight} (viewport ${innerWidth}x${innerHeight})` : "",
    scope ? `Only inside ${describe(scope)}` : "",
  ].filter(Boolean);
  return { header, lines, skipped, frames };
}

// Native form controls that a page hides from view while a custom widget stands in for them (react-aria
// dropdowns keep a <select> in a 1x1, clipped, aria-hidden container): the select or one of its nearest ancestors
// is clipped away, shrunk to a pixel or two, or aria-hidden. Only selects: hidden file inputs and checkboxes are
// what upload-file and set-checkbox target.
function isVisuallyHidden(el: Element): boolean {
  if (!(el instanceof HTMLSelectElement)) return false;
  let e: Element | null = el;
  for (let depth = 0; e && e !== document.body && depth < 4; depth++, e = e.parentElement) {
    if (e.getAttribute("aria-hidden") === "true") return true;
    const cs = getComputedStyle(e);
    if (/^rect\(\s*0(px)?[\s,]+0(px)?[\s,]+0(px)?[\s,]+0(px)?\s*\)$/.test(cs.clip)) return true;
    if (/inset\(\s*(50|100)%/.test(cs.clipPath)) return true;
    const r = e.getBoundingClientRect();
    if ((r.width <= 2 || r.height <= 2) && (e === el || cs.overflow !== "visible")) return true;
  }
  return false;
}

// ---------- indicator ----------

let indicatorHost: HTMLElement | null = null;
let indicatorBox: HTMLElement | null = null;
let indicatorPill: HTMLElement | null = null;
let indicatorTimer: number | undefined;

function ensureIndicator() {
  if (indicatorHost?.isConnected) return;
  indicatorHost = document.createElement("firefox-claude-indicator");
  const shadow = indicatorHost.attachShadow({ mode: "closed" });
  shadow.innerHTML = `<style>
    .pill{position:fixed;left:12px;bottom:12px;z-index:2147483647;pointer-events:none;
      font:600 12px/1.2 system-ui,sans-serif;color:#fff;background:#c2410c;padding:6px 10px;border-radius:999px;
      box-shadow:0 2px 8px rgba(0,0,0,.35);opacity:.92}
    .box{position:fixed;z-index:2147483646;pointer-events:none;border:2px solid #f97316;border-radius:4px;
      box-shadow:0 0 0 3px rgba(249,115,22,.3);transition:opacity .4s;opacity:0}
  </style><div class="pill">Claude is using this tab</div><div class="box"></div>`;
  indicatorPill = shadow.querySelector(".pill");
  indicatorBox = shadow.querySelector(".box");
  (document.body || document.documentElement).appendChild(indicatorHost);
}

function showActivity(target?: Element) {
  try {
    ensureIndicator();
    // Inside an iframe the pill would sit in a corner of the frame; the background page shows it in the top page.
    if (indicatorPill) indicatorPill.style.display = IS_TOP ? "block" : "none";
    if (target && indicatorBox) {
      const r = target.getBoundingClientRect();
      Object.assign(indicatorBox.style, {
        left: `${r.left - 3}px`,
        top: `${r.top - 3}px`,
        width: `${r.width + 2}px`,
        height: `${r.height + 2}px`,
        opacity: "1",
      });
      setTimeout(() => indicatorBox && (indicatorBox.style.opacity = "0"), 900);
    }
    clearTimeout(indicatorTimer);
    indicatorTimer = window.setTimeout(() => {
      if (indicatorPill) indicatorPill.style.display = "none";
    }, 5000);
  } catch {
    /* cosmetic */
  }
}

// ---------- actions ----------

function center(el: Element) {
  el.scrollIntoView({ block: "center", inline: "center", behavior: "instant" as ScrollBehavior });
  const r = el.getBoundingClientRect();
  return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
}

function mouse(el: Element, type: string, x: number, y: number) {
  const init = { bubbles: true, cancelable: true, composed: true, clientX: x, clientY: y, button: 0, detail: 1 };
  const ev = type.startsWith("pointer")
    ? new PointerEvent(type, { ...init, pointerId: 1, pointerType: "mouse", isPrimary: true })
    : new MouseEvent(type, init);
  return el.dispatchEvent(ev);
}

function coveredBy(el: Element, x: number, y: number): Element | null {
  const top = document.elementFromPoint(x, y);
  if (!top || top === el || el.contains(top) || top.contains(el)) return null;
  if (top === indicatorHost) return null;
  return top;
}

// In a window without OS focus (the user is working in another app), focus() moves activeElement but Firefox fires
// no focus or blur events until the window is focused again. Widgets that wait for focus never react then: react-aria
// comboboxes open their suggestions only once they saw focus. Fire the missing events ourselves.
function focusElement(el: Element) {
  if (!(el instanceof HTMLElement || el instanceof SVGElement)) return;
  const root = el.getRootNode() as Document | ShadowRoot;
  const before = root.activeElement;
  let fired = false;
  const seen = () => (fired = true);
  el.addEventListener("focus", seen, { capture: true });
  el.focus({ preventScroll: true });
  el.removeEventListener("focus", seen, { capture: true });
  if (fired || before === el || root.activeElement !== el) return;
  const prev = before && before !== document.body ? before : null;
  if (prev) {
    prev.dispatchEvent(new FocusEvent("blur", { relatedTarget: el }));
    prev.dispatchEvent(new FocusEvent("focusout", { bubbles: true, composed: true, relatedTarget: el }));
  }
  el.dispatchEvent(new FocusEvent("focus", { relatedTarget: prev }));
  el.dispatchEvent(new FocusEvent("focusin", { bubbles: true, composed: true, relatedTarget: prev }));
}

function click(el: Element): string {
  const { x, y } = center(el);
  showActivity(el);
  if ((el as any).disabled) throw new Error(`The element is disabled: ${describe(el)}`);
  const cover = coveredBy(el, x, y);
  for (const t of ["pointerover", "pointerenter", "mouseover", "pointerdown", "mousedown"]) mouse(el, t, x, y);
  focusElement(el);
  for (const t of ["pointerup", "mouseup", "click"]) mouse(el, t, x, y);
  let detail = `Clicked ${describe(el)}`;
  if (cover) {
    detail += `\nWarning: another element (${clean(cover.tagName.toLowerCase() + " " + nameOf(cover), 60)}) covers it; a real click would have hit that instead. If nothing happened, close the overlay first.`;
  }
  return detail;
}

function nativeSetValue(el: HTMLInputElement | HTMLTextAreaElement, value: string) {
  // Use the prototype setter so frameworks that wrap the value property (React) see the change.
  const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  const setter = Object.getOwnPropertyDescriptor(proto, "value")?.set;
  if (setter) setter.call(el, value);
  else el.value = value;
}

function fire(el: Element, type: string, data?: string) {
  const ev =
    type === "input" || type === "beforeinput"
      ? new InputEvent(type, { bubbles: true, cancelable: type === "beforeinput", composed: true, inputType: "insertText", data })
      : new Event(type, { bubbles: true });
  el.dispatchEvent(ev);
}

function isTextField(el: Element): el is HTMLInputElement | HTMLTextAreaElement {
  if (el instanceof HTMLTextAreaElement) return true;
  return el instanceof HTMLInputElement && !["checkbox", "radio", "button", "submit", "reset", "image", "file", "range", "color"].includes(el.type);
}

async function typeText(el: Element, text: string, append: boolean) {
  center(el);
  showActivity(el);
  focusElement(el);
  if (isTextField(el)) {
    if (el.readOnly || el.disabled) throw new Error(`The field is read-only or disabled: ${describe(el)}`);
    nativeSetValue(el, append ? el.value + text : text);
    fire(el, "input", text);
    fire(el, "change");
    return;
  }
  if ((el as HTMLElement).isContentEditable) {
    if (!append) selectContents(el);
    // insertText with "\n" collapses lines in rich editors (ProseMirror, Lexical, Draft), so lines go in
    // one at a time with an Enter between them, which those editors turn into a new paragraph.
    const lines = text.replace(/\r\n?/g, "\n").split("\n");
    if (!append && text === "") {
      document.execCommand("delete");
      return;
    }
    for (const [i, line] of lines.entries()) {
      // Editors keep their own model and read DOM edits in a MutationObserver, which runs only once this script
      // yields. An Enter fired before that splits the stale model and redraws over the line just typed
      // (a real site's editor lost every first line), so let the editor catch up around each Enter.
      if (i > 0) {
        await sleep(30);
        editableEnter(el);
        await sleep(30);
      }
      if (line && !document.execCommand("insertText", false, line)) {
        // execCommand refused (rare): fall back to a plain DOM edit.
        (el as HTMLElement).textContent = i === 0 && !append ? line : (el.textContent ?? "") + (i > 0 ? "\n" : "") + line;
        fire(el, "input", line);
      }
    }
    return;
  }
  throw new Error(`Not a text field: ${describe(el)}. Click it first if it opens an editor, then snapshot again.`);
}

// Selects everything inside an editable element. execCommand("selectAll") selects the whole document instead when
// the editor did not take the document's focus (background tab, window without OS focus), and then "delete" or
// typing leaves the editor's text in place (a real site's post editor kept its draft).
function selectContents(el: Element) {
  const sel = getSelection();
  if (!sel) return void document.execCommand("selectAll");
  const r = document.createRange();
  r.selectNodeContents(el);
  sel.removeAllRanges();
  sel.addRange(r);
}

function keyInit(ch: string, extra: KeyboardEventInit = {}): KeyboardEventInit {
  const named = KEYS[ch];
  const key = named ? named[0] : ch;
  const keyCode = named ? named[1] : ch.length === 1 ? ch.toUpperCase().charCodeAt(0) : 0;
  const code = named
    ? key === " " ? "Space" : key
    : /^[a-z]$/i.test(ch) ? `Key${ch.toUpperCase()}` : /^[0-9]$/.test(ch) ? `Digit${ch}` : "";
  const shiftKey = ch.length === 1 && ch !== ch.toLowerCase();
  return { key, code, keyCode, which: keyCode, shiftKey, bubbles: true, cancelable: true, composed: true, ...extra } as KeyboardEventInit;
}

// Enter inside a contenteditable: rich editors handle the keydown themselves (and cancel it); plain
// editable elements get a paragraph break instead.
function editableEnter(el: Element) {
  const init = keyInit("Enter");
  const notCancelled = el.dispatchEvent(new KeyboardEvent("keydown", init));
  if (notCancelled) {
    el.dispatchEvent(new KeyboardEvent("keypress", { ...init, charCode: 13 }));
    if (!document.execCommand("insertParagraph")) document.execCommand("insertLineBreak");
  }
  el.dispatchEvent(new KeyboardEvent("keyup", init));
}

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

// Types one character at a time with keydown/keypress/beforeinput/input/keyup, for widgets (comboboxes,
// autocompletes) that only react to typing and ignore a value set all at once.
async function typeKeys(el: Element, text: string, append: boolean, delayMs: number) {
  center(el);
  showActivity(el);
  focusElement(el);
  const field = isTextField(el) ? el : null;
  const editable = !field && (el as HTMLElement).isContentEditable;
  if (!field && !editable) throw new Error(`Not a text field: ${describe(el)}. Click it first if it opens an editor, then snapshot again.`);
  if (field && (field.readOnly || field.disabled)) throw new Error(`The field is read-only or disabled: ${describe(el)}`);

  if (!append) {
    if (field) {
      // Like a person: select everything and let the first key replace it. Clearing first and typing right after
      // raced React on a real site: the page put the old value back and swallowed the first key ("Securityube").
      if (field.value) {
        try {
          field.setSelectionRange(0, field.value.length);
        } catch {
          field.select();
        }
        if (!text) {
          nativeSetValue(field, "");
          el.dispatchEvent(new InputEvent("input", { bubbles: true, composed: true, inputType: "deleteContentBackward" }));
        }
      }
    } else {
      selectContents(el);
      document.execCommand("delete");
    }
  } else if (field) {
    try {
      field.setSelectionRange(field.value.length, field.value.length);
    } catch {
      /* email/number inputs have no selection API */
    }
  }

  // Let the page react to the focus (react-aria re-renders as focused) before the first key.
  await sleep(Math.max(delayMs, 30));
  for (const raw of Array.from(text.replace(/\r\n?/g, "\n"))) {
    if (!el.isConnected) throw new Error("The field was removed from the page while typing");
    if (raw === "\n") {
      if (editable) editableEnter(el);
      else if (field instanceof HTMLTextAreaElement) insertChar(field, "\n");
      else pressKey(el, "Enter");
    } else {
      const init = keyInit(raw);
      const notCancelled = el.dispatchEvent(new KeyboardEvent("keydown", init));
      if (notCancelled) {
        el.dispatchEvent(new KeyboardEvent("keypress", { ...init, charCode: raw.charCodeAt(0) }));
        if (field) insertChar(field, raw);
        else document.execCommand("insertText", false, raw); // fires beforeinput/input itself
      }
      el.dispatchEvent(new KeyboardEvent("keyup", init));
    }
    if (delayMs > 0) await sleep(delayMs);
  }
}

function insertChar(field: HTMLInputElement | HTMLTextAreaElement, ch: string) {
  const before = new InputEvent("beforeinput", { bubbles: true, cancelable: true, composed: true, inputType: ch === "\n" ? "insertLineBreak" : "insertText", data: ch });
  if (!field.dispatchEvent(before)) return;
  let start: number | null = null;
  let end: number | null = null;
  try {
    start = field.selectionStart;
    end = field.selectionEnd;
  } catch {
    /* no selection API */
  }
  const v = field.value;
  if (start === null || end === null) {
    nativeSetValue(field, v + ch);
  } else {
    nativeSetValue(field, v.slice(0, start) + ch + v.slice(end));
    try {
      field.setSelectionRange(start + 1, start + 1);
    } catch {
      /* ignore */
    }
  }
  field.dispatchEvent(new InputEvent("input", { bubbles: true, composed: true, inputType: ch === "\n" ? "insertLineBreak" : "insertText", data: ch }));
}

const KEYS: Record<string, [string, number]> = {
  Enter: ["Enter", 13], Tab: ["Tab", 9], Escape: ["Escape", 27], Esc: ["Escape", 27], Backspace: ["Backspace", 8],
  Delete: ["Delete", 46], ArrowUp: ["ArrowUp", 38], ArrowDown: ["ArrowDown", 40], ArrowLeft: ["ArrowLeft", 37],
  ArrowRight: ["ArrowRight", 39], Home: ["Home", 36], End: ["End", 35], PageUp: ["PageUp", 33], PageDown: ["PageDown", 34],
  Space: [" ", 32], " ": [" ", 32],
};

function focusables(): HTMLElement[] {
  return Array.from(
    document.querySelectorAll<HTMLElement>('a[href], button, input:not([type="hidden"]), select, textarea, [tabindex], [contenteditable="true"]')
  ).filter((e) => e.tabIndex >= 0 && !(e as any).disabled && isVisible(e));
}

function pressKey(target: Element, spec: string): string {
  const parts = spec.split("+");
  let keyName = parts.pop()!;
  if (keyName === "" && spec.endsWith("+")) keyName = "+";
  const mods = new Set(parts.map((m) => m.toLowerCase()));
  const ctrl = mods.has("control") || mods.has("ctrl");
  const shift = mods.has("shift");
  const alt = mods.has("alt");
  const meta = mods.has("meta") || mods.has("cmd");
  let key: string;
  let keyCode: number;
  let code: string;
  if (KEYS[keyName]) {
    [key, keyCode] = KEYS[keyName];
    code = key === " " ? "Space" : key;
  } else if (keyName.length === 1) {
    key = shift ? keyName.toUpperCase() : keyName;
    keyCode = keyName.toUpperCase().charCodeAt(0);
    code = /[a-z]/i.test(keyName) ? `Key${keyName.toUpperCase()}` : /[0-9]/.test(keyName) ? `Digit${keyName}` : "";
  } else if (/^F\d{1,2}$/.test(keyName)) {
    key = keyName;
    keyCode = 111 + Number(keyName.slice(1));
    code = keyName;
  } else {
    throw new Error(`Unknown key "${keyName}"`);
  }
  showActivity(target);
  const init = { key, code, keyCode, which: keyCode, bubbles: true, cancelable: true, composed: true, ctrlKey: ctrl, shiftKey: shift, altKey: alt, metaKey: meta };
  const notCancelled = target.dispatchEvent(new KeyboardEvent("keydown", init));
  const printable = key.length === 1 && !ctrl && !meta && !alt;
  let effect = "";
  if (notCancelled) {
    if (printable || key === "Enter") target.dispatchEvent(new KeyboardEvent("keypress", { ...init, charCode: key === "Enter" ? 13 : key.charCodeAt(0) }));
    if (printable && (isTextField(target) || (target as HTMLElement).isContentEditable)) {
      void typeText(target, key, true);
      effect = `typed "${key}"`;
    } else if (key === "Enter") {
      if (target instanceof HTMLInputElement && target.form) {
        target.form.requestSubmit();
        effect = "submitted the form";
      } else if (target instanceof HTMLTextAreaElement) {
        void typeText(target, "\n", true);
        effect = "inserted a newline";
      } else if ((target as HTMLElement).isContentEditable) {
        if (!document.execCommand("insertParagraph")) document.execCommand("insertLineBreak");
        effect = "inserted a new paragraph";
      } else if (target instanceof HTMLAnchorElement || target instanceof HTMLButtonElement || target.getAttribute("role") === "button") {
        click(target);
        effect = "activated the element";
      }
    } else if (key === " " && (target instanceof HTMLButtonElement || (target instanceof HTMLInputElement && ["checkbox", "radio"].includes(target.type)))) {
      click(target);
      effect = "activated the element";
    } else if (key === "Backspace" && isTextField(target)) {
      nativeSetValue(target, target.value.slice(0, -1));
      fire(target, "input");
      effect = "deleted a character";
    } else if (key === "Tab") {
      const list = focusables();
      const i = list.indexOf(target as HTMLElement);
      const next = list[(i + (shift ? -1 : 1) + list.length) % list.length];
      if (next) focusElement(next);
      effect = next ? `focus moved to ${describe(next)}` : "";
    } else if (ctrl && key.toLowerCase() === "a" && isTextField(target)) {
      target.select();
      effect = "selected all text";
    } else if (["PageDown", "PageUp", "Home", "End", "ArrowDown", "ArrowUp"].includes(key) && !isTextField(target)) {
      const se = scrollContainer();
      const step = key.startsWith("Page") ? innerHeight * 0.85 : key.startsWith("Arrow") ? 60 : Infinity;
      if (step === Infinity) se.scrollTop = key === "Home" ? 0 : se.scrollHeight;
      else se.scrollTop += key === "PageUp" || key === "ArrowUp" ? -step : step;
      effect = "scrolled";
    }
  }
  target.dispatchEvent(new KeyboardEvent("keyup", init));
  return `Pressed ${spec} on ${describe(target)}${effect ? ` (${effect})` : notCancelled ? "" : " (the page handled it)"}`;
}

function scrollContainer(): Element {
  const se = document.scrollingElement || document.documentElement;
  if (se.scrollHeight > se.clientHeight + 10) return se;
  // App-style pages scroll an inner element; pick the scrollable ancestor of the page centre.
  let el: Element | null = document.elementFromPoint(innerWidth / 2, innerHeight / 2);
  while (el && el !== document.body) {
    const cs = getComputedStyle(el);
    if (/(auto|scroll)/.test(cs.overflowY) && el.scrollHeight > el.clientHeight + 10) return el;
    el = el.parentElement;
  }
  return se;
}

function scroll(args: Record<string, any>): string {
  if (args.ref || args.selector) {
    const el = resolveTarget(args);
    center(el);
    showActivity(el);
    return `Scrolled ${describe(el)} into view`;
  }
  const c = scrollContainer();
  const amount = Number(args.pixels) || Math.round(c.clientHeight * 0.85);
  switch (args.direction) {
    case "up":
      c.scrollTop -= amount;
      break;
    case "top":
      c.scrollTop = 0;
      break;
    case "bottom":
      c.scrollTop = c.scrollHeight;
      break;
    default:
      c.scrollTop += amount;
  }
  showActivity();
  return `Scrolled ${args.direction ?? "down"}; now at y=${Math.round(c.scrollTop)} of ${c.scrollHeight - c.clientHeight}`;
}

// Inner elements that scroll on their own (feeds, side panels, modal lists), largest first.
function innerScrollers(limit = 8): Element[] {
  const out: Element[] = [];
  const all = document.body ? document.body.querySelectorAll("*") : [];
  if (all.length > 20000) return out;
  for (const el of Array.from(all)) {
    if (el.scrollHeight <= el.clientHeight + 50 || el.clientHeight < 80) continue;
    const oy = getComputedStyle(el).overflowY;
    if (oy === "auto" || oy === "scroll") out.push(el);
  }
  return out.sort((a, b) => b.scrollHeight - a.scrollHeight).slice(0, limit);
}

// "Show more" / "Load more" / "See all 25" buttons that make a list grow. Only real buttons: links (a "Show all"
// link usually opens another page), form submits and menu buttons are left alone, and so is "Show less".
const MORE_LABEL = /^(show|see|load|view)( \d+)? (more|all)\b/i;
const MAX_MORE_CLICKS = 30;

function moreButtons(): HTMLElement[] {
  return Array.from(document.querySelectorAll<HTMLElement>('button, [role="button"]')).filter((el) => {
    if (el.closest("a[href]") || el.getAttribute("aria-haspopup") || el.getAttribute("aria-expanded") === "true") return false;
    if ((el as HTMLButtonElement).disabled || el.getAttribute("aria-disabled") === "true") return false;
    if (el instanceof HTMLButtonElement && el.type === "submit" && el.form) return false;
    const label = clean(el.innerText || el.getAttribute("aria-label"), 60);
    return MORE_LABEL.test(label) && !/\b(less|fewer)\b/i.test(label) && isVisible(el);
  });
}

// Scrolls the page and its scrollable inner containers to the bottom until their heights and the page
// text stop changing (lazy lists, infinite feeds), or the time cap passes. Restores the scroll positions.
// With clickMore, it also clicks "Show more"-style buttons (see moreButtons) each round.
async function loadAll(args: Record<string, any>): Promise<string> {
  const cap = Math.max(1000, Math.min(Number(args.loadTimeoutMs) || 10_000, 30_000));
  const t0 = Date.now();
  const main = document.scrollingElement || document.documentElement;
  const scrollers = [main, ...innerScrollers().filter((e) => e !== main)];
  const saved = new Map<Element, number>(scrollers.map((e) => [e, e.scrollTop]));
  const measure = () =>
    [document.body?.innerText.length ?? 0, ...scrollers.map((e) => e.scrollHeight)].join(",") + "," + document.querySelectorAll("*").length;
  let last = measure();
  let stable = 0;
  let rounds = 0;
  let clicks = 0;
  const clicked = new Map<string, number>();
  showActivity();
  while (Date.now() - t0 < cap) {
    for (const e of scrollers) {
      if (e.isConnected) e.scrollTop = e.scrollHeight;
    }
    window.dispatchEvent(new Event("scroll"));
    rounds++;
    if (args.clickMore) {
      for (const b of moreButtons().slice(0, 3)) {
        if (clicks >= MAX_MORE_CLICKS) break;
        const label = clean(b.innerText || b.getAttribute("aria-label"), 40);
        click(b);
        clicks++;
        clicked.set(label, (clicked.get(label) ?? 0) + 1);
        stable = 0;
      }
    }
    await sleep(stable ? 400 : 700);
    const now = measure();
    if (now === last) {
      if (++stable >= 3) break;
    } else {
      stable = 0;
      last = now;
    }
  }
  const timedOut = stable < 3;
  for (const [e, y] of saved) if (e.isConnected) e.scrollTop = y;
  let note = timedOut
    ? `Content was still changing after ${Math.round(cap / 1000)}s of scrolling (${rounds} rounds); what follows may be incomplete.`
    : `Scrolled ${rounds} rounds until the content stopped changing (${scrollers.length} scroll area${scrollers.length === 1 ? "" : "s"}).`;
  if (args.clickMore) {
    note += clicks
      ? ` Clicked ${[...clicked].map(([l, n]) => `"${l}"${n > 1 ? ` ${n}x` : ""}`).join(", ")}${clicks >= MAX_MORE_CLICKS ? " (click limit reached)" : ""}.`
      : ' No "Show more"-style button was found.';
  }
  return note;
}

function selectOption(el: Element, option: string): string {
  if (!(el instanceof HTMLSelectElement)) {
    throw new Error(`Not a <select>: ${describe(el)}. For custom dropdowns, click it and then click the option.`);
  }
  const want = option.trim().toLowerCase();
  const opts = Array.from(el.options);
  const match =
    opts.find((o) => o.value === option) ||
    opts.find((o) => o.text.trim().toLowerCase() === want) ||
    opts.find((o) => o.text.trim().toLowerCase().includes(want));
  if (!match) throw new Error(`No option "${option}". Options: ${opts.map((o) => clean(o.text, 30)).join(" | ")}`);
  center(el);
  showActivity(el);
  focusElement(el);
  el.value = match.value;
  match.selected = true;
  fire(el, "input");
  fire(el, "change");
  return `Selected "${clean(match.text)}" in ${describe(el)}`;
}

function setChecked(el: Element, want: boolean): string {
  const current = el instanceof HTMLInputElement ? el.checked : el.getAttribute("aria-checked") === "true";
  if (current === want) return `Already ${want ? "checked" : "unchecked"}: ${describe(el)}`;
  click(el);
  return `Set ${want ? "checked" : "unchecked"}: ${describe(el)}`;
}

function hover(el: Element): string {
  const { x, y } = center(el);
  showActivity(el);
  for (const t of ["pointerover", "pointerenter", "mouseover", "mouseenter", "pointermove", "mousemove"]) {
    const ev = t.endsWith("enter")
      ? new MouseEvent(t, { bubbles: false, clientX: x, clientY: y })
      : null;
    if (ev) el.dispatchEvent(ev);
    else mouse(el, t, x, y);
  }
  return `Hovering over ${describe(el)}`;
}

function waitFor(args: Record<string, any>): Promise<string> {
  const timeout = Math.min(Number(args.timeoutMs) || 10_000, 60_000);
  const check = (): string | null => {
    if (args.selector) {
      let el: Element | null = null;
      try {
        el = document.querySelector(String(args.selector));
      } catch {
        throw new Error(`Invalid CSS selector: ${args.selector}`);
      }
      if (!el) return null;
      if (!args.text) return `Found ${describe(el)}`;
    }
    if (args.text) {
      if (!(document.body?.innerText ?? "").includes(String(args.text))) return null;
      return `Text "${clean(args.text, 60)}" is on the page`;
    }
    return "Condition met";
  };
  return new Promise((resolve, reject) => {
    const first = check();
    if (first) return resolve(first);
    const obs = new MutationObserver(() => {
      try {
        const r = check();
        if (r) {
          done();
          resolve(r);
        }
      } catch (e) {
        done();
        reject(e);
      }
    });
    const timer = setTimeout(() => {
      done();
      reject(new Error(`Timed out after ${timeout}ms waiting for ${args.selector ? `selector ${args.selector}` : ""}${args.text ? ` text "${args.text}"` : ""}`));
    }, timeout);
    const done = () => {
      obs.disconnect();
      clearTimeout(timer);
    };
    obs.observe(document.documentElement, { childList: true, subtree: true, characterData: true, attributes: true });
  });
}

// ---------- file upload ----------

interface UploadFile {
  name: string;
  type: string;
  data: Uint8Array;
}

// Does the file match the input's accept attribute (".pdf", "image/*", "text/plain")? Only used for a warning:
// a real file picker lets the user choose "All files" too.
function matchesAccept(accept: string, f: UploadFile): boolean {
  const tokens = accept.split(",").map((t) => t.trim().toLowerCase()).filter(Boolean);
  if (!tokens.length) return true;
  const name = f.name.toLowerCase();
  const type = f.type.toLowerCase();
  return tokens.some((t) =>
    t.startsWith(".") ? name.endsWith(t) : t.endsWith("/*") ? type.startsWith(t.slice(0, -1)) : type === t
  );
}

function uploadFiles(el: Element, files: UploadFile[]): string {
  if (!(el instanceof HTMLInputElement) || el.type !== "file") {
    throw new Error(`Not a file input: ${describe(el)}. Target an element whose snapshot role is "file-input".`);
  }
  if (el.disabled) throw new Error(`The file input is disabled: ${describe(el)}`);
  if (!Array.isArray(files) || !files.length) throw new Error("No files given");
  if (files.length > 1 && !el.multiple) {
    throw new Error(`This file input takes one file (no "multiple" attribute); ${files.length} were given.`);
  }
  center(el);
  showActivity(el);
  // File and DataTransfer are DOM objects, so the page's scripts see them through the same underlying object;
  // the bytes are copied into the Blob here, in the content script.
  const dt = new DataTransfer();
  for (const f of files) dt.items.add(new File([f.data as BlobPart], f.name, { type: f.type, lastModified: Date.now() }));
  el.files = dt.files;
  el.dispatchEvent(new Event("input", { bubbles: true, composed: true }));
  el.dispatchEvent(new Event("change", { bubbles: true, composed: true }));
  const list = files.map((f) => `${f.name} (${f.data.length} bytes, ${f.type})`).join(", ");
  let detail = `Put ${files.length === 1 ? "1 file" : `${files.length} files`} into ${describe(el)}: ${list}`;
  const accept = el.getAttribute("accept");
  const off = accept ? files.filter((f) => !matchesAccept(accept, f)) : [];
  if (off.length) {
    detail += `\nWarning: the input's accept="${clean(accept, 80)}" does not cover ${off.map((f) => f.name).join(", ")}; the site may reject it.`;
  }
  return detail;
}

// ---------- dispatch ----------

async function handle(msg: DriverRequest): Promise<unknown> {
  const a = msg.args ?? {};
  switch (msg.fc) {
    case "snapshot":
      return snapshot(a);
    case "click":
      return { detail: click(resolveTarget(a)) };
    case "type": {
      const el = resolveTarget(a);
      const text = String(a.text ?? "");
      const keys = a.typing === "keys";
      if (keys) await typeKeys(el, text, !!a.append, Math.max(0, Math.min(Number(a.keyDelayMs ?? 30), 500)));
      else await typeText(el, text, !!a.append);
      let detail = `Typed ${text.length} characters${keys ? " key by key" : ""} into ${describe(el)}`;
      if (a.submit) {
        const form = (el as HTMLInputElement).form;
        if (form) {
          form.requestSubmit();
          detail += " and submitted the form";
        } else {
          detail += `; ${pressKey(el, "Enter")}`;
        }
      }
      return { detail };
    }
    case "press-key": {
      const el = a.ref || a.selector ? resolveTarget(a) : document.activeElement || document.body;
      // Focus is inside an iframe: the key belongs to that frame's document.
      if (!(a.ref || a.selector) && el.matches(FRAMES) && frameIdOf(el) > 0) return { delegate: frameIdOf(el) };
      return { detail: pressKey(el, String(a.key)) };
    }
    case "indicate":
      showActivity();
      return {};
    case "select":
      return { detail: selectOption(resolveTarget(a), String(a.option)) };
    case "set-checked":
      return { detail: setChecked(resolveTarget(a), !!a.checked) };
    case "hover":
      return { detail: hover(resolveTarget(a)) };
    case "scroll":
      return { detail: scroll(a) };
    case "wait-for":
      return { detail: await waitFor(a) };
    case "load-all":
      return { detail: await loadAll(a) };
    case "upload-file":
      return { detail: uploadFiles(resolveTarget(a), a.files) };
    case "password-prompt":
      return promptCommand(String(a.phase), Number(a.tabId));
    case "ping":
      return { pong: true };
  }
  throw new Error(`Unknown driver command ${msg.fc}`);
}
