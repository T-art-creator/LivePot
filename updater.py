# -*- coding: utf-8 -*-
"""LivePot 零门槛基础设施：一键自动安装 ffmpeg + SHA-256 严格校验在线自更新。

零额外第三方依赖（仅 Python 标准库 urllib / zipfile / hashlib / shutil / subprocess）。
安全设计：
- 解压所有 ZIP 前强制防 Zip-Slip 路径穿越检查；
- 自更新包强制比对官方 SHA256SUMS.txt（单字节不符立即中止）；
- 原地替换严格保留用户个人文件（config.json / cookies.txt / favorites.json / history.json / tools / recordings / cache）。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"
NO_WINDOW = 0x08000000 if os.name == "nt" else 0

GITHUB_RELEASE_LATEST_API = "https://api.github.com/repos/T-art-creator/LivePot/releases/latest"

# 官方静态 Windows ffmpeg 构建源（按轻量与可达性排序）
FFMPEG_MIRRORS = (
    ("gyan.dev 官方精简版", "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"),
    ("BtbN GitHub 官方构建", "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip"),
)

# 原地更新时绝对不能覆盖的用户数据文件/目录
PRESERVED_USER_NAMES = frozenset({
    "config.json",
    "cookies.txt",
    "favorites.json",
    "history.json",
    "env.json",
    "run.log",
    "tools",
    "recordings",
    "cache",
})


def _openers(proxy=None):
    """构造下载 opener 列表：先直连/系统，再回退显式代理（兼容有/无梯子环境）。"""
    out = [urllib.request.build_opener()]
    if proxy:
        out.append(urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy})))
    out.append(urllib.request.build_opener(urllib.request.ProxyHandler({})))
    return out


def _download_file(url, dest_path: Path, progress_cb=None, proxy=None, timeout=30.0, cancel_ev=None):
    """流式下载单个文件到 dest_path（先写 .part 再原子重命名）。"""
    dest_path = Path(dest_path)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = dest_path.with_suffix(dest_path.suffix + ".part")
    last_exc = None

    for opener in _openers(proxy):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with opener.open(req, timeout=float(timeout)) as resp:
                cl = resp.headers.get("Content-Length")
                total = int(cl) if (cl and cl.isdigit()) else 0
                got = 0
                with open(part_path, "wb") as fp:
                    while True:
                        if cancel_ev is not None and cancel_ev.is_set():
                            raise InterruptedError("用户已取消下载。")
                        chunk = resp.read(131072)
                        if not chunk:
                            break
                        fp.write(chunk)
                        got += len(chunk)
                        if callable(progress_cb):
                            progress_cb(got, total, "downloading")
            os.replace(part_path, dest_path)
            return dest_path
        except InterruptedError:
            try:
                if part_path.exists():
                    part_path.unlink()
            except OSError:
                pass
            raise
        except Exception as exc:
            last_exc = exc
            try:
                if part_path.exists():
                    part_path.unlink()
            except OSError:
                pass
    raise RuntimeError(f"下载失败（{url}）：{last_exc}")


def _safe_extract_zip(zip_path: Path, dest_dir: Path):
    """防 Zip-Slip 路径穿越的安全解压。"""
    dest_root = Path(dest_dir).resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            name = member.filename
            if not name or name.startswith(("/", "\\")) or ".." in Path(name).parts:
                raise ValueError(f"检测到非法 ZIP 路径条目：{name}")
            target = (dest_root / name).resolve()
            try:
                target.relative_to(dest_root)
            except ValueError as exc:
                raise ValueError(f"ZIP 条目越界：{name}") from exc
        zf.extractall(dest_root)
    return dest_root


# ---------------------------------------------------------------------------
# 一键自动下载并安装 ffmpeg / ffprobe 到 tools\
# ---------------------------------------------------------------------------

def extract_ffmpeg_binaries_from_zip(zip_path: Path, tools_dir: Path):
    """从 ffmpeg 官方发布 zip 中精准提取 ffmpeg.exe 与 ffprobe.exe 到 tools_dir。"""
    tools_dir = Path(tools_dir)
    tools_dir.mkdir(parents=True, exist_ok=True)
    found = {}
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            if member.is_dir():
                continue
            parts = Path(member.filename).parts
            if not parts or ".." in parts:
                continue
            leaf = parts[-1].lower()
            if leaf in ("ffmpeg.exe", "ffprobe.exe") and leaf not in found:
                tmp_out = tools_dir / f"{leaf}.tmp"
                with zf.open(member, "r") as src, open(tmp_out, "wb") as dst:
                    shutil.copyfileobj(src, dst, length=262144)
                final_out = tools_dir / leaf
                os.replace(tmp_out, final_out)
                found[leaf] = final_out
    if "ffmpeg.exe" not in found:
        raise RuntimeError("压缩包中未找到 ffmpeg.exe。")
    return found


def verify_ffmpeg_exe(ffmpeg_path: Path, timeout=10.0):
    """运行 `ffmpeg -version` 验证二进制可执行并返回首行版本信息。"""
    p = subprocess.run(
        [str(ffmpeg_path), "-version"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=float(timeout), creationflags=NO_WINDOW,
    )
    if p.returncode != 0:
        raise RuntimeError(f"ffmpeg 自检失败（exit={p.returncode}）：{(p.stderr or '')[:200]}")
    first_line = (p.stdout or "").splitlines()[0].strip() if (p.stdout or "").strip() else "ffmpeg ok"
    return first_line


def install_ffmpeg_auto(tools_dir, progress_cb=None, proxy=None, cancel_ev=None, mirrors=None):
    """自动从官方构建源下载 ffmpeg essentials 并提取 ffmpeg.exe / ffprobe.exe 到 tools_dir。"""
    tools_path = Path(tools_dir)
    tools_path.mkdir(parents=True, exist_ok=True)
    sources = tuple(mirrors) if mirrors else FFMPEG_MIRRORS
    last_err = None

    with tempfile.TemporaryDirectory(prefix="livepot_ffmpeg_") as td:
        td_path = Path(td)
        for idx, (label, url) in enumerate(sources, 1):
            if cancel_ev is not None and cancel_ev.is_set():
                raise InterruptedError("用户已取消安装。")
            zip_file = td_path / f"ffmpeg_{idx}.zip"
            if callable(progress_cb):
                progress_cb(0, 0, f"正在连接 {label}…")
            try:
                def _cb(got, total, _stage, lbl=label):
                    if callable(progress_cb):
                        pct = f"{got * 100 // total}%" if total > 0 else f"{got / 1048576:.1f} MB"
                        progress_cb(got, total, f"正在下载 {lbl}：{pct}")

                _download_file(url, zip_file, progress_cb=_cb, proxy=proxy, timeout=45.0, cancel_ev=cancel_ev)
                if callable(progress_cb):
                    progress_cb(1, 1, "正在解压提取 ffmpeg.exe 与 ffprobe.exe…")
                bins = extract_ffmpeg_binaries_from_zip(zip_file, tools_path)
                ver = verify_ffmpeg_exe(bins["ffmpeg.exe"])
                return {
                    "ok": True,
                    "source": label,
                    "ffmpeg": str(bins["ffmpeg.exe"]),
                    "ffprobe": str(bins["ffprobe.exe"]) if "ffprobe.exe" in bins else "",
                    "version": ver,
                }
            except InterruptedError:
                raise
            except Exception as exc:
                last_err = exc
                continue
    raise RuntimeError(f"所有官方源均下载失败：{last_err}")


# ---------------------------------------------------------------------------
# SHA-256 严格校验的应用内一键自更新
# ---------------------------------------------------------------------------

def parse_sha256sums(text: str):
    """解析标准 SHA256SUMS.txt（支持 `<64位十六进制>  <文件名>` 格式），返回 {filename: sha256_lower}。"""
    mapping = {}
    for line in (text or "").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        m = re.match(r"^([0-9a-fA-F]{64})\s+\*?(.+?)$", s)
        if m:
            h, fname = m.group(1).lower(), Path(m.group(2).strip()).name
            mapping[fname] = h
    return mapping


def compute_file_sha256(file_path: Path):
    """流式计算文件 SHA-256 十六进制摘要（小写）。"""
    h = hashlib.sha256()
    with open(file_path, "rb") as fp:
        while True:
            buf = fp.read(262144)
            if not buf:
                break
            h.update(buf)
    return h.hexdigest().lower()


def verify_file_sha256(file_path: Path, expected_sha256: str):
    """校验文件 SHA-256，返回 (matched: bool, actual: str, expected: str)。"""
    exp = (expected_sha256 or "").strip().lower()
    act = compute_file_sha256(Path(file_path))
    return (bool(exp) and act == exp), act, exp


def select_release_asset(assets, is_lite=False):
    """从 GitHub Release assets 列表中精准挑选当前版本对应的 zip 与 SHA256SUMS.txt。"""
    want_name = "LivePot-lite-win64.zip" if is_lite else "LivePot-portable-win64.zip"
    zip_asset = None
    sums_asset = None
    for a in assets or []:
        if not isinstance(a, dict):
            continue
        name = str(a.get("name") or "")
        if name == want_name:
            zip_asset = a
        elif name.upper() == "SHA256SUMS.TXT":
            sums_asset = a
    return zip_asset, sums_asset


def fetch_latest_release(proxy=None, timeout=10.0, api_url=GITHUB_RELEASE_LATEST_API):
    """拉取 GitHub Releases 最新版本元信息与资产列表。"""
    last_exc = None
    for opener in _openers(proxy):
        try:
            req = urllib.request.Request(
                api_url,
                headers={"User-Agent": UA, "Accept": "application/vnd.github+json"},
            )
            with opener.open(req, timeout=float(timeout)) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            if isinstance(data, dict) and data.get("tag_name"):
                return {
                    "tag": str(data["tag_name"]).strip(),
                    "version": str(data["tag_name"]).strip().lstrip("vV"),
                    "name": str(data.get("name") or data["tag_name"]),
                    "url": str(data.get("html_url") or ""),
                    "assets": list(data.get("assets") or []),
                }
        except Exception as exc:
            last_exc = exc
            continue
    raise RuntimeError(f"获取最新 Release 信息失败：{last_exc}")


def download_and_stage_update(
    release_info,
    stage_dir: Path,
    is_lite=False,
    progress_cb=None,
    proxy=None,
    cancel_ev=None,
    require_sha256=True,
):
    """下载最新便携包，强制校验 SHA-256 并安全解压到 stage_dir 等待替换。"""
    assets = (release_info or {}).get("assets") or []
    zip_asset, sums_asset = select_release_asset(assets, is_lite=is_lite)
    if not zip_asset or not zip_asset.get("browser_download_url"):
        raise RuntimeError("该 Release 中未找到匹配的 Windows 便携包资产。")

    stage_root = Path(stage_dir)
    if stage_root.exists():
        shutil.rmtree(stage_root, ignore_errors=True)
    stage_root.mkdir(parents=True, exist_ok=True)

    zip_name = str(zip_asset["name"])
    zip_path = stage_root / zip_name
    extract_dir = stage_root / "payload"

    # 1) 下载并解析官方 SHA256SUMS.txt
    expected_hash = ""
    if sums_asset and sums_asset.get("browser_download_url"):
        if callable(progress_cb):
            progress_cb(0, 0, "正在获取官方 SHA256SUMS.txt 校验指纹…")
        sums_path = stage_root / "SHA256SUMS.txt"
        _download_file(sums_asset["browser_download_url"], sums_path, proxy=proxy, timeout=20.0, cancel_ev=cancel_ev)
        sums_map = parse_sha256sums(sums_path.read_text(encoding="utf-8", errors="replace"))
        expected_hash = sums_map.get(zip_name, "")
    if require_sha256 and not expected_hash:
        raise RuntimeError(f"官方 SHA256SUMS.txt 缺失或不含 {zip_name} 的指纹，已中止更新以保障安全。")

    # 2) 下载便携包
    def _cb(got, total, _st):
        if callable(progress_cb):
            pct = f"{got * 100 // total}%" if total > 0 else f"{got / 1048576:.1f} MB"
            progress_cb(got, total, f"正在下载 {zip_name}：{pct}")

    _download_file(zip_asset["browser_download_url"], zip_path, progress_cb=_cb, proxy=proxy, timeout=60.0, cancel_ev=cancel_ev)

    # 3) 强制 SHA-256 校验
    if expected_hash:
        if callable(progress_cb):
            progress_cb(1, 1, "正在核验 SHA-256 完整性指纹…")
        ok, act, exp = verify_file_sha256(zip_path, expected_hash)
        if not ok:
            try:
                zip_path.unlink()
            except OSError:
                pass
            raise RuntimeError(f"SHA-256 校验失败！期望 {exp[:16]}…，实际 {act[:16]}…，已拒绝安装。")

    # 4) 安全解压
    if callable(progress_cb):
        progress_cb(1, 1, "校验通过！正在解压更新包…")
    _safe_extract_zip(zip_path, extract_dir)
    if not (extract_dir / "LivePot.exe").is_file():
        raise RuntimeError("解压后的更新包内未找到 LivePot.exe。")

    return {
        "ok": True,
        "version": str(release_info.get("version") or ""),
        "zip_name": zip_name,
        "sha256": expected_hash,
        "payload_dir": str(extract_dir),
    }


def build_apply_update_script(payload_dir: Path, target_dir: Path, exe_name="LivePot.exe", wait_pid=None):
    """生成安全的 Windows 延迟替换脚本（等旧进程退出→保留用户数据→覆盖更新→自动重启）。"""
    pid = int(wait_pid or os.getpid())
    src = str(Path(payload_dir).resolve())
    dst = str(Path(target_dir).resolve())
    skip_dirs = " ".join(f'"{d}"' for d in sorted(PRESERVED_USER_NAMES) if "." not in d)
    skip_files = " ".join(f'"{f}"' for f in sorted(PRESERVED_USER_NAMES) if "." in f)
    return (
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        f"set WAIT_PID={pid}\r\n"
        ":waitloop\r\n"
        "tasklist /FI \"PID eq %WAIT_PID%\" 2>nul | find \"%WAIT_PID%\" >nul\r\n"
        "if not errorlevel 1 (\r\n"
        "  timeout /t 1 /nobreak >nul\r\n"
        "  goto waitloop\r\n"
        ")\r\n"
        f"robocopy \"{src}\" \"{dst}\" /E /R:3 /W:1 /XD {skip_dirs} /XF {skip_files} >nul\r\n"
        f"start \"\" \"{dst}\\{exe_name}\"\r\n"
        f"rmdir /S /Q \"{Path(src).parent}\" >nul 2>&1\r\n"
        "del \"%~f0\" >nul 2>&1\r\n"
    )


def launch_staged_update(payload_dir: Path, target_dir: Path, exe_name="LivePot.exe"):
    """落盘并后台拉起延迟替换脚本，调用后主程序应立即退出释放文件锁。"""
    script_text = build_apply_update_script(payload_dir, target_dir, exe_name=exe_name, wait_pid=os.getpid())
    script_path = Path(payload_dir).resolve().parent.parent / "_livepot_apply_update.cmd"
    script_path.write_text(script_text, encoding="utf-8")
    subprocess.Popen(
        ["cmd.exe", "/c", str(script_path)],
        creationflags=NO_WINDOW | getattr(subprocess, "DETACHED_PROCESS", 0),
        close_fds=True,
    )
    return str(script_path)


def git_pull_update(base_dir: Path):
    """源码运行态辅助自更新：仅在工作区干净时执行 `git pull --ff-only`。"""
    root = Path(base_dir)
    if not (root / ".git").exists():
        return {"ok": False, "msg": "当前目录不是 Git 仓库，请前往 GitHub Releases 下载便携包。"}
    st = subprocess.run(["git", "status", "--porcelain"], cwd=str(root), capture_output=True, text=True, creationflags=NO_WINDOW)
    if st.returncode != 0:
        return {"ok": False, "msg": f"无法检测 Git 状态：{st.stderr.strip()}"}
    if (st.stdout or "").strip():
        return {"ok": False, "msg": "检测到本地有未提交修改，为保护你的改动已跳过自动 git pull。"}
    p = subprocess.run(["git", "pull", "--ff-only"], cwd=str(root), capture_output=True, text=True, encoding="utf-8", errors="replace", creationflags=NO_WINDOW)
    if p.returncode != 0:
        return {"ok": False, "msg": f"git pull 失败：{(p.stderr or p.stdout).strip()[:240]}"}
    return {"ok": True, "msg": f"源码已快进更新：\n{(p.stdout or '').strip()[:300]}"}
