for (const b of document.querySelectorAll("button")) {
  b.addEventListener("click", (e) => browser.runtime.sendMessage(`${b.id} trusted:${e.isTrusted}`));
}
