#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SS01 - Windows 端 USB 副屏推流服务。

链路（唯一可行的 USB 通道）：
    Windows server.py  --TCP-->  127.0.0.1:9000 (iproxy)  --usbmuxd/USB-->  iPad App:9000

用法：
    python server.py --probe                 # 阶段一：发 1000 字节验证隧道
    python server.py --bench                 # 只做吞吐自测
    python server.py --monitor 1             # 阶段二/三：抓第 2 块屏并推流
    python server.py --list-monitors         # 列出显示器索引与坐标
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import os
import select
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

MAGIC = b"SS01"
MAGIC_H264 = b"SS02"
FRAME_LEN = struct.Struct(">I")
TOUCH_FMT = struct.Struct("<BffB")   # type=1 + x + y + button
STATUS_FMT = struct.Struct("<BQB")   # type=2 + iPad 已收字节数 + 保留
PACKET_SIZE = 10
DEFAULT_PORT = 9000
BENCH_FRAMES = 200
BENCH_FRAME_BYTES = 500 * 1024
BENCH_MIN_MBPS = 15.0
CREATE_NO_WINDOW = 0x08000000
TOOLS_DIR = Path(__file__).resolve().parent / "tools"

HINTS = """
连接 127.0.0.1:{port} 失败，请依次检查：
  1. 已安装 iTunes 或 Apple Devices，且 Windows 服务 "Apple Mobile Device Service" 正在运行
  2. iPad 已用数据线连接、已解锁，并在弹窗中点过"信任"，必要时重新插拔
  3. 数据线支持数据传输（纯充电线不行）
  4. iPad 上的 SS01 App 已打开并停留在前台
  5. iproxy 正在运行：iproxy {port} {port}
""".strip()


def log(msg: str) -> None:
    print("[{}] {}".format(time.strftime("%H:%M:%S"), msg), flush=True)


def human_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if abs(n) < 1024.0 or unit == "GB":
            return "{:.1f} {}".format(n, unit) if unit != "B" else "{:.0f} B".format(n)
        n /= 1024.0
    return "{:.1f} GB".format(n)


def enable_utf8_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def set_dpi_awareness() -> None:
    """必须在进程早期调用，否则 150% 缩放下枚举到的坐标是逻辑像素。"""
    if os.name != "nt":
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # PROCESS_PER_MONITOR_DPI_AWARE
        return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# 显示器枚举
# --------------------------------------------------------------------------- #

class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _CURSORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_ulong),
        ("flags", ctypes.c_ulong),
        ("hCursor", ctypes.c_void_p),
        ("ptScreenPos", _POINT),
    ]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_ulong),
        ("rcMonitor", _RECT),
        ("rcWork", _RECT),
        ("dwFlags", ctypes.c_ulong),
    ]


class CursorPainter:
    """DXGI 抓屏不含系统光标，这里把光标箭头直接画进帧里。"""

    CURSOR_SHOWING = 0x00000001
    _POLY = [(0, 0), (0, 17), (4, 13), (7, 19), (10, 18), (7, 12), (11, 12)]

    def __init__(self, origin):
        self.origin = (int(origin[0]), int(origin[1]))
        self.enabled = os.name == "nt"
        self._user32 = ctypes.windll.user32 if self.enabled else None

    def draw(self, frame):
        if not self.enabled or frame is None:
            return frame
        try:
            import numpy as np
            import cv2
        except ImportError:
            return frame
        info = _CURSORINFO()
        info.cbSize = ctypes.sizeof(_CURSORINFO)
        if not self._user32.GetCursorInfo(ctypes.byref(info)):
            return frame
        if not (info.flags & self.CURSOR_SHOWING):
            return frame
        x = int(info.ptScreenPos.x) - self.origin[0]
        y = int(info.ptScreenPos.y) - self.origin[1]
        h, w = frame.shape[:2]
        if not (0 <= x < w and 0 <= y < h):
            return frame
        poly = np.array([[x + px, y + py] for px, py in self._POLY], dtype=np.int32)
        if frame.shape[2] == 4:
            fill, line = (255, 255, 255, 255), (0, 0, 0, 255)
        else:
            fill, line = (255, 255, 255), (0, 0, 0)
        cv2.fillPoly(frame, [poly], fill)
        cv2.polylines(frame, [poly], True, line, 1)
        return frame


def list_monitors() -> list:
    if os.name != "nt":
        return []
    user32 = ctypes.windll.user32
    result = []

    proc_type = ctypes.WINFUNCTYPE(
        ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.POINTER(_RECT), ctypes.c_ssize_t,
    )

    def _callback(hmon, hdc, lprc, lparam):
        info = _MONITORINFO()
        info.cbSize = ctypes.sizeof(_MONITORINFO)
        if user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            r = info.rcMonitor
            result.append({
                "left": int(r.left),
                "top": int(r.top),
                "width": int(r.right - r.left),
                "height": int(r.bottom - r.top),
                "primary": bool(info.dwFlags & 1),
            })
        return 1

    user32.EnumDisplayMonitors(None, None, proc_type(_callback), 0)
    return result


def print_monitors(monitors: list) -> None:
    if not monitors:
        log("未枚举到显示器")
        return
    log("显示器列表（--monitor 使用此顺序的索引）：")
    for i, m in enumerate(monitors):
        log("  [{}] {}x{}  原点=({}, {}){}".format(
            i, m["width"], m["height"], m["left"], m["top"],
            "  [主屏]" if m["primary"] else "",
        ))
    log("提示：虚拟显示器驱动装好后，这里应多出一块屏，把它设为\"扩展\"后选它的索引。")


# --------------------------------------------------------------------------- #
# 抓屏：DXGI Desktop Duplication（dxcam）
# --------------------------------------------------------------------------- #

class LatestSlot:
    """只保留最新一帧；新帧覆盖旧帧，绝不排队。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._frame = None
        self._dropped = 0

    def push(self, frame) -> None:
        with self._lock:
            if self._frame is not None:
                self._dropped += 1
            self._frame = frame

    def take(self):
        with self._lock:
            frame = self._frame
            self._frame = None
            return frame

    @property
    def dropped(self) -> int:
        with self._lock:
            return self._dropped


class DxgiCapture(threading.Thread):
    def __init__(self, slot: LatestSlot, output_idx, fps: int, region):
        super().__init__(daemon=True, name="dxgi-capture")
        self._slot = slot
        self._stop = threading.Event()
        try:
            import dxcam  # 延迟导入，便于没有 dxcam 时仍能跑 --probe
        except ImportError as exc:
            raise RuntimeError(
                "缺少 dxcam，请先执行: python -m pip install -r requirements.txt"
            ) from exc
        try:
            kwargs = {"output_color": "BGRA"}
            if output_idx is not None:
                kwargs["output_idx"] = int(output_idx)
            if region is not None:
                kwargs["region"] = tuple(region)
            self._camera = dxcam.create(**kwargs)
        except Exception as exc:
            raise RuntimeError("DXGI 初始化失败：{}".format(exc)) from exc
        if self._camera is None:
            raise RuntimeError(
                "DXGI 创建采集器失败：可能是远程桌面会话、驱动不支持或显示器索引无效"
            )
        self._camera.start(target_fps=max(1, int(fps)), video_mode=True)

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                frame = self._camera.get_latest_frame()
            except Exception as exc:  # 拔显示器/锁屏时 DXGI 会短暂失败
                log("DXGI 取帧异常：{}".format(exc))
                time.sleep(0.2)
                continue
            if frame is not None:
                self._slot.push(frame)
        try:
            self._camera.stop()
        except Exception:
            pass

    def stop(self) -> None:
        self._stop.set()


class TestPatternCapture(threading.Thread):
    """无 dxcam / 无显示器时的管线自测源，不是抓屏方案。"""

    def __init__(self, slot: LatestSlot, width: int, fps: int):
        super().__init__(daemon=True, name="test-capture")
        self._slot = slot
        self._width = max(320, int(width))
        self._height = max(200, self._width * 10 // 16)
        self._fps = max(1, int(fps))
        self._stop = threading.Event()

    def run(self) -> None:
        try:
            import numpy as np
        except ImportError:
            log("缺少 numpy，测试源无法运行")
            return
        h, w = self._height, self._width
        base = np.zeros((h, w, 4), dtype=np.uint8)
        base[..., 0] = 30
        base[..., 1] = np.linspace(10, 90, w, dtype=np.uint8)[None, :]
        base[..., 2] = np.linspace(90, 10, w, dtype=np.uint8)[None, :]
        base[..., 3] = 255
        bar_w = max(40, w // 8)
        while not self._stop.is_set():
            frame = base.copy()
            x = int((time.time() * 300) % max(1, w))
            frame[:, x:min(w, x + bar_w), 1] = 230
            frame[:, x:min(w, x + bar_w), 2] = 230
            self._slot.push(frame)
            time.sleep(1.0 / self._fps)

    def stop(self) -> None:
        self._stop.set()


# --------------------------------------------------------------------------- #
# 编码
# --------------------------------------------------------------------------- #

class Encoder:
    def __init__(self, width: int, quality: int):
        self.width = int(width)
        self.quality = int(quality)
        self._cv2 = None
        self.cvt_sum = 0.0
        self.resize_sum = 0.0
        self.encode_sum = 0.0
        self.count = 0

    def reset_timing(self) -> None:
        self.cvt_sum = 0.0
        self.resize_sum = 0.0
        self.encode_sum = 0.0
        self.count = 0

    def encode(self, frame):
        if frame is None:
            return None
        if self._cv2 is None:
            import cv2
            self._cv2 = cv2
        cv2 = self._cv2

        t0 = time.perf_counter()
        if frame.ndim == 3 and frame.shape[2] == 4:
            bgr = cv2.cvtColor(frame, cv2.COLOR_BGRA2BGR)
        else:
            bgr = frame
        t1 = time.perf_counter()

        if self.width > 0 and bgr.shape[1] != self.width:
            new_h = max(1, int(round(bgr.shape[0] * self.width / bgr.shape[1])))
            bgr = cv2.resize(bgr, (self.width, new_h), interpolation=cv2.INTER_AREA)
        t2 = time.perf_counter()

        ok, buf = cv2.imencode(
            ".jpg", bgr, [int(cv2.IMWRITE_JPEG_QUALITY), self.quality]
        )
        t3 = time.perf_counter()
        if not ok:
            return None

        self.cvt_sum += t1 - t0
        self.resize_sum += t2 - t1
        self.encode_sum += t3 - t2
        self.count += 1
        return buf.tobytes()


# --------------------------------------------------------------------------- #
# 触摸注入
# --------------------------------------------------------------------------- #

class TouchInjector:
    def __init__(self, rect, enabled: bool):
        self.rect = rect  # (left, top, width, height)，物理像素
        self.enabled = enabled
        self.down = False
        self._mouse = None
        self._button = None
        self._warned = False
        if not enabled:
            return
        try:
            from pynput.mouse import Button, Controller
            self._mouse = Controller()
            self._button = Button.left
            log("触控回传已启用（pynput 注入鼠标），目标区域={}".format(rect))
        except Exception as exc:
            log("触控回传不可用：{}；如需使用请 pip install pynput".format(exc))
            self.enabled = False

    def feed(self, packet: bytes) -> None:
        if not self.enabled or len(packet) < TOUCH_FMT.size:
            return
        kind, nx, ny, button = TOUCH_FMT.unpack(packet[:TOUCH_FMT.size])
        if kind != 1:
            return
        nx = min(max(float(nx), 0.0), 1.0)
        ny = min(max(float(ny), 0.0), 1.0)
        x = int(self.rect[0] + nx * self.rect[2])
        y = int(self.rect[1] + ny * self.rect[3])
        try:
            self._mouse.position = (x, y)
            if button and not self.down:
                self._mouse.press(self._button)
                self.down = True
            elif not button and self.down:
                self._mouse.release(self._button)
                self.down = False
        except Exception as exc:
            if not self._warned:
                log("鼠标注入失败：{}".format(exc))
                self._warned = True

    def release(self) -> None:
        if self.down and self._mouse is not None:
            try:
                self._mouse.release(self._button)
            except Exception:
                pass
        self.down = False


# --------------------------------------------------------------------------- #
# 流会话
# --------------------------------------------------------------------------- #

class Disconnected(Exception):
    pass


class StreamSession:
    def __init__(self, sock: socket.socket, slot: LatestSlot, encoder: Encoder,
                 injector: TouchInjector, fps: int, width: int, quality: int,
                 stats_interval: float, duration: float, verbose: bool,
                 painter: "CursorPainter | None" = None):
        self.sock = sock
        self.slot = slot
        self.encoder = encoder
        self.injector = injector
        self.painter = painter
        self.fps = fps
        self.width = width
        self.quality = quality
        self.stats_interval = stats_interval
        self.duration = duration
        self.verbose = verbose

        self.pending = bytearray()
        self.touch_buf = bytearray()
        self.ipad_bytes = 0
        self.warned_no_ack = False

        self.frames_queued = 0
        self.frames_skipped = 0
        self.last_hash = None
        self.last_sent_at = 0.0
        self.last_drop_count = 0

        self.bytes_sent = 0
        self.bytes_window = 0
        self.frames_window = 0
        self.started_at = time.perf_counter()
        self.last_stats_at = self.started_at
        self.last_keepalive = 0.0

    # ---- 网络 ----

    def _flush(self) -> None:
        if not self.pending:
            return
        try:
            sent = self.sock.send(self.pending)
        except BlockingIOError:
            return
        except OSError as exc:
            raise Disconnected(str(exc)) from exc
        if sent:
            del self.pending[:sent]
            self.bytes_sent += sent
            self.bytes_window += sent
        elif self.pending:
            raise Disconnected("发送返回 0，对端已关闭")

    def _pump_touch(self) -> None:
        try:
            while True:
                chunk = self.sock.recv(4096)
                if not chunk:
                    raise Disconnected("iPad 关闭了连接")
                self.touch_buf.extend(chunk)
        except BlockingIOError:
            pass
        except OSError as exc:
            raise Disconnected(str(exc)) from exc
        while len(self.touch_buf) >= PACKET_SIZE:
            packet = bytes(self.touch_buf[:PACKET_SIZE])
            del self.touch_buf[:PACKET_SIZE]
            if packet[0] == 2:
                _, self.ipad_bytes, _ = STATUS_FMT.unpack(packet)
            else:
                self.injector.feed(packet)

    # ---- 统计 ----

    def _print_stats(self, now: float) -> None:
        elapsed = now - self.last_stats_at
        if elapsed <= 0:
            return
        fps = self.frames_window / elapsed
        avg_kb = (self.bytes_window / self.frames_window / 1024.0) if self.frames_window else 0.0
        mbps = self.bytes_window / elapsed / 1e6
        dropped = self.slot.dropped
        new_drops = dropped - self.last_drop_count
        self.last_drop_count = dropped
        enc = self.encoder
        timing = ""
        if enc.count:
            timing = " | 色彩 {:.1f}ms 缩放 {:.1f}ms 编码 {:.1f}ms".format(
                1000.0 * enc.cvt_sum / enc.count,
                1000.0 * enc.resize_sum / enc.count,
                1000.0 * enc.encode_sum / enc.count,
            )
        log("帧率 {:.1f} fps | 单帧 {:.0f} KB | 带宽 {:.1f} MB/s | 丢帧 {} (+{}) | iPad 已收 {} | {}px q{}{}".format(
            fps, avg_kb, mbps, dropped, new_drops, human_bytes(self.ipad_bytes),
            self.width, self.quality, timing,
        ))
        if self.ipad_bytes == 0 and not self.warned_no_ack and now - self.started_at > 5:
            self.warned_no_ack = True
            log("警告：已推流 5 秒，但 iPad 没有回传任何状态包。请确认 App 在前台、iPad 已信任本机、注意查看上面的连接提示。")
        self.frames_window = 0
        self.bytes_window = 0
        self.last_stats_at = now
        enc.reset_timing()

    # ---- 主循环 ----

    def run(self) -> None:
        self.sock.setblocking(False)
        log("推流开始：{}px q{} 目标 {} fps（Ctrl+C 停止）".format(
            self.width, self.quality, self.fps))
        while True:
            now = time.perf_counter()
            if self.duration > 0 and now - self.started_at >= self.duration:
                log("达到 --duration 设定时长，停止推流")
                return

            self._pump_touch()

            # 1) 先把上一帧剩余数据尽量写出去；没写完就绝不接新帧
            if self.pending:
                self._flush()
                if self.pending:
                    if now - self.last_stats_at >= self.stats_interval:
                        self._print_stats(now)
                    time.sleep(0.001)
                    continue

            # 2) 只有发送缓冲空时才取最新帧，旧帧已被覆盖丢弃
            frame = self.slot.take()
            if frame is None:
                time.sleep(0.002)
                if now - self.last_stats_at >= self.stats_interval:
                    self._print_stats(now)
                continue

            if self.painter is not None:
                frame = self.painter.draw(frame)

            jpeg = self.encoder.encode(frame)
            if jpeg is None:
                continue

            digest = hashlib.blake2b(jpeg, digest_size=8).digest()
            dedup_hit = digest == self.last_hash and (now - self.last_sent_at) < 1.0
            if dedup_hit:
                self.frames_skipped += 1
                if now - self.last_stats_at >= self.stats_interval:
                    self._print_stats(now)
                continue

            self.pending = bytearray(FRAME_LEN.pack(len(jpeg)))
            self.pending += jpeg
            self.last_hash = digest
            self.last_sent_at = now
            self.frames_queued += 1
            self.frames_window += 1

            self._flush()

            if now - self.last_stats_at >= self.stats_interval:
                self._print_stats(now)

            if self.verbose and self.frames_queued % 20 == 0:
                log("已排队 {} 帧，当前 {} KB".format(self.frames_queued, len(jpeg) // 1024))


# --------------------------------------------------------------------------- #
# iproxy / Apple 服务检测
# --------------------------------------------------------------------------- #

def run_cmd(cmd, timeout=5):
    try:
        return subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            timeout=timeout, creationflags=CREATE_NO_WINDOW,
        )
    except Exception:
        return None


def check_apple_service() -> bool:
    names = ["Apple Mobile Device Service", "AppleMobileDeviceService"]
    for name in names:
        proc = run_cmd(["sc", "query", name])
        if proc is None or proc.returncode != 0:
            continue
        text = proc.stdout.decode("mbcs", "replace").upper()
        if "RUNNING" in text:
            log("Apple Mobile Device Service 正在运行")
            return True
        log("检测到 Apple Mobile Device Service，但当前不是 RUNNING 状态")
        log("请以管理员身份运行: net start \"Apple Mobile Device Service\"")
        return False
    log("未检测到 Apple Mobile Device Service：请先安装 iTunes 或 Apple Devices")
    return False


def find_iproxy(explicit: str | None) -> Path | None:
    candidates = []
    if explicit:
        candidates.append(Path(explicit))
    candidates += [
        TOOLS_DIR / "win-x64" / "iproxy.exe",
        TOOLS_DIR / "iproxy.exe",
        TOOLS_DIR / "iproxy",
        Path(__file__).resolve().parent / "iproxy.exe",
    ]
    for path in candidates:
        if path.is_file():
            return path
    which = shutil.which("iproxy")
    if which:
        return Path(which)
    return None


def port_in_use(port: int) -> bool:
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind(("127.0.0.1", port))
        return False
    except OSError:
        return True
    finally:
        probe.close()


def start_iproxy(exe: Path, port: int):
    log("启动 iproxy：{} {} {}".format(exe, port, port))
    try:
        proc = subprocess.Popen(
            [str(exe), str(port), str(port)],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            creationflags=CREATE_NO_WINDOW,
        )
    except Exception as exc:
        log("无法启动 iproxy：{}".format(exc))
        return None
    time.sleep(1.5)
    if proc.poll() is not None:
        out = ""
        try:
            out = proc.stdout.read().decode("utf-8", "replace").strip()
        except Exception:
            pass
        log("iproxy 已退出：{}".format(out or "(无输出)"))
        if "no device" in out.lower():
            log("iproxy 报 no device found，说明 USB 侧还看不到 iPad。")
            log(HINTS.format(port=port))
        return None
    log("iproxy 已在后台启动（本地 {} 端口）".format(port))
    return proc


def ensure_tunnel(port: int, explicit_exe: str | None, disabled: bool):
    """返回 (iproxy 进程或 None, 是否假定隧道已就绪)。"""
    if disabled:
        log("已指定 --no-iproxy：直接连接 127.0.0.1:{}".format(port))
        return None
    if port_in_use(port):
        log("检测到 127.0.0.1:{} 已被监听，假定 iproxy 已在运行".format(port))
        log("如果这不是 iproxy（例如其他程序占用了端口），请关闭它或改用 --port")
        return None
    check_apple_service()
    exe = find_iproxy(explicit_exe)
    if exe is None:
        log("未找到 iproxy.exe。")
        log("请把 libimobiledevice 的 iproxy.exe 放到 {}，或加入 PATH。".format(TOOLS_DIR))
        log("参考 README 的\"安装 iproxy\"一节。")
        return None
    return start_iproxy(exe, port)


# --------------------------------------------------------------------------- #
# 吞吐自测
# --------------------------------------------------------------------------- #

def read_status(sock: socket.socket, target, timeout: float, baseline: int = 0):
    """读取 iPad 回传的状态包（type=2, 10 字节）。

    target 为 None 时收到第一个状态包就返回；否则等到 >= target 或超时。
    返回 (最新 iPad 已收字节数, 是否至少收到过一个状态包)。
    """
    buffer = bytearray()
    latest = baseline
    seen = False
    deadline = time.time() + timeout
    sock.setblocking(False)
    try:
        while True:
            if target is not None and latest >= target:
                break
            if target is None and seen:
                break
            remaining = deadline - time.time()
            if remaining <= 0:
                break
            readable, _, _ = select.select([sock], [], [], min(0.2, remaining))
            if not readable:
                continue
            try:
                chunk = sock.recv(8192)
            except BlockingIOError:
                continue
            except OSError:
                break
            if not chunk:
                break
            buffer.extend(chunk)
            while len(buffer) >= PACKET_SIZE:
                packet = bytes(buffer[:PACKET_SIZE])
                del buffer[:PACKET_SIZE]
                if packet[0] == 2:
                    _, latest, _ = STATUS_FMT.unpack(packet)
                    seen = True
    finally:
        sock.setblocking(True)
        sock.settimeout(30.0)
    return latest, seen


def run_bench(sock: socket.socket):
    log("吞吐自测：连续发送 {} 帧 x {} KB 假数据…".format(
        BENCH_FRAMES, BENCH_FRAME_BYTES // 1024))

    baseline, seen_ack = read_status(sock, None, 1.5)
    if not seen_ack:
        log("警告：还没收到 iPad 状态回传，自测数字可能只是本机缓冲，不能代表 USB 带宽")

    payload = FRAME_LEN.pack(BENCH_FRAME_BYTES) + bytes(BENCH_FRAME_BYTES)
    total = BENCH_FRAMES * BENCH_FRAME_BYTES
    started = time.perf_counter()
    for _ in range(BENCH_FRAMES):
        sock.sendall(payload)
    elapsed = max(time.perf_counter() - started, 1e-6)
    mbps = total / elapsed / 1e6
    log("吞吐自测：发送 {:.1f} MB 用了 {:.2f} 秒，折算 {:.1f} MB/s".format(
        total / 1e6, elapsed, mbps))

    if seen_ack:
        latest, confirmed = read_status(sock, baseline + total, 8.0, baseline)
        if confirmed:
            log("iPad 已确认收到全部自测数据（{}），带宽数字可信".format(
                human_bytes(latest - baseline)))
        else:
            log("警告：iPad 只确认了 {} / {}，带宽数字不可靠".format(
                human_bytes(max(0, latest - baseline)), human_bytes(total)))
    return mbps, seen_ack


def adjust_width_for_bandwidth(width: int, mbps: float) -> int:
    if mbps < BENCH_MIN_MBPS and width > 1280:
        log("带宽低于 {:.0f} MB/s，自动把推流宽度降到 1280（原 {}）".format(
            BENCH_MIN_MBPS, width))
        return 1280
    return width


# --------------------------------------------------------------------------- #
# 连接
# --------------------------------------------------------------------------- #

def connect_once(port: int, timeout: float = 2.0) -> socket.socket:
    return socket.create_connection(("127.0.0.1", port), timeout=timeout)


def wait_connection(port: int, overall_timeout: float, iproxy_proc):
    """返回 (socket, iproxy 进程)。iproxy 挂掉时会自动重新拉起。"""
    started = time.time()
    attempt = 0
    last_hint = 0.0
    while True:
        attempt += 1
        proc_alive = iproxy_proc is None or iproxy_proc.poll() is None
        try:
            sock = connect_once(port)
            log("已连接 127.0.0.1:{}".format(port))
            return sock, iproxy_proc
        except OSError:
            pass

        now = time.time()
        if now - last_hint >= 8.0:
            last_hint = now
            if iproxy_proc is not None and not proc_alive:
                log("iproxy 已退出，重新拉起")
                exe = find_iproxy(None)
                iproxy_proc = start_iproxy(exe, port) if exe else None
            if attempt >= 3:
                log(HINTS.format(port=port))

        if overall_timeout > 0 and now - started >= overall_timeout:
            raise TimeoutError("等待 127.0.0.1:{} 超时".format(port))
        time.sleep(1.0)


def prepare_socket(sock: socket.socket) -> None:
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1024 * 1024)
    except OSError:
        pass
    sock.settimeout(10.0)
    sock.sendall(MAGIC)
    log("已发送握手魔数 SS01")


# --------------------------------------------------------------------------- #
# 模式
# --------------------------------------------------------------------------- #

def run_probe(args) -> int:
    iproxy_proc = ensure_tunnel(args.port, args.iproxy, args.no_iproxy)
    try:
        sock, iproxy_proc = wait_connection(args.port, args.connect_timeout, iproxy_proc)
    except TimeoutError:
        log("阶段一失败：一直连不上 127.0.0.1:{}，隧道未建立。".format(args.port))
        return 2
    try:
        payload = b"PROBE" * 200  # 正好 1000 字节，且不含 SS01
        baseline, seen = read_status(sock, None, 1.5)
        sock.sendall(payload)
        log("阶段一：已发送 {} 字节。".format(len(payload)))
        ok = False
        if not seen:
            log("但 iPad 没有回传状态包。请确认 App 在前台、隧道已贯通，再以 iPad 上的计数为准。")
            log(HINTS.format(port=args.port))
        else:
            latest, confirmed = read_status(sock, baseline + len(payload), 3.0, baseline)
            if confirmed:
                ok = True
                log("阶段一通过：iPad 确认收到 {} 字节（当前计数 {}）。".format(
                    latest - baseline, latest))
            else:
                log("iPad 3 秒内只确认了 {} / {} 字节，请检查 App 计数和线材。".format(
                    max(0, latest - baseline), len(payload)))
        time.sleep(0.3)
    finally:
        sock.close()
        if iproxy_proc is not None and iproxy_proc.poll() is None:
            try:
                iproxy_proc.terminate()
            except Exception:
                pass
    log("若 iPad 计数不是 1000，请检查数据线是否支持数据传输、App 是否在前台。")
    return 0 if ok else 1


# --------------------------------------------------------------------------- #
# H.264 硬编（ffmpeg + Intel QSV / Media Foundation），iPad 端 VideoToolbox 解码
# --------------------------------------------------------------------------- #

def find_ffmpeg(explicit=None) -> Path | None:
    candidates = []
    if explicit:
        candidates.append(Path(explicit))
    candidates += [
        TOOLS_DIR / "ffmpeg" / "bin" / "ffmpeg.exe",
        TOOLS_DIR / "ffmpeg.exe",
    ]
    which = shutil.which("ffmpeg")
    if which:
        candidates.append(Path(which))
    for c in candidates:
        if c and Path(c).exists():
            return Path(c)
    return None


class H264Encoder:
    """用 ffmpeg 子进程做低延迟 H.264 编码，输出 Annex-B NAL。"""

    START_CODES = (b"\x00\x00\x01", b"\x00\x00\x00\x01")

    def __init__(self, ffmpeg: Path, width: int, height: int, fps: int, bitrate: str):
        self.width = width
        self.height = height
        self._nal_q: list = []
        self._lock = threading.Lock()
        self._latest = None
        self._latest_lock = threading.Lock()
        self._stop = threading.Event()
        self.codec_name = "?"
        self._proc = None
        self.nal_count = 0
        self.bytes_out = 0
        self.frames_in = 0
        self.write_error = ""
        self.read_error = ""

        for codec in ("h264_mf", "h264_qsv", "libx264"):
            cmd = [
                str(ffmpeg), "-hide_banner", "-loglevel", "error",
                "-f", "rawvideo", "-pix_fmt", "bgra",
                "-s", "{}x{}".format(width, height),
                "-r", str(fps), "-i", "pipe:0", "-an",
                "-c:v", codec,
            ]
            if codec == "h264_qsv":
                cmd += ["-preset", "veryfast", "-async_depth", "1", "-bf", "0",
                        "-g", str(max(1, fps)), "-b:v", bitrate]
            elif codec == "h264_mf":
                cmd += ["-scenario", "display_remoting", "-rate_control", "cbr",
                        "-b:v", bitrate]
            else:
                cmd += ["-preset", "ultrafast", "-tune", "zerolatency", "-bf", "0",
                        "-g", str(max(1, fps)), "-b:v", bitrate, "-pix_fmt", "yuv420p"]
            cmd += ["-f", "h264", "pipe:1"]
            try:
                proc = subprocess.Popen(
                    cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, creationflags=CREATE_NO_WINDOW,
                )
            except Exception:
                continue
            self.last_cmd = cmd
            time.sleep(0.6)
            if proc.poll() is None:
                self._proc = proc
                self.codec_name = codec
                break
            else:
                self.last_error = "exit={}".format(proc.returncode)
        if self._proc is None:
            raise RuntimeError("没有可用的 H.264 编码器（qsv/mf/libx264 都启动失败）")

        threading.Thread(target=self._write_loop, daemon=True, name="h264-write").start()
        threading.Thread(target=self._read_loop, daemon=True, name="h264-read").start()

    # 主线程：只保留最新一帧交给编码器
    def feed(self, frame) -> None:
        with self._latest_lock:
            self._latest = frame

    def _write_loop(self) -> None:
        while not self._stop.is_set():
            with self._latest_lock:
                frame = self._latest
                self._latest = None
            if frame is None:
                time.sleep(0.001)
                continue
            try:
                self._proc.stdin.write(frame.tobytes())
                self._proc.stdin.flush()
                self.frames_in += 1
            except Exception as exc:
                self.write_error = repr(exc)
                return

    def _read_loop(self) -> None:
        buf = b""
        while not self._stop.is_set():
            try:
                chunk = self._proc.stdout.read1(65536)
            except Exception as exc:
                self.read_error = repr(exc)
                return
            if not chunk:
                return
            buf += chunk
            try:
                nals, buf = self._split_nals(buf)
            except Exception as exc:
                self.read_error = repr(exc)
                return
            for nal in nals:
                with self._lock:
                    self._nal_q.append(nal)
                    if len(self._nal_q) > 12:
                        # 队列积压说明网络跟不上，丢最旧的
                        self._nal_q.pop(0)
                self.bytes_out += len(nal)
                self.nal_count += 1

    def _split_nals(self, buf: bytes):
        """切分 Annex-B，返回 (完整 NAL 列表, 剩余字节)。"""
        idxs = []
        i = 0
        while True:
            i = buf.find(b"\x00\x00\x01", i)
            if i < 0:
                break
            start = i + 3
            if i > 0 and buf[i - 1] == 0:
                start = i + 3  # 4 字节起始码，前导 0 会被跳过
            idxs.append((i, start))
            i = start
        if len(idxs) < 2:
            return [], buf
        nals = []
        for k in range(len(idxs) - 1):
            begin = idxs[k][1]
            end = idxs[k + 1][0]
            while end > begin and buf[end - 1] == 0:
                end -= 1
            if end > begin:
                nals.append(buf[begin:end])
        tail = buf[idxs[-1][0]:]
        return nals, tail

    def take_nal(self):
        with self._lock:
            if self._nal_q:
                return self._nal_q.pop(0)
        return None

    def stop(self) -> None:
        self._stop.set()
        if self._proc is not None:
            try:
                self._proc.stdin.close()
            except Exception:
                pass
            try:
                self._proc.kill()
            except Exception:
                pass


def run_h264_stream(args, slot, capture, rect, iproxy_proc, injector, painter) -> int:
    ffmpeg = find_ffmpeg(args.ffmpeg)
    if ffmpeg is None:
        log("未找到 ffmpeg.exe。请把它放到 {}，或用 --ffmpeg 指定路径。".format(
            TOOLS_DIR / "ffmpeg" / "bin" / "ffmpeg.exe"))
        return 6

    w = int(rect[2]) & ~1
    h = int(rect[3]) & ~1
    bitrate = args.bitrate
    log("H.264 模式：{}x{} @ {}fps，{}，ffmpeg={}".format(w, h, args.fps, bitrate, ffmpeg))

    sock = None
    while True:
        sock, iproxy_proc = wait_connection(args.port, 0, iproxy_proc)
        encoder = None
        try:
            encoder = H264Encoder(ffmpeg, w, h, args.fps, bitrate)
            log("编码器已启动：{}".format(encoder.codec_name))
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1024 * 1024)
            except OSError:
                pass
            sock.settimeout(10.0)
            sock.sendall(MAGIC_H264)
            log("已发送握手魔数 SS02（H.264）")
            sock.setblocking(False)

            pending = bytearray()
            touch_buf = bytearray()
            ipad_bytes = 0
            frames_sent = 0
            bytes_win = 0
            frames_win = 0
            last_stats = time.perf_counter()
            started = last_stats
            key_sent = False

            while True:
                now = time.perf_counter()
                if args.duration > 0 and now - started >= args.duration:
                    log("达到 --duration 设定时长，停止推流")
                    return 0

                # 触摸/状态回包
                try:
                    while True:
                        chunk = sock.recv(4096)
                        if not chunk:
                            raise Disconnected("iPad 关闭了连接")
                        touch_buf.extend(chunk)
                except BlockingIOError:
                    pass
                while len(touch_buf) >= PACKET_SIZE:
                    packet = bytes(touch_buf[:PACKET_SIZE])
                    del touch_buf[:PACKET_SIZE]
                    if packet[0] == 2:
                        _, ipad_bytes, _ = STATUS_FMT.unpack(packet)
                    else:
                        injector.feed(packet)

                # 写缓冲
                if pending:
                    try:
                        sent = sock.send(pending)
                        if sent:
                            del pending[:sent]
                            bytes_win += sent
                    except BlockingIOError:
                        pass
                    if pending:
                        time.sleep(0.001)

                # 取帧喂编码器
                frame = slot.take()
                if frame is not None:
                    if painter is not None:
                        frame = painter.draw(frame)
                    if frame.shape[1] != w or frame.shape[0] != h:
                        import cv2
                        frame = cv2.resize(frame, (w, h), interpolation=cv2.INTER_AREA)
                    encoder.feed(frame)

                # 发送编码后的 NAL（每个 NAL 一包：4B 总长 + 4B NAL 长 + NAL）
                if not pending:
                    nal = encoder.take_nal()
                    if nal is not None:
                        pending += FRAME_LEN.pack(len(nal) + 4)
                        pending += FRAME_LEN.pack(len(nal))
                        pending += nal
                        frames_sent += 1
                        frames_win += 1

                if now - last_stats >= args.stats_interval:
                    elapsed = max(1e-6, now - last_stats)
                    log("帧率 {:.1f} fps | 编码 {} | 队列 {} | 带宽 {:.1f} MB/s | iPad 已收 {} | {}x{}".format(
                        frames_win / elapsed, encoder.codec_name, len(encoder._nal_q),
                        bytes_win / elapsed / 1048576.0, human_bytes(ipad_bytes), w, h))
                    last_stats = now
                    frames_win = 0
                    bytes_win = 0
        except Disconnected as exc:
            log("连接断开：{}；1 秒后自动重连".format(exc))
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            log("H.264 推流异常：{}".format(exc))
            if args.verbose:
                traceback.print_exc()
        finally:
            if encoder is not None:
                encoder.stop()
            injector.release()
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
                sock = None
        time.sleep(1.0)


def run_stream(args) -> int:
    try:
        import numpy  # noqa: F401
        import cv2  # noqa: F401
    except ImportError as exc:
        log("缺少 Python 依赖：{}".format(exc))
        log("请先执行: python -m pip install -r requirements.txt")
        return 5

    if args.source == "test":
        log("使用测试图案源（--source test），仅用于验证编码与协议")

    iproxy_proc = ensure_tunnel(args.port, args.iproxy, args.no_iproxy)

    if args.source != "test":
        monitors = list_monitors()
        if not monitors:
            log("没有枚举到显示器，无法抓屏")
            return 3
        if args.monitor < 0 or args.monitor >= len(monitors):
            log("--monitor {} 超出范围".format(args.monitor))
            print_monitors(monitors)
            return 3
        monitor = monitors[args.monitor]
        rect = (monitor["left"], monitor["top"], monitor["width"], monitor["height"])
        dxgi_region = None
        if args.region:
            left, top, right, bottom = args.region
            if right <= left or bottom <= top:
                log("--region 参数非法：右/下必须大于左/上")
                return 3
            rect = (left, top, right - left, bottom - top)
            # dxcam 的 region 是相对于所选显示器左上角的
            dxgi_region = (
                left - monitor["left"], top - monitor["top"],
                right - monitor["left"], bottom - monitor["top"],
            )
            if dxgi_region[0] < 0 or dxgi_region[1] < 0 \
                    or dxgi_region[2] > monitor["width"] or dxgi_region[3] > monitor["height"]:
                log("--region 超出所选显示器的范围")
                return 3
        log("抓屏目标：显示器 {}，{}x{} @ ({}, {}){}".format(
            args.monitor, monitor["width"], monitor["height"],
            monitor["left"], monitor["top"],
            " [主屏]" if monitor["primary"] else "",
        ))
        if dxgi_region:
            log("抓屏区域（相对显示器）：{}".format(dxgi_region))
        if args.monitor == 0 and len(monitors) > 1:
            log("提示：若要做扩展屏，请把虚拟显示器设为\"扩展\"后用 --monitor 选它的索引")
    else:
        rect = (0, 0, args.width, max(1, args.width * 10 // 16))
        dxgi_region = None
        log("测试源画面区域固定为 {}x{}".format(rect[2], rect[3]))

    slot = LatestSlot()
    if args.source == "test":
        capture = TestPatternCapture(slot, args.width, args.fps)
    else:
        try:
            capture = DxgiCapture(slot, args.monitor, args.fps, dxgi_region)
        except RuntimeError as exc:
            log(str(exc))
            log("如需先验证协议，可加 --source test")
            return 4
    capture.start()

    encoder = Encoder(args.width, args.quality)
    injector = TouchInjector(rect, not args.no_touch)
    painter = CursorPainter(rect[:2])

    if args.codec == "h264":
        try:
            return run_h264_stream(args, slot, capture, rect, iproxy_proc, injector, painter)
        except KeyboardInterrupt:
            log("收到 Ctrl+C，退出")
            return 0
        finally:
            capture.stop()
            if iproxy_proc is not None and iproxy_proc.poll() is None:
                try:
                    iproxy_proc.terminate()
                except Exception:
                    pass

    bench_done = False
    width = args.width
    sock = None
    try:
        while True:
            try:
                sock, iproxy_proc = wait_connection(args.port, 0, iproxy_proc)
            except KeyboardInterrupt:
                raise
            try:
                prepare_socket(sock)
                if not bench_done and not args.skip_bench:
                    mbps, seen_ack = run_bench(sock)
                    if seen_ack:
                        width = adjust_width_for_bandwidth(width, mbps)
                    else:
                        log("iPad 未参与自测，跳过按带宽降宽（避免按错误数据调分辨率）")
                    encoder.width = width
                    bench_done = True
                session = StreamSession(
                    sock, slot, encoder, injector, args.fps, width, args.quality,
                    args.stats_interval, args.duration, args.verbose,
                    painter,
                )
                session.run()
                if args.duration > 0:
                    break
            except Disconnected as exc:
                log("连接断开：{}；1 秒后自动重连".format(exc))
            except KeyboardInterrupt:
                raise
            except Exception as exc:
                log("推流异常：{}".format(exc))
                if args.verbose:
                    traceback.print_exc()
            finally:
                injector.release()
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass
                    sock = None
            time.sleep(1.0)
    except KeyboardInterrupt:
        log("收到 Ctrl+C，退出")
    finally:
        capture.stop()
        injector.release()
        if iproxy_proc is not None and iproxy_proc.poll() is None:
            try:
                iproxy_proc.terminate()
            except Exception:
                pass
    return 0


def run_bench_only(args) -> int:
    iproxy_proc = ensure_tunnel(args.port, args.iproxy, args.no_iproxy)
    try:
        sock, iproxy_proc = wait_connection(args.port, args.connect_timeout, iproxy_proc)
    except TimeoutError:
        log("吞吐自测失败：隧道未建立")
        return 2
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1024 * 1024)
        sock.sendall(MAGIC)
        mbps, seen_ack = run_bench(sock)
    finally:
        sock.close()
        if iproxy_proc is not None and iproxy_proc.poll() is None:
            try:
                iproxy_proc.terminate()
            except Exception:
                pass
    if not seen_ack:
        log("结论：未收到 iPad 确认，自测结果不可信；请先跑通 --probe")
        return 1
    if mbps < BENCH_MIN_MBPS:
        log("结论：带宽不足，正式推流请用 --width 1280 或更低（默认会自动降宽）")
    else:
        log("结论：带宽充足，可尝试 --width 1600 --quality 82 或 --width 2360 --quality 88")
    return 0


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="SS01 iPad USB 第二屏服务端",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--port", type=int, default=DEFAULT_PORT, help="本地隧道端口")
    p.add_argument("--width", type=int, default=1600, help="推流目标宽度，0 表示原尺寸")
    p.add_argument("--quality", type=int, default=82, help="JPEG 质量 1-100")
    p.add_argument("--fps", type=int, default=20, help="目标帧率")
    p.add_argument("--monitor", type=int, default=0, help="抓第几块显示器")
    p.add_argument("--region", type=int, nargs=4, metavar=("L", "T", "R", "B"),
                   help="直接按物理像素矩形抓屏，优先于 --monitor")
    p.add_argument("--source", choices=["dxgi", "test"], default="dxgi",
                   help="dxgi=真实抓屏；test=测试图案（不用于生产）")
    p.add_argument("--probe", action="store_true", help="阶段一：只发 1000 字节")
    p.add_argument("--bench", action="store_true", help="只做吞吐自测")
    p.add_argument("--skip-bench", action="store_true", help="跳过启动时的吞吐自测")
    p.add_argument("--no-iproxy", action="store_true", help="不自动拉起 iproxy")
    p.add_argument("--iproxy", default=None, help="iproxy.exe 路径")
    p.add_argument("--no-touch", action="store_true", help="不注入触摸/鼠标")
    p.add_argument("--list-monitors", action="store_true", help="列出显示器后退出")
    p.add_argument("--stats-interval", type=float, default=5.0, help="统计打印间隔（秒）")
    p.add_argument("--duration", type=float, default=0.0, help="推流持续秒数，0=一直运行")
    p.add_argument("--connect-timeout", type=float, default=20.0,
                   help="--probe/--bench 等待隧道的秒数")
    p.add_argument("--verbose", action="store_true", help="打印更多诊断信息")
    p.add_argument("--codec", choices=["jpeg", "h264"], default="jpeg",
                   help="jpeg=软件编码（兼容旧 App）；h264=硬件编码（需新 App）")
    p.add_argument("--bitrate", default="16M", help="H.264 码率，如 16M / 8000k")
    p.add_argument("--ffmpeg", default=None, help="ffmpeg.exe 路径")
    return p


def main() -> int:
    set_dpi_awareness()
    enable_utf8_console()
    args = build_parser().parse_args()

    if args.list_monitors:
        print_monitors(list_monitors())
        return 0
    if args.probe:
        return run_probe(args)
    if args.bench:
        return run_bench_only(args)
    return run_stream(args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
    except Exception as exc:
        log("未处理的异常：{}".format(exc))
        traceback.print_exc()
        sys.exit(1)
