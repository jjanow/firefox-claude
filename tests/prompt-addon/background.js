browser.runtime.onMessage.addListener((msg, sender) => {
  if (msg === "tab") return Promise.resolve(sender.tab.id);
  return browser.tabs.sendMessage(sender.tab.id, msg, { frameId: 0 });
});
