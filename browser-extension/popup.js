const BRIDGE_BASE = "http://127.0.0.1:17866";

const pill = document.getElementById("statusPill");
const urlInput = document.getElementById("urlInput");
const qualSel = document.getElementById("qualSel");
const chkTrans = document.getElementById("chkTrans");
const chkDm = document.getElementById("chkDm");
const playBtn = document.getElementById("playBtn");
const msgBox = document.getElementById("msgBox");

function setMsg(text, cls = "") {
  msgBox.textContent = text;
  msgBox.className = "msg" + (cls ? " " + cls : "");
}

async function init() {
  try {
    const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
    if (tab && tab.url && tab.url.startsWith("http")) {
      urlInput.value = tab.url;
    }
  } catch (_e) {}

  try {
    const r = await fetch(`${BRIDGE_BASE}/health`);
    const d = await r.json();
    if (r.ok && d.ok) {
      pill.textContent = `● 已连接 v${d.version}`;
      pill.className = "pill ok";
    } else {
      throw new Error("bad health");
    }
  } catch (_e) {
    pill.textContent = "○ 桌面端未启动";
    pill.className = "pill off";
    setMsg("请先打开桌面端 LivePot（启动后自动监听 127.0.0.1:17866）。", "err");
  }
}

playBtn.addEventListener("click", async () => {
  const url = (urlInput.value || "").trim();
  if (!url) {
    setMsg("请先打开一个视频或直播间页面。", "err");
    return;
  }
  playBtn.disabled = true;
  setMsg("正在发往 LivePot…");
  try {
    const payload = {
      url,
      quality: qualSel.value || "smart"
    };
    if (chkTrans.checked) payload.translate = true;
    if (chkDm.checked) payload.danmaku = true;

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
});

init();
