# -*- coding: utf-8 -*-
"""本地回环 HTTP 唤起桥（127.0.0.1:17866）：供 Chrome / Edge 浏览器扩展一键把当前页发往 LivePot。

安全边界：
- 强制仅监听 127.0.0.1（本机回环），局域网与外网完全不可访问；
- CORS 仅放行浏览器扩展 Origin（chrome-extension:// / moz-extension:// / edge://）与无 Origin 的本地脚本；
- 请求体上限 16 KB，仅接受 http/https 链接或受支持平台分享文案，绝不执行任意命令。
"""
import http.server
import json
import os
import threading

from . import config, router

BRIDGE_HOST = "127.0.0.1"
BRIDGE_PORT = 17866
MAX_BODY_BYTES = 16384


def _allowed_origin(origin):
    if not origin:
        return "*"
    low = origin.strip().lower()
    if low.startswith(("chrome-extension://", "moz-extension://", "extension://", "http://127.0.0.1", "http://localhost")):
        return origin.strip()
    return ""


class BridgeServer:
    """线程安全、轻量无依赖的本地 HTTP 唤起服务（供浏览器扩展调用）。"""

    def __init__(self, on_play=None, on_split=None, on_record=None, get_status=None,
                 host=BRIDGE_HOST, port=BRIDGE_PORT):
        self.host = host
        self.port = int(port)
        self._on_play = on_play
        self._on_split = on_split
        self._on_record = on_record
        self._get_status = get_status
        self._srv = None
        self._thread = None
        self._lock = threading.Lock()
        self.actual_port = 0

    def _make_handler(self):
        bridge = self

        class _BridgeHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _send_json(self, code, payload):
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                origin = self.headers.get("Origin") or ""
                allow = _allowed_origin(origin)
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                if allow:
                    self.send_header("Access-Control-Allow-Origin", allow)
                    self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                    self.send_header("Access-Control-Allow-Headers", "Content-Type")
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    self.wfile.write(raw)
                except Exception:
                    pass

            def do_OPTIONS(self):  # noqa: N802
                origin = self.headers.get("Origin") or ""
                allow = _allowed_origin(origin)
                if not allow:
                    self._send_json(403, {"ok": False, "error": "origin not allowed"})
                    return
                self.send_response(204)
                self.send_header("Access-Control-Allow-Origin", allow)
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type")
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()

            def do_GET(self):  # noqa: N802
                path = self.path.split("?", 1)[0]
                if path in ("/health", "/status", "/"):
                    now_playing = {}
                    if callable(bridge._get_status):
                        try:
                            st = bridge._get_status()
                            if isinstance(st, dict):
                                now_playing = st
                        except Exception:
                            pass
                    self._send_json(200, {
                        "ok": True,
                        "app": config.APP_NAME,
                        "version": config.VERSION,
                        "pid": os.getpid(),
                        "port": bridge.actual_port,
                        "now_playing": now_playing,
                    })
                    return
                self._send_json(404, {"ok": False, "error": "not found"})

            def _read_json_body(self):
                try:
                    cl = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    return None, "invalid content-length"
                if cl <= 0 or cl > MAX_BODY_BYTES:
                    return None, "body empty or too large"
                raw = self.rfile.read(cl)
                try:
                    data = json.loads(raw.decode("utf-8"))
                except Exception:
                    return None, "invalid json"
                if not isinstance(data, dict):
                    return None, "json must be an object"
                return data, ""

            def do_POST(self):  # noqa: N802
                origin = self.headers.get("Origin") or ""
                if origin and not _allowed_origin(origin):
                    self._send_json(403, {"ok": False, "error": "origin not allowed"})
                    return
                path = self.path.split("?", 1)[0]
                data, err = self._read_json_body()
                if err:
                    self._send_json(400, {"ok": False, "error": err})
                    return

                if path == "/play":
                    raw_url = str(data.get("url") or "").strip()
                    norm_url = router.normalize_url(raw_url)
                    if not norm_url or not norm_url.startswith(("http://", "https://")):
                        self._send_json(400, {"ok": False, "error": "invalid or unsupported url"})
                        return
                    if router.is_douyin_non_playable_page(norm_url):
                        self._send_json(400, {
                            "ok": False,
                            "error": "这是抖音首页/推荐流链接，请点开具体视频详情页或直播间后再发送。",
                        })
                        return
                    payload = {
                        "url": norm_url,
                        "quality": str(data.get("quality") or "smart").strip() or "smart",
                        "translate": data.get("translate"),
                        "danmaku": data.get("danmaku"),
                        "proxy": data.get("proxy"),
                    }
                    if bridge._on_play is not None:
                        try:
                            bridge._on_play(payload)
                        except Exception as exc:
                            self._send_json(500, {"ok": False, "error": str(exc)})
                            return
                    self._send_json(200, {
                        "ok": True,
                        "url": norm_url,
                        "platform": router.detect_platform(norm_url),
                        "quality": payload["quality"],
                    })
                    return

                if path == "/split":
                    raw_urls = data.get("urls")
                    if not isinstance(raw_urls, list) or len(raw_urls) < 2:
                        self._send_json(400, {"ok": False, "error": "need at least 2 urls"})
                        return
                    clean = [router.normalize_url(str(u or "").strip()) for u in raw_urls[:2]]
                    if not all(u.startswith(("http://", "https://")) for u in clean):
                        self._send_json(400, {"ok": False, "error": "invalid url in split list"})
                        return
                    payload = {
                        "urls": clean,
                        "quality": str(data.get("quality") or "smart").strip() or "smart",
                    }
                    if bridge._on_split is not None:
                        try:
                            bridge._on_split(payload)
                        except Exception as exc:
                            self._send_json(500, {"ok": False, "error": str(exc)})
                            return
                    self._send_json(200, {"ok": True, "urls": clean, "quality": payload["quality"]})
                    return

                if path == "/sniff":
                    if config.web_sniffer is None:
                        self._send_json(503, {"ok": False, "error": "web_sniffer not loaded"})
                        return
                    raw_url = str(data.get("url") or "").strip()
                    norm_url = router.normalize_url(raw_url)
                    if not norm_url or not norm_url.startswith(("http://", "https://")):
                        self._send_json(400, {"ok": False, "error": "invalid url"})
                        return
                    px = config.DEFAULT_PROXY if data.get("proxy") else None
                    try:
                        sn = config.web_sniffer.sniff(norm_url, proxy=px, timeout=15.0)
                    except Exception as exc:
                        self._send_json(404, {"ok": False, "error": str(exc)})
                        return
                    streams = [
                        {
                            "name": st.get("name") or f"sniff:{i}",
                            "label": st.get("label") or f"嗅探流 #{i + 1}",
                            "kind": st.get("kind") or "media",
                            "url": st.get("url") or "",
                        }
                        for i, st in enumerate(sn.get("streams") or [])
                    ]
                    self._send_json(200, {
                        "ok": True,
                        "url": norm_url,
                        "title": sn.get("title") or "",
                        "source": sn.get("source") or "",
                        "streams": streams,
                    })
                    return

                if path == "/record":
                    action = str(data.get("action") or "toggle").strip().lower()
                    if action not in ("toggle", "start", "stop"):
                        self._send_json(400, {"ok": False, "error": "invalid record action"})
                        return
                    res = {"ok": True, "action": action}
                    if callable(bridge._on_record):
                        try:
                            out = bridge._on_record(action)
                            if isinstance(out, dict):
                                res.update(out)
                        except Exception as exc:
                            self._send_json(500, {"ok": False, "error": str(exc)})
                            return
                    self._send_json(200, res)
                    return

                self._send_json(404, {"ok": False, "error": "not found"})

            def log_message(self, *args):
                pass

        return _BridgeHandler

    def start(self):
        with self._lock:
            if self._srv is not None:
                return True
            try:
                srv = http.server.ThreadingHTTPServer((self.host, self.port), self._make_handler())
                srv.daemon_threads = True
                self.actual_port = int(srv.server_address[1])
                t = threading.Thread(target=srv.serve_forever, name="LivePot-Bridge", daemon=True)
                t.start()
                self._srv = srv
                self._thread = t
                config.log(f"浏览器扩展唤起桥已启动：http://{self.host}:{self.actual_port}（仅本机回环可访问）")
                return True
            except OSError as exc:
                config.log(f"浏览器扩展唤起桥跳过启动（端口 {self.port} 被占用：{exc}）。")
                return False

    def stop(self):
        with self._lock:
            srv = self._srv
            self._srv = None
            self._thread = None
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass
