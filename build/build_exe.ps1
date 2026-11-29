# 打包成单文件 exe（Windows）
# 用法：powershell -ExecutionPolicy Bypass -File build\build_exe.ps1
param(
    [string]$OutDir = ""
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

if (-not $OutDir) { $OutDir = Join-Path $root "build\dist" }

python -c "import PyInstaller" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "未安装 PyInstaller，正在安装…"
    python -m pip install -q pyinstaller
}

Write-Host "开始打包 LivePot …"
python -m PyInstaller `
    --noconfirm --clean --onefile --windowed `
    --name LivePot `
    --add-data "README.md;." `
    --add-data "使用说明.md;." `
    --add-data "CHANGELOG.md;." `
    --hidden-import qrcode `
    --hidden-import PIL.Image `
    --hidden-import PIL.ImageTk `
    --distpath "$OutDir" `
    --workpath "build\build" `
    --specpath "build" `
    LivePot.pyw

if ($LASTEXITCODE -ne 0) { throw "打包失败（退出码 $LASTEXITCODE）" }

$exe = Join-Path $OutDir "LivePot.exe"
Write-Host ""
Write-Host "完成：$exe"
Write-Host "提示：exe 不含 ffmpeg/PotPlayer，仍需用户自备；"
Write-Host "      把 ffmpeg.exe 放到 exe 同目录的 tools\ 下即可被自动找到。"
