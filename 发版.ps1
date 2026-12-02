param(
    [string]$Version,
    [string]$Notes = "",
    [switch]$Push,
    [switch]$Local,
    [switch]$SkipBuild
)

$ErrorActionPreference = "Stop"
<#
  一键启停 发版脚本
  ---------------------------------------------------------------
  用法：
    .\发版.ps1                     交互输入新版本号，打包 + 生成 version.json + 建 Release
    .\发版.ps1 -Version 2.2.0     直接指定版本号
    .\发版.ps1 -Version 2.2.0 -Notes "修复 xxx" -Push
                                 顺便提交并推送到 GitHub
    .\发版.ps1 -Local              只在本地产出 release\ 文件，不发布
    .\发版.ps1 -SkipBuild          跳过打包（dist 里已有 exe 时用）
#>

$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root
$repo = "Agoni-UI/launchforge"
$pythonDir = "D:\软件设计\python"
# PyInstaller 的 Qt 钩子用 8 位编码读路径，中文目录会变成 ????，所以打包走英文短路径
$buildLink = "D:\pyb"
if (-not (Test-Path -LiteralPath "$buildLink\python.exe")) {
    if (Test-Path -LiteralPath $buildLink) { cmd /c rmdir "$buildLink" | Out-Null }
    cmd /c mklink /J "$buildLink" "$pythonDir" | Out-Null
}
$python = "$buildLink\python.exe"

# ---------- 1. 版本号 ----------
$src = Join-Path $root "LaunchForge.py"
$text = Get-Content $src -Raw -Encoding utf8
$m = [regex]::Match($text, '(?m)^VERSION\s*=\s*"([^"]+)"')
if (-not $m.Success) { throw "LaunchForge.py 里找不到 VERSION 常量" }
$cur = $m.Groups[1].Value

if (-not $Version) {
    $Version = Read-Host "当前版本 $cur，输入新版本号（直接回车 = $cur）"
    if (-not $Version) { $Version = $cur }
}
Write-Host "版本：$cur -> $Version" -ForegroundColor Cyan

$text = $text -replace '(?m)^VERSION\s*=\s*"[^"]+"', "VERSION = `"$Version`""
[System.IO.File]::WriteAllText($src, $text, (New-Object System.Text.UTF8Encoding($false)))

# ---------- 2. 打包 ----------
$distExe = Join-Path $root "dist\一键启停.exe"
if (-not $SkipBuild) {
    Write-Host "正在打包（约 1 分钟）…" -ForegroundColor Cyan
    & $python -m PyInstaller --noconfirm --clean --onefile --windowed `
        --icon "logo.ico" --name "一键启停" `
        --add-data "logo.ico;." --add-data "check.png;." --add-data "dash.png;." `
        --hidden-import win32com.client --hidden-import pythoncom --hidden-import win32api `
        --hidden-import pynput.keyboard --hidden-import pynput.mouse `
        "LaunchForge.py"
    if ($LASTEXITCODE -ne 0) { throw "打包失败" }
    cmd /c rmdir "$buildLink" | Out-Null    # 打包用完就拆掉临时短路径
}
if (-not (Test-Path $distExe)) { throw "找不到 $distExe，先去掉 -SkipBuild 重新打包" }

# 自检：打包产物必须能跑通
Write-Host "自检中…" -ForegroundColor Cyan
$p = Start-Process -FilePath $distExe -ArgumentList "--selftest" -PassThru -Wait
if ($p.ExitCode -ne 0) { throw "自检失败 exit=$($p.ExitCode)，先看源码再发版" }
Write-Host "自检通过" -ForegroundColor Green

# ---------- 3. 整理发布物 ----------
$rel = Join-Path $root "release"
New-Item -ItemType Directory -Force -Path $rel | Out-Null
$assetName = "LaunchForge.exe"                 # 资产名用英文，URL 才干净
$assetPath = Join-Path $rel $assetName
Copy-Item -LiteralPath $distExe -Destination $assetPath -Force
$exeItem = Get-Item -LiteralPath $assetPath
$hash = (Get-FileHash -LiteralPath $assetPath -Algorithm SHA256).Hash.ToLower()

$info = [ordered]@{
    version = $Version
    asset   = $assetName
    size    = $exeItem.Length
    sha256  = $hash
    notes   = $Notes
    date    = (Get-Date -Format "yyyy-MM-dd")
    page    = "https://github.com/$repo/releases/latest"
}
$jsonPath = Join-Path $rel "version.json"
$jsonText = $info | ConvertTo-Json -Depth 4
# 必须写成不带 BOM 的 UTF-8，否则程序 json.loads 解析失败
[System.IO.File]::WriteAllText($jsonPath, $jsonText, (New-Object System.Text.UTF8Encoding($false)))
Copy-Item -LiteralPath $jsonPath -Destination (Join-Path $root "version.json") -Force

Write-Host ""
Write-Host "发布物已生成：" -ForegroundColor Green
Write-Host "  $assetPath  ($('{0:N1}' -f ($exeItem.Length / 1MB)) MB)"
Write-Host "  $jsonPath"
Write-Host "  sha256 = $hash"

# ---------- 4. 提交源码 ----------
if (-not $Local -and (git status --porcelain)) {
    git add -A | Out-Null
    $msg = if ($Notes) { "$Version $Notes" } else { $Version }
    git commit -m $msg | Out-Null
    Write-Host "已提交：$msg" -ForegroundColor Green
    if ($Push) { git push origin main }
}

if ($Local) {
    Write-Host ""
    Write-Host "只做了本地打包（-Local）。要发布就再跑一次不带 -Local。" -ForegroundColor Yellow
    return
}

# ---------- 5. 发布 Release ----------
$tag = "v$Version"
$gh = Get-Command gh -ErrorAction SilentlyContinue
if ($gh) {
    $exists = $false
    $eap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"        # gh 报 release not found 会走 stderr，别让它中断脚本
    gh release view $tag 2>$null | Out-Null
    if ($LASTEXITCODE -eq 0) { $exists = $true }
    $ErrorActionPreference = $eap
    if ($exists) {
        Write-Host "Release $tag 已存在，覆盖上传资产…" -ForegroundColor Cyan
        gh release upload $tag $assetPath $jsonPath --clobber
    } else {
        Write-Host "创建 Release $tag …" -ForegroundColor Cyan
        $noteText = if ($Notes) { $Notes } else { "一键启停 $Version" }
        gh release create $tag $assetPath $jsonPath --title "一键启停 $Version" --notes $noteText --latest
    }
    Write-Host "发布完成：https://github.com/$repo/releases/tag/$tag" -ForegroundColor Green
} else {
    Write-Host ""
    Write-Host "没装 gh 命令行，走网页上传（两个文件拖进浏览器即可）：" -ForegroundColor Yellow
    Write-Host "  1) 版本号填：$tag   标题：一键启停 $Version"
    Write-Host "  2) 上传：$assetPath"
    Write-Host "           $jsonPath"
    Write-Host "  3) 一定要选『设为最新版本 / Set as the latest release』，程序只认 latest"
    Write-Host ""
    Write-Host "以后想一条命令发布，先装 gh： winget install --id GitHub.cli -e" -ForegroundColor DarkGray
    Start-Process "https://github.com/$repo/releases/new"
}
