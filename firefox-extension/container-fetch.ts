// Downloads a PDF with the sign-ins of a container. The background page only has the cookies of tabs without one, so it
// opens one of the add-on's own pages (pdf-helper.html) in the container, in the background, and lets that page fetch.
// The add-on never handles the cookies themselves. The tab is closed as soon as the download ends, however it ends.
import { withTimeout } from "./dialogs";
import { HELPER_PORT, type Answer, type HelperReply, type HelperRequest } from "./pdf-answer";

const HELPER_PAGE = browser.runtime.getURL("pdf-helper.html");
const START_TIMEOUT_MS = 5_000;

// Something went wrong with the helper tab, not with the server.
export class HelperTabError extends Error {}

const waiting = new Map<string, (port: browser.runtime.Port) => void>();
browser.runtime.onConnect.addListener((port) => {
  if (!port.name.startsWith(HELPER_PORT)) return;
  const id = port.name.slice(HELPER_PORT.length);
  const take = port.sender?.url?.startsWith(HELPER_PAGE) ? waiting.get(id) : undefined;
  waiting.delete(id);
  if (take) take(port);
  else port.disconnect();
});

export const isHelperTab = (tab: browser.tabs.Tab) => tab.url?.startsWith(HELPER_PAGE) === true;

async function closeHelper(tabId: number) {
  // Leaving the page first, and waiting until it is left, keeps it out of Firefox's list of recently closed tabs.
  await browser.tabs.update(tabId, { url: "about:blank", loadReplace: true }).catch(() => {});
  for (let i = 0; i < 20 && (await browser.tabs.get(tabId).catch(() => undefined))?.url?.startsWith(HELPER_PAGE); i++) {
    await new Promise((r) => setTimeout(r, 50));
  }
  await browser.tabs.remove(tabId).catch(() => {});
}

// Asks for url in the container of `tab`. The helper tab lives until `signal` aborts: abort it when done, too.
export async function fetchInContainer(tab: browser.tabs.Tab, url: string, signal: AbortSignal): Promise<Answer> {
  const id = crypto.randomUUID();
  const connected = new Promise<browser.runtime.Port>((resolve) => waiting.set(id, resolve));
  let fail!: (e: Error) => void;
  const failed = new Promise<never>((_, reject) => (fail = reject));
  failed.catch(() => {}); // it may fail while nobody is asking
  let helperId: number | undefined;
  signal.addEventListener("abort", () => {
    waiting.delete(id);
    fail(new Error("stopped"));
    if (helperId !== undefined) void closeHelper(helperId);
  });

  try {
    // Popup windows take no further tabs; Firefox then picks a window.
    const win = await browser.windows.get(tab.windowId!);
    const helper = await browser.tabs.create({
      url: `${HELPER_PAGE}#${id}`,
      active: false,
      cookieStoreId: tab.cookieStoreId,
      ...(win.type === "normal" ? { windowId: win.id } : {}),
    });
    helperId = helper.id!;
  } catch (e) {
    throw new HelperTabError(`Could not open a helper tab in this tab's container to download the PDF: ${(e as Error)?.message ?? e}`);
  }
  if (signal.aborted) void closeHelper(helperId); // it was not there yet when the signal came

  const port = await Promise.race([
    failed,
    withTimeout(connected, START_TIMEOUT_MS).catch(() => {
      throw new HelperTabError("The helper tab that downloads the PDF in this tab's container did not start. Try again.");
    }),
  ]);
  port.onDisconnect.addListener(() => fail(new HelperTabError("The helper tab that was downloading the PDF was closed too early. Try again.")));
  let onReply: (r: HelperReply) => void = () => {};
  port.onMessage.addListener((m) => onReply(m as HelperReply));
  const ask = async (req: HelperRequest) => {
    const reply = new Promise<HelperReply>((resolve) => (onReply = resolve));
    port.postMessage(req);
    const r = await Promise.race([failed, reply]);
    if (r.failed) throw new Error("the request failed");
    return r;
  };
  const { head } = await ask({ url });
  return { ...head!, read: async () => (await ask({})).chunk };
}
