const BRIDGE_BASE = "http://127.0.0.1:17866";

const pill = document.getElementById("statusPill");
const nowBar = document.getElementById("nowBar");
const urlInput = document.getElementById("urlInput");
const qualSel = document.getElementById("qualSel");
const chkTrans = document.getElementById("chkTrans");
const chkDm = document.getElementById("chkDm");
const chkProxy = document.getElementById("chkProxy");
const playBtn = document.getElementById("playBtn");
const sniffBtn = document.getElementById("sniffBtn");
const splitBtn = document.getElementById("splitBtn");
const recBtn = document.getElementById("recBtn");
const sniffBox = document.getElementById("sniffBox");
const sniffHdr = document.getElementById("sniffHdr");
const sniffSel = document.getElementById("sniffSel");
const sniffPlayBtn = document.getElementById("sniffPlayBtn");
const msgBox = document.getElementById("msgBox");

let splitLeftUrl = "";

function setMsg(text, cls = "") {
  msgBox.textContent = text;
  msgBox.className = "msg" + (cls ? " " + cls : "");
}

function updateSplitButton() {
  if (splitLeftUrl) {
    splitBtn.textContent = "📺 启动双屏";
    splitBtn.classList.add("active");
    splitBtn.title = `左屏已存：${splitLeftUrl}；点击与当前页左右分屏`;
  } else {
    splitBtn.textContent = "📺 设为左屏";
    splitBtn.classList.remove("active");
    splitBtn.title = "先点设为左屏，换另一个标签页再点启动左右双屏";
  }
}

async function init() {
  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (tab && tab.url && tab.url.startsWith("http")) {
      urlInput.value = tab.url;
      if (/youtube\.com|youtu\.be|twitch\.tv/i.test(tab.url)) {
        chkProxy.checked = true;
      }
    }
  } catch (_e) {}

  try {
    chrome.storage.local.get(["splitLeftUrl"], (res) => {
      splitLeftUrl = (res && res.splitLeftUrl) || "";
      updateSplitButton();
    });
  } catch (_e) {}

  try {
    const r = await fetch(`${BRIDGE_BASE}/health`);
    const d = await r.json();
    if (r.ok && d.ok) {
      pill.textContent = `● 已连接 v${d.version}`;
      pill.className = "pill ok";
      const np = d.now_playing || {};
      if (np.platform || np.title) {
        const recMark = np.recording ? "● 录制中 · " : "";
        nowBar.textContent = `正在播放：${recMark}${np.platform || ""} ${np.quality || ""} ${np.title || ""}`.trim();
        nowBar.classList.add("show");
      }
      if (np.recording) {
        recBtn.textContent = "■ 停录";
        recBtn.classList.add("rec");
      }
    } else {
      throw new Error("bad health");
    }
  } catch (_e) {
    pill.textContent = "○ 桌面端未启动";
    pill.className = "pill off";
    setMsg("请先打开桌面端 LivePot（启动后自动监听 127.0.0.1:17866）。", "err");
  }
}

async function sendPlay(url, quality) {
  playBtn.disabled = true;
  setMsg("正在发往 LivePot…");
  try {
    const payload = { url, quality: quality || "smart" };
    if (chkTrans.checked) payload.translate = true;
    if (chkDm.checked) payload.danmaku = true;
    if (chkProxy.checked) payload.proxy = true;

    const r = await fetch(`${BRIDGE_BASE}/play`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
    const d = await r.json().catch(() => ({}));
    if (r.ok && d.ok) {
      setMsg(`已发送到 LivePot（${d.platform} · ${d.quality}），PotPlayer 正在秒开！`, "ok");
    } else {
      setMsg(d.error || "发送失败，请检查链接。", "err");
    }
  } catch (_e) {
    setMsg("无法连接本机 LivePot（127.0.0.1:17866），请先打开 LivePot 主窗口。", "err");
  } finally {
    playBtn.disabled = false;
  }
}

playBtn.addEventListener("click", () => {
  const url = (urlInput.value || "").trim();
  if (!url) {
    setMsg("请先打开一个视频或直播间页面。", "err");
    return;
  }
  sendPlay(url, qualSel.value || "smart");
});

sniffBtn.addEventListener("click", async () => {
  const url = (urlInput.value || "").trim();
  if (!url) {
    setMsg("请先输入或打开需要嗅探的网页。", "err");
    return;
  }
  sniffBtn.disabled = true;
  setMsg("正在三层嗅探当前网页视频流（.m3u8 / .mp4 / iframe）…");
  try {
    const r = await fetch(`${BRIDGE_BASE}/sniff`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url, proxy: chkProxy.checked })
    });
    const d = await r.json().catch(() => ({}));
    if (r.ok && d.ok && Array.isArray(d.streams) && d.streams.length > 0) {
      sniffSel.innerHTML = "";
      d.streams.forEach((st) => {
        const opt = document.createElement("option");
        opt.value = st.name;
        opt.textContent = st.label;
        sniffSel.appendChild(opt);
      });
      sniffHdr.textContent = `发现 ${d.streams.length} 条可播流（${d.source}）：`;
      sniffBox.classList.add("show");
      setMsg(`嗅探成功：${d.title || "当前网页"}（选流后点「播此流」即进 PotPlayer）`, "ok");
    } else {
      sniffBox.classList.remove("show");
      setMsg(d.error || "未在该网页发现公开视频流（若需登录或 DRM 加密则不绕过）。", "err");
    }
  } catch (_e) {
    setMsg("嗅探请求失败：请确认桌面端 LivePot 正在运行。", "err");
  } finally {
    sniffBtn.disabled = false;
  }
});

sniffPlayBtn.addEventListener("click", () => {
  const url = (urlInput.value || "").trim();
  const chosen = sniffSel.value || "sniff:0";
  if (url) sendPlay(url, chosen);
});

splitBtn.addEventListener("click", async () => {
  const url = (urlInput.value || "").trim();
  if (!url) {
    setMsg("当前页无有效链接。", "err");
    return;
  }
  if (!splitLeftUrl || splitLeftUrl === url) {
    splitLeftUrl = url;
    try { chrome.storage.local.set({ splitLeftUrl }); } catch (_e) {}
    updateSplitButton();
    setMsg("已设为分屏左屏！切换到第二个直播间标签页再点「启动双屏」。", "ok");
    return;
  }
  splitBtn.disabled = true;
  setMsg("正在启动左右 50% 双屏同看…");
  try {
    const r = await fetch(`${BRIDGE_BASE}/split`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ urls: [splitLeftUrl, url], quality: qualSel.value || "smart" })
    });
    const d = await r.json().catch(() => ({}));
    if (r.ok && d.ok) {
      splitLeftUrl = "";
      try { chrome.storage.local.remove("splitLeftUrl"); } catch (_e) {}
      updateSplitButton();
      setMsg("左右双屏 PotPlayer 已启动！", "ok");
    } else {
      setMsg(d.error || "分屏启动失败。", "err");
    }
  } catch (_e) {
    setMsg("无法连接本机 LivePot（127.0.0.1:17866）。", "err");
  } finally {
    splitBtn.disabled = false;
  }
});

recBtn.addEventListener("click", async () => {
  recBtn.disabled = true;
  try {
    const r = await fetch(`${BRIDGE_BASE}/record`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: "toggle" })
    });
    const d = await r.json().catch(() => ({}));
    if (r.ok && d.ok) {
      if (d.recording) {
        recBtn.textContent = "■ 停录";
        recBtn.classList.add("rec");
        setMsg("已远程开启当前直播无损录制（.ts）！", "ok");
      } else {
        recBtn.textContent = "● 录制";
        recBtn.classList.remove("rec");
        setMsg(d.msg || "已停止录制。", "ok");
      }
    } else {
      setMsg(d.error || "录制控制失败。", "err");
    }
  } catch (_e) {
    setMsg("无法连接本机 LivePot（127.0.0.1:17866）。", "err");
  } finally {
    recBtn.disabled = false;
  }
});

init();
