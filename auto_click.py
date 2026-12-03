#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
auto_click.py —— Windows 键盘连点器（命令行版）

按约 50ms ± 10ms 的随机节拍，向系统全局发送键盘按键（默认 F13）。
不绑定目标窗口：焦点在哪里，按键就发到哪里。

为什么默认 F13：F13–F24 是 Windows 标准虚拟键，但系统、桌面软件、
输入法几乎零绑定 —— 即使焦点在浏览器/编辑器上，连点也毫无副作用。
如需在某个程序里生效，把该程序内的动作绑定到 F13 即可。

用法示例：
    python auto_click.py                  # 连点 F13 共 1000 次
    python auto_click.py -n 200           # 连点 200 次
    python auto_click.py -k F14 -n 500    # 连点 F14 共 500 次
    python auto_click.py -k 0x7C -n 100   # 直接给 VK 码
    python auto_click.py -i 50 -j 10      # 平均 50ms，抖动 ±10ms

停止：Ctrl+C（随时中断，打印摘要）。
"""

import argparse
import ctypes
import random
import sys
import time
from ctypes import wintypes

if sys.platform != "win32":
    raise SystemExit("本程序仅支持 Windows（依赖 Win32 SendInput）。")

# 输出统一为 UTF-8：Windows 中文环境（cp936）下管道/重定向输出会乱码
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

# ---------------- Win32 常量与结构 ----------------

INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
MAPVK_VK_TO_VSC = 0
EXTRA_MARKER = 0xAC1C0C4D  # dwExtraInfo 标记：识别本程序注入的事件

ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class INPUT_UNION(ctypes.Union):
    # 必须包含最大的成员（MOUSEINPUT），保证 sizeof(INPUT) == 40 (x64) / 28 (x86)，
    # 否则 SendInput 会因 cbSize 不符而失败。
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [
        ("type", wintypes.DWORD),
        ("u", INPUT_UNION),
    ]


user32 = ctypes.WinDLL("user32", use_last_error=True)
user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT
user32.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
user32.MapVirtualKeyW.restype = wintypes.UINT


# ---------------- 按键解析 ----------------

def build_vk_table():
    table = {
        "PAUSE": 0x13,
        "SCROLLLOCK": 0x91,
        "PRINTSCREEN": 0x2C,
        "SNAPSHOT": 0x2C,
        "NUMLOCK": 0x90,
        "MULTIPLY": 0x6A,
        "ADD": 0x6B,
        "SUBTRACT": 0x6D,
        "DECIMAL": 0x6E,
        "DIVIDE": 0x6F,
    }
    for n in range(1, 25):          # F1–F24：F(n) = 0x6F + n（F13 = 0x7C）
        table[f"F{n}"] = 0x6F + n
    for n in range(0, 10):          # 小键盘 0–9
        table[f"NUMPAD{n}"] = 0x60 + n
    for ch in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        table[ch] = ord(ch)
    for ch in "0123456789":
        table[ch] = ord(ch)
    return table


VK_TABLE = build_vk_table()

# 会被系统 / 常用软件 / 输入法响应的按键（打字、快捷键、状态切换）。
NOISY_VK_RANGES = [
    (0x08, 0x0D),   # Backspace / Tab / Enter
    (0x1B, 0x1B),   # Esc
    (0x20, 0x2E),   # 空格、方向键、Home/End/PgUp/PgDn、PrintScreen、Insert、Delete
    (0x30, 0x39),   # 数字
    (0x41, 0x5A),   # 字母
    (0x5B, 0x5C),   # Win
    (0x70, 0x7B),   # F1–F12（IDE/浏览器/游戏大量占用）
    (0x90, 0x91),   # NumLock / ScrollLock（切换键盘状态）
    (0xA6, 0xB3),   # 浏览器 / 多媒体键
    (0xAE, 0xAF),   # 音量
]


def is_noisy_vk(vk):
    return any(lo <= vk <= hi for lo, hi in NOISY_VK_RANGES)


def parse_key(text):
    """把按键名（F13 / Pause / A / NumPad5）或 VK 码（0x7C / 124）解析为 VK 码。"""
    s = text.strip().upper()
    if s.startswith("VK_"):
        s = s[3:]
    if s in VK_TABLE:
        return VK_TABLE[s]
    try:
        vk = int(s, 0)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"无法识别的按键：{text!r}。可用：F13–F24、Pause、ScrollLock、NumPad0–9、"
            f"字母/数字，或 VK 码（如 0x7C）"
        )
    if not 1 <= vk <= 254:
        raise argparse.ArgumentTypeError(f"VK 码超出范围 1–254：{vk}")
    return vk


# ---------------- 按键注入 ----------------

def build_key_event(vk, up):
    event = INPUT()
    event.type = INPUT_KEYBOARD
    event.ki = KEYBDINPUT(
        wVk=vk,
        wScan=user32.MapVirtualKeyW(vk, MAPVK_VK_TO_VSC),
        dwFlags=KEYEVENTF_KEYUP if up else 0,
        time=0,
        dwExtraInfo=EXTRA_MARKER,
    )
    return event


def send_key(vk, up):
    event = build_key_event(vk, up)
    sent = user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(INPUT))
    if sent != 1:
        err = ctypes.get_last_error()
        raise OSError(err, f"SendInput 失败（错误码 {err}）")


def press_key(vk, hold_s):
    """一次完整触发：按下 → 保持 hold_s 秒 → 抬起。"""
    send_key(vk, up=False)
    if hold_s > 0:
        time.sleep(hold_s)
    send_key(vk, up=True)


# ---------------- 主流程 ----------------

def run(args):
    vk = args.key
    total = args.count
    lo_ms = args.interval - args.jitter
    hi_ms = args.interval + args.jitter
    hold_s = args.hold / 1000.0

    # 保持时长必须小于最小节拍，否则节拍会被拉长
    max_hold_ms = max(0.0, lo_ms - 5.0)
    if args.hold > max_hold_ms:
        hold_s = max_hold_ms / 1000.0
        print(f"提示：按住时长调整为 {max_hold_ms:.0f}ms（须小于最小节拍 {lo_ms:.0f}ms）")

    rng = random.Random(args.seed) if args.seed is not None else random.Random()

    print(f"键盘连点器启动：键=VK 0x{vk:02X}，次数={total}，"
          f"节拍={args.interval}±{args.jitter}ms，按住={hold_s * 1000:.0f}ms")
    if is_noisy_vk(vk):
        print(f"⚠ 警告：VK 0x{vk:02X} 可能被系统或常用软件响应（打字/快捷键/状态切换），"
              f"连点可能干扰正常使用。推荐输出键：F13–F24。")
    print("按 Ctrl+C 随时停止。\n")

    # timeBeginPeriod(1)：把系统时钟粒度提到 1ms，让 sleep 更接近设定节拍
    timer_period = False
    try:
        winmm = ctypes.WinDLL("winmm", use_last_error=True)
        winmm.timeBeginPeriod(1)
        timer_period = True
    except Exception:
        pass

    done = 0
    interrupted = False
    started = time.perf_counter()
    next_t = started
    last_draw = 0.0

    try:
        while done < total:
            press_key(vk, hold_s)
            done += 1

            # 绝对时刻调度：按随机节拍累加目标时刻，落后了也不追赶（避免突发连发）
            period_s = rng.uniform(lo_ms, hi_ms) / 1000.0
            next_t += period_s
            delay = next_t - time.perf_counter()
            if delay > 0:
                time.sleep(delay)
            else:
                next_t = time.perf_counter()

            if not args.quiet:
                now = time.perf_counter()
                if now - last_draw >= 0.2:
                    last_draw = now
                    print(f"\r  已触发 {done}/{total} 次（Ctrl+C 停止）", end="", flush=True)
    except KeyboardInterrupt:
        interrupted = True
    except OSError as exc:
        print(f"\n注入失败，已停止：{exc}")
        return 1
    finally:
        if timer_period:
            try:
                winmm.timeEndPeriod(1)
            except Exception:
                pass

    elapsed = time.perf_counter() - started
    if not args.quiet:
        print("\r" + " " * 60 + "\r", end="")

    avg = (elapsed / done * 1000.0) if done else 0.0
    if interrupted:
        print(f"已中断：触发 {done}/{total} 次，用时 {elapsed:.2f}s，平均节拍 {avg:.1f}ms")
        return 130
    print(f"完成：触发 {done}/{total} 次，用时 {elapsed:.2f}s，平均节拍 {avg:.1f}ms"
          f"（目标 {args.interval}±{args.jitter}ms）")
    return 0


def main():
    parser = argparse.ArgumentParser(
        description="Windows 键盘连点器：按 50ms±10ms 的随机节拍全局发送按键（默认 F13）。",
        epilog="示例：python auto_click.py -n 200 -k F14    停止：Ctrl+C",
    )
    parser.add_argument("-n", "--count", type=int, default=1000, metavar="N",
                        help="触发总次数（默认 1000）")
    parser.add_argument("-k", "--key", type=parse_key, default="F13", metavar="KEY",
                        help="按键名或 VK 码（默认 F13）。如 F14 / Pause / 0x7C")
    parser.add_argument("-i", "--interval", type=float, default=50.0, metavar="MS",
                        help="平均触发间隔，毫秒（默认 50）")
    parser.add_argument("-j", "--jitter", type=float, default=10.0, metavar="MS",
                        help="间隔随机抖动 ±毫秒（默认 10）")
    parser.add_argument("--hold", type=float, default=10.0, metavar="MS",
                        help="每次按键按住时长，毫秒（默认 10）")
    parser.add_argument("--seed", type=int, default=None, metavar="N",
                        help="随机种子（可复现的节拍序列）")
    parser.add_argument("-q", "--quiet", action="store_true",
                        help="不显示运行进度")
    args = parser.parse_args()

    if args.count < 1:
        parser.error("--count 必须 >= 1")
    if args.jitter < 0:
        parser.error("--jitter 不能为负")
    if args.interval - args.jitter <= 0:
        parser.error("平均间隔必须大于抖动（interval - jitter > 0）")
    if args.hold < 0:
        parser.error("--hold 不能为负")

    sys.exit(run(args))


if __name__ == "__main__":
    main()
