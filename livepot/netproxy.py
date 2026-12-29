# -*- coding: utf-8 -*-
"""本地 HTTP 流代理：把需要 UA/Referer 的直链包一层 127.0.0.1 转发（支持 Range 拖动与本地 MPEG-DASH MPD 秒开）。"""
import html
import http.server
import re
import secrets
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import config

# ---------------------------------------------------------------------------
# 本地流代理：把需要 UA/Referer 的直链包一层 http://127.0.0.1:PORT/p?u=…
# PotPlayer 直接播这个地址即可 —— 它自己会发 Range 请求，所以进度条能拖，
# 也不用先下载完整文件（抖音/B站长视频动辄几百 MB 到数 G）。
# ---------------------------------------------------------------------------

_PROXY_SRV = {"srv": None, "port": 0}
_PROXY_LOCK = threading.Lock()
_DASH_MANIFESTS = {}  # token -> (mpd_bytes, created_ts)
_DASH_LOCK = threading.Lock()
_PREFETCH_CACHE = {}  # (url, ref, px) -> {"event", "data", "total", "ctype", "ts"}
_PREFETCH_LOCK = threading.Lock()
_PREFETCH_TTL = 30.0
# 上游请求默认绕开系统代理（FlClash 等），否则国内直链与 127.0.0.1 会被转发卡住（不变量 5）
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def prefetch_stream_head(url, referer="https://www.bilibili.com/", proxy=None,
                         max_bytes=1048576):
    """后台预取流头部（默认 1MB 视频 / 256KB 音频）至内存，掩盖 PotPlayer 冷启动期间的 CDN 握手与首包延迟。"""
    if not url:
        return
    ref = referer or ""
    px = proxy or ""
    key = (url, ref, px)
    now = time.monotonic()
    with _PREFETCH_LOCK:
        old = _PREFETCH_CACHE.get(key)
        if old and (now - old["ts"]) < _PREFETCH_TTL:
            return
        if len(_PREFETCH_CACHE) >= 6:
            oldest = sorted(_PREFETCH_CACHE.items(), key=lambda kv: kv[1]["ts"])[:2]
            for k, _ in oldest:
                _PREFETCH_CACHE.pop(k, None)
        entry = {"event": threading.Event(), "data": b"", "total": 0, "ctype": "application/octet-stream", "ts": now}
        _PREFETCH_CACHE[key] = entry

    def _worker():
        try:
            hdrs = {"User-Agent": config.UA, "Accept": "*/*", "Range": f"bytes=0-{max(1024, int(max_bytes)) - 1}"}
            if ref:
                hdrs["Referer"] = ref
            req = urllib.request.Request(url, headers=hdrs, method="GET")
            with _opener_for_proxy(px or None).open(req, timeout=8) as resp:
                status = getattr(resp, "status", 200)
                if status not in (200, 206):
                    return
                cr = resp.headers.get("Content-Range") or ""
                total = 0
                if "/" in cr:
                    tail = cr.rsplit("/", 1)[-1].strip()
                    if tail.isdigit():
                        total = int(tail)
                if not total:
                    cl = resp.headers.get("Content-Length") or ""
                    if cl.isdigit():
                        total = int(cl)
                ctype = resp.headers.get("Content-Type") or "application/octet-stream"
                chunks = []
                got = 0
                cap = max(1024, int(max_bytes))
                while got < cap:
                    buf = resp.read(min(65536, cap - got))
                    if not buf:
                        break
                    chunks.append(buf)
                    got += len(buf)
                if chunks:
                    entry["data"] = b"".join(chunks)
                    entry["total"] = total or len(entry["data"])
                    entry["ctype"] = ctype
        except Exception:
            pass
        finally:
            entry["event"].set()

    threading.Thread(target=_worker, name="LivePot-Stream-Prefetch", daemon=True).start()


def _opener_for_proxy(proxy_url):
    if proxy_url:
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url})
        )
    return _NO_PROXY_OPENER


class _StreamProxyHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        super().setup()
        # 开启 TCP_NODELAY 消除 Windows Nagle 40ms 攒包延迟，并扩大本地发送缓冲区抗 4K 抖动
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 262144)
        except Exception:
            pass

    def do_HEAD(self):  # noqa: N802
        self._handle_request(head_only=True)

    def do_GET(self):  # noqa: N802
        self._handle_request(head_only=False)

    def _handle_request(self, head_only=False):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/hls":
            qs = urllib.parse.parse_qs(parsed.query)
            target = (qs.get("u") or [""])[0]
            if not target:
                self.send_error(400, "missing u")
                return
            referer = (qs.get("ref") or [""])[0]
            proxy_url = (qs.get("px") or [""])[0] or None
            hdrs = {"User-Agent": config.UA, "Accept": "*/*"}
            if referer:
                hdrs["Referer"] = referer
            try:
                req = urllib.request.Request(target, headers=hdrs, method="GET")
                with _opener_for_proxy(proxy_url).open(req, timeout=20) as resp:
                    final_url = resp.geturl() or target
                    raw_txt = resp.read(4 * 1024 * 1024).decode("utf-8", errors="replace")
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
                    self.send_error(502, "upstream hls")
                except Exception:
                    pass
                return
            rewritten = rewrite_hls_playlist(raw_txt, final_url, referer=referer, proxy=proxy_url).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/vnd.apple.mpegurl; charset=utf-8")
            self.send_header("Content-Length", str(len(rewritten)))
            self.send_header("Connection", "close")
            self.end_headers()
            if not head_only:
                try:
                    self.wfile.write(rewritten)
                except Exception:
                    pass
            return

        if parsed.path.startswith("/dash/") and parsed.path.endswith(".mpd"):
            token = parsed.path[len("/dash/"):-len(".mpd")]
            with _DASH_LOCK:
                entry = _DASH_MANIFESTS.get(token)
            if not entry:
                self.send_error(404, "manifest not found")
                return
            mpd_bytes = entry[0]
            self.send_response(200)
            self.send_header("Content-Type", "application/dash+xml")
            self.send_header("Content-Length", str(len(mpd_bytes)))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            if not head_only:
                try:
                    self.wfile.write(mpd_bytes)
                except Exception:
                    pass
            return

        qs = urllib.parse.parse_qs(parsed.query)
        target = (qs.get("u") or [""])[0]
        if not target:
            self.send_error(400, "missing u")
            return
        referer = (qs.get("ref") or ["https://www.douyin.com/"])[0]
        proxy_url = (qs.get("px") or [""])[0] or None
        headers = {
            "User-Agent": config.UA,
            "Accept": "*/*",
        }
        if referer:
            headers["Referer"] = referer
        rng = self.headers.get("Range")

        # 命中内存头部预缓冲时直接零延迟吐出首包（bytes=0-...），再无缝续接上游剩余字节
        if not head_only and (rng is None or rng.startswith("bytes=0-")):
            pf_key = (target, referer or "", proxy_url or "")
            with _PREFETCH_LOCK:
                pf = _PREFETCH_CACHE.get(pf_key)
            if pf and (time.monotonic() - pf["ts"]) <= _PREFETCH_TTL:
                pf["event"].wait(timeout=0.25)
                prefix = pf["data"]
                total = pf["total"]
                if prefix and total > 0:
                    req_end = None
                    if rng and rng.startswith("bytes=0-"):
                        end_s = rng[len("bytes=0-"):].split(",", 1)[0].strip()
                        if end_s.isdigit():
                            req_end = int(end_s)
                    try:
                        if req_end is not None and req_end < len(prefix):
                            slice_b = prefix[: req_end + 1]
                            self.send_response(206)
                            self.send_header("Content-Type", pf["ctype"])
                            self.send_header("Content-Range", f"bytes 0-{req_end}/{total}")
                            self.send_header("Content-Length", str(len(slice_b)))
                            self.send_header("Accept-Ranges", "bytes")
                            self.send_header("Connection", "close")
                            self.end_headers()
                            self.wfile.write(slice_b)
                            return
                        if req_end is None:
                            self.send_response(206 if rng else 200)
                            self.send_header("Content-Type", pf["ctype"])
                            if rng:
                                self.send_header("Content-Range", f"bytes 0-{total - 1}/{total}")
                            self.send_header("Content-Length", str(total))
                            self.send_header("Accept-Ranges", "bytes")
                            self.send_header("Connection", "close")
                            self.end_headers()
                            self.wfile.write(prefix)
                            self.wfile.flush()
                            if len(prefix) >= total:
                                return
                            cont_h = dict(headers)
                            cont_h["Range"] = f"bytes={len(prefix)}-"
                            req_c = urllib.request.Request(target, headers=cont_h, method="GET")
                            with _opener_for_proxy(proxy_url).open(req_c, timeout=30) as resp_c:
                                while True:
                                    chunk = resp_c.read(131072)
                                    if not chunk:
                                        break
                                    self.wfile.write(chunk)
                            return
                    except Exception:
                        return

        if rng:
            headers["Range"] = rng
        try:
            req = urllib.request.Request(
                target,
                headers=headers,
                method="HEAD" if head_only else "GET",
            )
            resp = _opener_for_proxy(proxy_url).open(req, timeout=30)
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
            if not head_only:
                cl_h = resp.headers.get("Content-Length") or ""
                expected_len = int(cl_h) if cl_h.isdigit() else 0
                # 解析起始偏移以便上游意外提前 EOF 时自动 Range 无感续传
                start_offset = 0
                cr_h = resp.headers.get("Content-Range") or ""
                m_cr = re.search(r"bytes\s+(\d+)-(\d+)/", cr_h)
                if m_cr:
                    start_offset = int(m_cr.group(1))
                elif rng and rng.startswith("bytes="):
                    s_part = rng[len("bytes="):].split("-", 1)[0].strip()
                    if s_part.isdigit():
                        start_offset = int(s_part)
                sent = 0
                cur_resp = resp
                retries_left = 3
                while True:
                    try:
                        chunk = cur_resp.read(131072)
                    except Exception:
                        chunk = b""
                    if chunk:
                        self.wfile.write(chunk)
                        sent += len(chunk)
                        continue
                    # 上游 EOF：若已发满预期长度或未声明总长，则正常结束；否则自动无感 Range 续传防卡死
                    if not expected_len or sent >= expected_len or retries_left <= 0:
                        break
                    retries_left -= 1
                    try:
                        cur_resp.close()
                    except Exception:
                        pass
                    resume_start = start_offset + sent
                    resume_end = start_offset + expected_len - 1
                    r_hdrs = dict(headers)
                    r_hdrs["Range"] = f"bytes={resume_start}-{resume_end}"
                    try:
                        r_req = urllib.request.Request(target, headers=r_hdrs, method="GET")
                        cur_resp = _opener_for_proxy(proxy_url).open(r_req, timeout=20)
                    except Exception:
                        break
                resp = cur_resp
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


def _proxied(url, referer=None, proxy=None):
    params = {"u": url}
    if referer is not None:
        params["ref"] = referer
    if proxy:
        params["px"] = proxy
    return _stream_proxy_base() + "/p?" + urllib.parse.urlencode(params)


def _proxied_hls(url, referer=None, proxy=None):
    """返回本地 /hls 防盗链重写代理地址，供 PotPlayer 顺畅播放带 Referer 校验的第三方 .m3u8 流。"""
    params = {"u": url}
    if referer is not None:
        params["ref"] = referer
    if proxy:
        params["px"] = proxy
    return _stream_proxy_base() + "/hls?" + urllib.parse.urlencode(params)


_HLS_URI_ATTR_RE = re.compile(r'URI="([^"]+)"')


def rewrite_hls_playlist(playlist_text, base_url, referer=None, proxy=None):
    """把 .m3u8 清单内的相对/绝对分片与子清单地址全部重写回本地代理，彻底解决第三方站点防盗链 403。"""
    def _wrap(raw_target):
        abs_u = urllib.parse.urljoin(base_url, raw_target.strip())
        path_low = (urllib.parse.urlparse(abs_u).path or "").lower()
        if path_low.endswith(".m3u8"):
            return _proxied_hls(abs_u, referer=referer, proxy=proxy)
        return _proxied(abs_u, referer=referer, proxy=proxy)

    out_lines = []
    for line in (playlist_text or "").splitlines():
        s = line.strip()
        if not s:
            out_lines.append("")
            continue
        if s.startswith("#"):
            if 'URI="' in s:
                line = _HLS_URI_ATTR_RE.sub(lambda m: f'URI="{_wrap(m.group(1))}"', line)
            out_lines.append(line)
            continue
        out_lines.append(_wrap(s))
    return "\n".join(out_lines) + "\n"


def register_dash_mpd(video_fmt, audio_fmt, duration_sec=0.0,
                      referer="https://www.bilibili.com/", proxy=None):
    """生成并注册本地 ISO-BMFF On-Demand MPEG-DASH .mpd 清单，供 PotPlayer 秒开与自由拖动进度条。

    返回 (mpd_url, proxied_audio_url)。
    """
    base = _stream_proxy_base()
    v_url = _proxied(video_fmt["url"], referer=referer, proxy=proxy)
    a_url = _proxied(audio_fmt["url"], referer=referer, proxy=proxy)

    dur = max(1.0, float(duration_sec or 0.0))
    v_codec = video_fmt.get("vcodec") or "avc1.640033"
    a_codec = audio_fmt.get("acodec") or "mp4a.40.2"
    v_mime = video_fmt.get("_bili_mime") or "video/mp4"
    a_mime = audio_fmt.get("_bili_mime") or "audio/mp4"
    v_w = int(video_fmt.get("width") or 1920)
    v_h = int(video_fmt.get("height") or 1080)
    v_bw = max(100_000, int((video_fmt.get("tbr") or video_fmt.get("vbr") or 1000) * 1000))
    a_bw = max(32_000, int((audio_fmt.get("abr") or audio_fmt.get("tbr") or 128) * 1000))

    def _sb_xml(fmt):
        idx_r = fmt.get("_bili_dash_index")
        init_r = fmt.get("_bili_dash_init")
        if idx_r and init_r:
            return (
                f'<SegmentBase indexRange="{html.escape(str(idx_r))}">'
                f'<Initialization range="{html.escape(str(init_r))}"/>'
                f"</SegmentBase>"
            )
        return ""

    mpd = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<MPD xmlns="urn:mpeg:dash:schema:mpd:2011" type="static" '
        f'mediaPresentationDuration="PT{dur:.2f}S" minBufferTime="PT1.5S" '
        f'profiles="urn:mpeg:dash:profile:isoff-on-demand:2011">\n'
        "  <Period>\n"
        f'    <AdaptationSet mimeType="{html.escape(v_mime)}" contentType="video">\n'
        f'      <Representation id="v" codecs="{html.escape(str(v_codec))}" '
        f'width="{v_w}" height="{v_h}" bandwidth="{v_bw}">\n'
        f"        <BaseURL>{html.escape(v_url)}</BaseURL>\n"
        f"        {_sb_xml(video_fmt)}\n"
        "      </Representation>\n"
        "    </AdaptationSet>\n"
        f'    <AdaptationSet mimeType="{html.escape(a_mime)}" contentType="audio">\n'
        f'      <Representation id="a" codecs="{html.escape(str(a_codec))}" bandwidth="{a_bw}">\n'
        f"        <BaseURL>{html.escape(a_url)}</BaseURL>\n"
        f"        {_sb_xml(audio_fmt)}\n"
        "      </Representation>\n"
        "    </AdaptationSet>\n"
        "  </Period>\n"
        "</MPD>\n"
    ).encode("utf-8")

    token = secrets.token_hex(8)
    now = time.monotonic()
    with _DASH_LOCK:
        # 仅保留最近 32 个清单，防长跑内存增长
        if len(_DASH_MANIFESTS) >= 32:
            oldest = sorted(_DASH_MANIFESTS.items(), key=lambda kv: kv[1][1])[:8]
            for k, _ in oldest:
                _DASH_MANIFESTS.pop(k, None)
        _DASH_MANIFESTS[token] = (mpd, now)
    # 趁 PotPlayer 启动窗口的 2~3 秒并行预取视频首 1MB + 音频首 256KB 到内存，起播零缓冲
    prefetch_stream_head(video_fmt["url"], referer=referer, proxy=proxy, max_bytes=1048576)
    prefetch_stream_head(audio_fmt["url"], referer=referer, proxy=proxy, max_bytes=262144)
    return f"{base}/dash/{token}.mpd", a_url
