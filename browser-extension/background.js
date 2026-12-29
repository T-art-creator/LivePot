const BRIDGE_BASE = "http://127.0.0.1:17866";

chrome.runtime.onInstalled.addListener(() => {
  chrome.contextMenus.removeAll(() => {
    chrome.contextMenus.create({
      id: "livepot-play-link",
      title: "⚡ 用 LivePot (PotPlayer) 播放此链接",
      contexts: ["link"]
    });
    chrome.contextMenus.create({
      id: "livepot-play-media",
      title: "⚡ 用 LivePot (PotPlayer) 播放此视频",
      contexts: ["video", "audio"]
    });
    chrome.contextMenus.create({
      id: "livepot-play-page",
      title: "⚡ 用 LivePot (PotPlayer) 播放当前页面",
      contexts: ["page"]
    });
    chrome.contextMenus.create({
      id: "livepot-split-left",
      title: "📺 设为 LivePot 分屏左屏",
      contexts: ["page", "link"]
    });
    chrome.contextMenus.create({
      id: "livepot-split-launch",
      title: "📺 与已存左屏左右分屏同看",
      contexts: ["page", "link"]
    });
  });
});

function flashBadge(text, color) {
  chrome.action.setBadgeBackgroundColor({ color });
  chrome.action.setBadgeText({ text });
  setTimeout(() => chrome.action.setBadgeText({ text: "" }), 2800);
}

async function sendToLivePot(url, quality = "smart") {
  try {
    const resp = await fetch(`${BRIDGE_BASE}/play`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url, quality })
    });
    const data = await resp.json().catch(() => ({}));
    if (resp.ok && data.ok) {
      flashBadge("OK", "#16A34A");
    } else {
      flashBadge("ERR", "#DC2626");
    }
  } catch (_err) {
    flashBadge("OFF", "#EA580C");
  }
}

async function sendSplitToLivePot(leftUrl, rightUrl, quality = "smart") {
  try {
    const resp = await fetch(`${BRIDGE_BASE}/split`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ urls: [leftUrl, rightUrl], quality })
    });
    const data = await resp.json().catch(() => ({}));
    if (resp.ok && data.ok) {
      flashBadge("2X", "#2563EB");
    } else {
      flashBadge("ERR", "#DC2626");
    }
  } catch (_err) {
    flashBadge("OFF", "#EA580C");
  }
}

chrome.contextMenus.onClicked.addListener((info, tab) => {
  const target = info.linkUrl || info.srcUrl || info.pageUrl || (tab && tab.url) || "";
  if (!target) return;

  if (info.menuItemId === "livepot-split-left") {
    chrome.storage.local.set({ splitLeftUrl: target }, () => flashBadge("L", "#2563EB"));
    return;
  }
  if (info.menuItemId === "livepot-split-launch") {
    chrome.storage.local.get(["splitLeftUrl"], (res) => {
      const left = res && res.splitLeftUrl;
      if (left && left !== target) {
        sendSplitToLivePot(left, target, "smart");
        chrome.storage.local.remove("splitLeftUrl");
      } else {
        chrome.storage.local.set({ splitLeftUrl: target }, () => flashBadge("L", "#2563EB"));
      }
    });
    return;
  }
  sendToLivePot(target, "smart");
});

chrome.commands.onCommand.addListener(async (command) => {
  if (command !== "play-current-tab") return;
  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (tab && tab.url && tab.url.startsWith("http")) {
      sendToLivePot(tab.url, "smart");
    }
  } catch (_err) {}
});
