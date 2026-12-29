const BRIDGE_BASE = "http://127.0.0.1:17866";

chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.removeAll(() => {
    chrome.contextMenus.create({
      id: "livepot-play-link",
      title: "⚡ 用 LivePot (PotPlayer) 播放此链接",
      contexts: ["link"]
    });
    chrome.contextMenus.create({
      id: "livepot-play-page",
      title: "⚡ 用 LivePot (PotPlayer) 播放当前页面",
      contexts: ["page"]
    });
  });
});

async function sendToLivePot(url, quality = "smart") {
  try {
    const resp = await fetch(`${BRIDGE_BASE}/play`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url, quality })
    });
    const data = await resp.json().catch(() => ({}));
    if (resp.ok && data.ok) {
      chrome.action.setBadgeBackgroundColor({ color: "#16A34A" });
      chrome.action.setBadgeText({ text: "OK" });
    } else {
      chrome.action.setBadgeBackgroundColor({ color: "#DC2626" });
      chrome.action.setBadgeText({ text: "ERR" });
    }
  } catch (_err) {
    chrome.action.setBadgeBackgroundColor({ color: "#EA580C" });
    chrome.action.setBadgeText({ text: "OFF" });
  }
  setTimeout(() => chrome.action.setBadgeText({ text: "" }), 2800);
}

chrome.contextMenus.onClicked.addListener((info, tab) => {
  const target = info.menuItemId === "livepot-play-link"
    ? info.linkUrl
    : (info.pageUrl || (tab && tab.url) || "");
  if (target) {
    sendToLivePot(target, "smart");
  }
});
