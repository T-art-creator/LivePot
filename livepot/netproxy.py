# -*- coding: utf-8 -*-
"""本地 HTTP 流代理：把需要 UA/Referer 的直链包一层 127.0.0.1 转发（支持 Range 拖动）。"""
import http.server
import threading
import urllib.error
import urllib.parse
import urllib.request

from . import config

# ---------------------------------------------------------------------------
# 本地流代理：把需要 UA/Referer 的直链包一层 http://127.0.0.1:PORT/p?u=…
# PotPlayer 直接播这个地址即可 —— 它自己会发 Range 请求，所以进度条能拖，
# 也不用先下载完整文件（抖音长视频动辄几个 G）。
# ---------------------------------------------------------------------------

_PROXY_SRV = {"srv": None, "port": 0}
_PROXY_LOCK = threading.Lock()
# 上游请求要绕开系统代理（FlClash 等），否则 127.0.0.1 的请求也会被转发出去卡住
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class _StreamProxyHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):  # noqa: N802
        qs = urllib.parse.urlparse(self.path).query
        target = (urllib.parse.parse_qs(qs).get("u") or [""])[0]
        if not target:
            self.send_error(400, "missing u")
            return
        headers = {"User-Agent": config.UA, "Referer": "https://www.douyin.com/",
                   "Accept": "*/*"}
        rng = self.headers.get("Range")
        if rng:
            headers["Range"] = rng
        try:
            req = urllib.request.Request(target, headers=headers)
            resp = _NO_PROXY_OPENER.open(req, timeout=30)
        except urllib.error.HTTPError as exc:
            try:
                self.send_response(exc.code)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
            except Exception:
                pass
            return
        except Exception:
            try:
                self.send_error(502, "upstream")
            except Exception:
                pass
            return

        try:
            self.send_response(getattr(resp, "status", 200))
            for h in ("Content-Type", "Content-Length", "Content-Range"):
                v = resp.headers.get(h)
                if v:
                    self.send_header(h, v)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Connection", "close")
            self.end_headers()
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except Exception:
            pass
        finally:
            try:
                resp.close()
            except Exception:
                pass

    def log_message(self, *args):  # 静音，避免刷屏
        pass


def _stream_proxy_base():
    """启动（幂等）本地代理，返回 http://127.0.0.1:PORT。"""
    with _PROXY_LOCK:
        srv = _PROXY_SRV.get("srv")
        if srv is None:
            srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0),
                                                  _StreamProxyHandler)
            srv.daemon_threads = True
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            _PROXY_SRV["srv"] = srv
            _PROXY_SRV["port"] = srv.server_address[1]
            config.log(f"本地流代理已启动：http://127.0.0.1:{_PROXY_SRV['port']}")
        return f"http://127.0.0.1:{_PROXY_SRV['port']}"


def _proxied(url):
    return _stream_proxy_base() + "/p?" + urllib.parse.urlencode({"u": url})
