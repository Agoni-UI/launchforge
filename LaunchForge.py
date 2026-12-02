# -*- coding: utf-8 -*-
"""
一键启停 · LaunchForge
把「一键多启」的预设启动能力，与「关闭应用程序」的批量关停能力，合并成一个桌面工具。
双击即用：启动组 → 干活 → 一键全部关掉。

作者说明：
    * 配置保存在 %LOCALAPPDATA%\\LaunchForge\\config.json
    * 首次运行会自动继承旧版 MultiLauncher 的预设
"""

import csv
import ctypes
import getpass
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from ctypes import wintypes

from PyQt5.QtCore import Qt, QThread, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QDragEnterEvent, QDropEvent, QIcon, QPixmap
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QAction,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressDialog,
    QPushButton,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

APP_NAME = "一键启停"
APP_SUBTITLE = "预设启动 · 批量关停"
VERSION = "2.1.1"

# ---- 更新通道：GitHub Releases 的 latest/download 固定路径 ----
UPDATE_REPO = "Agoni-UI/launchforge"
UPDATE_BASE = os.environ.get(
    "LAUNCHFORGE_UPDATE_BASE",
    f"https://github.com/{UPDATE_REPO}/releases/latest/download/",
)
VERSION_URL = UPDATE_BASE + "version.json"
RELEASE_PAGE = f"https://github.com/{UPDATE_REPO}/releases/latest"

# 上一次检查更新时连通的源，下次优先用它（省掉重新试错的时间）
PREFERRED_UPDATE_BASE = ""
HTTP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    f"(KHTML, like Gecko) LaunchForge/{VERSION}"
)


def update_bases():
    """能同时提供 version.json 与 exe 的源（GitHub Releases 路径）。"""
    env = os.environ.get("LAUNCHFORGE_UPDATE_BASE")
    if env:
        return [env]
    tail = f"https://github.com/{UPDATE_REPO}/releases/latest/download/"
    bases = [
        "https://gh-proxy.com/" + tail,
        "https://ghfast.top/" + tail,
        tail,
        "https://ghproxy.net/" + tail,
    ]
    if PREFERRED_UPDATE_BASE and PREFERRED_UPDATE_BASE in bases:
        bases.remove(PREFERRED_UPDATE_BASE)
        bases.insert(0, PREFERRED_UPDATE_BASE)
    return bases


def version_json_bases():
    """只用来取 version.json 的补充 CDN 源（可能带缓存，仅作兜底）。"""
    if os.environ.get("LAUNCHFORGE_UPDATE_BASE"):
        return []
    head = f"https://fastly.jsdelivr.net/gh/{UPDATE_REPO}@main/version.json"
    return [head, head.replace("fastly.", "gcore.")]


def fetch_version_info(bases=None, timeout=6, extra_bases=None, soft_cap=1.5):
    """并发探测所有源，取版本号最高的那份。

    不再"谁先回就用谁"：CDN 缓存常常先回但版本旧，所以统一等到 soft_cap 秒
    或全部返回，再比较版本号；若最高版本只来自 CDN，再把没回的源补探一次。
    """
    bases = list(bases or update_bases())
    extra = list(extra_bases if extra_bases is not None else version_json_bases())
    targets = [(b, b + "version.json") for b in bases] + [(None, u) for u in extra]
    lock = threading.Lock()
    state = {}

    def probe(slot, tmo):
        info = None
        try:
            info = fetch_json(targets[slot][1], timeout=tmo)
        except Exception:
            info = None
        with lock:
            state[slot] = info

    def wait_round(slots, tmo):
        with lock:
            for s in slots:
                state.pop(s, None)
        for s in slots:
            threading.Thread(target=probe, args=(s, tmo), daemon=True).start()
        start = time.time()
        while time.time() - start < tmo + 1:
            with lock:
                finished = [s for s in slots if s in state]
                ok = [s for s in finished if state[s] is not None]
            if len(finished) >= len(slots) or (ok and time.time() - start >= soft_cap):
                break
            time.sleep(0.05)

    slots = list(range(len(targets)))
    wait_round(slots, timeout)

    with lock:
        ok = [s for s in slots if state.get(s)]
        miss = [s for s in slots if not state.get(s)]
    # 只拿到 CDN 的结果（可能缓存旧版本）时，把没回的源再补探一次
    if ok and miss and all(targets[s][0] is None for s in ok):
        wait_round(miss, min(timeout, 4))
        with lock:
            ok = [s for s in slots if state.get(s)]

    if not ok:
        raise RuntimeError("所有更新源都无法连接")

    with lock:
        got = [(targets[s][0], state[s]) for s in slots if state.get(s)]
    best_base, best_info = got[0]
    for base, info in got[1:]:
        if parse_version(str(info.get("version") or "")) > parse_version(
            str(best_info.get("version") or "")
        ):
            best_base, best_info = base, info
    # CDN 源下不了 exe，回落到 GitHub 源
    return best_info, (best_base or update_bases()[0])

CREATE_NO_WINDOW = 0x08000000
IS_WIN = sys.platform == "win32"

# 老版本里的特殊连坐规则：启动脚本的进程名 -> 额外要一起结束的进程
SPECIAL_KILL_MAP = {"start_without_steam.bat": ["VTube Studio.exe"]}

# 默认保护名单（关闭所有程序时永不误杀）
DEFAULT_WHITELIST = [
    "explorer.exe",
    "dwm.exe",
    "taskkill.exe",
    "ctfmon.exe",
    "TextInputHost.exe",
    "ShellExperienceHost.exe",
    "StartMenuExperienceHost.exe",
    "SearchApp.exe",
    "SearchHost.exe",
    "sihost.exe",
    "ApplicationFrameHost.exe",
    "Doubao.exe",
]

# 已知"启动器"：自己启动完就退出，真正在跑的是下面这些进程
DEFAULT_ALIASES = {
    "ksolaunch.exe": ["wps.exe", "et.exe", "wpp.exe"],
}


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #
def resource_path(name):
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)


def app_data_dir():
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    elif sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Application Support")
    else:
        base = os.path.expanduser("~/.config")
    path = os.path.join(base, "LaunchForge")
    os.makedirs(path, exist_ok=True)
    return path


CONFIG_DIR = app_data_dir()
CONFIG_FILE = os.path.join(CONFIG_DIR, "config.json")
LEGACY_FILE = os.path.join(
    os.environ.get("LOCALAPPDATA", ""), "MultiLauncher", "launcher_presets.json"
)


def decode_bytes(raw):
    for enc in ("utf-8", "mbcs", "gbk"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "ignore")


def hidden_run(args, timeout=25):
    return subprocess.run(
        args,
        capture_output=True,
        timeout=timeout,
        creationflags=CREATE_NO_WINDOW if IS_WIN else 0,
    )


def friendly_name(path):
    base = os.path.basename(path.rstrip("\\/"))
    if base.lower().endswith(".lnk"):
        base = base[:-4]
    elif base.lower().endswith(".exe"):
        base = base[:-4]
    return base


# --------------------------------------------------------------------------- #
# 进程表：靠 tasklist 拿 pid / 名称 / 所属用户
# --------------------------------------------------------------------------- #
class ProcInfo:
    __slots__ = ("pid", "name", "user", "session")

    def __init__(self, pid, name, user="", session=""):
        self.pid = pid
        self.name = name
        self.user = user
        self.session = session

    @property
    def own(self):
        u = (self.user or "").split("\\")[-1].strip().lower()
        return u == CURRENT_USER.lower()


CURRENT_USER = getpass.getuser()


def list_processes(detail=False):
    """detail=True 时带用户名（较慢），否则只取名称与 pid（快）。"""
    if not IS_WIN:
        return []
    args = ["tasklist", "/fo", "csv", "/nh"]
    if detail:
        args.append("/v")
    try:
        out = hidden_run(args)
    except Exception:
        return []
    text = decode_bytes(out.stdout or b"")
    procs = []
    for row in csv.reader(io.StringIO(text)):
        if len(row) < 2:
            continue
        try:
            pid = int(row[1])
        except (TypeError, ValueError):
            continue
        user = row[6] if detail and len(row) > 6 else ""
        session = row[2] if len(row) > 2 else ""
        procs.append(ProcInfo(pid, row[0], user, session))
    return procs


def parent_map():
    """pid -> (ppid, name)，用于保护自身的整条父进程链。"""
    TH32CS_SNAPPROCESS = 0x00000002

    class PROCESSENTRY32(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    result = {}
    if not IS_WIN:
        return result
    snap = ctypes.windll.kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap in (0, -1):
        return result
    entry = PROCESSENTRY32()
    entry.dwSize = ctypes.sizeof(PROCESSENTRY32)
    try:
        ok = ctypes.windll.kernel32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            result[int(entry.th32ProcessID)] = (
                int(entry.th32ParentProcessID),
                entry.szExeFile,
            )
            ok = ctypes.windll.kernel32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        ctypes.windll.kernel32.CloseHandle(snap)
    return result


def ancestor_pids():
    pmap = parent_map()
    protected, cursor = set(), os.getpid()
    while cursor and cursor not in protected:
        protected.add(cursor)
        cursor = pmap.get(cursor, (0, ""))[0]
    return protected


# --------------------------------------------------------------------------- #
# 启动 / 结束
# --------------------------------------------------------------------------- #
class ShellProc:
    """WScript.Shell.Run 启动的进程，行为对齐 subprocess.Popen。"""

    def __init__(self, pid, target):
        self.pid = pid
        self.target = target

    def wait(self, timeout=None):
        return 0

    def kill(self):
        try:
            hidden_run(["taskkill", "/f", "/t", "/pid", str(self.pid)], timeout=6)
        except Exception:
            pass


def resolve_lnk(path):
    if not (IS_WIN and path.lower().endswith(".lnk")):
        return path
    try:
        import pythoncom
        import win32com.client

        pythoncom.CoInitialize()
        try:
            shell = win32com.client.Dispatch("WScript.Shell")
            target = shell.CreateShortCut(path).TargetPath
        finally:
            pythoncom.CoUninitialize()
        if target and os.path.exists(target):
            return target
    except Exception:
        pass
    return path


def launch_program(path):
    """启动一个文件，返回 (proc 或 None, 解析后的真实路径)。"""
    resolved = resolve_lnk(path)
    ext = os.path.splitext(resolved)[1].lower()

    if IS_WIN:
        if ext in (".bat", ".cmd"):
            work_dir = os.path.dirname(resolved) or os.getcwd()
            proc = subprocess.Popen(
                [resolved], cwd=work_dir, creationflags=subprocess.CREATE_NEW_CONSOLE
            )
            return proc, resolved
        if ext in (".exe", ".com"):
            proc = subprocess.Popen(resolved, cwd=tempfile.mkdtemp())
            return proc, resolved

    if sys.platform == "darwin":
        subprocess.Popen(["open", path])
        return None, resolved
    if os.name != "nt":
        subprocess.Popen(["xdg-open", path])
        return None, resolved

    # .lnk、文档、快捷方式等交给 shell
    if IS_WIN:
        try:
            import pythoncom
            import win32com.client

            pythoncom.CoInitialize()
            try:
                shell = win32com.client.Dispatch("WScript.Shell")
                pid = shell.Run(resolved, 1, False)
            finally:
                pythoncom.CoUninitialize()
            if pid:
                return ShellProc(pid, resolved), resolved
        except Exception:
            pass
        try:
            os.startfile(path)
        except Exception:
            pass
    return None, resolved


def kill_pid(pid, tree=True):
    if not pid:
        return
    args = ["taskkill", "/f", "/pid", str(pid)]
    if tree:
        args.insert(3, "/t")
    try:
        hidden_run(args, timeout=8)
    except Exception:
        pass


def kill_image(name):
    if not name:
        return
    try:
        hidden_run(["taskkill", "/f", "/im", name], timeout=8)
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# 样式
# --------------------------------------------------------------------------- #
QSS = """
QWidget {
    color: #e7eaf3;
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    font-size: 10pt;
}
QMainWindow, QDialog, QMessageBox, QInputDialog { background: #12151c; }
QLabel, QCheckBox, QStatusBar, QStatusBar QLabel { background: transparent; }
QMenuBar { background: #12151c; color: #aab3c7; }
QMenuBar::item { padding: 4px 10px; background: transparent; }
QMenuBar::item:selected { background: #232a3a; border-radius: 5px; }
QMenu { background: #1a1f2b; border: 1px solid #2a3143; padding: 6px; }
QMenu::item { padding: 6px 22px 6px 14px; border-radius: 5px; }
QMenu::item:selected { background: #2c3a58; }
QFrame#header {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
                stop:0 #1b2440, stop:1 #23203d);
    border: 1px solid #2c3550;
    border-radius: 12px;
}
QLabel#title { font-size: 15pt; font-weight: 600; color: #ffffff; }
QLabel#subtitle { font-size: 9pt; color: #8f9bb5; }
QLabel#hint { color: #8f9bb5; font-size: 9pt; }
QLabel#count { color: #7ee2a8; font-size: 9pt; }

QListWidget {
    background: #0d1016;
    border: 1px solid #232a3a;
    border-radius: 10px;
    padding: 6px;
    outline: none;
}
QListWidget::item {
    padding: 9px 10px;
    border-radius: 7px;
    margin: 2px 0px;
    background: transparent;
}
QListWidget::item:hover { background: #1a1f2b; }
QListWidget::item:selected { background: #2a3a5c; color: #ffffff; }

QComboBox {
    background: #1a1f2b;
    border: 1px solid #2a3143;
    border-radius: 8px;
    padding: 6px 10px;
}
QComboBox:hover { border-color: #43506e; }
QComboBox QAbstractItemView {
    background: #1a1f2b;
    border: 1px solid #2a3143;
    selection-background-color: #2c3a58;
    outline: none;
}

QPushButton {
    background: #1f2534;
    border: 1px solid #2c3448;
    border-radius: 8px;
    padding: 8px 13px;
    color: #d6dced;
}
QPushButton:hover { background: #27303f; border-color: #3d4a66; }
QPushButton:pressed { background: #171c27; }
QPushButton:disabled { color: #5c6479; background: #171b24; border-color: #222834; }

QPushButton#primary {
    background: #1f7a4d;
    border: 1px solid #2a9660;
    color: #ffffff;
    font-weight: 600;
}
QPushButton#primary:hover { background: #25905c; }
QPushButton#primary:disabled { background: #1d3b2d; border-color: #24493a; color: #6f8b7d; }

QPushButton#danger {
    background: #7a2530;
    border: 1px solid #96303d;
    color: #ffe9ec;
    font-weight: 600;
}
QPushButton#danger:hover { background: #91303c; }
QPushButton#danger:disabled { background: #3a1f25; border-color: #4a2830; color: #8d6a70; }

QPushButton#flat {
    background: transparent;
    border: 1px solid #262d3d;
    padding: 6px 10px;
    color: #a9b3c8;
}
QPushButton#flat:hover { background: #1b2130; color: #e7eaf3; }

QTextEdit, QLineEdit {
    background: #0d1016;
    border: 1px solid #262d3d;
    border-radius: 8px;
    padding: 6px;
    selection-background-color: #2c3a58;
}
QCheckBox { spacing: 8px; }
QCheckBox::indicator {
    width: 15px; height: 15px;
    border: 1px solid #3b4459;
    border-radius: 4px;
    background: #131722;
}
QCheckBox::indicator:hover { border-color: #55648a; }
QCheckBox::indicator:checked {
    background: #25905c;
    border-color: #2a9660;
    image: url(__CHECK__);
}
QCheckBox::indicator:indeterminate {
    background: #354a72;
    border-color: #4a5f8a;
    image: url(__DASH__);
}
QScrollBar:vertical {
    background: transparent; width: 9px; margin: 2px;
}
QScrollBar::handle:vertical {
    background: #2f3a52; border-radius: 4px; min-height: 28px;
}
QScrollBar::handle:vertical:hover { background: #3d4a66; }
QScrollBar::add-line, QScrollBar::sub-line { height: 0px; }
QStatusBar { background: #0f1218; color: #8f9bb5; }
"""


def style_sheet():
    """把图标占位符换成真实路径（打包后也一样能用）。"""
    qss = QSS
    for token, name in (("__CHECK__", "check.png"), ("__DASH__", "dash.png")):
        path = resource_path(name)
        if os.path.exists(path):
            qss = qss.replace(token, path.replace("\\", "/"))
        else:
            qss = qss.replace("image: url(%s);" % token, "")
    return qss


# --------------------------------------------------------------------------- #
# 后台进程监视
# --------------------------------------------------------------------------- #
class ProcWatcher(QThread):
    updated = pyqtSignal(set, set)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._stop = False

    def run(self):
        while not self._stop:
            procs = list_processes(detail=False)
            names = {p.name.lower() for p in procs}
            pids = {p.pid for p in procs}
            if self._stop:
                return
            try:
                self.updated.emit(names, pids)
            except RuntimeError:
                return
            for _ in range(30):
                if self._stop:
                    return
                self.msleep(100)

    def stop(self):
        self._stop = True
        self.wait(1500)


# --------------------------------------------------------------------------- #
# 宏录制
# --------------------------------------------------------------------------- #
try:
    from pynput.keyboard import Key
    from pynput.keyboard import Listener as KeyboardListener
    from pynput.mouse import Button
    from pynput.mouse import Controller as MouseController
    from pynput.mouse import Listener as MouseListener

    HAS_PYNPUT = True
except Exception:
    HAS_PYNPUT = False


class MacroRecorderDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("录制总宏")
        self.setModal(True)
        self.setMinimumSize(340, 150)
        layout = QVBoxLayout(self)
        self.label = QLabel("准备录制，请执行要记忆的鼠标操作…\n按 ESC 或点「停止录制」结束。")
        self.label.setWordWrap(True)
        layout.addWidget(self.label)
        row = QHBoxLayout()
        self.btn_stop = QPushButton("停止录制")
        self.btn_stop.clicked.connect(self.stop_recording)
        row.addStretch()
        row.addWidget(self.btn_stop)
        layout.addLayout(row)

        self.events = []
        self.recording = False
        self.start_time = 0.0
        self._stop_flag = threading.Event()
        self.mouse_listener = None
        self.keyboard_listener = None
        self.start_recording()

    def start_recording(self):
        if not HAS_PYNPUT:
            QMessageBox.warning(self, "无法录制", "缺少 pynput，鼠标宏功能不可用。")
            self.reject()
            return
        self.events.clear()
        self.start_time = time.perf_counter()
        self.recording = True

        def on_move(x, y):
            if not self.recording or self._stop_flag.is_set():
                return False
            self.events.append(
                {"type": "move", "x": x, "y": y, "time": time.perf_counter() - self.start_time}
            )
            return True

        def on_click(x, y, button, pressed):
            if not self.recording or self._stop_flag.is_set():
                return False
            self.events.append(
                {
                    "type": "click",
                    "x": x,
                    "y": y,
                    "button": button.name,
                    "pressed": pressed,
                    "time": time.perf_counter() - self.start_time,
                }
            )
            return True

        def on_scroll(x, y, dx, dy):
            if not self.recording or self._stop_flag.is_set():
                return False
            self.events.append(
                {"type": "scroll", "x": x, "y": y, "dx": dx, "dy": dy,
                 "time": time.perf_counter() - self.start_time}
            )
            return True

        self.mouse_listener = MouseListener(on_move=on_move, on_click=on_click, on_scroll=on_scroll)
        self.mouse_listener.start()

        def on_press(key):
            if key == Key.esc:
                QTimer.singleShot(0, self.stop_recording)
                return False
            return True

        self.keyboard_listener = KeyboardListener(on_press=on_press)
        self.keyboard_listener.start()
        self.label.setText("● 录制中… 按 ESC 或点「停止录制」结束。")

    def stop_recording(self):
        if not self.recording:
            return
        self.recording = False
        self._stop_flag.set()
        if self.mouse_listener and self.mouse_listener.running:
            self.mouse_listener.stop()
        if self.keyboard_listener and self.keyboard_listener.running:
            self.keyboard_listener.stop()
        self.label.setText(f"录制完成，共 {len(self.events)} 个事件。")
        self.btn_stop.setEnabled(False)
        self.btn_stop.setText("已停止")

    def get_events(self):
        return self.events

    def closeEvent(self, event):
        self.stop_recording()
        event.accept()


def play_macro(macro):
    if not macro or not HAS_PYNPUT:
        return
    controller = MouseController()
    last_time = 0.0
    for event in macro:
        delta = event.get("time", 0) - last_time
        if delta > 0:
            time.sleep(delta)
        last_time = event.get("time", 0)
        etype = event.get("type")
        if etype == "move":
            controller.position = (event["x"], event["y"])
        elif etype == "click":
            btn = {"left": Button.left, "right": Button.right, "middle": Button.middle}.get(
                event.get("button")
            )
            if btn:
                if event.get("pressed"):
                    controller.press(btn)
                else:
                    controller.release(btn)
        elif etype == "scroll":
            controller.scroll(event.get("dx", 0), event.get("dy", 0))


# --------------------------------------------------------------------------- #
# 检查更新
# --------------------------------------------------------------------------- #
def parse_version(text):
    parts = []
    for chunk in str(text or "").replace("-", ".").replace("_", ".").split("."):
        digits = "".join(ch for ch in chunk if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts)


def fetch_json(url, timeout=10):
    req = urllib.request.Request(url, headers={"User-Agent": HTTP_UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        # utf-8-sig：容忍带 BOM 的 json（Windows 记事本/PowerShell 写出来常带 BOM）
        return json.loads(resp.read().decode("utf-8-sig", "ignore"))


class DownloadWorker(QThread):
    progress = pyqtSignal(int, int)
    failed = pyqtSignal(str)
    finished_ok = pyqtSignal(str)

    def __init__(self, url, dest, expect_sha="", parent=None):
        super().__init__(parent)
        self.url = url
        self.dest = dest
        self.expect_sha = (expect_sha or "").lower()

    def run(self):
        try:
            req = urllib.request.Request(self.url, headers={"User-Agent": HTTP_UA})
            with urllib.request.urlopen(req, timeout=30) as resp, open(self.dest, "wb") as f:
                total = int(resp.headers.get("Content-Length") or 0)
                got = 0
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    f.write(chunk)
                    got += len(chunk)
                    self.progress.emit(got, total)
        except Exception as exc:
            self.failed.emit(f"下载失败：{exc}")
            return

        if self.expect_sha:
            digest = hashlib.sha256()
            try:
                with open(self.dest, "rb") as f:
                    for chunk in iter(lambda: f.read(1 << 20), b""):
                        digest.update(chunk)
            except Exception as exc:
                self.failed.emit(f"读取下载文件失败：{exc}")
                return
            if digest.hexdigest().lower() != self.expect_sha:
                self.failed.emit("校验失败：文件不完整或被改动，已放弃安装。")
                return
        self.finished_ok.emit(self.dest)


def apply_update(new_file, exe=None, pid=None):
    """用批处理等待目标进程退出，再替换 exe 并重启。成功返回 True。"""
    if exe is None:
        if not getattr(sys, "frozen", False):
            return False
        exe = os.path.abspath(sys.executable)
    if pid is None:
        pid = os.getpid()
    exe = os.path.abspath(exe)
    bat = os.path.join(tempfile.gettempdir(), f"launchforge_update_{pid}.bat")
    lines = [
        "@echo off",
        "setlocal enabledelayedexpansion",
        "chcp 936 >nul",
        ":wait",
        f'tasklist /fi "PID eq {pid}" | findstr /i "{pid}" >nul',
        "if not errorlevel 1 (",
        "  timeout /t 1 /nobreak >nul",
        "  goto wait",
        ")",
        "timeout /t 1 /nobreak >nul",
        "set /a tries=0",
        ":mv",
        f'move /y "{new_file}" "{exe}" >nul 2>&1',
        "if not errorlevel 1 goto ok",
        "set /a tries+=1",
        "if !tries! lss 20 (",
        "  timeout /t 1 /nobreak >nul",
        "  goto mv",
        ")",
        'echo update failed > "%TEMP%\\launchforge_update.err"',
        "goto end",
        ":ok",
        f'start "" "{exe}"',
        ":end",
        'del "%~f0"',
    ]
    try:
        with open(bat, "w", encoding="gbk", errors="ignore") as f:
            f.write("\r\n".join(lines) + "\r\n")
        subprocess.Popen(["cmd", "/c", bat], creationflags=CREATE_NO_WINDOW, close_fds=True)
        return True
    except Exception:
        return False


# --------------------------------------------------------------------------- #
# 关闭所有程序：确认对话框
# --------------------------------------------------------------------------- #
class KillAllDialog(QDialog):
    def __init__(self, targets, kept=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("关闭所有程序")
        self.setMinimumSize(440, 480)
        self.setModal(True)
        layout = QVBoxLayout(self)

        tip = QLabel(
            "下面这些程序将被 <b>强制结束</b>，未保存的内容会丢失。<br>"
            "取消勾选的会被保留；系统外壳进程已在保护名单内。"
        )
        tip.setWordWrap(True)
        layout.addWidget(tip)

        self.list = QListWidget()
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        for p in targets:
            item = QListWidgetItem(f"{p.name}    PID {p.pid}")
            item.setData(Qt.UserRole, p.pid)
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked)
            self.list.addItem(item)
        if kept:
            sep = QListWidgetItem("以下在保护名单内，不会被关闭")
            sep.setFlags(Qt.NoItemFlags)
            sep.setForeground(QColor("#6b7488"))
            self.list.addItem(sep)
            for p in kept:
                item = QListWidgetItem(f"{p.name}    PID {p.pid}    受保护")
                item.setFlags(Qt.NoItemFlags)
                item.setForeground(QColor("#6b7488"))
                self.list.addItem(item)
        layout.addWidget(self.list, 1)

        row = QHBoxLayout()
        btn_all = QPushButton("全选")
        btn_all.setObjectName("flat")
        btn_none = QPushButton("全不选")
        btn_none.setObjectName("flat")
        btn_all.clicked.connect(lambda: self._set_all(True))
        btn_none.clicked.connect(lambda: self._set_all(False))
        row.addWidget(btn_all)
        row.addWidget(btn_none)
        row.addStretch()
        self.chk_exit = QCheckBox("关闭完成后退出本工具")
        row.addWidget(self.chk_exit)
        layout.addLayout(row)

        buttons = QDialogButtonBox()
        self.btn_ok = QPushButton(f"强制关闭 {len(targets)} 个")
        self.btn_ok.setObjectName("danger")
        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.setObjectName("flat")
        buttons.addButton(self.btn_ok, QDialogButtonBox.AcceptRole)
        buttons.addButton(self.btn_cancel, QDialogButtonBox.RejectRole)
        self.btn_ok.clicked.connect(self.accept)
        self.btn_cancel.clicked.connect(self.reject)
        layout.addWidget(buttons)
        self.list.itemChanged.connect(self._sync_count)

    def _set_all(self, state):
        for i in range(self.list.count()):
            self.list.item(i).setCheckState(Qt.Checked if state else Qt.Unchecked)

    def _sync_count(self, *_):
        n = len(self.selected())
        self.btn_ok.setText(f"强制关闭 {n} 个")
        self.btn_ok.setEnabled(n > 0)

    def selected(self):
        pids = []
        for i in range(self.list.count()):
            item = self.list.item(i)
            pid = item.data(Qt.UserRole)
            if pid is None:
                continue
            if item.checkState() == Qt.Checked:
                pids.append(int(pid))
        return pids


class WhitelistDialog(QDialog):
    def __init__(self, names, parent=None):
        super().__init__(parent)
        self.setWindowTitle("保护名单")
        self.setMinimumSize(380, 380)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("每行一个进程名，「关闭所有程序」时永不结束它们。"))
        self.edit = QTextEdit()
        self.edit.setPlainText("\n".join(names))
        layout.addWidget(self.edit, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def values(self):
        out = []
        for line in self.edit.toPlainText().splitlines():
            name = line.strip()
            if not name:
                continue
            if not name.lower().endswith(".exe"):
                name += ".exe"
            out.append(name)
        return out


def exe_description(path):
    """读 exe 的版本信息（FileDescription / ProductName），取不到就返回空串。"""
    if not path.lower().endswith(".exe"):
        return ""
    try:
        import win32api

        trans = win32api.GetFileVersionInfo(path, "\\VarFileInfo\\Translation")
        for lang, cp in list(trans)[:4]:
            base = "\\%04x%04x\\%%s" % (lang, cp)
            for key in ("FileDescription", "ProductName"):
                try:
                    val = win32api.GetFileVersionInfo(path, base % key)
                    if val:
                        return val
                except Exception:
                    continue
    except Exception:
        pass
    return ""


class FolderImportDialog(QDialog):
    """选一个文件夹，自动挑出主程序，勾选后批量加入方案。"""

    EXTS = (".exe", ".lnk", ".bat", ".cmd", ".com")
    # 这些名字基本不是"启动程序"，直接排除在推荐之外
    NOISE = (
        "unins", "uninstall", "卸载", "setup", "install", "update", "upgrade",
        "crash", "crashpad", "helper", "report", "feedback", "repair", "修复",
        "vcredist", "dxsetup", "eula", "license", "remove", "register",
    )

    def __init__(self, folder, existing=(), parent=None):
        super().__init__(parent)
        self.setWindowTitle("从文件夹导入")
        self.setMinimumSize(500, 540)
        self.setModal(True)
        self.folder = folder
        self.existing = {os.path.normcase(os.path.abspath(p)) for p in existing}
        self._cache = {}

        layout = QVBoxLayout(self)
        head = QLabel(f"<b>{folder}</b>")
        head.setWordWrap(True)
        layout.addWidget(head)

        opt_row = QHBoxLayout()
        self.chk_recursive = QCheckBox("包含子文件夹")
        self.chk_recursive.toggled.connect(self.scan)
        self.chk_main_only = QCheckBox("只看启动程序")
        self.chk_main_only.setChecked(True)
        self.chk_main_only.toggled.connect(self.scan)
        opt_row.addWidget(self.chk_recursive)
        opt_row.addWidget(self.chk_main_only)
        opt_row.addStretch()
        self.lbl_count = QLabel("")
        self.lbl_count.setObjectName("hint")
        opt_row.addWidget(self.lbl_count)
        layout.addLayout(opt_row)

        all_row = QHBoxLayout()
        self.chk_all = QCheckBox("全选")
        self.chk_all.setTristate(True)
        self.chk_all.setCheckState(Qt.Checked)
        self.chk_all.clicked.connect(self._on_all_clicked)
        all_row.addWidget(self.chk_all)
        self.lbl_tip = QLabel("")
        self.lbl_tip.setObjectName("hint")
        all_row.addWidget(self.lbl_tip, 1)
        layout.addLayout(all_row)

        self.list = QListWidget()
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list.itemChanged.connect(self._sync_count)
        layout.addWidget(self.list, 1)

        buttons = QDialogButtonBox()
        self.btn_ok = QPushButton("加入 0 个")
        self.btn_ok.setObjectName("primary")
        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.setObjectName("flat")
        self.btn_ok.clicked.connect(self.accept)
        self.btn_cancel.clicked.connect(self.reject)
        buttons.addButton(self.btn_ok, QDialogButtonBox.AcceptRole)
        buttons.addButton(self.btn_cancel, QDialogButtonBox.RejectRole)
        layout.addWidget(buttons)

        self.scan()

    # ---- 扫描与识别 ----
    def collect(self):
        key = self.chk_recursive.isChecked()
        if key in self._cache:
            return self._cache[key]
        exts = self.EXTS
        self_exe = os.path.normcase(os.path.abspath(sys.executable))
        found = []
        if key:
            for root, dirs, files in os.walk(self.folder):
                dirs[:] = [
                    d for d in dirs
                    if not d.startswith("$") and d.lower() != "system volume information"
                ]
                for f in files:
                    if f.lower().endswith(exts):
                        found.append(os.path.join(root, f))
                if len(found) > 800:
                    break
        else:
            try:
                names = os.listdir(self.folder)
            except OSError:
                names = []
            for f in names:
                p = os.path.join(self.folder, f)
                if os.path.isfile(p) and f.lower().endswith(exts):
                    found.append(p)
        out = []
        for p in sorted(found, key=lambda x: os.path.basename(x).lower()):
            if os.path.normcase(os.path.abspath(p)) == self_exe:
                continue  # 不把本工具自己加进去
            out.append(p)
        out = out[:800]
        self._cache[key] = out
        return out

    def _score(self, path, root, folder_name):
        base = os.path.splitext(os.path.basename(path))[0]
        low = base.lower()
        ext = os.path.splitext(path)[1].lower()
        if ext in (".bat", ".cmd"):
            return 40  # 脚本本身就算入口
        for noise in self.NOISE:
            if noise in low:
                return -999

        score = 0
        if folder_name:
            if low == folder_name:
                score += 120
            elif folder_name in low:
                score += 70
            elif len(folder_name) >= 4 and low.startswith(folder_name[:4]):
                score += 30
        if os.path.dirname(os.path.abspath(path)) == root:
            score += 40
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
        if size >= 5 * 1024 * 1024:
            score += 25
        elif size >= 1024 * 1024:
            score += 15
        elif size >= 200 * 1024:
            score += 5
        if ext == ".exe" and exe_description(path):
            score += 20
        if any(k in low for k in ("launcher", "start", "main", "app", "启动")):
            score += 10
        return score

    def analyze(self, paths):
        folder_name = os.path.basename(os.path.normpath(self.folder)).lower()
        root = os.path.abspath(self.folder)
        scored = {p: self._score(p, root, folder_name) for p in paths}
        mains = {p for p, s in scored.items() if s >= 70}
        if not mains and scored:
            best = max(scored.values())
            if best > 0:
                mains = {p for p, s in scored.items() if s >= best - 10}
        return scored, mains

    def scan(self, *_):
        paths = self.collect()
        scored, mains = self.analyze(paths)
        only_main = self.chk_main_only.isChecked()

        shown = [p for p in paths if (p in mains or not only_main)]
        if only_main and not shown:
            shown = paths
            self.lbl_tip.setText("没识别出明显的启动程序，已列出全部")
        elif only_main:
            self.lbl_tip.setText(f"已自动勾选 {len([p for p in shown if p in mains])} 个启动程序")
        else:
            self.lbl_tip.setText("已取消筛选，列出全部文件")

        self.list.blockSignals(True)
        self.list.clear()
        for p in shown:
            in_plan = os.path.normcase(os.path.abspath(p)) in self.existing
            label = os.path.relpath(p, self.folder) if self.chk_recursive.isChecked() else os.path.basename(p)
            if p in mains and len(paths) > 1:
                label += "      ★ 启动程序"
            if in_plan:
                label += "     已在方案中"
            item = QListWidgetItem(label)
            item.setData(Qt.UserRole, p)
            item.setToolTip(p)
            if in_plan:
                item.setFlags(Qt.NoItemFlags)
                item.setForeground(QColor("#6b7488"))
            else:
                item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
                default_on = (p in mains) if mains else True
                item.setCheckState(Qt.Checked if default_on else Qt.Unchecked)
                if p in mains:
                    item.setForeground(QColor("#7ee2a8"))
            self.list.addItem(item)
        self.list.blockSignals(False)
        self._sync_count()

    # ---- 全选开关 ----
    def _on_all_clicked(self, _checked):
        target = self.chk_all.checkState() != Qt.Unchecked
        self.list.blockSignals(True)
        for i in range(self.list.count()):
            it = self.list.item(i)
            if it.flags() & Qt.ItemIsUserCheckable:
                it.setCheckState(Qt.Checked if target else Qt.Unchecked)
        self.list.blockSignals(False)
        self._sync_count()

    def _sync_count(self, *_):
        n = len(self.selected())
        total = self.list.count()
        self.lbl_count.setText(f"显示 {total} 项，已勾选 {n} 项")
        self.btn_ok.setText(f"加入 {n} 个")
        self.btn_ok.setEnabled(n > 0)
        self.chk_all.blockSignals(True)
        if n == 0:
            self.chk_all.setCheckState(Qt.Unchecked)
        elif n == total:
            self.chk_all.setCheckState(Qt.Checked)
        else:
            self.chk_all.setCheckState(Qt.PartiallyChecked)
        self.chk_all.blockSignals(False)

    def selected(self):
        out = []
        for i in range(self.list.count()):
            it = self.list.item(i)
            p = it.data(Qt.UserRole)
            if p and (it.flags() & Qt.ItemIsUserCheckable) and it.checkState() == Qt.Checked:
                out.append(p)
        return out


# --------------------------------------------------------------------------- #
# 主窗口
# --------------------------------------------------------------------------- #
class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"{APP_NAME} · LaunchForge")
        self.setAcceptDrops(True)
        self.setMinimumSize(760, 560)
        icon_path = resource_path("logo.ico")
        if os.path.exists(icon_path):
            self.setWindowIcon(QIcon(icon_path))

        self.presets = {}
        self.current_preset_name = ""
        self.launched = []           # (proc, resolved, preset, extra_pids)
        self.auto_launch_enabled = True
        self.confirm_kill_all = True
        self.auto_check_update = True
        self.global_macro = []
        self.whitelist = list(DEFAULT_WHITELIST)
        self.aliases = {k: list(v) for k, v in DEFAULT_ALIASES.items()}
        self._running = set()
        self._alive_pids = set()
        self._launch_pids = {}        # 程序路径 -> 本次启动的 pid 集合
        self._lnk_cache = {}
        self._launching = False
        self._stop_launch = False
        self._launch_lock = threading.Lock()
        self._readonly = False

        self.load_config()
        self.build_ui()

        self.watcher = ProcWatcher(self)
        self.watcher.updated.connect(self.on_procs_updated)
        self.watcher.start()

        self.save_config()
        if self.auto_launch_enabled:
            QTimer.singleShot(400, self.auto_launch)
        if self.auto_check_update:
            QTimer.singleShot(2500, lambda: self.check_update(silent=True))

    # ---------------- UI ---------------- #
    def build_ui(self):
        menubar = self.menuBar()
        m = menubar.addMenu("设置")
        self.act_auto = QAction("打开即自动启动当前方案", self, checkable=True)
        self.act_auto.setChecked(self.auto_launch_enabled)
        self.act_auto.triggered.connect(self.on_toggle_auto)
        m.addAction(self.act_auto)

        self.act_confirm = QAction("关闭所有程序前二次确认", self, checkable=True)
        self.act_confirm.setChecked(self.confirm_kill_all)
        self.act_confirm.triggered.connect(self.on_toggle_confirm)
        m.addAction(self.act_confirm)
        m.addSeparator()
        m.addAction(QAction("检查更新…", self, triggered=lambda: self.check_update(silent=False)))
        m.addAction(QAction("编辑保护名单…", self, triggered=self.edit_whitelist))
        m.addAction(QAction("打开配置文件夹", self, triggered=self.open_config_dir))
        m.addSeparator()
        m.addAction(QAction(f"关于 {APP_NAME}", self, triggered=self.about))

        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(14, 12, 14, 10)
        root.setSpacing(10)

        # 头部
        header = QFrame()
        header.setObjectName("header")
        hl = QHBoxLayout(header)
        hl.setContentsMargins(14, 12, 14, 12)
        icon_label = QLabel()
        logo = resource_path("logo.ico")
        if os.path.exists(logo):
            pm = QIcon(logo).pixmap(40, 40)
            icon_label.setPixmap(pm)
        hl.addWidget(icon_label)
        title_box = QVBoxLayout()
        title_box.setSpacing(1)
        t = QLabel(APP_NAME)
        t.setObjectName("title")
        s = QLabel(APP_SUBTITLE)
        s.setObjectName("subtitle")
        title_box.addWidget(t)
        title_box.addWidget(s)
        hl.addLayout(title_box)
        hl.addStretch()
        self.lbl_count = QLabel("运行中 0/0")
        self.lbl_count.setObjectName("count")
        hl.addWidget(self.lbl_count)
        root.addWidget(header)

        # 预设行
        preset_row = QHBoxLayout()
        preset_row.setSpacing(8)
        lbl = QLabel("方案")
        lbl.setObjectName("hint")
        preset_row.addWidget(lbl)
        self.cmb_preset = QComboBox()
        self.cmb_preset.setMinimumWidth(160)
        preset_row.addWidget(self.cmb_preset, 1)
        self.btn_new = QPushButton("新建")
        self.btn_new.setObjectName("flat")
        self.btn_del_preset = QPushButton("删除")
        self.btn_del_preset.setObjectName("flat")
        preset_row.addWidget(self.btn_new)
        preset_row.addWidget(self.btn_del_preset)
        root.addLayout(preset_row)

        # 列表
        self.list_widget = QListWidget()
        self.list_widget.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.list_widget.setDragDropMode(QAbstractItemView.DropOnly)
        self.list_widget.setDefaultDropAction(Qt.CopyAction)
        self.list_widget.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list_widget.setContextMenuPolicy(Qt.CustomContextMenu)
        self.list_widget.customContextMenuRequested.connect(self.show_list_menu)
        root.addWidget(self.list_widget, 1)

        hint = QLabel("提示：拖入 exe / 文件夹即可加入，也可「从文件夹导入」；右键列表可单独增删，双击单项单独启停。")
        hint.setWordWrap(True)
        hint.setObjectName("hint")
        root.addWidget(hint)

        # 主按钮行
        main_row = QHBoxLayout()
        main_row.setSpacing(8)
        self.btn_add_folder = QPushButton("从文件夹导入")
        self.btn_remove = QPushButton("移除选中")
        self.btn_run = QPushButton("一键启动")
        self.btn_run.setObjectName("primary")
        self.btn_run.setMinimumHeight(38)
        self.btn_stop_launched = QPushButton("结束本次启动")
        self.btn_kill_all = QPushButton("关闭所有程序")
        self.btn_kill_all.setObjectName("danger")
        self.btn_kill_all.setMinimumHeight(38)
        main_row.addWidget(self.btn_add_folder)
        main_row.addWidget(self.btn_remove)
        main_row.addStretch()
        main_row.addWidget(self.btn_run, 2)
        main_row.addWidget(self.btn_stop_launched, 1)
        main_row.addWidget(self.btn_kill_all, 1)
        root.addLayout(main_row)

        # 宏行
        macro_row = QHBoxLayout()
        macro_row.setSpacing(8)
        lbl_macro = QLabel("总宏")
        lbl_macro.setObjectName("hint")
        self.btn_rec = QPushButton("录制")
        self.btn_play = QPushButton("播放")
        self.btn_clear_macro = QPushButton("清除")
        for b in (self.btn_rec, self.btn_play, self.btn_clear_macro):
            b.setObjectName("flat")
        self.lbl_macro = QLabel("未录制")
        self.lbl_macro.setObjectName("hint")
        macro_row.addWidget(lbl_macro)
        macro_row.addWidget(self.btn_rec)
        macro_row.addWidget(self.btn_play)
        macro_row.addWidget(self.btn_clear_macro)
        macro_row.addWidget(self.lbl_macro, 1)
        root.addLayout(macro_row)

        self.status = self.statusBar()
        self.status.showMessage("就绪")

        # 信号
        self.cmb_preset.currentTextChanged.connect(self.on_preset_changed)
        self.btn_new.clicked.connect(self.new_preset)
        self.btn_del_preset.clicked.connect(self.delete_preset)
        self.btn_add_folder.clicked.connect(self.add_from_folder)
        self.btn_remove.clicked.connect(self.remove_selected)
        self.btn_run.clicked.connect(self.launch_all)
        self.btn_stop_launched.clicked.connect(self.stop_launched)
        self.btn_kill_all.clicked.connect(self.kill_all_apps)
        self.list_widget.itemDoubleClicked.connect(self.on_item_double_click)
        self.btn_rec.clicked.connect(self.record_macro)
        self.btn_play.clicked.connect(self.play_macro_clicked)
        self.btn_clear_macro.clicked.connect(self.clear_macro)

        # 填充预设
        names = list(self.presets.keys())
        self.cmb_preset.blockSignals(True)
        self.cmb_preset.addItems(names)
        self.cmb_preset.blockSignals(False)
        if self.current_preset_name in self.presets:
            self.cmb_preset.setCurrentText(self.current_preset_name)
        self.reload_list()
        self.update_macro_label()

    # ---------------- 预设与列表 ---------------- #
    def current_paths(self):
        return [self.list_widget.item(i).data(Qt.UserRole) for i in range(self.list_widget.count())]

    def target_of(self, path):
        if path.lower().endswith(".lnk"):
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                mtime = 0
            cached = self._lnk_cache.get(path)
            if cached and cached[1] == mtime:
                return cached[0]
            target = resolve_lnk(path)
            self._lnk_cache[path] = (target, mtime)
            return target
        return path

    def exe_of(self, path):
        base = os.path.basename(self.target_of(path))
        return base if base.lower().endswith((".exe", ".com")) else ""

    def display_name(self, path):
        if path.lower().endswith(".lnk"):
            target = self.target_of(path)
            if target and target != path:
                return friendly_name(target)
            return friendly_name(path)
        return friendly_name(path)

    def reload_list(self):
        self.list_widget.clear()
        for p in self.presets.get(self.current_preset_name, []):
            if os.path.exists(p):
                self.add_item(p, save=False)
        self.refresh_status()

    def add_item(self, path, save=True):
        for i in range(self.list_widget.count()):
            if self.list_widget.item(i).data(Qt.UserRole) == path:
                return
        item = QListWidgetItem(self.display_name(path))
        item.setData(Qt.UserRole, path)
        item.setToolTip(path)
        self.list_widget.addItem(item)
        if save and self.current_preset_name:
            self.presets.setdefault(self.current_preset_name, [])
            if path not in self.presets[self.current_preset_name]:
                self.presets[self.current_preset_name].append(path)
            self.save_config()
        self.refresh_status()

    def sync_preset(self):
        if self.current_preset_name:
            self.presets[self.current_preset_name] = self.current_paths()

    def on_preset_changed(self, name):
        if not name or name == self.current_preset_name:
            return
        self.sync_preset()
        self.current_preset_name = name
        self.reload_list()
        self.save_config()

    def new_preset(self):
        name, ok = QInputDialog.getText(self, "新建方案", "方案名称：")
        if not ok:
            return
        name = name.strip()
        if not name:
            return
        if name in self.presets:
            QMessageBox.warning(self, "重名", "这个名字已经存在了。")
            return
        self.sync_preset()
        self.presets[name] = []
        self.cmb_preset.addItem(name)
        self.cmb_preset.setCurrentText(name)
        self.save_config()

    def delete_preset(self):
        if self.cmb_preset.count() <= 1:
            QMessageBox.information(self, "提示", "至少保留一个方案。")
            return
        if QMessageBox.question(
            self, "删除方案", f"确定删除「{self.current_preset_name}」？"
        ) != QMessageBox.Yes:
            return
        self.presets.pop(self.current_preset_name, None)
        idx = self.cmb_preset.currentIndex()
        self.cmb_preset.blockSignals(True)
        self.cmb_preset.removeItem(idx)
        self.cmb_preset.blockSignals(False)
        self.current_preset_name = self.cmb_preset.currentText()
        self.reload_list()
        self.save_config()

    def show_list_menu(self, pos):
        menu = QMenu(self)
        act_file = menu.addAction("添加单个程序…")
        act_folder = menu.addAction("从文件夹导入…")
        sel = self.list_widget.selectedItems()
        menu.addSeparator()
        act_alias = menu.addAction("指定关联进程…")
        act_alias.setEnabled(len(sel) == 1)
        act_del = menu.addAction("移除选中")
        act_del.setEnabled(bool(sel))
        act = menu.exec_(self.list_widget.mapToGlobal(pos))
        if act is act_file:
            self.add_programs()
        elif act is act_folder:
            self.add_from_folder()
        elif act is act_alias:
            self.edit_alias()
        elif act is act_del:
            self.remove_selected()

    def edit_alias(self):
        items = self.list_widget.selectedItems()
        if len(items) != 1:
            return
        path = items[0].data(Qt.UserRole)
        key = self.exe_of(path).lower()
        if not key:
            QMessageBox.information(self, "提示", "脚本类条目没有可关联的进程名。")
            return
        current = ", ".join(self.aliases.get(key, []))
        text, ok = QInputDialog.getText(
            self,
            "指定关联进程",
            f"「{key}」启动后会真正运行哪些进程？\n多个用逗号分隔，例如 wps.exe, et.exe",
            text=current,
        )
        if not ok:
            return
        raw = text.replace("，", ",").replace("；", ",").replace(";", ",")
        names = []
        for token in raw.split(","):
            name = token.strip().lower()
            if not name:
                continue
            if not name.endswith(".exe"):
                name += ".exe"
            if name != key:
                names.append(name)
        if names:
            self.aliases[key] = names
        else:
            self.aliases.pop(key, None)
        self.save_config()
        self.refresh_status()
        self.status.showMessage(f"{key} 关联：{', '.join(names) if names else '无'}", 4000)

    def add_programs(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self, "选择程序", "", "程序 (*.exe *.lnk *.bat *.cmd *.com);;所有文件 (*)"
        )
        for p in paths:
            self.add_item(p)

    def add_from_folder(self):
        folder = QFileDialog.getExistingDirectory(
            self, "选择文件夹（导入其中的程序）", os.path.expanduser("~\\Desktop")
        )
        if not folder:
            return
        self.import_folder(folder)

    def import_folder(self, folder):
        dlg = FolderImportDialog(folder, self.current_paths(), self)
        if dlg.exec_() != QDialog.Accepted:
            return
        picked = dlg.selected()
        for p in picked:
            self.add_item(p)
        self.status.showMessage(f"已从「{os.path.basename(folder)}」加入 {len(picked)} 个程序", 5000)

    def remove_selected(self):
        for item in self.list_widget.selectedItems():
            self.list_widget.takeItem(self.list_widget.row(item))
        self.sync_preset()
        self.save_config()

    def dragEnterEvent(self, event: QDragEnterEvent):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event: QDropEvent):
        folders = []
        for url in event.mimeData().urls():
            p = url.toLocalFile()
            if not p:
                continue
            if os.path.isfile(p):
                self.add_item(p)
            elif os.path.isdir(p):
                folders.append(p)
        for folder in folders:
            self.import_folder(folder)
        event.acceptProposedAction()

    # ---------------- 状态刷新 ---------------- #
    def on_procs_updated(self, names, pids):
        self._running = names
        self._alive_pids = pids
        self.refresh_status()

    def running_state(self, path):
        """返回 (是否运行, 命中的进程名)。支持启动器别名和本次启动的 pid。"""
        key = self.exe_of(path).lower()
        if not key:
            return None, ""
        if key in self._running:
            return True, ""
        for alias in self.aliases.get(key, []):
            if alias.lower() in self._running:
                return True, alias.lower()
        for pid in self._launch_pids.get(path, ()):
            if pid in self._alive_pids:
                return True, ""
        return False, ""

    def refresh_status(self):
        alive = 0
        total = self.list_widget.count()
        for i in range(total):
            item = self.list_widget.item(i)
            path = item.data(Qt.UserRole)
            name = self.display_name(path)
            running, via = self.running_state(path)
            if running is None:
                item.setText(f"{name}      ⌁ 脚本")
                item.setForeground(QColor("#9aa4b8"))
                continue
            if running:
                alive += 1
                tail = f"（{via}）" if via else ""
                item.setText(f"{name}      ● 运行中{tail}")
                item.setForeground(QColor("#7ee2a8"))
            else:
                item.setText(f"{name}      ○ 未运行")
                item.setForeground(QColor("#9aa4b8"))
        self.lbl_count.setText(f"运行中 {alive}/{total}")

    # ---------------- 启动 ---------------- #
    def launch_all(self):
        if self._launching:
            self.status.showMessage("正在启动中，请稍候…")
            return
        paths = self.current_paths()
        if not paths:
            self.status.showMessage("当前方案是空的")
            return
        self._launching = True
        self._stop_launch = False
        self.btn_run.setEnabled(False)
        self.btn_run.setText("启动中…")
        threading.Thread(target=self._launch_worker, args=(self.current_preset_name, paths),
                         daemon=True).start()

    def _launch_worker(self, preset, paths):
        learn = []
        before = {p.pid for p in list_processes()}
        try:
            for path in paths:
                if self._stop_launch:
                    break
                ext = os.path.splitext(path)[1].lower()
                extra = []
                try:
                    if ext in (".bat", ".cmd"):
                        pre = {p.pid for p in list_processes()}
                        proc, resolved = launch_program(path)
                        time.sleep(2)
                        extra = list({p.pid for p in list_processes()} - pre)
                    else:
                        proc, resolved = launch_program(path)
                except Exception as exc:
                    self.status.showMessage(f"启动失败：{os.path.basename(path)} ({exc})")
                    continue
                pid = getattr(proc, "pid", None) if proc else None
                if pid:
                    with self._launch_lock:
                        self._launch_pids.setdefault(path, set()).add(pid)
                    learn.append((path, pid))
                with self._launch_lock:
                    self.launched.append((proc, resolved, preset, extra))
            if learn and not self._stop_launch:
                time.sleep(2.0)
                self._learn_aliases(learn, before)
            if not self._stop_launch and self.global_macro and HAS_PYNPUT:
                time.sleep(1)
                threading.Thread(target=play_macro, args=(list(self.global_macro),),
                                 daemon=True).start()
        finally:
            QTimer.singleShot(0, self._launch_done)

    def _learn_aliases(self, pairs, before):
        """启动器拉起主程序后自己会退出，记下"谁生成了谁"，以后就能认出运行状态。"""
        noise = {
            "conhost.exe", "werfault.exe", "runtimebroker.exe", "dllhost.exe",
            "backgroundtaskhost.exe", "sihost.exe", "explorer.exe", "searchprotocolhost.exe",
            "searchfilterhost.exe", "taskhostw.exe", "smartscreen.exe",
        }
        after = list_processes()
        by_pid = {p.pid: p.name.lower() for p in after}
        new_pids = set(by_pid) - before
        if not new_pids:
            return
        pmap = parent_map()
        changed = False
        for path, pid in pairs:
            key = self.exe_of(path).lower()
            if not key:
                continue
            for npid in new_pids:
                cursor, depth = npid, 0
                while cursor and depth < 4:
                    if cursor == pid:
                        name = by_pid.get(npid, "")
                        if (
                            name
                            and name != key
                            and name not in noise
                            and name not in self.aliases.get(key, [])
                        ):
                            self.aliases.setdefault(key, []).append(name)
                            changed = True
                        break
                    cursor = pmap.get(cursor, (0, ""))[0]
                    depth += 1
        if changed:
            QTimer.singleShot(0, self.save_config)

    def _launch_done(self):
        self._launching = False
        self.btn_run.setEnabled(True)
        self.btn_run.setText("一键启动")
        self.status.showMessage(f"已启动 {len(self.launched)} 项", 4000)
        self.refresh_status()

    def on_item_double_click(self, item):
        path = item.data(Qt.UserRole)
        key = self.exe_of(path).lower()
        running, _ = self.running_state(path)
        if running:
            if QMessageBox.question(
                self, "结束程序", f"「{self.display_name(path)}」正在运行，结束它？"
            ) != QMessageBox.Yes:
                return
            for proc, resolved, _, extra in list(self.launched):
                if os.path.basename(resolved).lower() == key:
                    kill_pid(proc.pid if proc else None)
            for pid in [p.pid for p in list_processes() if p.name.lower() == key]:
                kill_pid(pid)
            for alias in self.aliases.get(key, []):
                kill_image(alias)
            self.status.showMessage(f"已结束 {self.display_name(path)}", 3000)
        else:
            try:
                proc, resolved = launch_program(path)
                with self._launch_lock:
                    self.launched.append((proc, resolved, self.current_preset_name, []))
                self.status.showMessage(f"已启动 {self.display_name(path)}", 3000)
            except Exception as exc:
                QMessageBox.warning(self, "启动失败", str(exc))
        QTimer.singleShot(800, self.refresh_status)

    # ---------------- 结束 ---------------- #
    def stop_launched(self):
        with self._launch_lock:
            items = list(self.launched)
        if not items:
            self.status.showMessage("本次还没有启动任何程序")
            return
        self._stop_launch = True
        names = []
        for proc, resolved, _, extra in items:
            if proc and proc.pid:
                kill_pid(proc.pid)
            for pid in extra:
                kill_pid(pid)
            base = os.path.basename(resolved)
            names.append(base)
            if base.lower().endswith((".exe", ".com")):
                kill_image(base)
            # 启动器拉起的主程序也要一起收掉（如 ksolaunch → wps）
            for alias in self.aliases.get(base.lower(), []):
                kill_image(alias)
            for extra_name in SPECIAL_KILL_MAP.get(base, []):
                kill_image(extra_name)
        with self._launch_lock:
            self.launched.clear()
        self._launch_pids.clear()
        self.status.showMessage(f"已结束：{', '.join(names)}", 5000)
        QTimer.singleShot(600, self.refresh_status)

    def kill_candidates(self):
        protected = {n.lower() for n in self.whitelist}
        protected |= {n.lower() for n in DEFAULT_WHITELIST}
        mine = ancestor_pids()
        self_name = os.path.basename(sys.executable).lower()
        protected.add(self_name)

        killable, kept = [], []
        for p in list_processes(detail=True):
            if not p.own:
                continue
            if p.pid in mine:
                continue
            if (p.session or "").lower() == "services":
                continue
            if p.name.lower() in protected:
                if p.name.lower() != self_name:
                    kept.append(p)
                continue
            killable.append(p)
        killable.sort(key=lambda x: x.name.lower())
        kept.sort(key=lambda x: x.name.lower())
        return killable, kept

    def kill_all_apps(self):
        targets, kept = self.kill_candidates()
        if not targets:
            self.status.showMessage("没有需要关闭的程序")
            return
        chosen = [p.pid for p in targets]
        exit_after = False
        if self.confirm_kill_all:
            dlg = KillAllDialog(targets, kept, self)
            if dlg.exec_() != QDialog.Accepted:
                return
            chosen = dlg.selected()
            exit_after = dlg.chk_exit.isChecked()
        if not chosen:
            return
        self.status.showMessage(f"正在关闭 {len(chosen)} 个程序…")
        QApplication.processEvents()
        self._stop_launch = True
        for i in range(0, len(chosen), 12):
            batch = chosen[i:i + 12]
            args = ["taskkill", "/f", "/t"]
            for pid in batch:
                args += ["/pid", str(pid)]
            try:
                hidden_run(args, timeout=30)
            except Exception:
                for pid in batch:
                    kill_pid(pid)
        with self._launch_lock:
            self.launched.clear()
        self.status.showMessage(f"已关闭 {len(chosen)} 个程序", 6000)
        QTimer.singleShot(700, self.refresh_status)
        if exit_after:
            QTimer.singleShot(900, self.close)

    # ---------------- 宏 ---------------- #
    def update_macro_label(self):
        if self.global_macro:
            self.lbl_macro.setText(f"已录制 {len(self.global_macro)} 个事件，启动后自动播放")
        else:
            self.lbl_macro.setText("未录制")

    def record_macro(self):
        if not HAS_PYNPUT:
            QMessageBox.warning(self, "无法录制", "缺少 pynput 组件。")
            return
        dlg = MacroRecorderDialog(self)
        dlg.exec_()
        events = dlg.get_events()
        if events:
            self.global_macro = events
            self.update_macro_label()
            self.save_config()
            self.status.showMessage(f"总宏已保存（{len(events)} 个事件）", 4000)

    def play_macro_clicked(self):
        if not self.global_macro:
            self.status.showMessage("还没有录制总宏")
            return
        threading.Thread(target=play_macro, args=(list(self.global_macro),), daemon=True).start()
        self.status.showMessage("正在播放总宏…", 3000)

    def clear_macro(self):
        if not self.global_macro:
            return
        if QMessageBox.question(self, "清除宏", "确定清除已录制的总宏？") == QMessageBox.Yes:
            self.global_macro = []
            self.update_macro_label()
            self.save_config()

    # ---------------- 设置 ---------------- #
    def on_toggle_auto(self, checked):
        self.auto_launch_enabled = checked
        self.save_config()

    def on_toggle_confirm(self, checked):
        self.confirm_kill_all = checked
        self.save_config()

    def edit_whitelist(self):
        dlg = WhitelistDialog(self.whitelist, self)
        if dlg.exec_() == QDialog.Accepted:
            self.whitelist = dlg.values()
            self.save_config()

    def open_config_dir(self):
        try:
            os.startfile(CONFIG_DIR)
        except Exception:
            pass

    def about(self):
        QMessageBox.information(
            self,
            f"关于 {APP_NAME}",
            f"{APP_NAME} · LaunchForge v{VERSION}\n\n"
            "预设方案一键启动多个程序，收工时一键全部关停。\n"
            f"更新来源：github.com/{UPDATE_REPO}\n"
            f"配置文件：{CONFIG_FILE}",
        )

    def auto_launch(self):
        if self.current_preset_name and self.presets.get(self.current_preset_name):
            self.launch_all()

    # ---------------- 检查更新 ---------------- #
    def check_update(self, silent=False):
        if getattr(self, "_checking", False):
            if not silent:
                self.status.showMessage("正在检查更新，请稍候…", 4000)
            return
        self._checking = True
        if not silent:
            self.status.showMessage("正在检查更新…")   # 不自动消失，出结果再清

        def work():
            try:
                info, base = fetch_version_info()
            except Exception as exc:
                QTimer.singleShot(0, lambda: self._update_failed(silent, exc))
                return
            QTimer.singleShot(0, lambda: self._update_checked(info, base, silent))

        threading.Thread(target=work, daemon=True).start()

    def _update_failed(self, silent, exc):
        self._checking = False
        self.status.clearMessage()
        if silent:
            self.status.showMessage("检查更新失败，可稍后从菜单手动检查", 5000)
            return
        QMessageBox.warning(
            self,
            "检查更新",
            f"连不上更新服务器：\n{exc}\n\n更新地址：\n{VERSION_URL}",
        )

    def _update_checked(self, info, base, silent):
        global PREFERRED_UPDATE_BASE
        self._checking = False
        self.status.clearMessage()
        self._update_base = base
        PREFERRED_UPDATE_BASE = base
        latest = str(info.get("version") or "").strip()
        if not latest:
            if not silent:
                QMessageBox.warning(self, "检查更新", "更新信息格式不对，缺少 version 字段。")
            return
        if parse_version(latest) <= parse_version(VERSION):
            if not silent:
                QMessageBox.information(self, "检查更新", f"当前已是最新版本 {VERSION}。")
            return
        self._prompt_update(latest, info)

    def _prompt_update(self, latest, info):
        notes = str(info.get("notes") or "").strip()
        box = QMessageBox(self)
        box.setWindowTitle("发现新版本")
        box.setIcon(QMessageBox.Information)
        box.setText(f"有新版本：{VERSION} → {latest}")
        if notes:
            box.setInformativeText(notes)
        btn_now = box.addButton("立即更新", QMessageBox.AcceptRole)
        btn_page = box.addButton("打开发布页", QMessageBox.ActionRole)
        box.addButton("以后再说", QMessageBox.RejectRole)
        box.exec_()
        clicked = box.clickedButton()
        if clicked is btn_now:
            self.start_download(info)
        elif clicked is btn_page:
            try:
                os.startfile(RELEASE_PAGE)
            except Exception:
                pass

    def start_download(self, info):
        if not getattr(sys, "frozen", False):
            QMessageBox.information(
                self,
                "开发模式",
                "当前是源码运行，无法自动替换 exe。\n会打开下载页，手动替换即可。",
            )
            try:
                os.startfile(RELEASE_PAGE)
            except Exception:
                pass
            return

        asset = info.get("asset") or "LaunchForge.exe"
        url = info.get("url") or ((self._update_base or UPDATE_BASE) + asset)
        dest = os.path.join(tempfile.gettempdir(), "LaunchForge_update.exe")
        try:
            if os.path.exists(dest):
                os.remove(dest)
        except OSError:
            pass

        dlg = QProgressDialog("正在下载更新…", "取消", 0, 0, self)
        dlg.setWindowTitle("更新中")
        dlg.setWindowModality(Qt.WindowModal)
        dlg.setMinimumDuration(0)
        dlg.setAutoClose(False)
        dlg.setAutoReset(False)
        dlg.setMinimumWidth(380)

        worker = DownloadWorker(url, dest, info.get("sha256", ""), self)
        self._update_worker = worker
        self._update_dlg = dlg

        def on_progress(got, total):
            if total:
                dlg.setMaximum(total)
                dlg.setValue(got)
                dlg.setLabelText(f"正在下载 {got / 1048576:.1f} / {total / 1048576:.1f} MB")
            else:
                dlg.setLabelText(f"正在下载 {got / 1048576:.1f} MB")

        def on_failed(msg):
            dlg.reset()
            dlg.close()
            if QMessageBox.question(
                self, "更新失败", f"{msg}\n\n要不要打开发布页手动下载？"
            ) == QMessageBox.Yes:
                try:
                    os.startfile(RELEASE_PAGE)
                except Exception:
                    pass

        def on_done(path):
            dlg.reset()
            dlg.close()
            if apply_update(path):
                self.save_config()
                self.status.showMessage("更新就绪，程序即将重启…")
                QTimer.singleShot(400, lambda: os._exit(0))
            else:
                QMessageBox.information(
                    self,
                    "需要手动替换",
                    f"新版已下载到：\n{path}\n\n请关闭本程序后手动替换。",
                )

        worker.progress.connect(on_progress)
        worker.failed.connect(on_failed)
        worker.finished_ok.connect(on_done)
        dlg.canceled.connect(lambda: worker.terminate())
        worker.start()
        dlg.show()

    # ---------------- 配置 ---------------- #
    def save_config(self):
        if getattr(self, "_readonly", False):
            return
        self.sync_preset()
        data = {
            "version": VERSION,
            "last_used": self.current_preset_name,
            "presets": self.presets,
            "settings": {
                "auto_launch": self.auto_launch_enabled,
                "confirm_kill_all": self.confirm_kill_all,
                "auto_check_update": self.auto_check_update,
                "update_base": PREFERRED_UPDATE_BASE,
                "whitelist": self.whitelist,
            },
            "global_macro": self.global_macro,
            "aliases": self.aliases,
            "geometry": [self.width(), self.height()],
        }
        try:
            with open(CONFIG_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
        except Exception as exc:
            self.status.showMessage(f"配置保存失败：{exc}")

    def load_config(self):
        global PREFERRED_UPDATE_BASE
        self.presets = {}
        self.current_preset_name = ""
        self.auto_launch_enabled = True
        self.confirm_kill_all = True
        self.whitelist = list(DEFAULT_WHITELIST)
        self.global_macro = []

        if os.path.exists(CONFIG_FILE):
            try:
                with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)
                for name, items in (data.get("presets") or {}).items():
                    paths = []
                    for entry in items:
                        if isinstance(entry, dict):
                            p = entry.get("path")
                        else:
                            p = entry
                        if isinstance(p, str):
                            paths.append(p)
                    self.presets[name] = paths
                self.current_preset_name = data.get("last_used", "")
                settings = data.get("settings") or {}
                self.auto_launch_enabled = bool(settings.get("auto_launch", True))
                self.confirm_kill_all = bool(settings.get("confirm_kill_all", True))
                self.auto_check_update = bool(settings.get("auto_check_update", True))
                PREFERRED_UPDATE_BASE = str(settings.get("update_base") or "")
                wl = settings.get("whitelist") or []
                if wl:
                    self.whitelist = list(wl)
                self.global_macro = data.get("global_macro") or []
                saved_alias = data.get("aliases") or {}
                for k, v in saved_alias.items():
                    if isinstance(v, list):
                        merged = set(self.aliases.get(k.lower(), [])) | {x.lower() for x in v if isinstance(x, str)}
                        self.aliases[k.lower()] = sorted(merged)
                geo = data.get("geometry") or []
                if len(geo) == 2:
                    self.resize(int(geo[0]), int(geo[1]))
            except Exception:
                self.presets = {}

        if not self.presets:
            self._import_legacy()

        if not self.presets:
            self.presets = {"默认方案": []}
        if self.current_preset_name not in self.presets:
            self.current_preset_name = next(iter(self.presets))
        self.resize(820, 640)

    def _import_legacy(self):
        if not os.path.exists(LEGACY_FILE):
            return
        try:
            with open(LEGACY_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            for name, items in (data.get("presets") or {}).items():
                paths = []
                for entry in items:
                    p = entry.get("path") if isinstance(entry, dict) else entry
                    if isinstance(p, str):
                        paths.append(p)
                if paths:
                    self.presets[name] = paths
            self.current_preset_name = data.get("last_used", "")
            settings = data.get("settings") or {}
            self.auto_launch_enabled = bool(settings.get("auto_launch", True))
            self.global_macro = data.get("global_macro") or []
        except Exception:
            pass

    def closeEvent(self, event):
        try:
            if hasattr(self, "watcher"):
                self.watcher.stop()
        except Exception:
            pass
        self.save_config()
        event.accept()


# --------------------------------------------------------------------------- #
# 单实例保护：第二次双击就把已有窗口叫到前台
# --------------------------------------------------------------------------- #
_MUTEX = None


def acquire_single_instance():
    global _MUTEX
    if not IS_WIN:
        return True
    kernel32 = ctypes.windll.kernel32
    _MUTEX = kernel32.CreateMutexW(None, False, "LaunchForge_SingleInstance_Mutex")
    ERROR_ALREADY_EXISTS = 183
    if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
        try:
            hwnd = ctypes.windll.user32.FindWindowW(None, "一键启停 · LaunchForge")
            if hwnd:
                ctypes.windll.user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                ctypes.windll.user32.SetForegroundWindow(hwnd)
        except Exception:
            pass
        return False
    return True


def install_excepthook():
    """打包成窗口程序后没有控制台，出错时写日志并弹窗，别静默退出。"""
    log_path = os.path.join(CONFIG_DIR, "error.log")

    def hook(exc_type, exc_value, exc_tb):
        import traceback

        text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
        try:
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}]\n{text}")
        except Exception:
            pass
        if sys.stderr is not None:
            sys.stderr.write(text)
        try:
            QMessageBox.critical(
                None,
                f"{APP_NAME} 出错了",
                f"程序遇到异常：\n{exc_value}\n\n详细信息已写入：\n{log_path}",
            )
        except Exception:
            pass

    sys.excepthook = hook


def main():
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
    app = QApplication(sys.argv)
    app.setStyleSheet(style_sheet())
    app.setApplicationName(APP_NAME)
    install_excepthook()
    icon = resource_path("logo.ico")
    if os.path.exists(icon):
        app.setWindowIcon(QIcon(icon))

    if "--selftest" in sys.argv:
        w = MainWindow()
        w._readonly = True
        w.auto_launch_enabled = False
        info = (len(w.presets), w.list_widget.count(), w.current_preset_name)
        w.watcher.stop()
        w.watcher.wait(2000)
        if sys.stdout is not None:
            print(f"SELFTEST OK {info[0]} presets, {info[1]} items, active: {info[2]}")
            sys.stdout.flush()
        os._exit(0)

    if not acquire_single_instance():
        return 0

    w = MainWindow()
    w.show()
    return app.exec_()


if __name__ == "__main__":
    sys.exit(main())
