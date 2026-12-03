#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
wuwatappo_locate.py —— WuwaTappo 桌宠"倒计时标签 / 宝箱"桌面绝对坐标定位器

自动开宝箱第一步：定位窗口右下角桌宠（最右下角那个）右侧的 0–2 个
倒计时标签（倒计时结束后自动变成宝箱），输出"标签/宝箱矩形中心"在
各坐标系下的坐标：

  1) 窗口坐标系：相对 WuwaTappo 窗口客户区左上角
  2) 相对窗口右下角的偏移（标定值；运行期固定不变）
  3) 屏幕绝对坐标（物理像素；Per-Monitor DPI Aware 视角）
  4) 鼠标坐标系：
     - 逻辑像素（pyautogui 等 DPI 非感知进程所见坐标）= 物理 / 缩放
     - 物理像素（DPI 感知进程内 SetCursorPos 直接可用）

设计要点（与用户约定）：
  * 桌宠、倒计时标签、宝箱相对窗口右下角的偏移值固定不变 ——
    运行期**不做图像识别**，读标定偏移(JSON) + 实时窗口矩形即可换算；
  * 图像识别只在**开发标定期**使用（calibrate 子命令，色块检测，零依赖）；
  * 运行期最多读取**局部像素**做兜底：存在性校验、邻域微调（兜底定位）、
    状态判别（倒计时中 → 宝箱），以支持"等到倒计时结束再定位"。

纯 Python 3 + ctypes，无第三方依赖（与 auto_click.py 同风格）。

用法示例：
    python wuwatappo_locate.py pick                   # 点击拾取桌宠中心锚点（钩子吞点击，推荐）
    python wuwatappo_locate.py pick --pick-by key     # 悬停桌宠中心按 F8 拾取（零干扰备选）
    python wuwatappo_locate.py calibrate              # 开发标定：测偏移存 JSON
    python wuwatappo_locate.py locate                 # 定位全部槽位，输出所有坐标系坐标
    python wuwatappo_locate.py locate --slot 1        # 只定位 1 号槽位（上方）
    python wuwatappo_locate.py locate --slot 1 --wait-chest   # 等倒计时结束变宝箱后再定位
    python wuwatappo_locate.py locate --json          # JSON 输出（供上层程序消费）
    python wuwatappo_locate.py locate --move          # 把鼠标移到定位点（验证换算正确性）
    python wuwatappo_locate.py locate --rect -120,-170,400,340  # 临时覆盖锚点搜索矩形
    python wuwatappo_locate.py capture --from-br -260,-320,260,320  # 抓区域存 BMP（开发用）

定位算法（locate / status / watcher 的 --mode 参数，两套算法并存）：
  * pick   拾取识别：pick 拾取桌宠中心锚点，运行期在锚点搜索矩形内做
           局部气泡检测定位 —— 桌宠可被拖到屏幕任意位置；
  * offset 偏移计算：calibrate 标定的固定偏移 + 实时窗口矩形换算
           （桌宠需停在右下角标定位置）；
  * auto   自动（默认）：配置有锚点用 pick，否则用 offset。

退出码：0 成功 ｜ 1 窗口/配置错误 ｜ 2 等待超时 ｜ 130 Ctrl+C。
"""

import argparse
import ctypes
import json
import os
import sys
import time
from collections import deque
from ctypes import wintypes

if sys.platform != "win32":
    raise SystemExit("本程序仅支持 Windows（依赖 Win32 GDI / 窗口 API）。")

# 输出统一 UTF-8：Windows 中文环境（cp936）管道输出防乱码
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

# ---------------- Win32 常量 / 结构 ----------------

SRCCOPY = 0x00CC0020
DIB_RGB_COLORS = 0
TH32CS_SNAPPROCESS = 0x00000002
PROCESS_QUERY_LIMITED = 0x1000
MONITOR_DEFAULTTONEAREST = 2
MDT_EFFECTIVE_DPI = 0
# DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2（伪句柄）
DPI_AWARENESS_CONTEXT_PMAV2 = -4

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
try:
    shcore = ctypes.WinDLL("shcore", use_last_error=True)
except OSError:
    shcore = None


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


class MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
user32.GetDC.argtypes = [wintypes.HWND]
user32.GetDC.restype = wintypes.HDC
user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
user32.ReleaseDC.restype = ctypes.c_int
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetWindowRect.restype = wintypes.BOOL
user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetClientRect.restype = wintypes.BOOL
user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
user32.ClientToScreen.restype = wintypes.BOOL
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
user32.EnumWindows.restype = wintypes.BOOL
user32.EnumChildWindows.argtypes = [wintypes.HWND, WNDENUMPROC, wintypes.LPARAM]
user32.EnumChildWindows.restype = wintypes.BOOL
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
user32.MonitorFromWindow.restype = wintypes.HMONITOR
user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFO)]
user32.GetMonitorInfoW.restype = wintypes.BOOL
user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
user32.SetCursorPos.restype = wintypes.BOOL

gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
gdi32.CreateCompatibleDC.restype = wintypes.HDC
gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
gdi32.SelectObject.restype = wintypes.HGDIOBJ
gdi32.BitBlt.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                         ctypes.c_int, wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.DWORD]
gdi32.BitBlt.restype = wintypes.BOOL
gdi32.GetDIBits.argtypes = [wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT,
                            ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT]
gdi32.GetDIBits.restype = ctypes.c_int
gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
gdi32.DeleteObject.restype = wintypes.BOOL
gdi32.DeleteDC.argtypes = [wintypes.HDC]
gdi32.DeleteDC.restype = wintypes.BOOL

kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
kernel32.Process32FirstW.restype = wintypes.BOOL
kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
kernel32.Process32NextW.restype = wintypes.BOOL
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL

if shcore is not None:
    shcore.GetDpiForMonitor.argtypes = [wintypes.HMONITOR, ctypes.c_int,
                                        ctypes.POINTER(wintypes.UINT), ctypes.POINTER(wintypes.UINT)]
    shcore.GetDpiForMonitor.restype = ctypes.c_long  # HRESULT


# ---------------- DPI 感知 ----------------

def set_dpi_awareness():
    """让本进程的窗口矩形/截屏/光标坐标统一为物理像素（与标定一致）。"""
    try:
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(DPI_AWARENESS_CONTEXT_PMAV2)):
            return
    except (AttributeError, OSError):
        pass
    try:
        if shcore is not None:
            shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
            return
    except (AttributeError, OSError):
        pass
    try:
        user32.SetProcessDPIAware()
    except (AttributeError, OSError):
        pass


def get_dpi_scale(hwnd):
    """返回窗口所在显示器的 DPI 缩放（1.0 / 1.5 / 2.0 …）。"""
    dpi = 96
    try:
        hmon = user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
        if hmon and shcore is not None:
            x = wintypes.UINT()
            y = wintypes.UINT()
            if shcore.GetDpiForMonitor(hmon, MDT_EFFECTIVE_DPI, ctypes.byref(x), ctypes.byref(y)) == 0:
                dpi = x.value
    except (AttributeError, OSError):
        pass
    return max(dpi, 96) / 96.0


# ---------------- 进程 / 窗口查找 ----------------

def find_pids(process_name):
    """按进程名（如 WuwaTappo.exe）查 PID 列表。"""
    want = process_name.lower()
    pids = []
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap in (0, -1, None):
        raise OSError(ctypes.get_last_error(), "CreateToolhelp32Snapshot 失败")
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            if entry.szExeFile.lower() == want:
                pids.append(entry.th32ProcessID)
            ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snap)
    return pids


def find_main_window(process_name):
    """返回 (hwnd, title)：该进程可见顶层窗口里面积最大的一个。"""
    pids = set(find_pids(process_name))
    if not pids:
        raise LookupError(f"未找到进程 {process_name}，请先启动 WuwaTappo")

    candidates = []

    @WNDENUMPROC
    def enum_cb(hwnd, _lparam):
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in pids and user32.IsWindowVisible(hwnd):
            r = wintypes.RECT()
            if user32.GetWindowRect(hwnd, ctypes.byref(r)):
                area = max(0, r.right - r.left) * max(0, r.bottom - r.top)
                buf = ctypes.create_unicode_buffer(256)
                user32.GetWindowTextW(hwnd, buf, 256)
                candidates.append((area, hwnd, buf.value, (r.left, r.top, r.right, r.bottom)))
        return True

    user32.EnumWindows(enum_cb, 0)
    if not candidates:
        raise LookupError(f"进程 {process_name} 没有可见顶层窗口")
    candidates.sort(key=lambda t: t[0], reverse=True)
    _area, hwnd, title, _rect = candidates[0]
    return hwnd, title


def get_window_rect(hwnd):
    r = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(r)):
        raise OSError(ctypes.get_last_error(), "GetWindowRect 失败")
    return (r.left, r.top, r.right, r.bottom)


# ---------------- 屏幕截取（纯 GDI） ----------------

def grab_rgb(x, y, w, h):
    """截取屏幕物理像素矩形，返回 (rgb bytes, w, h)，行优先、top-down。"""
    if w <= 0 or h <= 0:
        raise ValueError("截取尺寸必须为正")
    hdc = user32.GetDC(0)
    memdc = gdi32.CreateCompatibleDC(hdc)
    hbmp = gdi32.CreateCompatibleBitmap(hdc, w, h)
    try:
        old = gdi32.SelectObject(memdc, hbmp)
        gdi32.BitBlt(memdc, 0, 0, w, h, hdc, x, y, SRCCOPY)
        gdi32.SelectObject(memdc, old)  # GetDIBits 要求位图未被选入 DC
        bi = BITMAPINFOHEADER()
        bi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bi.biWidth = w
        bi.biHeight = -h  # top-down
        bi.biPlanes = 1
        bi.biBitCount = 32
        buf = ctypes.create_string_buffer(w * h * 4)
        lines = gdi32.GetDIBits(memdc, hbmp, 0, h, buf, ctypes.byref(bi), DIB_RGB_COLORS)
        if lines != h:
            raise OSError(ctypes.get_last_error(), "GetDIBits 失败")
        raw = buf.raw
    finally:
        gdi32.DeleteObject(hbmp)
        gdi32.DeleteDC(memdc)
        user32.ReleaseDC(0, hdc)
    rgb = bytearray(w * h * 3)
    rgb[0::3] = raw[2::4]  # BGRA -> RGB
    rgb[1::3] = raw[1::4]
    rgb[2::3] = raw[0::4]
    return bytes(rgb), w, h


def save_bmp(path, rgb, w, h, marks=(), mark_color=(255, 0, 0)):
    """把 RGB 位图存成 24bpp BMP；marks=[(x,y,w,h), …] 画红框（开发调试用）。"""
    data = bytearray(rgb)
    for (mx, my, mw, mh) in marks:
        for dx in range(mw):
            for py in (my, my + mh - 1):
                if 0 <= mx + dx < w and 0 <= py < h:
                    i = (py * w + mx + dx) * 3
                    data[i:i + 3] = bytes(mark_color)
        for dy in range(mh):
            for px in (mx, mx + mw - 1):
                if 0 <= px < w and 0 <= my + dy < h:
                    i = ((my + dy) * w + px) * 3
                    data[i:i + 3] = bytes(mark_color)
    stride = (w * 3 + 3) & ~3
    pad = b"\x00" * (stride - w * 3)
    rows = []
    for yy in range(h - 1, -1, -1):  # BMP bottom-up
        row = bytearray(w * 3)
        src = yy * w * 3
        for xx in range(w):
            row[xx * 3:xx * 3 + 3] = data[src + xx * 3 + 2:src + xx * 3 + 3] + \
                                     data[src + xx * 3 + 1:src + xx * 3 + 2] + \
                                     data[src + xx * 3:src + xx * 3 + 1]  # RGB -> BGR
        rows.append(bytes(row) + pad)
    pixel_data = b"".join(rows)
    file_size = 54 + len(pixel_data)
    with open(path, "wb") as f:
        f.write(b"BM")
        f.write(file_size.to_bytes(4, "little"))
        f.write(b"\x00" * 4)
        f.write((54).to_bytes(4, "little"))
        f.write((40).to_bytes(4, "little"))
        f.write(w.to_bytes(4, "little", signed=True))
        f.write(h.to_bytes(4, "little", signed=True))
        f.write((1).to_bytes(2, "little"))
        f.write((24).to_bytes(2, "little"))
        f.write(b"\x00" * 4)
        f.write(len(pixel_data).to_bytes(4, "little"))
        f.write(b"\x00" * 16)
        f.write(pixel_data)


# ---------------- 颜色块检测（开发标定用，零依赖） ----------------

def is_light(r, g, b):
    """气泡浅色填充：宝箱橙奶油 (250,206,141) 与倒计时暖白 (250,240,230) 通吃。"""
    return r > 230 and g > 185 and b > 110 and r >= g >= b - 5


def is_cream(r, g, b):
    """（兼容保留）橙奶油色 = 宝箱气泡填充色。"""
    return r > 230 and 185 < g < 240 and 110 < b < 200 and (r - b) > 45


def is_white(r, g, b):
    return r > 235 and g > 235 and b > 235


def find_blobs(rgb, w, h, pred, min_area=200):
    """对满足 pred(r,g,b) 的像素做连通域检测，返回 [ {bbox, center, area}, … ]。"""
    mask = bytearray(w * h)
    for i in range(w * h):
        j = i * 3
        if pred(rgb[j], rgb[j + 1], rgb[j + 2]):
            mask[i] = 1
    seen = bytearray(w * h)
    blobs = []
    for start in range(w * h):
        if not mask[start] or seen[start]:
            continue
        seen[start] = 1
        q = deque([start])
        min_x = max_x = start % w
        min_y = max_y = start // w
        area = 0
        while q:
            p = q.popleft()
            area += 1
            px, py = p % w, p // w
            if px < min_x: min_x = px
            if px > max_x: max_x = px
            if py < min_y: min_y = py
            if py > max_y: max_y = py
            for np_ in (p - 1, p + 1, p - w, p + w):
                if 0 <= np_ < w * h and mask[np_] and not seen[np_]:
                    nx = np_ % w
                    if abs(nx - px) > 1:  # 防止跨行粘连
                        continue
                    seen[np_] = 1
                    q.append(np_)
        if area >= min_area:
            blobs.append({
                "bbox": (min_x, min_y, max_x + 1, max_y + 1),
                "center": ((min_x + max_x + 1) / 2.0, (min_y + max_y + 1) / 2.0),
                "area": area,
            })
    return blobs


# ---------------- 状态特征与分类（局部像素，非图像识别） ----------------

def blob_features(rgb, w, h, bbox):
    """测量气泡特征：填充色(r−b)、棕色占比(宝箱图标)、深色占比(倒计时数字)。

    - 宝箱气泡：填充橙奶油(r−b≈108)，核心有大块棕色箱体(brown≈0.65)
    - 倒计时气泡：填充暖白(r−b≈20)，核心是深/棕色数字笔画(brown≈0.2)
    """
    x0, y0, x1, y1 = bbox
    fill_rs = fill_bs = fill_n = 0
    # 填充色采样：blob 上 1/3 带的浅色像素（避开图标/数字）
    for yy in range(y0, y0 + max(1, (y1 - y0) // 3)):
        for xx in range(x0, x1):
            i = (yy * w + xx) * 3
            r, g, b = rgb[i], rgb[i + 1], rgb[i + 2]
            if is_light(r, g, b):
                fill_rs += r
                fill_bs += b
                fill_n += 1
    fill_rb = (fill_rs - fill_bs) / fill_n if fill_n else -1

    # 核心区（bbox 内缩 22%）：棕色/深色像素占比
    sx, sy = int((x1 - x0) * 0.22), int((y1 - y0) * 0.22)
    cx0, cy0 = max(0, x0 + sx), max(0, y0 + sy)
    cx1, cy1 = min(w, x1 - sx), min(h, y1 - sy)
    brown = dark = tot = 0
    for yy in range(cy0, cy1):
        for xx in range(cx0, cx1):
            i = (yy * w + xx) * 3
            r, g, b = rgb[i], rgb[i + 1], rgb[i + 2]
            lum = (r * 299 + g * 587 + b * 114) // 1000
            tot += 1
            if 60 <= lum <= 165 and r > g > b and 25 <= (r - b) <= 130:
                brown += 1
            if lum < 105:
                dark += 1
    return {
        "fill_rb": fill_rb,
        "brown_frac": brown / tot if tot else 0.0,
        "dark_frac": dark / tot if tot else 0.0,
    }


def classify_state(feat):
    """特征 → 'chest' | 'countdown' | 'present'(不确定)。

    机制保证槽位内容二选一（倒计时标签/宝箱），故主判别用填充色：
    r−b > 60 → 宝箱；r−b < 40 → 倒计时；中间带用棕色占比复核。
    """
    rb = feat["fill_rb"]
    brown = feat["brown_frac"]
    if rb < 0:
        return "present"
    if rb > 60:
        return "chest"
    if rb < 40:
        return "countdown"
    # 40–60 过渡带：宝箱图标棕色大块 vs 数字细笔画
    return "chest" if brown > 0.40 else "countdown"


def is_bubble_like(bw, bh, feat):
    """判断浅色块是否真为气泡（排除名牌/≡按钮/桌宠毛发等，实测特征分离）。

    实测特征：
      宝箱气泡   39x28  fill(r−b)≈108  brown≈0.65   → 橙奶油填充，一眼可辨
      倒计时气泡 40x19  fill(r−b)≈20   brown≈0.17–0.22 → 长条气泡 + 棕色数字
      名牌       100x23 fill≈16 brown≈0.13（或截断 49x15 brown≈0）→ 太宽/棕色不足
      ≡/★按钮   28x23  fill≈14 brown≈0.149 → 太方、棕色不足、太窄
      桌宠毛发   33x16 / 33x33  brown≈0 → 无棕色
    """
    if not (20 <= bw <= 90 and 12 <= bh <= 50):
        return False
    aspect = bw / max(1.0, bh)
    if feat["fill_rb"] > 60:                     # 宝箱：橙奶油填充
        return (1.1 <= aspect <= 3.4
                and feat["brown_frac"] >= 0.35)  # 内部必有大块棕色箱体（毛发/亮色UI无）
    return (8 <= feat["fill_rb"] <= 45           # 倒计时：暖白填充
            and feat["brown_frac"] >= 0.15       # 棕色数字笔画
            and aspect >= 1.8 and bw >= 30)      # 长条形气泡


# ---------------- 签名（状态判别） ----------------

SIG_GRID = 8


def make_sig(rgb, w, h, box=None):
    """box 内 8x8 网格灰度均值签名（64 个 0–255 浮点）。"""
    x0, y0, x1, y1 = box if box else (0, 0, w, h)
    x0 = max(0, min(w, x0)); x1 = max(0, min(w, x1))
    y0 = max(0, min(h, y0)); y1 = max(0, min(h, y1))
    gw, gh = x1 - x0, y1 - y0
    sig = []
    for gy in range(SIG_GRID):
        for gx in range(SIG_GRID):
            bx0 = x0 + gw * gx // SIG_GRID
            bx1 = x0 + gw * (gx + 1) // SIG_GRID
            by0 = y0 + gh * gy // SIG_GRID
            by1 = y0 + gh * (gy + 1) // SIG_GRID
            total = 0
            cnt = 0
            for yy in range(by0, by1):
                base = (yy * w + bx0) * 3
                for _xx in range(bx1 - bx0):
                    total += (rgb[base] * 299 + rgb[base + 1] * 587 + rgb[base + 2] * 114) // 1000
                    base += 3
                    cnt += 1
            sig.append(total / cnt if cnt else 0.0)
    return sig


def sig_dist(a, b):
    return sum(abs(x - y) for x, y in zip(a, b)) / max(1, len(a))


# ---------------- 配置（标定结果） ----------------

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG = os.path.join(SCRIPT_DIR, "wuwatappo_slots.json")


def load_config(path):
    """读取配置（旧格式自动迁移）。

    v2 schema —— 两套定位算法的配置**分区存放**在同一份 JSON，互不覆盖：
      {
        "version": 2,
        "process": "WuwaTappo.exe",
        "offset": { … },   # 偏移计算算法（calibrate 独占写入）：
                           #   calibrated_at / window_rect_at_calib / dpi_scale /
                           #   slots / pet_tag（旧版残留的 sig_tol 仅保留不使用）
        "pick":   { … }    # 拾取识别算法（pick 独占写入）：
                           #   center_phys / search_rect / label_offset / pet_sig /
                           #   sig_source / chest_sig / countdown_sig / picked_at …
      }
    v1（平铺 slots/pet_tag/anchor）读取时归一化为 v2，下次保存即完成升级。
    """
    with open(path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    return normalize_config(cfg)


def normalize_config(cfg):
    """v1 平铺结构 → v2 分组结构（已是 v2 原样返回）。"""
    if cfg.get("version", 1) >= 2:
        return cfg
    out = {"version": 2, "process": cfg.get("process", "WuwaTappo.exe")}
    offset = {}
    for k in ("calibrated_at", "window_rect_at_calib", "dpi_scale", "sig_tol",
              "slots", "pet_tag"):
        if k in cfg:
            offset[k] = cfg[k]
    if offset:
        out["offset"] = offset
    if cfg.get("anchor"):
        out["pick"] = cfg["anchor"]
    return out


def save_config(path, cfg):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


# ---------------- 坐标换算 ----------------

def build_coords(center_phys, win_rect, dpi_scale):
    """物理屏幕坐标 + 窗口矩形 -> 各坐标系坐标字典。"""
    cx, cy = int(round(center_phys[0])), int(round(center_phys[1]))
    wl, wt, wr, wb = win_rect
    return {
        "window_coord": [cx - wl, cy - wt],          # 窗口坐标系（窗口左上为原点）
        "offset_from_br": [cx - wr, cy - wb],        # 相对窗口右下角偏移
        "screen_phys": [cx, cy],                     # 屏幕绝对坐标（物理像素）
        "mouse_logical": [round(cx / dpi_scale, 1),
                          round(cy / dpi_scale, 1)],  # 鼠标坐标系（非 DPI 感知进程）
        "mouse_phys": [cx, cy],                      # 鼠标坐标系（DPI 感知进程）
    }


def to_mouse(x_phys, y_phys, dpi_scale, dpi_aware=False):
    """物理屏幕坐标 -> 鼠标坐标系。dpi_aware=False 时按缩放换算逻辑像素。"""
    if dpi_aware:
        return (float(x_phys), float(y_phys))
    return (x_phys / dpi_scale, y_phys / dpi_scale)


def to_physical(x_mouse, y_mouse, dpi_scale, dpi_aware=False):
    """鼠标坐标系 -> 物理屏幕坐标（to_mouse 的逆变换）。"""
    if dpi_aware:
        return (float(x_mouse), float(y_mouse))
    return (x_mouse * dpi_scale, y_mouse * dpi_scale)


# ---------------- 鼠标点击（物理坐标） ----------------

INPUT_MOUSE = 0
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
MK_LBUTTON = 0x0001
EXTRA_MARKER = 0xAC1C0C4D  # 与 auto_click.py 一致的注入标记

ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD),
    ]


class INPUT_UNION(ctypes.Union):
    # 必须含最大成员 MOUSEINPUT，保证 sizeof(INPUT)==40 (x64)，否则 SendInput 校验失败
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", INPUT_UNION)]


user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT
user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.PostMessageW.restype = wintypes.BOOL
user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
user32.GetCursorPos.restype = wintypes.BOOL


def find_webview_child(hwnd):
    """查找承载网页内容的输入子窗口（Chrome_WidgetWin_1，Tauri/WebView2 架构）。

    WuwaTappo 的顶层 Tauri 窗口是 WS_EX_TRANSPARENT 点击穿透的，
    鼠标消息实际由其 webview 子窗口 Chrome_WidgetWin_1 处理；
    直接给它投递鼠标消息即可触发点击（实测有效，且完全不动用户的鼠标）。
    多个候选时取面积最大者。
    """
    found = []

    @WNDENUMPROC
    def cb(h, _lp):
        buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(h, buf, 256)
        if buf.value == "Chrome_WidgetWin_1":
            found.append(h)
        return True

    user32.EnumChildWindows(hwnd, cb, 0)
    if not found:
        return None
    if len(found) == 1:
        return found[0]

    def area(h):
        r = get_window_rect(h)
        return (r[2] - r[0]) * (r[3] - r[1])

    return max(found, key=area)


def click_phys(x, y, hwnd=None, method="send", restore=True, settle=0.08):
    """在物理屏幕坐标点击一次鼠标左键。

    - method='webview'：给目标窗口的 webview 子窗口投递 WM_MOUSEMOVE/WM_LBUTTONDOWN/UP
      （不移动鼠标、零干扰；实测 WuwaTappo 可正常开宝箱，推荐）
    - method='send'：SetCursorPos + SendInput 真实点击（会短暂移动鼠标并还原；
      注意 WuwaTappo 会忽略注入的真实点击，此方式对它无效，保留作通用兜底）
    - method='post'：给 hwnd 本体投递 WM_LBUTTONDOWN/UP（不移动鼠标；
      WuwaTappo 的顶层窗口为点击穿透，此方式对它无效，保留作通用兜底）
    - restore=True：send 模式下点击后把鼠标还原到原位置
    """
    x, y = int(round(x)), int(round(y))
    if method == "webview":
        if not hwnd:
            raise ValueError("webview 点击需要目标 hwnd")
        wv = find_webview_child(hwnd)
        if not wv:
            raise OSError(0, "未找到 webview 输入子窗口（Chrome_WidgetWin_1）")
        wl, wt, _wr, _wb = get_window_rect(wv)
        lp = ((y - wt) << 16) | ((x - wl) & 0xFFFF)
        user32.PostMessageW(wv, WM_MOUSEMOVE, 0, lp)
        time.sleep(0.05)
        user32.PostMessageW(wv, WM_LBUTTONDOWN, MK_LBUTTON, lp)
        time.sleep(0.15)  # 慢节奏按下，防止被轮询采样漏检
        user32.PostMessageW(wv, WM_LBUTTONUP, 0, lp)
        return
    if method == "post":
        if not hwnd:
            raise ValueError("post 点击需要目标 hwnd")
        wl, wt, _wr, _wb = get_window_rect(hwnd)
        lp = ((y - wt) << 16) | ((x - wl) & 0xFFFF)
        user32.PostMessageW(hwnd, WM_LBUTTONDOWN, MK_LBUTTON, lp)
        time.sleep(0.03)
        user32.PostMessageW(hwnd, WM_LBUTTONUP, 0, lp)
        return
    old = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(old))
    if not user32.SetCursorPos(x, y):
        raise OSError(ctypes.get_last_error(), "SetCursorPos 失败")
    time.sleep(settle)  # 让目标窗口先收到 WM_MOUSEMOVE
    for flags in (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP):
        ev = INPUT()
        ev.type = INPUT_MOUSE
        ev.mi = MOUSEINPUT(0, 0, 0, flags, 0, EXTRA_MARKER)
        if user32.SendInput(1, ctypes.byref(ev), ctypes.sizeof(INPUT)) != 1:
            raise OSError(ctypes.get_last_error(), "SendInput 点击失败")
        time.sleep(0.03)
    if restore:
        time.sleep(settle)
        user32.SetCursorPos(old.x, old.y)


# ---------------- 拾取锚点（点击拾取 / 按键拾取） ----------------

WH_MOUSE_LL = 14
WM_QUIT = 0x0012
PM_REMOVE = 0x0001
VK_F8 = 0x77
VK_LBUTTON = 0x01
VK_RETURN = 0x0D

VK_NAMES = {"f8": 0x77, "f9": 0x78, "f10": 0x79,
            "space": 0x20, "enter": 0x0D, "esc": 0x1B}

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", wintypes.POINT), ("mouseData", wintypes.DWORD),
        ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND), ("message", wintypes.UINT),
        ("wParam", wintypes.WPARAM), ("lParam", wintypes.LPARAM),
        ("time", wintypes.DWORD), ("pt", wintypes.POINT),
    ]


HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int,
                              wintypes.WPARAM, wintypes.LPARAM)

user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC,
                                     wintypes.HANDLE, wintypes.DWORD]
user32.SetWindowsHookExW.restype = wintypes.HANDLE
user32.UnhookWindowsHookEx.argtypes = [wintypes.HANDLE]
user32.UnhookWindowsHookEx.restype = wintypes.BOOL
user32.CallNextHookEx.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                  wintypes.WPARAM, wintypes.LPARAM]
user32.CallNextHookEx.restype = ctypes.c_ssize_t
user32.PeekMessageW.argtypes = [ctypes.POINTER(MSG), wintypes.HANDLE,
                                wintypes.UINT, wintypes.UINT, wintypes.UINT]
user32.PeekMessageW.restype = wintypes.BOOL
user32.TranslateMessage.argtypes = [ctypes.POINTER(MSG)]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
user32.DispatchMessageW.restype = ctypes.c_ssize_t
user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = ctypes.c_short
user32.GetSystemMetrics.argtypes = [ctypes.c_int]
user32.GetSystemMetrics.restype = ctypes.c_int
kernel32.GetModuleHandleW.argtypes = [wintypes.LPWSTR]
kernel32.GetModuleHandleW.restype = wintypes.HANDLE


def virtual_screen_rect():
    """虚拟屏幕（全部显示器）矩形，物理像素：(l, t, r, b)。"""
    x = user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
    y = user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
    w = user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)
    h = user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)
    return (x, y, x + w, y + h)


def pick_point_click(timeout=None, skip_vk=None):
    """点击拾取：捕获下一次左键单击的屏幕物理坐标；按 skip_vk 则返回 None。

    双通道捕获：
      1) 低级鼠标钩子——捕获并**吞掉**该次按下+抬起（不落到桌宠身后的桌面）；
      2) 左键异步状态轮询兜底——钩子被 UIPI 等因素挡住时仍能拾取到位置。
    """
    captured = {}
    hhk_box = [None]

    def _proc(n_code, w_param, l_param):
        if n_code >= 0:
            if w_param == WM_LBUTTONDOWN and "pt" not in captured:
                s = ctypes.cast(l_param, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                captured["pt"] = (s.pt.x, s.pt.y)
                return 1  # 吞掉按下
            if w_param == WM_LBUTTONUP and "pt" in captured:
                captured["done"] = True
                user32.PostQuitMessage(0)
                return 1  # 吞掉抬起（成对吞掉，桌面无感）
        return user32.CallNextHookEx(hhk_box[0], n_code, w_param, l_param)

    proc = HOOKPROC(_proc)  # 必须持有引用，防止 GC 回收回调导致崩溃
    hhk = user32.SetWindowsHookExW(WH_MOUSE_LL, proc,
                                   kernel32.GetModuleHandleW(None), 0)
    if not hhk:
        raise OSError(ctypes.get_last_error(), "SetWindowsHookExW(WH_MOUSE_LL) 失败")
    hhk_box[0] = hhk
    try:
        msg = MSG()
        deadline = time.monotonic() + timeout if timeout else None
        while True:
            # 兜底通道：钩子没收到时看左键物理按下状态
            if "pt" not in captured and (user32.GetAsyncKeyState(VK_LBUTTON) & 0x8000):
                pt = wintypes.POINT()
                user32.GetCursorPos(ctypes.byref(pt))
                captured["pt"] = (pt.x, pt.y)
            if skip_vk and (user32.GetAsyncKeyState(skip_vk) & 0x8000):
                return None  # 跳过（finally 会卸钩）
            while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
                if msg.message == WM_QUIT:
                    captured["done"] = True
                    break
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
            if captured.get("done"):
                break
            if "pt" in captured:
                # 已捕获：给钩子片刻吞掉抬起事件，随后无论如何结束
                t0 = captured.setdefault("t0", time.monotonic())
                if time.monotonic() - t0 > 0.3:
                    break
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("拾取超时：未检测到鼠标单击")
            time.sleep(0.01)  # 保持消息泵活跃（LL 钩子在取消息时回调）
    finally:
        user32.UnhookWindowsHookEx(hhk)
    return captured.get("pt")


def pick_point_key(vk=VK_F8, timeout=None, skip_vk=None):
    """按键拾取：悬停后按 vk（默认 F8）返回光标物理坐标；按 skip_vk 返回 None。

    不产生鼠标点击，零副作用；作为点击拾取的备选（--pick-by key）。
    """
    deadline = time.monotonic() + timeout if timeout else None
    while True:
        if user32.GetAsyncKeyState(vk) & 0x8000:
            pt = wintypes.POINT()
            if not user32.GetCursorPos(ctypes.byref(pt)):
                raise OSError(ctypes.get_last_error(), "GetCursorPos 失败")
            return (pt.x, pt.y)
        if skip_vk and (user32.GetAsyncKeyState(skip_vk) & 0x8000):
            return None
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("拾取超时：未检测到按键")
        time.sleep(0.02)


# ---------------- 通用矩形气泡检测（局部像素，非图像识别） ----------------

ANCHOR_EXCLUDE_R = 50          # 锚点（桌宠中心）排除半径：防宠物本体浅色块冒充气泡
# 未拾取标签时的默认搜索矩形（相对锚点）：覆盖标签带的可能范围——
# 实测标签在桌宠中心右侧约 +85px；用户可能点到头部/身体不同高度，
# 纵向放宽到 -140~+200，横向覆盖 +(-40)~+280。
DEFAULT_ANCHOR_RECT = (-40, -140, 320, 340)


def find_bubbles_in_rect(rx, ry, rw, rh, min_area=150,
                         exclude=(), exclude_r=ANCHOR_EXCLUDE_R):
    """在任意屏幕矩形内找出全部气泡（倒计时标签/宝箱），按 y 升序返回。

    不依赖标定偏移，只读这一小块局部像素（不是全屏图像识别）。
    每项：{state, center(屏幕物理), size, bbox, fill_rb, brown_frac, dark_frac,
          adjusted, _sig}；_sig 为气泡核心区 8×8 灰度签名（调用方用完请 pop）。
    exclude：需要跳过的锚点（桌宠中心）屏幕坐标列表——桌宠本体位于搜索区
    时其浅色毛发/装饰可能被误检，落在锚点邻域（exclude_r）内的色块直接丢弃。
    """
    sl, st, sr, sb = virtual_screen_rect()
    x0, y0 = max(rx, sl), max(ry, st)
    x1, y1 = min(rx + rw, sr), min(ry + rh, sb)
    if x1 - x0 < 8 or y1 - y0 < 8:
        return []
    rgb, w, h = grab_rgb(x0, y0, x1 - x0, y1 - y0)
    out = []
    for b in find_blobs(rgb, w, h, is_light, min_area=min_area):
        bx0, by0, bx1, by1 = b["bbox"]
        bw, bh = bx1 - bx0, by1 - by0
        feat = blob_features(rgb, w, h, b["bbox"])
        if not is_bubble_like(bw, bh, feat):
            continue  # 非气泡浅色块（名牌/按钮/毛发）已在特征层排除
        bcx, bcy = x0 + b["center"][0], y0 + b["center"][1]
        if any((bcx - ex) ** 2 + (bcy - ey) ** 2 <= exclude_r ** 2
               for ex, ey in exclude):
            continue  # 靠近锚点 = 桌宠本体，不是标签/宝箱
        sx = int((bx1 - bx0) * 0.22); sy = int((by1 - by0) * 0.22)
        sig = make_sig(rgb, w, h, (bx0 + sx, by0 + sy, bx1 - sx, by1 - sy))
        out.append({
            "state": classify_state(feat),
            "center": (int(round(bcx)), int(round(bcy))),
            "size": [bw, bh],
            "bbox": [x0 + bx0, y0 + by0, x0 + bx1, y0 + by1],
            "fill_rb": round(feat["fill_rb"], 1),
            "brown_frac": round(feat["brown_frac"], 3),
            "dark_frac": round(feat["dark_frac"], 3),
            "adjusted": False,
            "_sig": sig,
        })
    out.sort(key=lambda v: v["center"][1])
    return out


# ---------------- 定位器 ----------------

class ChestLocator:
    """运行期定位器：固定偏移 + 实时窗口矩形；局部像素仅作兜底。"""

    def __init__(self, config_path=DEFAULT_CONFIG, process_name="WuwaTappo.exe"):
        self.config_path = config_path
        self.process_name = process_name
        self.cfg = load_config(config_path)
        self.hwnd, self.title = find_main_window(process_name)

    # --- 几何 ---
    def window_info(self):
        win_rect = get_window_rect(self.hwnd)
        scale = get_dpi_scale(self.hwnd)
        return {"hwnd": self.hwnd, "title": self.title, "rect": win_rect, "dpi_scale": scale}

    def slot_coords(self, slot_id):
        key = str(slot_id)
        slots = self.cfg.get("offset", {}).get("slots", {})
        if key not in slots:
            raise KeyError(f"配置中没有槽位 {key}（已标定槽位：{sorted(slots)}）")
        win_rect = get_window_rect(self.hwnd)
        scale = get_dpi_scale(self.hwnd)
        off = slots[key]["center_offset_br"]
        center = (win_rect[2] + off[0], win_rect[3] + off[1])
        return build_coords(center, win_rect, scale)

    # --- 局部像素兜底 ---
    def probe_slots(self, refine=True):
        """探测全部槽位（唯一配对）：同一气泡只归属最近的槽位，防止重复计数。

        返回 {slot_id: probe_slot 结果}。相邻槽位邻域重叠时，
        后探测槽位不会认领已被占用的气泡 → 未认领者报 empty。
        """
        keys = sorted(self.cfg.get("offset", {}).get("slots", {}).keys())
        out = {}
        claimed = []
        for key in keys:
            info = self.probe_slot(key, refine=refine, exclude=claimed)
            if info["present"]:
                claimed.append(info["center"])
            out[key] = info
        return out

    def probe_slot(self, slot_id, refine=True, exclude=()):
        """读槽位局部像素：气泡检测（存在性+微调）+ 特征分类（宝箱/倒计时）。

        运行期不做图像识别，只在固定偏移附近做小范围像素分析；
        检测到的气泡中心与标定偏移不一致时自动校正（兜底定位）。
        exclude：已被其他槽位占用的气泡中心列表（防止相邻槽位争抢同一个气泡）。
        """
        key = str(slot_id)
        slot = self.cfg["offset"]["slots"][key]
        off = slot["center_offset_br"]
        size = slot["size"]
        pad = 30
        w = size[0] + pad * 2
        h = size[1] + pad * 2
        win_rect = get_window_rect(self.hwnd)
        cx, cy = win_rect[2] + off[0], win_rect[3] + off[1]
        x, y = cx - w // 2, cy - h // 2
        rgb, w, h = grab_rgb(x, y, w, h)

        def usable(b):
            """候选气泡须是气泡形状/特征，且未被其他槽位占用。"""
            bx0, by0, bx1, by1 = b["bbox"]
            bw, bh = bx1 - bx0, by1 - by0
            if not is_bubble_like(bw, bh, blob_features(rgb, w, h, b["bbox"])):
                return False
            bcx, bcy = x + b["center"][0], y + b["center"][1]
            for exx, exy in exclude:
                if (bcx - exx) ** 2 + (bcy - exy) ** 2 <= 20 ** 2:
                    return False  # 已被相邻槽位认领
            return True

        # 1) 找气泡：广义浅色块（两种状态通吃），取离期望中心最近的合理尺寸块
        expected = (cx - x, cy - y)  # 期望中心在截图内的坐标
        best = None
        for b in find_blobs(rgb, w, h, is_light, min_area=120):
            if not usable(b):
                continue
            d2 = (b["center"][0] - expected[0]) ** 2 + (b["center"][1] - expected[1]) ** 2
            if best is None or d2 < best[0]:
                best = (d2, b)

        # 2) 邻域兜底：附近没找到则扩大搜索（应对布局漂移）
        adjusted = False
        refined = (cx, cy)
        feat = {"fill_rb": -1.0, "brown_frac": 0.0, "dark_frac": 0.0}
        state = "empty"
        if best is None and refine:
            rw, rh = w + 140, h + 140
            rx, ry = cx - rw // 2, cy - rh // 2
            rrgb, rw, rh = grab_rgb(rx, ry, rw, rh)

            def usable2(b):
                bx0, by0, bx1, by1 = b["bbox"]
                bw, bh = bx1 - bx0, by1 - by0
                if not is_bubble_like(bw, bh, blob_features(rrgb, rw, rh, b["bbox"])):
                    return False
                bcx, bcy = rx + b["center"][0], ry + b["center"][1]
                for exx, exy in exclude:
                    if (bcx - exx) ** 2 + (bcy - exy) ** 2 <= 20 ** 2:
                        return False
                return True

            for b in find_blobs(rrgb, rw, rh, is_light, min_area=120):
                if not usable2(b):
                    continue
                d2 = (b["center"][0] - rw / 2) ** 2 + (b["center"][1] - rh / 2) ** 2
                if d2 <= 90 ** 2 and (best is None or d2 < best[0]):
                    best = (d2, b)
                    rgb, w, h = rrgb, rw, rh
                    x, y = rx, ry
                    adjusted = True

        if best is not None:
            b = best[1]
            bx0, by0, bx1, by1 = b["bbox"]
            refined = (x + b["center"][0], y + b["center"][1])
            if abs(refined[0] - cx) > 2 or abs(refined[1] - cy) > 2:
                adjusted = True
            feat = blob_features(rgb, w, h, b["bbox"])
            state = classify_state(feat)

            # 签名距离（辅助证据，宝箱闪烁动画下仅供旁证）
            sx = int((bx1 - bx0) * 0.22); sy = int((by1 - by0) * 0.22)
            sig = make_sig(rgb, w, h, (bx0 + sx, by0 + sy, bx1 - sx, by1 - sy))
            chest_sig = slot.get("chest_sig")
            cd_sig = slot.get("countdown_sig")
            chest_dist = sig_dist(sig, chest_sig) if chest_sig else None
            cd_dist = sig_dist(sig, cd_sig) if cd_sig else None

            # 交叉校验：特征判了某状态，但与该状态签名距离过远（>40）时
            # 降级为"未知"——防毛发/亮色 UI 等冒充（真目标签名距离通常 <20）
            if state == "chest" and chest_dist is not None and chest_dist > 40:
                state = "present"
            elif state == "countdown" and cd_dist is not None and cd_dist > 40:
                state = "present"
        else:
            chest_dist = cd_dist = None

        return {
            "slot": key,
            "present": best is not None,
            "state": state,
            "fill_rb": round(feat["fill_rb"], 1),
            "brown_frac": round(feat["brown_frac"], 3),
            "dark_frac": round(feat["dark_frac"], 3),
            "chest_dist": round(chest_dist, 2) if chest_dist is not None else None,
            "countdown_dist": round(cd_dist, 2) if cd_dist is not None else None,
            "center": (int(round(refined[0])), int(round(refined[1]))),
            "adjusted": adjusted,
        }

    def scan_band(self, band_w=220, band_h=260):
        """兜底扫描：在窗口右下"标签带"内找出全部气泡（倒计时/宝箱）。

        不依赖标定偏移，返回 [ {state, center(screen), size}, … ] 按 x 降序
        （最右 = 桌宠右侧第一个）。用于：计数现有标签/宝箱个数、布局异常时定位。
        运行期只读这一小块局部像素，不是全屏图像识别。
        """
        win_rect = get_window_rect(self.hwnd)
        wr, wb = win_rect[2], win_rect[3]
        out = find_bubbles_in_rect(wr - band_w, wb - band_h, band_w, band_h,
                                   min_area=150)
        for it in out:
            it.pop("_sig", None)
        out.sort(key=lambda v: v["center"][0], reverse=True)
        return out

    # --- 锚点模式（用户 pick 拾取桌宠中心，桌宠可拖到任意位置） ---

    def anchor_search_rect(self, rect_override=None):
        """锚点搜索矩形（屏幕物理像素 l,t,w,h）；rect_override=(dx,dy,w,h) 相对锚点。"""
        a = self.cfg.get("pick")
        if not a:
            raise KeyError("配置中没有锚点（请先运行：python wuwatappo_locate.py pick）")
        dx, dy, rw, rh = rect_override if rect_override else tuple(a["search_rect"])
        cx, cy = a["center_phys"]
        return (cx + dx, cy + dy, rw, rh)

    def probe_anchor(self, rect_override=None):
        """锚点模式探测：在锚点搜索矩形内枚举气泡，按 y 升序编号槽位（上=1）。

        返回 [probe_slot 同构结果]（含 slot/state/center/…/chest_dist/countdown_dist）。
        与 probe_slots 不同：槽位是动态枚举的，只有实际存在的气泡才有条目。
        """
        a = self.cfg.get("pick")
        if not a:
            raise KeyError("配置中没有锚点（请先运行：python wuwatappo_locate.py pick）")
        rx, ry, rw, rh = self.anchor_search_rect(rect_override)
        items = find_bubbles_in_rect(rx, ry, rw, rh, min_area=150,
                                     exclude=[tuple(a["center_phys"])])
        chest_sig = a.get("chest_sig")
        cd_sig = a.get("countdown_sig")
        kept = []
        for it in items:
            sig = it.pop("_sig")
            dist_chest = sig_dist(sig, chest_sig) if chest_sig else None
            dist_cd = sig_dist(sig, cd_sig) if cd_sig else None
            # 两个状态的真实签名都对不上（>40）→ 桌宠本体假气泡，直接丢弃
            if chest_sig and cd_sig and dist_chest > 40 and dist_cd > 40:
                continue
            # 交叉校验：特征判了某状态但与该状态签名距离过远（>40）→ 降级未知
            if it["state"] == "chest" and dist_chest is not None and dist_chest > 40:
                it["state"] = "present"
            elif it["state"] == "countdown" and dist_cd is not None and dist_cd > 40:
                it["state"] = "present"
            it["chest_dist"] = round(dist_chest, 2) if dist_chest is not None else None
            it["countdown_dist"] = round(dist_cd, 2) if dist_cd is not None else None
            kept.append(it)
        for i, it in enumerate(kept, start=1):
            it["slot"] = str(i)
        return kept

    def anchor_pet_sig_dist(self):
        """锚点漂移校验：桌宠区域当前 8×8 签名与 pick 时的距离（小=没动）。

        返回 None 表示 pick 时未存签名。桌宠有动画，距离只能作宽松旁证：
        偏大（>45）提示"可能已拖动，建议重新 pick"，不阻断定位。
        """
        a = self.cfg.get("pick") or {}
        sig0 = a.get("pet_sig")
        if not sig0:
            return None
        cx, cy = a["center_phys"]
        rgb, w, h = grab_rgb(cx - 60, cy - 60, 120, 120)
        return sig_dist(make_sig(rgb, w, h), sig0)

    def wait_for_chest_anchor(self, slot_ids=None, timeout=300.0, poll=0.3,
                              log=print, rect_override=None):
        """锚点模式：等待目标气泡倒计时结束变宝箱（按初始位置就近跟踪）。

        目标 = 等待开始时已存在的气泡（slot_ids 选 y 升序编号子集，None=全部）；
        空位/中途消失视为无需等待（与槽位模式语义一致）。
        """
        items = self.probe_anchor(rect_override)
        targets = {it["slot"]: it["center"] for it in items
                   if slot_ids is None or it["slot"] in slot_ids}
        if not targets:
            return {}
        pending = set(targets)
        states = {}
        deadline = time.monotonic() + timeout
        while pending:
            allp = self.probe_anchor(rect_override)
            for key in sorted(pending):
                tcx, tcy = targets[key]
                near, nd2 = None, 60 ** 2  # 位置容差：状态切换时气泡中心微移
                for it in allp:
                    d2 = (it["center"][0] - tcx) ** 2 + (it["center"][1] - tcy) ** 2
                    if d2 <= nd2:
                        near, nd2 = it, d2
                if near is None:
                    states[key] = {"slot": key, "present": False, "state": "empty"}
                    pending.discard(key)
                    continue
                states[key] = near
                if near["state"] == "chest":
                    pending.discard(key)
            if not pending:
                break
            if time.monotonic() >= deadline:
                raise TimeoutError(f"等待超时：槽位 {sorted(pending)} 未变成宝箱")
            desc = "，".join(f"{k}={states[k]['state']}" for k in sorted(pending))
            log(f"\r  等待倒计时结束…（{desc}，Ctrl+C 中止）", end="", flush=True)
            time.sleep(poll)
        log("\r" + " " * 60 + "\r", end="")
        return states

    def wait_for_chest(self, slot_ids, timeout=300.0, poll=0.3, log=print):
        """等待指定槽位的倒计时结束（变宝箱）。空槽位视为无需等待。"""
        deadline = time.monotonic() + timeout
        pending = {str(s) for s in slot_ids}
        states = {}
        while pending:
            allp = self.probe_slots()
            for key in sorted(pending):
                info = allp[key]
                states[key] = info
                if info["state"] == "chest" or not info["present"]:
                    pending.discard(key)
            if not pending:
                break
            if time.monotonic() >= deadline:
                raise TimeoutError(f"等待超时：槽位 {sorted(pending)} 未变成宝箱")
            desc = "，".join(f"{k}={states[k]['state']}" for k in sorted(pending))
            log(f"\r  等待倒计时结束…（{desc}，Ctrl+C 中止）", end="", flush=True)
            time.sleep(poll)
        log("\r" + " " * 60 + "\r", end="")
        return states


# ---------------- 子命令：calibrate（开发标定） ----------------

def cmd_calibrate(args):
    set_dpi_awareness()
    hwnd, title = find_main_window(args.process)
    win_rect = get_window_rect(hwnd)
    scale = get_dpi_scale(hwnd)
    wl, wt, wr, wb = win_rect
    print(f"窗口: {args.process} hwnd={hwnd} title={title!r}")
    print(f"窗口矩形(物理像素): ({wl},{wt})-({wr},{wb})  DPI 缩放={scale}")

    # 截取窗口右下区域（含桌宠右侧的 0–2 个气泡标签）
    reg_w, reg_h = args.region_w, args.region_h
    rx, ry = wr - reg_w, wb - reg_h
    rgb, w, h = grab_rgb(rx, ry, reg_w, reg_h)
    print(f"截取区域(物理像素): ({rx},{ry}) 大小 {w}x{h}")

    # 1) 气泡标签（广义浅色块，倒计时/宝箱两种状态通吃）：限定在窗口右缘附近、上半部分（避开任务栏）
    slot_blobs = []
    for b in find_blobs(rgb, w, h, is_light, min_area=args.min_area):
        x0, y0, x1, y1 = b["bbox"]
        cx, cy = b["center"]
        if cx < w - 170:            # 只要靠右缘的
            continue
        if cy > h - 70:             # 避开任务栏区域
            continue
        if (x1 - x0) < 24 or (y1 - y0) < 16:
            continue
        slot_blobs.append(b)

    # 按 y 排序：上方 = 1 号槽位，下方 = 2 号槽位
    slot_blobs.sort(key=lambda b: b["center"][1])
    marks = []
    # 旧配置（load_config 自动迁移 v1→v2）：偏移节可复用旧槽位；pick 节必须原样保留
    old_cfg = {}
    if os.path.exists(args.config):
        try:
            old_cfg = load_config(args.config)
        except (OSError, ValueError):
            pass
    old_offset = old_cfg.get("offset") or {}
    old_slots = old_offset.get("slots") or {}
    old_tag = old_offset.get("pet_tag")

    offset = {
        "calibrated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "window_rect_at_calib": list(win_rect),
        "dpi_scale": round(scale, 4),
        "slots": {},
    }
    cfg = {
        "version": 2,
        "process": args.process,
        "offset": offset,
    }
    if old_cfg.get("pick"):
        cfg["pick"] = old_cfg["pick"]  # 拾取识别（pick）的锚点配置不受标定影响

    if len(slot_blobs) > 2:
        slot_blobs = slot_blobs[:2]
        print("⚠ 检测到多于 2 个奶油色块，仅取最上方两个")

    for idx, b in enumerate(slot_blobs, start=1):
        x0, y0, x1, y1 = b["bbox"]
        cx, cy = rx + b["center"][0], ry + b["center"][1]
        size = [x1 - x0, y1 - y0]
        # 宝箱签名：包围盒内缩 22% 核心区
        sx = int(size[0] * 0.22); sy = int(size[1] * 0.22)
        sig_box = (int(b["center"][0]) - size[0] // 2 + sx,
                   int(b["center"][1]) - size[1] // 2 + sy,
                   int(b["center"][0]) + size[0] // 2 - sx,
                   int(b["center"][1]) + size[1] // 2 - sy)
        sig = make_sig(rgb, w, h, sig_box)
        entry = {
            "center_offset_br": [int(round(cx - wr)), int(round(cy - wb))],
            "size": size,
            "chest_sig": [round(v, 1) for v in sig],
            "countdown_sig": None,   # --mark-countdown 时填入
            "cream_frac_note": "状态判别=填充色+棕色占比特征",
        }
        if args.mark_countdown:
            # 倒计时态：只更新签名字段，保留旧 chest_sig / 偏移
            old = old_slots.get(str(idx), {})
            entry["chest_sig"] = old.get("chest_sig", entry["chest_sig"])
            entry["countdown_sig"] = [round(v, 1) for v in sig]
        else:
            # 若旧配置已有倒计时签名则沿用
            if str(idx) in old_slots and old_slots[str(idx)].get("countdown_sig"):
                entry["countdown_sig"] = old_slots[str(idx)]["countdown_sig"]
        offset["slots"][str(idx)] = entry
        marks.append((x0, y0, x1 - x0, y1 - y0))
        print(f"槽位 {idx}（{'上方' if idx == 1 else '下方'}）: 区域包围盒={size}"
              f" 中心(物理)=({cx:.0f},{cy:.0f})"
              f" 相对窗口右下角偏移=({entry['center_offset_br'][0]},{entry['center_offset_br'][1]})")

    if not slot_blobs:
        print("⚠ 未检测到气泡标签（当前可能为 0 个标签）。请在标签出现后重新标定。")
        if old_slots:
            offset["slots"] = old_slots
            print("  已沿用旧配置中的槽位标定。")

    # 2) 桌宠名牌（白色圆角牌，"最右下角"桌宠下方）——锚点校验用
    tag_blobs = [b for b in find_blobs(rgb, w, h, is_white, min_area=1200)
                 if h - 150 < b["center"][1] < h - 55 and b["center"][0] > w - 300]
    if tag_blobs:
        b = max(tag_blobs, key=lambda t: t["area"])
        x0, y0, x1, y1 = b["bbox"]
        cx, cy = rx + b["center"][0], ry + b["center"][1]
        offset["pet_tag"] = {
            "center_offset_br": [int(round(cx - wr)), int(round(cy - wb))],
            "size": [x1 - x0, y1 - y0],
        }
        marks.append((x0, y0, x1 - x0, y1 - y0))
        print(f"桌宠名牌锚点: 中心(物理)=({cx:.0f},{cy:.0f})"
              f" 相对窗口右下角偏移=({offset['pet_tag']['center_offset_br'][0]},{offset['pet_tag']['center_offset_br'][1]})")
    else:
        if old_tag:
            offset["pet_tag"] = old_tag  # 未检测到则沿用旧名牌锚点
        print("⚠ 未检测到桌宠名牌锚点（跳过，不影响定位）")

    save_config(args.config, cfg)
    print(f"\n标定完成 → {args.config}")

    if args.debug:
        dbg = os.path.join(os.path.dirname(os.path.abspath(args.config)), "wuwatappo_calib_debug.bmp")
        save_bmp(dbg, rgb, w, h, marks=marks)
        print(f"调试图（红框=检测目标）→ {dbg}")
    return 0


# ---------------- 子命令：pick（拾取桌宠中心锚点） ----------------

def cmd_pick(args):
    """两击拾取：① 点桌宠中心（锚点）② 点一个标签/宝箱中心（可跳过），写入配置。

    第②击把搜索矩形**钉在真实标签位置**（实测"桌宠→标签"偏移），
    并记录该标签的真实状态签名 —— 彻底避免"矩形被桌宠本体假气泡拽偏"。
    两次点击都会被吞掉：不会拖动桌宠、不会点开宝箱。
    """
    set_dpi_awareness()
    hwnd, title = find_main_window(args.process)
    win_rect = get_window_rect(hwnd)
    scale = get_dpi_scale(hwnd)
    wl, wt, wr, wb = win_rect
    print(f"窗口: {args.process} hwnd={hwnd} title={title!r}")
    print(f"窗口矩形(物理像素): ({wl},{wt})-({wr},{wb})  DPI 缩放={scale}")

    vk = None
    if args.pick_by == "key":
        vk = VK_NAMES.get(args.pick_key.lower())
        if vk is None:
            raise ValueError(f"不支持的按键 {args.pick_key!r}，可选：{sorted(VK_NAMES)}")

    def capture(prompt):
        print(prompt)
        if args.pick_by == "key":
            return pick_point_key(vk, timeout=args.timeout, skip_vk=VK_RETURN)
        return pick_point_click(timeout=args.timeout, skip_vk=VK_RETURN)

    try:
        print("\n== ① 拾取桌宠中心 ==")
        trig = f"按 {args.pick_key.upper()}" if args.pick_by == "key" else "单击左键"
        p1 = capture(f"请把鼠标移到桌宠本体中心，{trig}拾取"
                     f"（该次点击会被吞掉，不会拖动桌宠）…")
        if p1 is None:
            raise ValueError("第一步不能跳过：请在桌宠中心拾取")
        cx, cy = p1
        print(f"拾取点(物理像素): ({cx},{cy})")

        print("\n== ② 拾取一个倒计时标签/宝箱中心（强烈推荐） ==")
        print("能看到标签/宝箱就再拾取一次它的中心（同样吞掉，不会点开宝箱）；")
        print("看不到就按 ENTER 跳过（沿用上次实测偏移或默认估计矩形）。")
        p2 = capture("等待拾取标签或按 ENTER 跳过…")
    except KeyboardInterrupt:
        print("\n已中断")
        return 130
    except TimeoutError as exc:
        print(f"\n{exc}")
        return 2

    lx = ly = None
    label_state = label_sig = None
    if p2:
        lx, ly = p2
        print(f"标签拾取点(物理像素): ({lx},{ly})  相对锚点: ({lx - cx},{ly - cy})")
        # 在拾取点附近识别气泡 → 记录真实状态与签名（运行期交叉校验/过滤假气泡）
        near = find_bubbles_in_rect(lx - 60, ly - 45, 120, 90)
        best = min(near, key=lambda b: (b["center"][0] - lx) ** 2 + (b["center"][1] - ly) ** 2,
                   default=None)
        if best:
            label_state, label_sig = best["state"], best["_sig"]
            print(f"  该标签状态: {STATE_CN.get(label_state, label_state)}"
                  f"（真实签名已记录）")
        else:
            print("  ⚠ 拾取点附近未识别到气泡（可能点偏了），仅记录位置偏移")

    old = {}
    if os.path.exists(args.config):
        try:
            old = load_config(args.config)
        except (OSError, ValueError):
            old = {}
    old_pick = old.get("pick") or {}

    # 搜索矩形：钉在实测标签偏移上；无实测则沿用上次/默认估计（--rect 可覆盖）
    if p2:
        label_offset = (lx - cx, ly - cy)
    else:
        prev = old_pick.get("label_offset")
        label_offset = tuple(prev) if prev else None
    if args.rect:
        dx, dy, rw, rh = parse_rect(args.rect)
    elif label_offset:
        ldx, ldy = label_offset
        dx, dy, rw, rh = int(ldx) - 170, int(ldy) - 130, 340, 260
        print(f"\n搜索矩形按实测标签偏移 {label_offset} 确定")
    else:
        dx, dy, rw, rh = DEFAULT_ANCHOR_RECT
        print("\n⚠ 无实测标签偏移，使用默认估计搜索矩形；"
              "标签出现后建议重跑 pick 并在第②步拾取标签")

    # 探查显示：锚点周围气泡的相对位置（核对区域/标签方位是否合理）
    explore = max(60, args.explore)
    bubbles = find_bubbles_in_rect(cx - explore, cy - explore,
                                   explore * 2, explore * 2,
                                   exclude=[(cx, cy)])
    print(f"\n锚点周围探查（{explore * 2}x{explore * 2}）发现 {len(bubbles)} 个候选：")
    for i, b in enumerate(bubbles, 1):
        bx, by = b["center"]
        print(f"  {i}: {STATE_CN.get(b['state'], b['state'])}"
              f" 相对锚点=({bx - cx:+d},{by - cy:+d}) 尺寸={b['size']}")

    # 签名只信"真实标签点击"的来源，防止桌宠本体假气泡污染交叉校验
    new_chest = new_cd = None
    sig_source = "none"
    if label_sig:
        sig_source = "label_click"
        if label_state == "chest":
            new_chest = label_sig
        elif label_state == "countdown":
            new_cd = label_sig
        if old_pick.get("sig_source") == "label_click":
            new_chest = new_chest or old_pick.get("chest_sig")
            new_cd = new_cd or old_pick.get("countdown_sig")

    # 锚点区域签名（桌宠本体 120×120）：运行期漂移校验旁证（桌宠有动画，仅作参考）
    rgb, w, h = grab_rgb(cx - 60, cy - 60, 120, 120)
    pet_sig = make_sig(rgb, w, h)

    old["version"] = 2
    old.setdefault("process", args.process)
    old["pick"] = {
        "center_phys": [int(cx), int(cy)],
        "center_offset_br": [int(cx - wr), int(cy - wb)],
        "search_rect": [int(dx), int(dy), int(rw), int(rh)],
        "label_offset": [int(label_offset[0]), int(label_offset[1])] if label_offset else None,
        "picked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "pick_method": args.pick_by,
        "pet_sig": [round(v, 1) for v in pet_sig],
        "sig_source": sig_source,
        "chest_sig": [round(v, 1) for v in new_chest] if new_chest else None,
        "countdown_sig": [round(v, 1) for v in new_cd] if new_cd else None,
    }
    save_config(args.config, old)

    coords = build_coords((cx, cy), win_rect, scale)
    print(f"\n锚点已保存 → {args.config}")
    print(f"  拾取点窗口坐标: {tuple(coords['window_coord'])}")
    print(f"  拾取点屏幕物理: {tuple(coords['screen_phys'])}")
    print(f"  搜索矩形(相对锚点): ({dx},{dy}) {rw}x{rh}"
          f"  → 屏幕物理 ({cx + dx},{cy + dy}) {rw}x{rh}"
          f"  [矩形左上角在锚点{'右' if dx >= 0 else '左'}{abs(dx)}px/"
          f"{'下' if dy >= 0 else '上'}{abs(dy)}px]")

    if args.debug:
        dbg = os.path.join(os.path.dirname(os.path.abspath(args.config)),
                           "wuwatappo_pick_debug.bmp")
        mx, my = cx + dx, cy + dy
        mrgb, mw, mh = grab_rgb(mx, my, rw, rh)
        marks = []
        for b in bubbles:
            bx0, by0, bx1, by1 = b["bbox"]
            if mx <= bx0 and my <= by0 and bx1 <= mx + rw and by1 <= my + rh:
                marks.append((bx0 - mx, by0 - my, bx1 - bx0, by1 - by0))
        if p2 and mx <= lx <= mx + rw and my <= ly <= my + mh:
            marks.append((lx - mx - 8, ly - my - 8, 16, 16))  # 标签拾取点（红框十字）
        save_bmp(dbg, mrgb, mw, mh, marks=marks)
        print(f"调试图（红框=检测气泡/标签拾取点）→ {dbg}")

    print("\n下一步：")
    print("  python wuwatappo_locate.py locate              # 锚点模式定位（有锚点时自动启用）")
    print("  python wuwatappo_locate.py locate --wait-chest # 等倒计时结束变宝箱后再定位")
    print("  桌宠拖到新位置后重新运行 pick 即可更新锚点。")
    return 0


# ---------------- 子命令：status（状态识别） ----------------

STATE_CN = {
    "chest": "宝箱（可开）",
    "countdown": "倒计时中",
    "present": "有标签（状态未知）",
    "empty": "空",
}


def cmd_status(args):
    """识别桌宠当前状态：各槽位是倒计时还是宝箱，并给出建议动作。"""
    set_dpi_awareness()
    loc = ChestLocator(args.config, args.process)
    info_w = loc.window_info()
    wl, wt, wr, wb = info_w["rect"]
    mode = resolve_mode(args, loc)
    print(f"窗口: {args.process} hwnd={info_w['hwnd']} 矩形=({wl},{wt})-({wr},{wb})  模式: {mode}")

    # 计数标签/宝箱：仅报告像素存在性与特征，不做 OCR
    if mode == "pick":
        rect_override = None
        if args.rect:
            rect_override = parse_rect(args.rect)
        states = loc.probe_anchor(rect_override)
    else:
        if args.rect:
            print("注意：--rect 仅 pick 模式生效，本次已忽略")
        allp = loc.probe_slots()
        states = [allp[k] for k in sorted(loc.cfg.get("offset", {}).get("slots", {}).keys())]
    for probe in states:
        win_rect = get_window_rect(loc.hwnd)
        coords = build_coords(probe["center"], win_rect, info_w["dpi_scale"])
        print(f"\n== 槽位 {probe['slot']} ==")
        print(f"  状态: {STATE_CN.get(probe['state'], probe['state'])}")
        print(f"  证据: 填充r−b={probe['fill_rb']} 棕色占比={probe['brown_frac']}"
              f" 深色占比={probe['dark_frac']}"
              f"（签名距离 宝箱={probe['chest_dist']} 倒计时={probe['countdown_dist']}）")
        drift = "" if not probe["adjusted"] else "  [兜底微调已校正]"
        print(f"  中心(物理像素): {tuple(coords['screen_phys'])}"
              f"  实测偏移: {tuple(coords['offset_from_br'])}{drift}")
    if not states:
        print("未发现倒计时标签/宝箱（可 --rect 调整搜索范围或重新 pick）")

    if mode == "pick":
        d = loc.anchor_pet_sig_dist()
        if d is not None:
            flag = "正常" if d <= 45 else "⚠ 偏大：桌宠可能已拖动，建议重新 pick"
            print(f"\n锚点(桌宠)签名距离: {d} → {flag}")

    n_chest = sum(1 for s in states if s["state"] == "chest")
    n_cd = sum(1 for s in states if s["state"] == "countdown")
    n_empty = sum(1 for s in states if s["state"] == "empty")
    n_unknown = sum(1 for s in states if s["state"] == "present")
    n_visible = len(states) - n_empty

    print(f"\n---- 汇总 ----")
    print(f"宝箱 {n_chest} 个 ｜ 倒计时 {n_cd} 个 ｜ 空位 {n_empty} 个 ｜ 未知 {n_unknown} 个")

    if n_chest > 0:
        print(f"建议动作: 点击 {n_chest} 个宝箱开箱")
    elif n_visible < 2:
        need = 2 - n_visible
        print(f"建议动作: 右方标签/宝箱不足 2 个（{n_visible}/2），"
              f"触发 auto_click.py 连点 1000 次按键生成 {need} 个新机会")
    else:
        print(f"建议动作: 2 个都在倒计时，无事可做（等待 CD 结束）")

    if args.json:
        out = {
            "window": {"rect": list(info_w["rect"]), "dpi_scale": info_w["dpi_scale"]},
            "mode": mode,
            "slots": states,
            "summary": {"chest": n_chest, "countdown": n_cd, "empty": n_empty,
                        "unknown": n_unknown, "visible": n_visible},
        }
        print("\nJSON:")
        print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


# ---------------- 子命令：locate（运行定位） ----------------

def fmt_slot(info, coords, scale, offset_note="[标定固定值]"):
    lines = []
    tag = ""
    if info["adjusted"]:
        tag = "  [兜底微调已校正]"
    lines.append(f"状态: {STATE_CN.get(info['state'], info['state'])}"
                 f"（填充r−b {info['fill_rb']}，棕色 {info['brown_frac']}，深色 {info['dark_frac']}）{tag}")
    lines.append(f"  窗口坐标(客户区左上为原点): {tuple(coords['window_coord'])}")
    lines.append(f"  相对窗口右下角偏移:        {tuple(coords['offset_from_br'])}  {offset_note}")
    lines.append(f"  屏幕绝对坐标(物理像素):    {tuple(coords['screen_phys'])}")
    lines.append(f"  鼠标坐标(逻辑像素/pyautogui): {tuple(coords['mouse_logical'])}   (物理 ÷ {scale})")
    lines.append(f"  鼠标坐标(物理像素/感知进程):  {tuple(coords['mouse_phys'])}")
    return lines


# --mode 可选值
MODE_CHOICES = ["auto", "pick", "offset"]


def resolve_mode(args, loc):
    """解析定位算法（--mode）：pick=拾取识别 / offset=偏移计算 / auto=自动。

    pick（拾取识别）：pick 拾取锚点，运行期在锚点搜索矩形内做气泡检测定位；
    offset（偏移计算）：calibrate 标定的固定偏移 + 实时窗口矩形换算；
    auto：配置里有锚点用 pick，否则用 offset（默认）。
    """
    mode = getattr(args, "mode", "auto")
    if mode != "auto":
        return mode
    return "pick" if loc.cfg.get("pick") else "offset"


def parse_rect(s):
    """'dx,dy,w,h' → (dx, dy, w, h)，相对锚点的搜索矩形。"""
    parts = [int(v) for v in s.split(",")]
    if len(parts) != 4:
        raise ValueError("--rect 格式为 dx,dy,w,h（相对锚点/拾取点）")
    return tuple(parts)


def cmd_locate(args):
    set_dpi_awareness()
    loc = ChestLocator(args.config, args.process)
    info_w = loc.window_info()
    wl, wt, wr, wb = info_w["rect"]
    scale = info_w["dpi_scale"]
    mode = resolve_mode(args, loc)
    print(f"窗口: {args.process} hwnd={info_w['hwnd']} title={info_w['title']!r}")
    print(f"窗口矩形(物理像素): ({wl},{wt})-({wr},{wb})  DPI 缩放={scale}"
          f"  鼠标换算: 逻辑=物理÷{scale}  模式: {mode}")

    rect_override = None
    if args.rect:
        if mode == "pick":
            rect_override = parse_rect(args.rect)
        else:
            print("注意：--rect 仅 pick 模式生效，本次已忽略")
    if mode == "pick" and not args.verify:
        print("注意：pick 模式始终做检测，--no-verify 仅 offset 模式生效，本次已忽略")
    note = "[标定固定值]" if mode == "offset" else "[实时偏移]"
    results = []
    try:
        if mode == "pick":
            want = None if args.slot == "all" else {str(args.slot)}
            if args.wait_chest:
                tgt = sorted(want) if want else "全部"
                print(f"等待槽位 {tgt} 倒计时结束变宝箱（超时 {args.timeout:.0f}s）…")
                loc.wait_for_chest_anchor(want, timeout=args.timeout, poll=args.poll,
                                          rect_override=rect_override)
            items = loc.probe_anchor(rect_override)
            if want:
                missing = want - {it["slot"] for it in items}
                items = [it for it in items if it["slot"] in want]
                if missing:
                    print(f"错误：搜索矩形内未发现槽位 {sorted(missing)} 的气泡"
                          f"（可调整 --rect 或重新 pick）", file=sys.stderr)
                    return 1
            if not items:
                rx, ry, rw, rh = loc.anchor_search_rect(rect_override)
                print(f"搜索矩形 ({rx},{ry}) {rw}x{rh} 内未发现倒计时标签/宝箱"
                      f"（可 --rect 调整范围或重新 pick）")
            for it in items:
                coords = build_coords(it["center"], get_window_rect(loc.hwnd), scale)
                results.append({"slot": it["slot"], "probe": it, "coords": coords})
        else:
            slot_ids = sorted(loc.cfg.get("offset", {}).get("slots", {}).keys()) if args.slot == "all" else [str(args.slot)]
            for s in slot_ids:
                if s not in loc.cfg.get("offset", {}).get("slots", {}):
                    print(f"错误：配置 {args.config} 中没有槽位 {s}", file=sys.stderr)
                    return 1

            if args.wait_chest:
                print(f"等待槽位 {slot_ids} 倒计时结束变宝箱（超时 {args.timeout:.0f}s）…")
                loc.wait_for_chest(slot_ids, timeout=args.timeout, poll=args.poll)

            allp = loc.probe_slots() if args.verify else {}
            for s in slot_ids:
                probe = allp.get(s)
                # 微调后以校正中心为准重算坐标
                if probe and probe["adjusted"]:
                    win_rect = get_window_rect(loc.hwnd)
                    coords = build_coords(probe["center"], win_rect, scale)
                else:
                    coords = loc.slot_coords(s)
                if probe is None:
                    probe = {"state": "present", "fill_rb": "-", "brown_frac": "-",
                             "dark_frac": "-", "adjusted": False}
                results.append({"slot": s, "probe": probe, "coords": coords})

        for r in results:
            print(f"\n== 槽位 {r['slot']} ==")
            for line in fmt_slot(r["probe"], r["coords"], scale, note):
                print(line)

        # 锚点/漂移校验
        if mode == "pick":
            d = loc.anchor_pet_sig_dist()
            if d is not None:
                flag = "正常" if d <= 45 else "⚠ 偏大：桌宠可能已拖动，建议重新 pick"
                print(f"\n锚点(桌宠)签名距离: {d} → {flag}")
        else:
            tag = loc.cfg.get("offset", {}).get("pet_tag")
            if tag and args.verify:
                off = tag["center_offset_br"]
                win_rect = get_window_rect(loc.hwnd)
                cx, cy = win_rect[2] + off[0], win_rect[3] + off[1]
                sz = tag["size"]
                w2, h2 = sz[0] + 24, sz[1] + 24
                rgb, ww, hh = grab_rgb(cx - w2 // 2, cy - h2 // 2, w2, h2)
                white = sum(1 for i in range(ww * hh) if is_white(rgb[i * 3], rgb[i * 3 + 1], rgb[i * 3 + 2]))
                frac = white / float(ww * hh)
                ok = frac > 0.10
                print(f"\n锚点(桌宠名牌)校验: 白色占比 {frac:.2f} → {'正常' if ok else '⚠ 偏移可能已变化，建议重新标定'}")
    except KeyboardInterrupt:
        print("\n已中断")
        return 130
    except TimeoutError as exc:
        print(f"\n{exc}")
        return 2

    if args.json:
        out = {
            "window": {"rect": list(info_w["rect"]), "dpi_scale": scale, "hwnd": info_w["hwnd"]},
            "mode": mode,
            "slots": [
                {"slot": r["slot"], "state": r["probe"]["state"] if r["probe"] else None, **r["coords"]}
                for r in results
            ],
        }
        if mode == "pick":
            a = loc.cfg["pick"]
            out["pick"] = {"center_phys": list(a["center_phys"]),
                           "search_rect": list(a["search_rect"])}
        print("\nJSON:")
        print(json.dumps(out, ensure_ascii=False, indent=2))

    if args.move and results:
        c = results[0]["coords"]["screen_phys"]
        user32.SetCursorPos(int(c[0]), int(c[1]))
        print(f"\n鼠标已移到槽位 {results[0]['slot']} 定位点（物理 {tuple(c)}）——可打开截图验证换算。")
    return 0


# ---------------- 子命令：capture（开发抓图） ----------------

def cmd_capture(args):
    set_dpi_awareness()
    parts = [int(v) for v in args.rect.split(",")]
    if len(parts) != 4:
        print("错误：--rect 格式为 x,y,w,h", file=sys.stderr)
        return 1
    x, y, w, h = parts
    if args.from_br:
        hwnd, _t = find_main_window(args.process)
        _l, _t2, wr, wb = get_window_rect(hwnd)
        x, y = wr + x, wb + y  # 负偏移从窗口右下角起算
    rgb, w, h = grab_rgb(x, y, w, h)
    out = args.out or os.path.join(SCRIPT_DIR, "capture.bmp")
    save_bmp(out, rgb, w, h)
    print(f"已保存: {out}（物理像素 ({x},{y}) 大小 {w}x{h}）")
    return 0


# ---------------- 入口 ----------------

def main():
    parser = argparse.ArgumentParser(
        description="WuwaTappo 倒计时标签/宝箱 桌面绝对坐标定位器（纯 ctypes，零依赖）\n"
                    "\n"
                    "两套定位算法（用 locate/status/watcher 的 --mode 参数选用）：\n"
                    "  pick   拾取识别 —— 运行期在锚点搜索矩形内做气泡检测定位；\n"
                    "         标定命令 = pick（两击拾取）；适用：桌宠可拖到屏幕任意位置。\n"
                    "  offset 偏移计算 —— 标定的固定偏移 + 实时窗口矩形换算，不做检测；\n"
                    "         标定命令 = calibrate（自动测偏移）；适用：桌宠固定停在右下角。\n"
                    "  auto（默认）：配置里有 pick 锚点用 pick，否则用 offset。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="标定示例（二选一，与 --mode 对应）：\n"
               "  python wuwatappo_locate.py pick        # 拾取识别标定：两击拾取（桌宠可拖动）\n"
               "  python wuwatappo_locate.py calibrate   # 偏移计算标定：自动测右下角固定偏移\n"
               "运行示例：\n"
               "  python wuwatappo_locate.py locate                 # 输出各坐标系坐标\n"
               "  python wuwatappo_locate.py locate --slot 1 --wait-chest",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser(
        "calibrate",
        help="标定偏移计算（--mode offset）：自动测右下角槽位固定偏移",
        description="偏移计算算法（--mode offset）的标定：截取窗口右下区域自动检测\n"
                    "倒计时/宝箱槽位，测出相对窗口右下角的固定偏移与状态签名，\n"
                    "写入配置的 offset 节（pick 节不受影响）。\n"
                    "适用：桌宠固定停在屏幕右下角标定位置。\n"
                    "桌宠会被拖动 → 请改用 pick 子命令（拾取识别标定）。",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", default=DEFAULT_CONFIG, help=f"配置文件路径（默认 {DEFAULT_CONFIG}）")
    p.add_argument("--process", default="WuwaTappo.exe", help="目标进程名")
    p.add_argument("--region-w", type=int, default=340, help="标定截取区域宽（物理像素）")
    p.add_argument("--region-h", type=int, default=340, help="标定截取区域高（物理像素）")
    p.add_argument("--min-area", type=int, default=250, help="气泡色块最小面积")
    p.add_argument("--mark-countdown", action="store_true",
                   help="把当前签名存为'倒计时'签名（在倒计时标签可见时运行）")
    p.add_argument("--debug", action="store_true", help="输出调试图 BMP（红框=检测目标）")
    p.set_defaults(func=cmd_calibrate)

    p = sub.add_parser(
        "pick",
        help="标定拾取识别（--mode pick）：两击拾取桌宠中心+标签确定搜索矩形",
        description="拾取识别算法（--mode pick）的标定：两击拾取——\n"
                    "  ① 单击桌宠本体中心 → 锚点（必做）；\n"
                    "  ② 单击一个可见标签/宝箱中心 → 实测偏移、钉死搜索矩形\n"
                    "     （推荐；看不到标签可按 ENTER 跳过）。\n"
                    "拾取的单击会被吞掉：不会拖动桌宠、不会点开宝箱。\n"
                    "写入配置的 pick 节（offset 节不受影响）。\n"
                    "适用：桌宠可被拖到屏幕任意位置，拖动后重跑本命令即可。\n"
                    "桌宠固定停在右下角 → 也可用 calibrate 子命令（偏移计算标定）。",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", default=DEFAULT_CONFIG, help=f"配置文件路径（默认 {DEFAULT_CONFIG}）")
    p.add_argument("--process", default="WuwaTappo.exe", help="目标进程名")
    p.add_argument("--pick-by", choices=["click", "key"], default="click",
                   help="拾取方式：click=钩子吞点击（推荐）/ key=悬停按键")
    p.add_argument("--pick-key", default="f8",
                   help="--pick-by key 时的按键（f8/f9/f10/space/enter， 默认 f8）")
    p.add_argument("--rect", default=None,
                   help="手动指定搜索矩形 dx,dy,w,h（相对拾取点；默认自动测定）")
    p.add_argument("--explore", type=int, default=260,
                   help="拾取后自动探查半径（默认 260 → 520x520）")
    p.add_argument("--timeout", type=float, default=None,
                   help="拾取等待超时秒数（默认一直等待，Ctrl+C 中止）")
    p.add_argument("--debug", action="store_true", help="输出调试图 BMP（红框=检测目标）")
    p.set_defaults(func=cmd_pick)

    p = sub.add_parser("status", help="状态识别（--mode 选算法）：倒计时/宝箱 + 建议动作")
    p.add_argument("--config", default=DEFAULT_CONFIG, help=f"配置文件路径（默认 {DEFAULT_CONFIG}）")
    p.add_argument("--process", default="WuwaTappo.exe", help="目标进程名")
    p.add_argument("--mode", choices=MODE_CHOICES, default="auto",
                   help="定位算法：pick=拾取识别（锚点矩形内检测，桌宠可拖动）｜"
                        "offset=偏移计算（标定偏移+窗口矩形换算）｜"
                        "auto=有锚点用 pick 否则 offset（默认）")
    p.add_argument("--rect", default=None,
                   help="搜索矩形 dx,dy,w,h（相对锚点，覆盖配置值；仅 pick 模式生效）")
    p.add_argument("--json", action="store_true", help="附带 JSON 输出")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("locate", help="运行定位（--mode 选算法）：输出各坐标系坐标")
    p.add_argument("--config", default=DEFAULT_CONFIG, help=f"配置文件路径（默认 {DEFAULT_CONFIG}）")
    p.add_argument("--process", default="WuwaTappo.exe", help="目标进程名")
    p.add_argument("--mode", choices=MODE_CHOICES, default="auto",
                   help="定位算法：pick=拾取识别（锚点矩形内检测，桌宠可拖动）｜"
                        "offset=偏移计算（标定偏移+窗口矩形换算）｜"
                        "auto=有锚点用 pick 否则 offset（默认）")
    p.add_argument("--slot", default="all", help="槽位号 1/2 或 all（默认 all）")
    p.add_argument("--rect", default=None,
                   help="搜索矩形 dx,dy,w,h（相对锚点，覆盖配置值；仅 pick 模式生效）")
    p.add_argument("--wait-chest", action="store_true", help="等待倒计时结束变宝箱后再定位")
    p.add_argument("--timeout", type=float, default=300.0, help="等待超时秒数（默认 300）")
    p.add_argument("--poll", type=float, default=0.3, help="等待轮询间隔秒数（默认 0.3）")
    p.add_argument("--verify", action="store_true", default=True,
                   help="局部像素兜底校验/微调（默认开；仅 offset 模式生效，pick 模式始终检测）")
    p.add_argument("--no-verify", dest="verify", action="store_false",
                   help="关闭像素兜底（仅 offset 模式生效）")
    p.add_argument("--json", action="store_true", help="附带 JSON 输出")
    p.add_argument("--move", action="store_true", help="把鼠标移到第一个定位点（验证换算）")
    p.set_defaults(func=cmd_locate)

    p = sub.add_parser("capture", help="开发抓图：截取屏幕区域存 BMP")
    p.add_argument("--rect", required=True, help="x,y,w,h（物理像素）")
    p.add_argument("--from-br", action="store_true", help="坐标为相对窗口右下角的偏移（负值）")
    p.add_argument("--out", default=None, help="输出 BMP 路径")
    p.add_argument("--process", default="WuwaTappo.exe", help="目标进程名")
    p.set_defaults(func=cmd_capture)

    args = parser.parse_args()
    try:
        sys.exit(args.func(args))
    except TimeoutError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        sys.exit(2)
    except (LookupError, OSError, KeyError, ValueError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
