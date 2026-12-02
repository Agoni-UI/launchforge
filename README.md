# 一键启停 · LaunchForge

Windows 上的「一键多启 + 一键关停」小工具。把预设方案里的程序一次性拉起来，收工时再一次性全部结束。
绿色单文件，免安装，双击就用。

## 功能

- **预设方案**：办公 / 游戏 / 直播各存一套，下拉切换，打开即自动启动
- **从文件夹导入**：自动识别哪一个是真正的启动程序（目录同名、体积大、带版本信息），默认只列它；另有「全选」三态开关
- **运行状态**：● 运行中 / ○ 未运行，自动刷新；能识别「启动器拉起主程序后自己退出」这类情况（如 WPS 的 `ksolaunch.exe` → `wps.exe`）
- **三种结束**：结束本次启动 / 关闭所有程序（带确认框、可逐个取消）/ 菜单快捷结束
- **保护名单**：explorer、dwm、输入法、豆包等不会被误杀
- **自动更新**：启动后静默查 GitHub Release，有新版可一键下载、校验、替换、重启

## 更新机制

程序读的是固定地址，发多少个版本都不用改代码：

```
https://github.com/Agoni-UI/launchforge/releases/latest/download/version.json
https://github.com/Agoni-UI/launchforge/releases/latest/download/LaunchForge.exe
```

`version.json` 结构：

```json
{
  "version": "2.1.0",
  "asset": "LaunchForge.exe",
  "size": 40551071,
  "sha256": "…",
  "notes": "本次更新说明",
  "date": "2026-12-02",
  "page": "https://github.com/Agoni-UI/launchforge/releases/latest"
}
```

客户端流程：拉 version.json → 比版本号（2.1.0 这样的数字段逐段比）→ 弹窗 →
下载到 `%TEMP%` → SHA256 校验 → 批处理等进程退出后覆盖旧 exe → 自动重启。
配置在 `%LOCALAPPDATA%\LaunchForge\config.json`，升级不动它。

## 发版

```powershell
.\发版.ps1                       # 交互输入版本号，一键走完
.\发版.ps1 -Version 2.2.0 -Notes "修复 xxx" -Push
.\发版.ps1 -Local                # 只本地打包，不发布
```

脚本会：改源码里的 `VERSION` → PyInstaller 打包 → 跑 `--selftest` 自检 →
算 SHA256 → 生成 `release\version.json` → 建 Release 并上传。
装了 `gh` 就全自动；没装就打开网页让你把两个文件拖上去（记得勾 latest）。

> 用 `gh` 一条命令搞定，需要先装：`winget install --id GitHub.cli -e`，再 `gh auth login`。

## 目录

| 文件 | 说明 |
| --- | --- |
| `LaunchForge.py` | 主源码（PyQt5） |
| `发版.ps1` | 打包 + 生成版本清单 + 发布 |
| `version.json` | 当前发布版本的清单（脚本生成） |
| `logo.ico` `check.png` `dash.png` | 图标资源，打包时要 `--add-data` |
| `使用说明.txt` | 给最终用户看的说明 |
| `release/` | 发版产物，不进 git |

## 手动打包

```powershell
D:\software\python\python.exe -m PyInstaller --noconfirm --onefile --windowed --icon "logo.ico" `
  --name "一键启停" --add-data "logo.ico;." --add-data "check.png;." --add-data "dash.png;." `
  --hidden-import win32com.client --hidden-import pythoncom --hidden-import win32api `
  --hidden-import pynput.keyboard --hidden-import pynput.mouse LaunchForge.py
```

依赖：`PyQt5 pywin32 pynput pyinstaller pillow`
