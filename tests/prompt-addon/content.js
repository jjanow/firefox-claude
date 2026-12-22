// Puts up the same structure as the real prompt; the page's ?prompt= picks a variant.
(async () => {
  const kind = new URLSearchParams(location.search).get("prompt") || "none";
  if (kind === "none" || kind.startsWith("page-")) return;
  const tabId = (await browser.runtime.sendMessage("tab")) + (kind === "other-tab" ? 1 : 0);
  const edge = kind === "bottom" ? "bottom" : "top";
  const show = () => {
    const host = document.createElement("com-1password-uso");
    const frame = document.createElement("iframe");
    frame.style.cssText =
      `all: initial; position: fixed; ${edge}: 0; left: 50%; transform: translate(-50%, 0%); width: 100%; max-width: 420px; ` +
      `height: ${kind === "list-open" ? 550 : 112}px; z-index: 2147483647`;
    frame.src = browser.runtime.getURL(`inline/universal-sign-on/universal-sign-on.html?tabId=${tabId}&position=${edge}`);
    host.attachShadow({ mode: "closed" }).appendChild(frame);
    host.setAttribute("popover", "manual");
    host.style.cssText = "border: 0; padding: 0; margin: 0; background: none";
    document.documentElement.appendChild(host);
    host.showPopover();
    browser.runtime.onMessage.addListener((m) => {
      document.getElementById("out").textContent = m;
      if (m.startsWith("sign-in")) host.remove();
    });
  };
  show();
  if (kind === "two") show();
})();
