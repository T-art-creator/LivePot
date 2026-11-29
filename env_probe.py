# -*- coding: utf-8 -*-
"""本机环境探测：CPU / 内存 / 显卡 / 屏幕 / 磁盘 / 网络带宽与延迟。
只读检测，不修改任何系统设置。输出 JSON 供主程序与人工参考。
用法：python env_probe.py [--speed]
"""
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request

PS = ["powershell", "-NoProfile", "-Command"]


def ps(cmd, timeout=25):
    try:
        p = subprocess.run(PS + [cmd], capture_output=True, timeout=timeout,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return p.stdout.decode("utf-8", "replace").strip()
    except Exception as e:
        return "ERR:%s" % e


def ps_json(cmd):
    txt = ps(cmd + " | ConvertTo-Json -Compress -Depth 4")
    try:
        v = json.loads(txt)
        return v
    except Exception:
        return None


def cpu_info():
    d = ps_json("Get-CimInstance Win32_Processor | Select-Object Name,NumberOfCores,"
                "NumberOfLogicalProcessors,MaxClockSpeed,L3CacheSize") or {}
    if isinstance(d, list):
        d = d[0] if d else {}
    return {"name": (d.get("Name") or "").strip(), "cores": d.get("NumberOfCores"),
            "threads": d.get("NumberOfLogicalProcessors"),
            "max_mhz": d.get("MaxClockSpeed"), "l3_kb": d.get("L3CacheSize")}


def mem_info():
    d = ps_json("Get-CimInstance Win32_ComputerSystem | Select-Object TotalPhysicalMemory") or {}
    total = d.get("TotalPhysicalMemory") or 0
    osinfo = ps_json("Get-CimInstance Win32_OperatingSystem | Select-Object Caption,Version,"
                     "FreePhysicalMemory,TotalVisibleMemorySize") or {}
    return {"total_gb": round(total / 1024 ** 3, 1),
            "os": osinfo.get("Caption"), "build": osinfo.get("Version"),
            "free_gb": round((osinfo.get("FreePhysicalMemory") or 0) / 1024 ** 2, 1)}


def gpu_info():
    d = ps_json("Get-CimInstance Win32_VideoController | Select-Object Name,AdapterRAM,"
                "DriverVersion,CurrentHorizontalResolution,CurrentVerticalResolution,"
                "CurrentRefreshRate,VideoProcessor") or {}
    if not isinstance(d, list):
        d = [d] if d else []
    out = []
    for g in d:
        out.append({"name": (g.get("Name") or "").strip(),
                    "vram_gb": round((g.get("AdapterRAM") or 0) / 1024 ** 3, 1),
                    "driver": g.get("DriverVersion"),
                    "res": "%sx%s" % (g.get("CurrentHorizontalResolution"),
                                      g.get("CurrentVerticalResolution")),
                    "hz": g.get("CurrentRefreshRate"),
                    "codec": g.get("VideoProcessor")})
    return out


def disk_info():
    out = {}
    for drv in ["C:", "D:", "E:"]:
        d = ps_json("Get-PSDrive %s | Select-Object Used,Free" % drv[0]) or {}
        if d:
            out[drv] = {"free_gb": round((d.get("Free") or 0) / 1024 ** 3, 1)}
    return out


HOSTS = [
    ("虎牙AL", "al.hls.huya.com", 443),
    ("虎牙HS", "hs.hls.huya.com", 443),
    ("虎牙TX", "tx.hls.huya.com", 443),
    ("B站直播", "live.bilibili.com", 443),
    ("B站API", "api.bilibili.com", 443),
    ("B站CDN", "upos-sz-mirrorcos.bilivideo.com", 443),
    ("抖音", "live.douyin.com", 443),
    ("YouTube", "www.youtube.com", 443),
]


def latency(host, port, n=3):
    vals = []
    for _ in range(n):
        t0 = time.time()
        try:
            s = socket.create_connection((host, port), timeout=3)
            s.close()
            vals.append(round((time.time() - t0) * 1000, 1))
        except Exception:
            pass
    if not vals:
        return None
    return min(vals)


SPEED_URLS = [
    ("清华镜像", "https://mirrors.tuna.tsinghua.edu.cn/anaconda/pkgs/main/win-64/repodata.json"),
    ("阿里PyPI", "https://mirrors.aliyun.com/pypi/web/packages/source/s/six/six-1.16.0.tar.gz"),
    ("Cloudflare", "https://speed.cloudflare.com/__down?bytes=20000000"),
]


def speed_test(budget_s=4.0, max_mb=12):
    """流式下载，取 4 秒内实测速率（MB/s）。"""
    best = None
    for name, url in SPEED_URLS:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            t0 = time.time()
            got = 0
            with urllib.request.urlopen(req, timeout=8) as r:
                while time.time() - t0 < budget_s and got < max_mb * 1024 * 1024:
                    chunk = r.read(262144)
                    if not chunk:
                        break
                    got += len(chunk)
            dt = max(time.time() - t0, 0.001)
            mbps = got / dt / 1024 / 1024
            cand = {"source": name, "mbps_mb": round(mbps, 2),
                    "mbytes": round(got / 1024 / 1024, 1)}
            if best is None or cand["mbps_mb"] > best["mbps_mb"]:
                best = cand
            if mbps > 8:
                break
        except Exception as e:
            continue
    return best or {"source": None, "mbps_mb": None}


def main():
    want_speed = "--speed" in sys.argv
    out = {"time": time.strftime("%Y-%m-%d %H:%M:%S"),
           "cpu": cpu_info(), "mem": mem_info(), "gpu": gpu_info(),
           "disk": disk_info(), "latency_ms": {}}
    for label, h, p in HOSTS:
        out["latency_ms"][label] = latency(h, p)
    if want_speed:
        out["speed"] = speed_test()
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
