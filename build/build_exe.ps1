# 打包 Windows 绿色便携版（默认 --onedir 秒开、零临时解压；支持 -Lite 轻量版、-OneFile 单文件、-Zip 压缩包）
# 用法：
#   全功能绿色版：powershell -ExecutionPolicy Bypass -File build\build_exe.ps1 -Zip
#   轻量绿色版  ：powershell -ExecutionPolicy Bypass -File build\build_exe.ps1 -Lite -Zip
param(
    [string]$OutDir = "",
    [switch]$Zip,
    [switch]$OneFile,
    [switch]$Lite
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

if (-not $OutDir) { $OutDir = Join-Path $root "build\dist" }

$py = (Get-Command python -ErrorAction SilentlyContinue)
if ($py) { $pyExe = $py.Source } elseif (Test-Path "D:\Program Files\python\python.exe") { $pyExe = "D:\Program Files\python\python.exe" } else { throw "未找到 python.exe" }

& $pyExe -c "import PyInstaller" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "未安装 PyInstaller，正在安装…"
    & $pyExe -m pip install -q pyinstaller
}

$rootPosix = $root.Replace('\', '/')
$oneFilePy = if ($OneFile) { "True" } else { "False" }
$litePy = if ($Lite) { "True" } else { "False" }
$appDirName = if ($Lite) { "LivePot-lite" } else { "LivePot" }
$zipName = if ($Lite) { "LivePot-lite-win64.zip" } else { "LivePot-portable-win64.zip" }
$specPath = Join-Path $root "build\$appDirName.spec"

$specContent = @"
# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
from PyInstaller.utils.hooks import (
    collect_all,
    collect_data_files,
    collect_submodules,
    copy_metadata,
)

ROOT = "$rootPosix"
ONEFILE = $oneFilePy
LITE = $litePy
APP_DIR_NAME = "$appDirName"

datas = [
    (f"{ROOT}/README.md", "."),
    (f"{ROOT}/使用说明.md", "."),
    (f"{ROOT}/CHANGELOG.md", "."),
]
binaries = []
hiddenimports = [
    "huya",
    "bili_login",
    "env_probe",
    "caption_window",
    "win_tray",
    "live_radar",
    "danmaku",
    "recorder",
    "potplayer_tuner",
    "web_sniffer",
    "hud_bar",
    "updater",
    "qrcode",
    "PIL.Image",
    "PIL.ImageTk",
    "yt_dlp",
    "yt_dlp.version",
    "streamlink",
    "streamlink_cli",
    "streamlink_cli.main",
]
if not LITE:
    hiddenimports += ["douyin", "asr_engine"]
hiddenimports += collect_submodules("livepot")

# 完整打包 streamlink + streamlink_cli，并显式复制 plugins/*.py 供 load_path() 运行时加载
for pkg in ("streamlink", "streamlink_cli"):
    try:
        d, b, h = collect_all(pkg)
        datas += d
        binaries += b
        hiddenimports += h
    except Exception:
        pass

try:
    import streamlink as _sl_mod
    _sl_plugins = Path(_sl_mod.__file__).resolve().parent / "plugins"
    if _sl_plugins.is_dir():
        datas.append((str(_sl_plugins), "streamlink/plugins"))
except Exception:
    pass

# 打包 yt-dlp 子模块与数据文件（排除测试）
try:
    hiddenimports += [
        m for m in collect_submodules("yt_dlp")
        if not m.startswith("yt_dlp.extractor.test")
    ]
    datas += collect_data_files("yt_dlp")
except Exception:
    pass

# 复制关键包元数据，使冻结版 --doctor / --diagnose 精准显示版本号
meta_pkgs = ["streamlink", "yt-dlp", "qrcode"]
if not LITE:
    meta_pkgs += ["playwright", "faster-whisper", "ctranslate2", "numpy"]
for dist_name in meta_pkgs:
    try:
        datas += copy_metadata(dist_name)
    except Exception:
        pass

excludes = ["torch", "spacy", "stanza", "matplotlib", "scipy", "pandas", "pyarrow", "cv2", "sklearn"]
if LITE:
    excludes += [
        "faster_whisper",
        "ctranslate2",
        "onnxruntime",
        "av",
        "playwright",
        "tokenizers",
        "huggingface_hub",
        "numpy",
        "argostranslate",
        "sentencepiece",
        "asr_engine",
        "douyin",
    ]

a = Analysis(
    [f"{ROOT}/LivePot.pyw"],
    pathex=[ROOT],
    binaries=binaries,
    datas=datas,
    hiddenimports=sorted(set(hiddenimports)),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)

# 剔除未使用且无 CUDA 12 / TensorRT 10 运行库支撑的巨型 GPU provider DLL（立省 ~580 MB）
_DROP_DLLS = (
    "onnxruntime_providers_cuda.dll",
    "onnxruntime_providers_tensorrt.dll",
)
a.binaries = [
    item for item in a.binaries
    if not any(d in item[0].lower() for d in _DROP_DLLS)
]

pyz = PYZ(a.pure)

if ONEFILE:
    exe = EXE(
        pyz,
        a.scripts,
        a.binaries,
        a.datas,
        [],
        name="LivePot",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        runtime_tmpdir=None,
        console=False,
        disable_windowed_traceback=False,
    )
else:
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name="LivePot",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=False,
        disable_windowed_traceback=False,
    )
    coll = COLLECT(
        exe,
        a.binaries,
        a.datas,
        strip=False,
        upx=False,
        name=APP_DIR_NAME,
    )
"@

Set-Content -Path $specPath -Value $specContent -Encoding UTF8

$editionLabel = if ($Lite) { "轻量版 (-Lite，不含离线 ASR / Playwright)" } else { "全功能离线版" }
$modeLabel = if ($OneFile) { "单文件 (--onefile)" } else { "绿色便携目录 (--onedir，秒开零临时解压)" }
Write-Host "开始打包 LivePot [$editionLabel | $modeLabel] …"

& $pyExe -m PyInstaller --noconfirm --clean --distpath "$OutDir" --workpath "build\build" "$specPath"
if ($LASTEXITCODE -ne 0) { throw "打包失败（退出码 $LASTEXITCODE）" }

if ($OneFile) {
    $exe = Join-Path $OutDir "LivePot.exe"
    $sizeMb = [Math]::Round((Get-Item $exe).Length / 1MB, 2)
    Write-Host ""
    Write-Host "完成：$exe ($sizeMb MB)"
} else {
    $dirOut = Join-Path $OutDir $appDirName
    $exe = Join-Path $dirOut "LivePot.exe"
    $dirBytes = (Get-ChildItem -Recurse -File $dirOut | Measure-Object -Property Length -Sum).Sum
    $dirMb = [Math]::Round($dirBytes / 1MB, 2)
    New-Item -ItemType Directory -Force -Path (Join-Path $dirOut "tools") | Out-Null
    foreach ($doc in @("README.md", "README.en.md", "使用说明.md", "CHANGELOG.md", "LICENSE")) {
        if (Test-Path $doc) { Copy-Item $doc $dirOut -Force }
    }
    if (Test-Path "browser-extension") {
        Copy-Item "browser-extension" (Join-Path $dirOut "browser-extension") -Recurse -Force
    }
    Write-Host ""
    Write-Host "完成：$exe（便携目录总计 $dirMb MB）"
}

if ($Zip) {
    $zipPath = Join-Path $OutDir $zipName
    if (Test-Path $zipPath) { Remove-Item -Force $zipPath }
    if ($OneFile) {
        $stage = Join-Path $OutDir "$appDirName-stage"
        if (Test-Path $stage) { Remove-Item -Recurse -Force $stage }
        New-Item -ItemType Directory -Path (Join-Path $stage "tools") | Out-Null
        Copy-Item (Join-Path $OutDir "LivePot.exe") $stage
        foreach ($doc in @("README.md", "README.en.md", "使用说明.md", "CHANGELOG.md", "LICENSE")) {
            if (Test-Path $doc) { Copy-Item $doc $stage }
        }
        if (Test-Path "browser-extension") {
            Copy-Item "browser-extension" (Join-Path $stage "browser-extension") -Recurse -Force
        }
        Compress-Archive -Path "$stage\*" -DestinationPath $zipPath -Force
        Remove-Item -Recurse -Force $stage
    } else {
        $dirOut = Join-Path $OutDir $appDirName
        Compress-Archive -Path "$dirOut\*" -DestinationPath $zipPath -Force
    }
    $zipMb = [Math]::Round((Get-Item $zipPath).Length / 1MB, 2)
    Write-Host "绿色版压缩包：$zipPath ($zipMb MB)"

    if (Test-Path "browser-extension") {
        $extZip = Join-Path $OutDir "LivePot-browser-extension.zip"
        if (Test-Path $extZip) { Remove-Item -Force $extZip }
        Compress-Archive -Path "browser-extension\*" -DestinationPath $extZip -Force
        $extKb = [Math]::Round((Get-Item $extZip).Length / 1KB, 1)
        Write-Host "浏览器扩展包：$extZip ($extKb KB)"
    }

    $sumLines = @()
    foreach ($fn in @("LivePot-portable-win64.zip", "LivePot-lite-win64.zip", "LivePot-browser-extension.zip")) {
        $fp = Join-Path $OutDir $fn
        if (Test-Path $fp) {
            $h = (Get-FileHash -Algorithm SHA256 -Path $fp).Hash.ToLower()
            $sumLines += "$h  $fn"
        }
    }
    if ($sumLines.Count -gt 0) {
        $sumFile = Join-Path $OutDir "SHA256SUMS.txt"
        Set-Content -Path $sumFile -Value ($sumLines -join "`n") -Encoding UTF8
        Write-Host "校验文件：$sumFile"
    }
}

Write-Host "提示：便携包不含 ffmpeg/PotPlayer，仍需用户自备；"
Write-Host "      把 ffmpeg.exe 放到 LivePot.exe 同目录的 tools\ 下即可被自动找到。"
