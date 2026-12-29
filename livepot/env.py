# -*- coding: utf-8 -*-
"""本机硬件与带宽探测、诊断报告、缓存清理与全项健康体检。"""
import json
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

from . import config

# ---------------------------------------------------------------------------
# 本机环境探测 + 智能画质上限
# ---------------------------------------------------------------------------

ENV_FILE = config.BASE / "env.json"
ENV_TTL = 6 * 3600          # 6 小时内复用上次探测结果
_ENV_CACHE = {"t": 0.0, "data": None}
_ENV_REFRESH_LOCK = threading.Lock()
_ENV_REFRESHING = False

# 没有码率信息时，按分辨率估算所需码率（kbps）
RES_KBPS = {2160: 20000, 1440: 12000, 1080: 6000, 720: 2800, 480: 1200, 360: 700}

HARDWARE_PS = (
    "$c=Get-CimInstance Win32_Processor|Select-Object -First 1 Name,NumberOfCores,"
    "NumberOfLogicalProcessors;"
    "$m=Get-CimInstance Win32_ComputerSystem|Select-Object TotalPhysicalMemory;"
    "$g=Get-CimInstance Win32_VideoController|Sort-Object AdapterRAM -Descending|"
    "Select-Object -First 1 Name,AdapterRAM;"
    "$s=Get-CimInstance Win32_VideoController|Where-Object {$_.CurrentHorizontalResolution}"
    "|Select-Object -First 1 CurrentHorizontalResolution,CurrentVerticalResolution,"
    "CurrentRefreshRate;"
    "[pscustomobject]@{cpu=$c.Name;cores=$c.NumberOfCores;"
    "threads=$c.NumberOfLogicalProcessors;"
    "mem_gb=[math]::Round($m.TotalPhysicalMemory/1GB,1);gpu=$g.Name;"
    "vram_gb=[math]::Round($g.AdapterRAM/1GB,1);width=$s.CurrentHorizontalResolution;"
    "height=$s.CurrentVerticalResolution;hz=$s.CurrentRefreshRate}"
)

SPEED_URLS = [
    ("清华镜像", "https://mirrors.tuna.tsinghua.edu.cn/anaconda/pkgs/main/win-64/repodata.json"),
    ("B站CDN", "https://upos-sz-mirrorcos.bilivideo.com/"),
    ("Cloudflare", "https://speed.cloudflare.com/__down?bytes=20000000"),
]


def _ps_json(script):
    try:
        p = subprocess.run(["powershell", "-NoProfile", "-Command",
                            script + " | ConvertTo-Json -Compress -Depth 3"],
                           capture_output=True, timeout=30, creationflags=config.NO_WINDOW)
        txt = p.stdout.decode("utf-8", "replace").strip()
        if not txt:
            return None
        v = json.loads(txt)
        return (v[0] if v else None) if isinstance(v, list) else v
    except Exception:
        return None


def measure_speed(budget=5.0):
    """实测下载带宽（Mbps）：直连、绕开系统代理，多源取最快。"""
    best = None
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    for name, url in SPEED_URLS:
        try:
            t0 = time.time()
            got = 0
            req = urllib.request.Request(url, headers={"User-Agent": config.UA})
            with opener.open(req, timeout=8) as resp:
                while time.time() - t0 < budget and got < 24 * 1024 * 1024:
                    chunk = resp.read(262144)
                    if not chunk:
                        break
                    got += len(chunk)
            dt = max(time.time() - t0, 0.001)
            if got < 262144:
                continue
            mbps = got * 8 / dt / 1024 / 1024
            if best is None or mbps > best["mbps"]:
                best = {"source": name, "mbps": round(mbps, 1)}
            if mbps >= 40:
                break
        except Exception:
            continue
    return best


def _limits_from(hw, speed):
    """由硬件与带宽推出：最高可用分辨率、可承受码率（留 40% 余量）。"""
    cores = hw.get("cores") or 0
    mem = hw.get("mem_gb") or 0
    scr_h = hw.get("height") or 1080
    max_h = 2160 if scr_h >= 2160 else (1440 if scr_h >= 1440 else 1080)
    if cores and cores <= 2:
        max_h = min(max_h, 1080)
    if mem and mem < 8:
        max_h = min(max_h, 1080)
    mbps = (speed or {}).get("mbps")
    return {"max_height": max_h,
            "capacity_kbps": round(mbps * 1000 * 0.6) if mbps else None,
            "measured_mbps": mbps}


def _refresh_env_async(with_speed=True):
    """后台静默刷新 env.json，绝不阻塞播放启动。"""
    global _ENV_REFRESHING
    with _ENV_REFRESH_LOCK:
        if _ENV_REFRESHING:
            return
        _ENV_REFRESHING = True

    def _bg():
        global _ENV_REFRESHING
        try:
            probe_env(force=True, with_speed=with_speed, silent=True)
        except Exception:
            pass
        finally:
            with _ENV_REFRESH_LOCK:
                _ENV_REFRESHING = False

    threading.Thread(target=_bg, name="LivePot-Env-Refresh", daemon=True).start()


def probe_env(force=False, with_speed=True, silent=False):
    """探测硬件 + 带宽，缓存到 env.json（6 小时）。非强制调用走 Stale-While-Revalidate，绝不阻塞起播。"""
    now = time.time()
    if not force and _ENV_CACHE["data"]:
        if now - _ENV_CACHE["t"] >= ENV_TTL:
            _refresh_env_async(with_speed=with_speed)
        return _ENV_CACHE["data"]
    if not force and ENV_FILE.exists():
        try:
            d = json.loads(ENV_FILE.read_text(encoding="utf-8"))
            if d:
                ts = float(d.get("_ts", 0))
                _ENV_CACHE.update(t=ts, data=d)
                if now - ts >= ENV_TTL:
                    _refresh_env_async(with_speed=with_speed)
                return d
        except Exception:
            pass
    if not force:
        # 首次尚无 env.json：先秒返默认上限，后台异步探测落盘，不让首次播放白等 7~10 秒
        fallback = {
            "_ts": 0.0,
            "hardware": {},
            "speed": None,
            "limits": {"max_height": 1440, "capacity_kbps": None, "measured_mbps": None},
        }
        _ENV_CACHE.update(t=0.0, data=fallback)
        _refresh_env_async(with_speed=with_speed)
        return fallback
    if not silent:
        config.log("探测本机硬件与网络带宽（约 5~10 秒）…")
    hw = _ps_json(HARDWARE_PS) or {}
    speed = measure_speed() if with_speed else None
    data = {"_ts": now, "hardware": hw, "speed": speed}
    data["limits"] = _limits_from(hw, speed)
    try:
        ENV_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                            encoding="utf-8")
    except Exception:
        pass
    _ENV_CACHE.update(t=now, data=data)
    return data


def env_summary(env=None):
    env = env or probe_env()
    hw = env.get("hardware") or {}
    lim = env.get("limits") or {}
    sp = env.get("speed") or {}
    return {
        "cpu": f"{hw.get('cpu') or '未知'}（{hw.get('cores') or '?'}核"
               f"{hw.get('threads') or '?'}线程）",
        "mem_gb": hw.get("mem_gb"),
        "gpu": f"{hw.get('gpu') or '未知'}（显存 {hw.get('vram_gb') or '?'}G）",
        "screen": f"{hw.get('width')}x{hw.get('height')} @{hw.get('hz')}Hz",
        "bandwidth_mbps": sp.get("mbps"),
        "bandwidth_src": sp.get("source"),
        "max_height": lim.get("max_height"),
        "capacity_kbps": lim.get("capacity_kbps"),
    }


# ---------------------------------------------------------------------------
# 诊断报告、缓存清理与健康体检
# ---------------------------------------------------------------------------

def _mod_version(dist_name, module=None, attr="__version__"):
    try:
        from importlib.metadata import version as _v
        return _v(dist_name)
    except Exception:
        pass
    try:
        import importlib
        return getattr(importlib.import_module(module or dist_name), attr, "?")
    except Exception:
        return "未安装"


def build_diagnostic_report(env=None, summary=None):
    import platform
    from . import quality

    env = env or probe_env()
    summary = summary or env_summary(env)
    rows = [
        f"# {config.APP_NAME} 诊断报告",
        "",
        f"- 版本：{config.VERSION}",
        f"- 系统：{platform.platform()}  ({platform.machine()})",
        f"- Python：{platform.python_version()}  可执行文件：{sys.executable}",
        f"- PotPlayer：{config.POTPLAYER or '未找到'}",
        f"- ffmpeg：{config.FFMPEG or '未找到'}",
        f"- ffprobe：{config.FFPROBE or '未找到'}",
        f"- streamlink：{_mod_version('streamlink')}",
        f"- yt-dlp：{_mod_version('yt-dlp', 'yt_dlp.version')}",
        f"- qrcode：{_mod_version('qrcode')}",
        "",
        "## 本机环境",
    ]
    for k, v in summary.items():
        rows.append(f"- {k}: {v}")
    rows += [
        "",
        "## 建议画质上限",
        f"- 最高分辨率：{summary.get('max_height')}P",
        f"- 可承受码率：{summary.get('capacity_kbps')} kbps",
        "",
        "## B 站登录",
        f"- {quality.bili_login_check().get('msg')}",
        "",
        "<sub>本报告不含 Cookie 原文与带签名的播放地址，可直接粘贴到 issue。</sub>",
    ]
    return config.sanitize("\n".join(rows))


def clean_cache(keep_meta=True):
    """清理 cache\\ 下的缓存视频与字幕文件（默认保留 argos_ready.json、pid 与 PotPlayer/LAV 永久备份）。"""
    deleted = 0
    freed_bytes = 0
    if not config.CACHE_DIR.exists():
        return {"deleted": 0, "freed_bytes": 0, "freed_mb": 0.0}
    keep_names = {"argos_ready.json", "livepot_gui.pid", "lav_orig_backup.json"} if keep_meta else set()
    for p in list(config.CACHE_DIR.iterdir()):
        if not p.is_file() or p.name in keep_names or (keep_meta and p.name.endswith(".orig.bak")):
            continue
        try:
            sz = p.stat().st_size
            p.unlink()
            deleted += 1
            freed_bytes += sz
        except OSError:
            pass
    return {"deleted": deleted, "freed_bytes": freed_bytes, "freed_mb": round(freed_bytes / 1048576.0, 2)}


def run_doctor():
    """全项健康体检（PotPlayer/ffmpeg/依赖/Playwright+Edge/B站登录/Whisper/Argos/代理/缓存）。"""
    from . import quality

    rows = []

    def _add(name, ok, detail):
        mark = "✅" if ok is True else ("⚠️" if ok is None else "❌")
        rows.append({"name": name, "ok": ok, "mark": mark, "detail": detail})

    _add("PotPlayer", bool(config.POTPLAYER), config.POTPLAYER or "未找到（请在 config.json 指定或切换 mpv）")
    _add("mpv（可选播放器）", True if config.MPV else None, config.MPV or "未安装（可选极客后端：scoop install mpv）")
    _add("ffmpeg", bool(config.FFMPEG), config.FFMPEG or "未找到（可在界面一键自动安装或运行 --install-ffmpeg）")
    _add("ffprobe", bool(config.FFPROBE), config.FFPROBE or "未找到")

    for dist, mod, label, required in (
        ("streamlink", "streamlink", "streamlink", True),
        ("yt-dlp", "yt_dlp.version", "yt-dlp", True),
        ("playwright", "playwright", "playwright", False),
        ("faster-whisper", "faster_whisper", "faster-whisper", False),
        ("ctranslate2", "ctranslate2", "ctranslate2", False),
        ("numpy", "numpy", "numpy", False),
    ):
        v = _mod_version(dist, mod)
        if v != "未安装":
            _add(label, True, v)
        elif required:
            _add(label, False, "未安装")
        else:
            _add(label, None, "未安装（可选依赖 / 轻量版不含）")

    # Edge / Chrome 探测（供 douyin.py 复用）
    edge_cands = [
        Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
        Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
    ]
    browser_found = next((str(p) for p in edge_cands if p.is_file()), "")
    _add("本机 Edge/Chrome", bool(browser_found), browser_found or "未在默认目录找到（抖音视频解析依赖）")

    # B站 Cookie 登录态
    try:
        ck = quality.bili_login_check()
        _add("B站登录态", bool(ck.get("ok")), ck.get("msg") or "未登录")
    except Exception as exc:
        _add("B站登录态", None, f"检测异常：{exc}")

    # GPU/CUDA 加速(ASR) 与本地 Ollama 服务探测
    tcfg = config._translate_cfg()
    if config.asr_engine is not None and hasattr(config.asr_engine, "probe_acceleration"):
        try:
            acc = config.asr_engine.probe_acceleration(
                ollama_url=tcfg.get("ollama_url", "http://127.0.0.1:11434")
            )
            _add("GPU/CUDA 加速(ASR)", True if acc["cuda_ready"] else None, acc["cuda_detail"])
            _add("本地 Ollama 服务", True if acc["ollama_online"] else None, acc["ollama_detail"])
        except Exception as exc:
            _add("GPU/CUDA 加速(ASR)", None, f"探测异常：{exc}")
            _add("本地 Ollama 服务", None, f"探测异常：{exc}")
    else:
        _add("GPU/CUDA 加速(ASR)", None, "未加载 asr_engine（轻量版或未安装 faster-whisper）")
        _add("本地 Ollama 服务", None, "未加载 asr_engine（离线翻译未启用）")

    # Argos 离线翻译模型缓存状态
    argos_cache = config.CACHE_DIR / "argos_ready.json"
    argos_ok = False
    argos_detail = "未初始化（首次开启翻译自动准备，或点「测试后端」）"
    if argos_cache.is_file():
        try:
            d = json.loads(argos_cache.read_text(encoding="utf-8"))
            if d.get("installed") and Path(d.get("model_dir", "")).is_dir():
                argos_ok = True
                argos_detail = f"已就绪（离线零联网直载：{Path(d.get('package_dir', '')).name}）"
        except Exception:
            pass
    _add("Argos 离线英译中", True if argos_ok else None, argos_detail)

    # 本地代理端口 127.0.0.1:7890
    proxy_up = False
    try:
        with socket.create_connection(("127.0.0.1", 7890), timeout=0.6):
            proxy_up = True
    except Exception:
        pass
    _add("本地代理 127.0.0.1:7890", True if proxy_up else None, "在线（海外平台可用）" if proxy_up else "未开启（国内平台不受影响）")

    # 缓存目录统计
    c_files, c_bytes = 0, 0
    if config.CACHE_DIR.exists():
        for p in config.CACHE_DIR.iterdir():
            if p.is_file():
                c_files += 1
                try:
                    c_bytes += p.stat().st_size
                except OSError:
                    pass
    _add("缓存目录 (cache\\)", True, f"{c_files} 个文件，共 {c_bytes / 1048576.0:.1f} MB")

    lines = [f"# {config.APP_NAME} v{config.VERSION} 健康体检报告", ""]
    for r in rows:
        lines.append(f"- {r['mark']} **{r['name']}**：{r['detail']}")
    return {"rows": rows, "report": config.sanitize("\n".join(lines))}


def run_bench(timeout=4.0):
    """并发检测四大国内直播平台、斗鱼弹幕 WSS、本地代理与海外线路延迟（毫秒），严守不变量 5。"""
    import concurrent.futures

    no_proxy = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    t_all = time.perf_counter()

    def _probe_http(name, url, use_proxy=False):
        t0 = time.perf_counter()
        try:
            opener = (
                urllib.request.build_opener(
                    urllib.request.ProxyHandler({"http": config.DEFAULT_PROXY, "https": config.DEFAULT_PROXY})
                )
                if use_proxy
                else no_proxy
            )
            req = urllib.request.Request(url, headers={"User-Agent": config.UA}, method="GET")
            with opener.open(req, timeout=float(timeout)) as resp:
                code = getattr(resp, "status", 200)
                resp.read(128)
            ms = round((time.perf_counter() - t0) * 1000.0, 1)
            return {"name": name, "ok": True, "ms": ms, "detail": f"HTTP {code} · {ms:.1f} ms"}
        except urllib.error.HTTPError as exc:
            ms = round((time.perf_counter() - t0) * 1000.0, 1)
            return {"name": name, "ok": exc.code < 500, "ms": ms, "detail": f"HTTP {exc.code} · {ms:.1f} ms"}
        except Exception as exc:
            ms = round((time.perf_counter() - t0) * 1000.0, 1)
            return {"name": name, "ok": False, "ms": ms, "detail": f"不可达（{type(exc).__name__}）"}

    def _probe_tcp(name, host, port):
        t0 = time.perf_counter()
        try:
            with socket.create_connection((host, int(port)), timeout=min(2.0, float(timeout))):
                pass
            ms = round((time.perf_counter() - t0) * 1000.0, 1)
            return {"name": name, "ok": True, "ms": ms, "detail": f"TCP 连通 · {ms:.1f} ms"}
        except Exception as exc:
            ms = round((time.perf_counter() - t0) * 1000.0, 1)
            return {"name": name, "ok": False, "ms": ms, "detail": f"未连通（{type(exc).__name__}）"}

    tasks = [
        ("虎牙直连 (huya.com)", lambda: _probe_http("虎牙直连 (huya.com)", "https://www.huya.com", False)),
        ("B站直连 (bilibili.com)", lambda: _probe_http("B站直连 (bilibili.com)", "https://api.bilibili.com/x/web-interface/nav", False)),
        ("斗鱼直连 (douyu.com)", lambda: _probe_http("斗鱼直连 (douyu.com)", "https://www.douyu.com", False)),
        ("抖音直连 (douyin.com)", lambda: _probe_http("抖音直连 (douyin.com)", "https://www.douyin.com", False)),
        ("斗鱼弹幕 WSS (8506)", lambda: _probe_tcp("斗鱼弹幕 WSS (8506)", "danmuproxy.douyu.com", 8506)),
        ("本地代理 (127.0.0.1:7890)", lambda: _probe_tcp("本地代理 (127.0.0.1:7890)", "127.0.0.1", 7890)),
        ("海外代理测试 (YouTube)", lambda: _probe_http("海外代理测试 (YouTube)", "https://www.youtube.com/generate_204", True)),
    ]
    rows = [None] * len(tasks)
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        futs = {pool.submit(fn): i for i, (_n, fn) in enumerate(tasks)}
        for fut in concurrent.futures.as_completed(futs):
            i = futs[fut]
            try:
                rows[i] = fut.result()
            except Exception as exc:
                rows[i] = {"name": tasks[i][0], "ok": False, "ms": 0.0, "detail": str(exc)}

    total_ms = round((time.perf_counter() - t_all) * 1000.0, 1)
    lines = [f"# {config.APP_NAME} v{config.VERSION} 全平台线路延迟测速（总耗时 {total_ms:.0f} ms）", ""]
    for r in rows:
        mark = "✅" if r["ok"] else "⚠️"
        lines.append(f"- {mark} **{r['name']}**：{r['detail']}")
    return {"rows": rows, "total_ms": total_ms, "report": config.sanitize("\n".join(lines))}


def _parse_semver(ver_str):
    """解析 SemVer 版本字符串（如 'v3.1.0' -> (3, 1, 0)），便于准确比较新旧版本。"""
    import re
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", str(ver_str or ""))
    if not m:
        return (0, 0, 0)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def check_for_updates(current_version=None, timeout=5.0):
    """非侵入式版本更新检查：优先查 GitHub Releases/Tags，自动回退国内直连 Gitee Tags（不阻塞启动）。"""
    cur = str(current_version or config.VERSION).lstrip("vV")
    cur_t = _parse_semver(cur)
    no_proxy = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    sys_opener = urllib.request.build_opener()
    gh_rel_page = "https://github.com/T-art-creator/LivePot/releases"
    gt_rel_page = "https://gitee.com/Mr_Tangtang/LivePot/releases"

    probes = [
        ("github", "https://api.github.com/repos/T-art-creator/LivePot/releases/latest", sys_opener, gh_rel_page),
        ("github", "https://api.github.com/repos/T-art-creator/LivePot/tags?per_page=10", sys_opener, gh_rel_page),
        ("gitee", "https://gitee.com/api/v5/repos/Mr_Tangtang/LivePot/tags", no_proxy, gt_rel_page),
    ]
    for src, api_url, opener, fallback_url in probes:
        try:
            req = urllib.request.Request(
                api_url,
                headers={"User-Agent": config.UA, "Accept": "application/json"},
            )
            with opener.open(req, timeout=float(timeout)) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            latest_tag = ""
            rel_url = fallback_url
            if isinstance(data, dict) and data.get("tag_name"):
                latest_tag = str(data["tag_name"]).strip()
                rel_url = str(data.get("html_url") or fallback_url)
            elif isinstance(data, list) and data:
                names = [str(it.get("name") or "") for it in data if isinstance(it, dict)]
                valid = [n for n in names if _parse_semver(n) > (0, 0, 0)]
                if valid:
                    latest_tag = max(valid, key=_parse_semver)
            if latest_tag:
                lat_clean = latest_tag.lstrip("vV")
                has_upd = _parse_semver(lat_clean) > cur_t
                msg = (
                    f"发现新版本 v{lat_clean}（当前 v{cur}，来源：{src}）\n下载地址：{rel_url}"
                    if has_upd
                    else f"当前已是最新版本 v{cur}（远端最新 v{lat_clean}，来源：{src}）。"
                )
                return {
                    "ok": True,
                    "current": cur,
                    "latest": lat_clean,
                    "has_update": has_upd,
                    "source": src,
                    "release_url": rel_url,
                    "msg": msg,
                }
        except Exception:
            continue

    return {
        "ok": False,
        "current": cur,
        "latest": "",
        "has_update": False,
        "source": "",
        "release_url": gh_rel_page,
        "msg": f"暂时无法连接 GitHub / Gitee 检查更新（当前版本 v{cur}），请稍后重试。",
    }
