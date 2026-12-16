import { NativeClient } from "./native-client";
import { MessageHandler } from "./message-handler";
import { grantCaptureConsent, revokeCaptureConsent, showConsentGrantedFeedback } from "./capture-consent";

const client = new NativeClient();
const handler = new MessageHandler();
client.onRequest((req) => handler.handle(req));
client.connect();

// The options page asks for the bridge status. Only accept this from our own pages.
browser.runtime.onMessage.addListener((msg: any, sender) => {
  if (sender.id !== browser.runtime.id || sender.tab?.url?.startsWith(browser.runtime.getURL("")) === false) return undefined;
  if (msg?.type === "get-bridge-status") return Promise.resolve(client.status);
  return undefined;
});

// Clicking the toolbar button grants "activeTab" for that tab, which screenshot capture runs on.
browser.browserAction.onClicked.addListener(async (tab) => {
  if (tab.id === undefined) return;
  grantCaptureConsent(tab.id, tab.url);
  await showConsentGrantedFeedback(tab.id);
});
browser.tabs.onUpdated.addListener((tabId) => revokeCaptureConsent(tabId), { properties: ["url"] });
browser.tabs.onRemoved.addListener((tabId) => revokeCaptureConsent(tabId));

// Show the options page once, on the first install. A temporary add-on (the autoload setup loads it that way at every
// Firefox start) gets reason "install" each time, so remember that the page was shown and skip it once sites are allowed.
browser.runtime.onInstalled.addListener(async (details) => {
  if (details.reason !== "install") return;
  const { welcomeShown } = await browser.storage.local.get("welcomeShown");
  const { origins = [] } = await browser.permissions.getAll();
  if (welcomeShown || origins.length > 0) return;
  await browser.storage.local.set({ welcomeShown: true });
  browser.runtime.openOptionsPage();
});
