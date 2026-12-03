#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
wuwatappo_watcher.py —— WuwaTappo 桌宠自动开宝箱（低频巡检版）

本脚本按"每 1 分钟 ± 随机 10s"的节奏
周期巡检，动作策略注重**不打扰用户当前工作**：

机制（与游戏设定一致）：
  1. 统计全局按键点击数（桌宠下方名牌显示）；
  2. 每 1000 次按键产生一次开宝箱机会；
  3. 宝箱 CD 30 分钟（从开箱时刻起算）：CD 未到 → 显示倒计时标签；
     CD 到 → 显示宝箱（二者中心坐标一致，即同一槽位）；
  4. 倒计时标签/宝箱最多同时 2 个，各自独立计时。

每轮巡检逻辑：
  A. 任一槽位出现宝箱 → 触发一次模拟鼠标点击开箱；
  B. 可见（倒计时标签 + 宝箱）不足 2 个 → **复检 6 次（每次间隔 5s）防误检**，
     6 次全部确认不足才触发 auto_click.py 连点 1000 次按键补机会；
     中途任一次复检恢复到 2 个即取消本轮连点；
  C. 否则（2 个都在倒计时）→ 等待下一轮。
  A、B 可在同轮先后触发（开箱把"宝箱→倒计时"，不改变可见计数）。

防打扰设计：
  * 点击默认 auto 模式 = webview 消息点击：给目标窗口的 webview 子窗口
    （Chrome_WidgetWin_1）投递 WM_MOUSEMOVE/WM_LBUTTONDOWN/UP——**完全不移动鼠标**，
    实测可正常开宝箱（顶层 Tauri 窗口是点击穿透的，且会忽略注入式真实点击，
    因此 SendInput 反而无效，这正是实测结论）；
  * send 模式（真实鼠标点击，保留作通用兜底）点击前做"安全窗口"检查：
    鼠标左键正被按住（拖拽/点击中）或光标正在快速移动时**推迟开箱到下一轮**
    （宝箱不会消失，晚开无损失），点击后把光标精确还原；
  * 连点默认 F13（系统基本无绑定，不会打进你正在输入的窗口）。

定位：与 wuwatappo_locate.py **完全同一套算法**（--mode 参数区分，两套并存）：
     pick=拾取识别（pick 锚点 + 矩形内气泡检测，桌宠可拖到任意位置）；
     offset=偏移计算（calibrate 标定偏移 + 实时窗口矩形换算）；
     auto=自动选择（默认：有锚点用 pick 否则 offset）。两边检测结果一致。
     运行期只读局部像素做状态判别与兜底微调，不做全屏图像识别。

用法：
    python wuwatappo_watcher.py                  # 启动巡检（Ctrl+C 停止）
    python wuwatappo_watcher.py --dry-run        # 只观察打印，不点击、不连点
    python wuwatappo_watcher.py --once           # 只跑一轮（观察+动作）就退出
    python wuwatappo_watcher.py --click-method send    # 强制真实鼠标点击（会短暂移动鼠标）

退出码：0 正常结束 ｜ 130 Ctrl+C ｜ 1 环境错误（无窗口/无配置）。
"""

import argparse
import ctypes
import os
import random
import subprocess
import sys
import time
from ctypes import wintypes

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import wuwatappo_locate as cl  # noqa: E402

if sys.platform != "win32":
    raise SystemExit("本程序仅支持 Windows。")

for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
AUTO_CLICK = os.path.join(SCRIPT_DIR, "auto_click.py")

VK_LBUTTON = 0x01
cl.user32.GetAsyncKeyState.argtypes = [wintypes.INT]
cl.user32.GetAsyncKeyState.restype = wintypes.SHORT

# 安全窗口检查参数
MOUSE_SAMPLE_S = 0.20     # 光标移动采样时长
MOUSE_MOVE_PX = 15        # 采样期间移动超过该像素数视为"正在动鼠标"
CLICK_DEDUPE_PX = 20      # 同一气泡（中心距 <20px）只点一次


def cursor_pos():
    pt = wintypes.POINT()
    cl.user32.GetCursorPos(ctypes.byref(pt))
    return pt.x, pt.y


def mouse_busy_reason():
    """安全窗口检查：返回忙碌原因字符串，空闲返回 None。"""
    if cl.user32.GetAsyncKeyState(VK_LBUTTON) & 0x8000:
        return "鼠标左键正被按住（可能在拖拽/点击中）"
    x0, y0 = cursor_pos()
    time.sleep(MOUSE_SAMPLE_S)
    x1, y1 = cursor_pos()
    if (x1 - x0) ** 2 + (y1 - y0) ** 2 > MOUSE_MOVE_PX ** 2:
        return "光标正在快速移动"
    return None


class ChestWatcher:
    """低频巡检式自动开宝箱。"""

    def __init__(self, args):
        cl.set_dpi_awareness()  # 必须：坐标统一为物理像素（否则点击会偏移）
        self.args = args
        self.loc = cl.ChestLocator(args.config, args.process)
        self.mode = cl.resolve_mode(args, self.loc)  # pick / offset（与 locate 一致）
        if self.mode == "pick" and not self.loc.cfg.get("pick"):
            raise KeyError("配置中没有锚点（请先运行：python wuwatappo_locate.py pick）")
        self.rect_override = None
        if args.rect:
            if self.mode == "pick":
                self.rect_override = cl.parse_rect(args.rect)
            else:
                print("注意：--rect 仅 pick 模式生效，本次已忽略")
        if self.mode == "pick" and not args.band_scan:
            print("注意：--no-band-scan 仅 offset 模式生效，本次已忽略")
        self.click_mode = args.click_method  # auto / post / send
        self.rounds = 0
        self.opened = 0        # 累计开箱数
        self.click_rounds = 0  # 累计连点轮数
        self.deferred = 0      # 因鼠标忙碌推迟的开箱次数

    # ---- 状态观察 ----
    def observe(self):
        """返回 (slots, band)：气泡探测结果（唯一配对）+ 标签带兜底扫描结果。

        锚点模式：slots=锚点搜索矩形内的检测结果（与 locate 同一逻辑
        probe_anchor），矩形内检测本身就是兜底扫描，故 band 为空。
        """
        if self.mode == "pick":
            return self.loc.probe_anchor(self.rect_override), []
        allp = self.loc.probe_slots()
        slots = [allp[k] for k in sorted(allp)]
        band = self.loc.scan_band() if self.args.band_scan else []
        return slots, band

    @staticmethod
    def summarize(slots, band):
        """以标签带扫描为准统计可见数（更可靠），槽位探测用于精确坐标。"""
        if band:
            n_chest = sum(1 for b in band if b["state"] == "chest")
            n_cd = sum(1 for b in band if b["state"] == "countdown")
        else:
            n_chest = sum(1 for s in slots if s["state"] == "chest")
            n_cd = sum(1 for s in slots if s["state"] == "countdown")
        return n_chest, n_cd

    @staticmethod
    def collect_targets(slots, band):
        """收集本轮要开的宝箱目标（槽位探测优先，标签带兜底），并去重。"""
        targets = [{"center": s["center"], "slot": s["slot"]}
                   for s in slots if s["state"] == "chest"]
        if not targets and band:
            targets = [{"center": b["center"], "slot": "band"}
                       for b in band if b["state"] == "chest"]
        deduped = []
        for t in targets:
            cx, cy = t["center"]
            if any((cx - px) ** 2 + (cy - py) ** 2 <= CLICK_DEDUPE_PX ** 2
                   for px, py in (d["center"] for d in deduped)):
                continue
            deduped.append(t)
        return deduped

    def chest_still_there(self, center, radius=25):
        """点击后复查：指定中心附近是否仍有宝箱（用于验证点击是否生效）。"""
        slots, band = self.observe()
        pts = [s["center"] for s in slots if s["state"] == "chest"]
        pts += [b["center"] for b in band if b["state"] == "chest"]
        cx, cy = center
        return any((cx - px) ** 2 + (cy - py) ** 2 <= radius ** 2 for px, py in pts)

    # ---- 动作 ----
    def open_chest(self, target):
        """开一个宝箱。返回 True=已开掉，False=失败或推迟。"""
        cx, cy = target["center"]
        args = self.args
        if args.dry_run:
            print(f"  [dry-run] 将点击宝箱 @ 物理({cx},{cy})（模式 {self.click_mode}）")
            return True

        def do_click(method):
            print(f"  → 点击宝箱 @ 物理({cx},{cy})（{method}）")
            cl.click_phys(cx, cy, hwnd=self.loc.hwnd, method=method,
                          restore=not args.keep_cursor)
            time.sleep(args.settle)  # 等界面更新为倒计时
            return not self.chest_still_there((cx, cy))

        mode = self.click_mode
        if mode == "auto":
            # webview 消息点击：完全不移动鼠标，零干扰（实测有效）
            try:
                if do_click("webview"):
                    self.click_mode = "webview"  # 实测有效，缓存
                    self.opened += 1
                    return True
                print("  ↳ webview 点击后宝箱仍在，留待下一轮重试")
            except OSError as exc:
                print(f"  ↳ webview 点击失败: {exc}")
            return False

        if mode == "send":
            # send 会移动光标 → 安全窗口检查，忙碌则推迟到下一轮
            reason = mouse_busy_reason()
            if reason:
                self.deferred += 1
                print(f"  ⏸ 推迟开箱（{reason}），留待下一轮（宝箱不会消失）")
                return False
            try:
                ok = do_click("send")
            except OSError as exc:
                print(f"  ✗ 点击失败: {exc}")
                return False
            if ok:
                self.click_mode = "send"  # 缓存有效方式
                self.opened += 1
                return True
            print("  ✗ 点击后宝箱仍在（可能被遮挡或状态误判）")
            return False

        # mode == "webview"（用户强制指定）或 "post"（通用兜底）
        try:
            if do_click(mode):
                self.opened += 1
                return True
            print(f"  ✗ {mode} 点击后宝箱仍在，留待下一轮重试"
                  f"（若持续无效可试 --click-method send）")
        except OSError as exc:
            print(f"  ✗ {mode} 点击失败: {exc}")
        return False

    def trigger_clicks(self):
        """触发 auto_click.py 连点 N 次按键，补出新的开箱机会。"""
        args = self.args
        if args.dry_run:
            print(f"  [dry-run] 将触发 auto_click.py 连点 {args.clicks} 次"
                  f"（{args.click_key}）")
            return True
        if not os.path.exists(AUTO_CLICK):
            print(f"  ✗ 未找到 {AUTO_CLICK}")
            return False
        self.click_rounds += 1
        est = args.clicks * 0.05
        print(f"  → 触发连点: auto_click.py -n {args.clicks} -k {args.click_key}"
              f"（约需 {est:.0f}s）")
        cmd = [sys.executable, AUTO_CLICK, "-n", str(args.clicks),
               "-k", args.click_key, "-q"]
        try:
            ret = subprocess.run(cmd, cwd=SCRIPT_DIR, timeout=est + 60)
        except subprocess.TimeoutExpired:
            print("  ✗ 连点超时")
            return False
        if ret.returncode != 0:
            print(f"  ✗ 连点进程退出码 {ret.returncode}")
            return False
        time.sleep(args.settle)  # 等新倒计时标签出现
        return True

    # ---- 主循环 ----
    def confirm_deficit(self):
        """误检防护：初始检测不足后复检 N 次（每次间隔 M 秒），全部不足才确认。

        复检期间任一次发现可见数恢复到 target（状态自然变化或初始误检）
        即取消本轮连点。复检异常（窗口丢失等）按"未确认"处理，宁可不连点。
        """
        args = self.args
        for i in range(1, args.confirm + 1):
            time.sleep(args.confirm_interval)
            try:
                slots, band = self.observe()
                n_chest, n_cd = self.summarize(slots, band)
            except (OSError, LookupError, KeyError, ValueError) as exc:
                print(f"  复检 {i}/{args.confirm} 异常（{exc}），视为未确认，取消连点")
                return False
            n_vis = n_chest + n_cd
            ts = time.strftime("%H:%M:%S")
            print(f"[{ts}] 复检 {i}/{args.confirm}：宝箱 {n_chest} ｜ 倒计时 {n_cd} ｜ "
                  f"可见 {n_vis}/{args.target}")
            if n_vis >= args.target:
                print(f"  复检发现可见 {n_vis} ≥ {args.target}"
                      f"（误检或状态已变化），取消本轮连点")
                return False
        return True

    def next_delay(self):
        """本轮到下一轮的休眠秒数：interval ± 随机 jitter。"""
        d = self.args.interval + random.uniform(-self.args.jitter, self.args.jitter)
        return max(1.0, d)

    def one_round(self):
        """执行一轮巡检：观察 → 开宝箱 → 不足则复检确认后连点补机会。"""
        args = self.args
        self.rounds += 1
        slots, band = self.observe()
        n_chest, n_cd = self.summarize(slots, band)
        n_visible = n_chest + n_cd
        ts = time.strftime("%H:%M:%S")
        print(f"[{ts}] 第 {self.rounds} 轮：宝箱 {n_chest} ｜ 倒计时 {n_cd} ｜ "
              f"可见 {n_visible}/{args.target}"
              f"  （累计开箱 {self.opened}，连点轮 {self.click_rounds}，"
              f"推迟 {self.deferred}）")

        # 锚点漂移检查：桌宠被拖走后矩形检测会"盲检"，避免误触发连点
        blind = False
        if self.mode == "pick":
            d = self.loc.anchor_pet_sig_dist()
            if d is not None and d > 45:
                blind = True
                print(f"  ⚠ 锚点签名距离 {d:.1f}（>45）：桌宠可能已拖动，"
                      f"请重新运行 pick；本轮跳过连点补机会")

        # A. 有宝箱 → 逐个开箱
        for t in self.collect_targets(slots, band):
            self.open_chest(t)

        # B. 可见不足 2 个 → 复检确认后连点补机会（开箱不改变可见计数，故与 A 不冲突）
        if n_visible < args.target:
            if blind:
                print("  （锚点漂移，跳过复检与连点，防止盲连点）")
                return
            need = args.target - n_visible
            print(f"  可见 {n_visible} < {args.target}，复检 {args.confirm} 次"
                  f"（每次 {args.confirm_interval:.0f}s）防误检……")
            if self.confirm_deficit():
                print(f"  {args.confirm} 次复检均确认不足，补 {need} 个开箱机会")
                self.trigger_clicks()
            else:
                print("  本轮不连点，等待下一轮巡检")
        elif n_chest == 0:
            print("  状态满足（2 个标签都在倒计时），本轮无动作")

    def run(self):
        args = self.args
        w = self.loc.window_info()
        wl, wt, wr, wb = w["rect"]
        print(f"自动开宝箱巡检启动：窗口 hwnd={w['hwnd']} ({wl},{wt})-({wr},{wb})"
              f"  DPI={w['dpi_scale']}  定位={self.mode}"
              f"  模式={'dry-run' if args.dry_run else '正式'}")
        print(f"节奏 {args.interval:.0f}s ± {args.jitter:.0f}s 随机 ｜ "
              f"不足复检 {args.confirm} 次×{args.confirm_interval:.0f}s ｜ "
              f"点击方式 {args.click_method} ｜ 连点 {args.clicks} 次/{args.click_key} ｜ "
              f"Ctrl+C 停止\n")

        while True:
            try:
                self.one_round()
            except (OSError, LookupError, KeyError, ValueError) as exc:
                # 窗口可能关闭/重建：尝试重找，失败则本轮跳过
                print(f"  ⚠ 本轮异常: {exc}")
                try:
                    self.loc = cl.ChestLocator(args.config, args.process)
                    print("  ↳ 已重新定位窗口，继续")
                except (LookupError, OSError) as exc2:
                    print(f"  ↳ 重新定位失败: {exc2}，下轮再试")

            if args.once:
                print("  一轮完成，退出（--once）")
                return 0
            delay = self.next_delay()
            ts = time.strftime("%H:%M:%S")
            print(f"[{ts}] 休眠 {delay:.1f}s 后进入下一轮\n")
            time.sleep(delay)


def main():
    cl.set_dpi_awareness()  # 必须在任何窗口/截屏调用之前
    p = argparse.ArgumentParser(
        description="WuwaTappo 桌宠自动开宝箱（每 %d±%ds 巡检）：见宝箱点击开箱，"
                    "不足 2 个标签/宝箱时触发 auto_click.py 连点补机会" % (60, 10)
                    + "\n\n定位算法与 wuwatappo_locate.py 同套（--mode 选用，先做对应标定）：\n"
                      "  pick   拾取识别 —— 标定用 pick（两击拾取）；桌宠可拖到任意位置。\n"
                      "  offset 偏移计算 —— 标定用 calibrate（测右下角固定偏移）；桌宠固定右下角。\n"
                      "  auto（默认）：配置里有 pick 锚点用 pick，否则用 offset。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="示例：\n"
               "  python wuwatappo_watcher.py --dry-run   # 只观察一轮（不动作）\n"
               "  python wuwatappo_watcher.py             # 正式运行",
    )
    p.add_argument("--config", default=cl.DEFAULT_CONFIG, help="标定配置路径")
    p.add_argument("--process", default="WuwaTappo.exe", help="目标进程名")
    p.add_argument("--mode", choices=cl.MODE_CHOICES, default="auto",
                   help="定位算法：pick=拾取识别（锚点矩形内检测）｜"
                        "offset=偏移计算（标定偏移换算）｜auto=有锚点用 pick 否则 offset"
                        "（与 locate 一致）")
    p.add_argument("--rect", default=None,
                   help="搜索矩形 dx,dy,w,h（相对锚点，覆盖配置值；仅 pick 模式生效）")
    p.add_argument("--interval", type=float, default=60.0,
                   help="巡检周期秒（默认 60）")
    p.add_argument("--jitter", type=float, default=10.0,
                   help="周期随机抖动上限秒（默认 10，即 50~70s 均匀随机）")
    p.add_argument("--settle", type=float, default=1.5,
                   help="动作后等待界面更新秒数（默认 1.5）")
    p.add_argument("--target", type=int, default=2,
                   help="目标可见标签/宝箱数（默认 2）")
    p.add_argument("--confirm", type=int, default=6,
                   help="可见数不足时的复检次数（默认 6，全部确认不足才连点）")
    p.add_argument("--confirm-interval", type=float, default=5.0,
                   help="复检间隔秒（默认 5）")
    p.add_argument("--clicks", type=int, default=1000,
                   help="每轮补机会的连点次数（默认 1000，转发 auto_click.py）")
    p.add_argument("--click-key", default="F13",
                   help="连点按键（默认 F13；勿换普通按键，会打进当前焦点窗口）")
    p.add_argument("--click-method", choices=["auto", "webview", "post", "send"],
                   default="auto",
                   help="开箱点击方式：auto=webview 消息点击（默认，零干扰）｜"
                        "webview=显式指定消息点击｜post=顶层窗口消息兜底｜"
                        "send=真实鼠标点击（点击前检查鼠标空闲；注意 WuwaTappo 忽略注入点击）")
    p.add_argument("--keep-cursor", action="store_true",
                   help="send 点击后不还原鼠标位置")
    p.add_argument("--no-band-scan", dest="band_scan", action="store_false",
                   help="关闭标签带兜底扫描（默认开；仅 offset 模式生效）")
    p.add_argument("--dry-run", action="store_true", help="只观察打印，不点击、不连点")
    p.add_argument("--once", action="store_true", help="只跑一轮（观察+动作）就退出")
    args = p.parse_args()

    if not os.path.exists(args.config):
        print(f"错误：缺少标定配置 {args.config}，请先运行 "
              f"python wuwatappo_locate.py pick（推荐，桌宠可拖动）"
              f"或 calibrate（桌宠固定右下角）", file=sys.stderr)
        return 1

    try:
        bot = ChestWatcher(args)
        return bot.run()
    except KeyboardInterrupt:
        print("\n已停止。")
        return 130
    except (LookupError, OSError, KeyError, ValueError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
