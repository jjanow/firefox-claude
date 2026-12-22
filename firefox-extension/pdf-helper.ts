// Runs in pdf-helper.html, a tab the background page opens in a container (container-fetch.ts). A fetch from here uses
// that container's cookies. It does what the background page asks, one message at a time, and decides nothing itself.
import { HELPER_PORT, answerOf, type Answer, type HelperReply, type HelperRequest } from "./pdf-answer";

const port = browser.runtime.connect({ name: HELPER_PORT + location.hash.slice(1) });
let answer: Answer | undefined;

port.onMessage.addListener(async (msg: object) => {
  const req = msg as HelperRequest;
  let reply: HelperReply;
  try {
    if (req.url !== undefined) {
      answer = answerOf(await fetch(req.url, { credentials: "include", cache: "no-store" }));
      const { url, ok, status, type, length } = answer;
      reply = { head: { url, ok, status, type, length } };
    } else {
      reply = { chunk: await answer!.read() };
    }
  } catch {
    reply = { failed: true };
  }
  port.postMessage(reply);
});

// Nobody waits for this page (restored with a session, or the add-on reloaded): it has no use, so it closes.
port.onDisconnect.addListener(async () => {
  const tab = await browser.tabs.getCurrent();
  if (tab?.id !== undefined) await browser.tabs.remove(tab.id);
});
