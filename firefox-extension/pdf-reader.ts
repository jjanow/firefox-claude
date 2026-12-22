// Reads the PDF a tab shows. Firefox keeps add-ons out of its built-in PDF viewer, so the background page asks the
// server for the tab's address again and extracts the text with a bundled pdf.js (dist/pdf.js, loaded on first use).
//
// Callers check access to the tab first; checkUrl repeats that check on the address the server finally answered
// from, before any of the answer is read. Only the tab's own address is ever fetched, never one from the caller.
import type { PDFDocumentLoadingTask, PDFDocumentProxy } from "pdfjs-dist";
import { withTimeout } from "./dialogs";

const MAX_PDF_BYTES = 50 * 1024 * 1024;
// Together these stay under the 45 s the MCP server waits for get-tab-content.
const FETCH_TIMEOUT_MS = 15_000;
const OPEN_TIMEOUT_MS = 8_000;
const TEXT_BUDGET_MS = 10_000;
const SIGNATURE_WITHIN = 1024;
const PDF_JS = "/dist/pdf.js";
const PDF_WORKER = "/dist/pdf.worker.js";
const PDF_CMAPS = "/dist/cmaps/";
// The last PDF stays open this long after its last use, so reading it in pieces does not download it every time.
const KEEP_OPEN_MS = 3 * 60_000;
const DEFAULT_COOKIE_STORE = "firefox-default";

interface OpenPdf {
  tabId: number;
  tabUrl: string;
  finalUrl: string;
  notes: string[];
  doc: PDFDocumentProxy;
  worker: Worker;
  pages: Map<number, string>;
  timer?: ReturnType<typeof setTimeout>;
  users: number; // calls reading it right now (several sessions can ask at once)
}
let open: OpenPdf | undefined;

export interface PdfText {
  text: string;
  note: string;
}

function drop(pdf: OpenPdf | undefined) {
  if (!pdf) return;
  clearTimeout(pdf.timer);
  if (open === pdf) open = undefined;
  if (pdf.users === 0) pdf.worker.terminate(); // otherwise the last reader does it
}

function forgetTab(tabId: number) {
  if (open?.tabId === tabId) drop(open);
}
browser.webNavigation.onCommitted.addListener((d) => {
  if (d.frameId === 0) forgetTab(d.tabId);
});
browser.tabs.onRemoved.addListener(forgetTab);

export function parsePages(v: unknown): { first: number; last?: number } | undefined {
  if (v === undefined || v === null || v === "") return undefined;
  const m = /^\s*(\d{1,6})\s*(-\s*(\d{1,6})?)?\s*$/.exec(String(v));
  const first = m ? Number(m[1]) : 0;
  const last = m?.[2] ? (m[3] ? Number(m[3]) : undefined) : first;
  if (!m || first < 1 || (last !== undefined && last < first)) throw new Error('pages must be a page or a range, like "3", "3-7" or "3-"');
  return { first, last };
}

export async function readPdf(tab: browser.tabs.Tab, pagesArg: unknown, checkUrl: (url: string) => Promise<void>): Promise<PdfText> {
  const range = parsePages(pagesArg);
  let pdf = open;
  if (!pdf || pdf.tabId !== tab.id || pdf.tabUrl !== tab.url) {
    pdf = await load(tab, checkUrl);
    drop(open);
    open = pdf;
  }
  pdf.users++;
  clearTimeout(pdf.timer);
  try {
    await checkUrl(pdf.finalUrl); // for a PDF kept open: the user may have changed the grants or the deny list since
    return await extract(pdf, range);
  } catch (e) {
    if (e instanceof Error && e.message === "timed out") {
      drop(pdf); // the worker is stuck on that page
      throw new Error("The PDF took too long to read. Try fewer or other pages with the pages argument.");
    }
    throw e;
  } finally {
    const p = pdf;
    p.users--;
    clearTimeout(p.timer);
    if (open === p) p.timer = setTimeout(() => drop(p), KEEP_OPEN_MS);
    else if (p.users === 0) p.worker.terminate();
  }
}

async function load(tab: browser.tabs.Tab, checkUrl: (url: string) => Promise<void>): Promise<OpenPdf> {
  // The background page has the cookies of normal (no container, not private) tabs only. A container tab's PDF is
  // asked for without any cookies, so that it can never be some other account's document.
  if (tab.incognito) {
    throw new Error("This tab is in a private window. A PDF there can't be read: the add-on would have to download it again outside the private session.");
  }
  const container = tab.cookieStoreId !== DEFAULT_COOKIE_STORE;
  const hint = container
    ? " The tab is in a container, whose sign-ins the add-on can't use, so it asked without cookies. Opening the PDF in a tab without a container may work."
    : " It may need a form submission, be a one-time link, or the sign-in may have expired. capture-tab-screenshot shows what is on screen.";
  const tabUrl = tab.url!;
  const { bytes, finalUrl } = await download(tabUrl, container, hint, checkUrl);
  const { doc, worker } = await openDocument(bytes);
  const now = await browser.tabs.get(tab.id!).catch(() => undefined);
  if (now?.url !== tabUrl) {
    worker.terminate();
    throw new Error("The tab went to another page (or was closed) while its PDF was being read. Try again.");
  }
  const notes = container
    ? ["the tab is in a container, so this copy was downloaded without cookies: it may differ from what the tab shows"]
    : [];
  return { tabId: tab.id!, tabUrl, finalUrl, notes, doc, worker, pages: new Map(), users: 0 };
}

async function download(url: string, anonymous: boolean, hint: string, checkUrl: (url: string) => Promise<void>) {
  const abort = new AbortController();
  const timer = setTimeout(() => abort.abort(), FETCH_TIMEOUT_MS);
  try {
    let res: Response;
    try {
      res = await fetch(url, { credentials: anonymous ? "omit" : "include", cache: "no-store", signal: abort.signal });
    } catch (e) {
      if (abort.signal.aborted) throw e;
      // Firefox itself refuses a redirect to a site without a grant, and does not say where it led.
      throw new Error(`Downloading this tab's PDF again failed: a network error, or the server redirected to a site the user has not granted.${hint}`);
    }
    await checkUrl(res.url);
    if (!res.ok) throw new Error(`The server answered ${res.status} when asked for this tab's PDF again.${hint}`);
    const tooBig = () => new Error(`The PDF is larger than ${MAX_PDF_BYTES / 1024 / 1024} MB, the most the add-on reads.`);
    if (Number(res.headers.get("content-length")) > MAX_PDF_BYTES) throw tooBig();
    // The signature, not the content type or the name, says what it is. It may follow a little junk.
    const notPdf = () => {
      const type = (res.headers.get("content-type") ?? "").split(";")[0].trim().slice(0, 60) || "no content type";
      return new Error(
        `Firefox does not let extensions read this tab, and asking the server for its address again did not give a PDF (${type}).${hint}`
      );
    };
    let head = "";
    const chunks: Uint8Array[] = [];
    let size = 0;
    const reader = res.body!.getReader();
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.length;
      if (size > MAX_PDF_BYTES) throw tooBig();
      chunks.push(value);
      if (head.length < SIGNATURE_WITHIN) {
        head += new TextDecoder("latin1").decode(value.subarray(0, SIGNATURE_WITHIN - head.length));
        if (head.length >= SIGNATURE_WITHIN && !head.includes("%PDF-")) throw notPdf();
      }
    }
    if (!head.includes("%PDF-")) throw notPdf();
    const bytes = new Uint8Array(size);
    let at = 0;
    for (const c of chunks) {
      bytes.set(c, at);
      at += c.length;
    }
    return { bytes, finalUrl: res.url };
  } catch (e) {
    if (abort.signal.aborted) throw new Error(`Downloading this tab's PDF again took longer than ${FETCH_TIMEOUT_MS / 1000} s.`);
    throw e;
  } finally {
    clearTimeout(timer);
    abort.abort(); // stops a body that was refused half-way
  }
}

async function openDocument(data: Uint8Array): Promise<{ doc: PDFDocumentProxy; worker: Worker }> {
  const pdfjs: typeof import("pdfjs-dist") = await withTimeout(import(browser.runtime.getURL(PDF_JS)), 3_000, "the add-on's pdf.js did not load");
  const worker = new Worker(browser.runtime.getURL(PDF_WORKER), { type: "module" });
  try {
    const task: PDFDocumentLoadingTask = pdfjs.getDocument({
      data,
      worker: pdfjs.PDFWorker.create({ port: worker as any }),
      // Text only: no fonts, images or rendering. The character maps (for East Asian PDFs) are in the add-on.
      cMapUrl: browser.runtime.getURL(PDF_CMAPS),
      disableFontFace: true,
      useSystemFonts: false,
      useWasm: false,
      disableWorkerRendering: true,
      verbosity: 0,
    } as any);
    return { doc: await withTimeout(task.promise, OPEN_TIMEOUT_MS), worker };
  } catch (e) {
    worker.terminate();
    const err = e as Error;
    if (err?.name === "PasswordException") throw new Error("This PDF is encrypted and needs a password, so its text can't be read.");
    if (err?.message === "timed out") throw new Error("The PDF took too long to open.");
    throw new Error(`The PDF could not be opened: ${err?.message ?? err}`);
  }
}

async function extract(pdf: OpenPdf, range: { first: number; last?: number } | undefined): Promise<PdfText> {
  const total = pdf.doc.numPages;
  const first = range?.first ?? 1;
  if (first > total) throw new Error(`The PDF has ${total} page${total === 1 ? "" : "s"}; there is no page ${first}`);
  const wanted = Math.min(range?.last ?? total, total);
  const deadline = Date.now() + TEXT_BUDGET_MS;
  let last = first - 1;
  let hasText = false;
  const parts: string[] = [];
  while (last < wanted && (last < first || Date.now() < deadline)) {
    const n = ++last;
    let t = pdf.pages.get(n);
    if (t === undefined) {
      try {
        t = await withTimeout(pageText(pdf.doc, n), Math.max(1_000, deadline - Date.now()));
      } catch (e) {
        if (!parts.length || !(e instanceof Error && e.message === "timed out")) throw e;
        drop(pdf); // stuck on this page: give what there is, and start afresh next time
        last--;
        break;
      }
      pdf.pages.set(n, t);
    }
    if (t) hasText = true;
    parts.push(`[Page ${n} of ${total}]\n${t || "(no text on this page)"}`);
  }
  const span = first === last ? `page ${first}` : `pages ${first}-${last}`;
  if (!hasText) {
    throw new Error(
      `The PDF has ${total} page${total === 1 ? "" : "s"}, but there is no text on ${span} (scanned images?). ` +
        "capture-tab-screenshot shows what is on screen."
    );
  }
  const notes = [`PDF, ${total} page${total === 1 ? "" : "s"} in total; this is ${span}`, ...pdf.notes];
  if (last < wanted) notes.push(`stopped at page ${last} to save time: go on with pages "${last + 1}-"`);
  return { text: parts.join("\n\n"), note: notes.join("; ") };
}

async function pageText(doc: PDFDocumentProxy, n: number): Promise<string> {
  const page = await doc.getPage(n);
  try {
    const { items } = await page.getTextContent();
    let s = "";
    for (const i of items) if ("str" in i) s += i.str + (i.hasEOL ? "\n" : "");
    return s.trim();
  } finally {
    page.cleanup();
  }
}
