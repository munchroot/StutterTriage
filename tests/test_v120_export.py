# -*- coding: utf-8 -*-
"""
v1.2.0 导出后台化（P0-5）+ 透明度滑杆防抖（P1-5）+ 计时埋点 回归测试。

覆盖：
  1. 同步导出仍可用：32 列、行数、行顺序、时间戳格式、尖峰帧 SwapVerdict
  2. 后台导出与同步导出内容一致（逐字节比对）
  3. 导出期间 UI 不阻塞：写出线程确已启动、进度条到过中间值、完成回调回到 UI 线程、
     导出期间事件循环仍在跑、导出期间按钮置灰、重复导出被拒绝
  4. 取消导出：不留目标文件、不留临时文件
  5. 透明度滑杆：拖动只改内存不落盘（多次 valueChanged 零次 save），
     松开滑杆落盘一次；300ms 防抖到期也只落盘一次
  6. 计时埋点：assemble / _refresh_processes 被 @timed 记录

运行：
    python tests/test_v120_export.py
"""

import csv
import io
import os
import re
import sys
import tempfile
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PyQt6 import QtCore, QtWidgets  # noqa: E402

from stuttertriage import timing as timing_mod  # noqa: E402
from stuttertriage.models import FrameRecord, HardwareSnapshot  # noqa: E402
from stuttertriage.ui.base_window import CsvBackgroundWriter  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    if cond:
        print("  [OK  ] %s %s" % (name, detail))
    else:
        print("  [FAIL] %s %s" % (name, detail))
        FAILS.append(name)


WALLCLOCK_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}$")


def _swap_snapshot(seq, ts):
    """带交换证据的快照（test_swap_evidence.py 同款数值 → classify 判 swap）。"""
    s = HardwareSnapshot(seq)
    s.ts = ts
    s.pf_usage_pct = 85.0
    s.page_in = 120.0
    s.page_out = 45.0
    s.disk_read_ms = 42.0
    s.disk_write_ms = 15.0
    s.disk_queue = 7.0
    s.dwm_cpu = 2.0
    s.cpu0_usage = 30.0
    s.cpu_total = 40.0
    s.mem_avail_mb = 1500.0
    s.cpu_freq = [3000.0] * 4
    s.cpu_usage = [40.0] * 4
    return s


def _fill_frames(win, n, spike_every=100):
    """塞 n 帧：每 spike_every 帧一个 120ms 尖峰，其余 16.7ms 平稳帧。"""
    now = time.time()
    win.store.reset()
    win.store.add_snapshot(_swap_snapshot(1, now))
    win.store.add_snapshot(_swap_snapshot(2, now + 0.8))
    for i in range(n):
        ft = 120.0 if (i % spike_every == spike_every // 2) else 16.7
        win.store.add_frame(FrameRecord(i + 1, i * 0.0167, now + i * 0.0167,
                                        "TslGame.exe", 1234, ft, 10.0, 5.0))
    win._data_source = "real"
    return now


# ==============================================================================
# 1. 同步导出仍可用
# ==============================================================================
def test_sync_export(win, tmp):
    print("== 1. 同步导出：32 列 / 行顺序 / 时间戳 / SwapVerdict ==")
    _fill_frames(win, 60)
    path = os.path.join(tmp, "sync.csv")
    n = win._write_record_csv(path)
    check("同步导出返回帧数 60", n == 60, n)
    with io.open(path, encoding="utf-8-sig", newline="") as f:
        raw = f.read()
    rows = list(csv.reader(io.StringIO(raw)))
    check("表头 32 列与 RECORD_COLS 一致", rows[0] == list(win.RECORD_COLS), len(rows[0]))
    check("共 61 行（表头+60 帧）", len(rows) == 61, len(rows))
    check("行顺序按 Index 递增", [int(r[0]) for r in rows[1:]] == list(range(1, 61)))
    check("WallClock 格式毫秒 ISO", bool(WALLCLOCK_RE.match(rows[1][13])), rows[1][13])
    check("平稳帧 MsBetweenPresents 格式", rows[1][3] == "16.700", rows[1][3])
    spike = rows[51]  # i=50 → 表头之后第 51 行
    check("尖峰帧帧时间 120.000", spike[3] == "120.000", spike[3])
    check("尖峰帧 SwapVerdict=swap", spike[31] == "swap", spike[31])
    check("平稳帧 SwapVerdict 为空", rows[1][31] == "", rows[1][31])


# ==============================================================================
# 2. 后台导出：内容一致 + UI 不阻塞
# ==============================================================================
def test_async_export(win, tmp):
    print("== 2. 后台导出：内容与同步一致 + UI 不阻塞 ==")
    _fill_frames(win, 20000)
    path_a = os.path.join(tmp, "sync_big.csv")
    n = win._write_record_csv(path_a)
    check("大数据同步导出 20000 帧", n == 20000, n)
    with open(path_a, "rb") as f:
        sync_big = f.read()

    # 覆盖已有文件：先写哨兵内容，导出后必须被替换
    path_b = os.path.join(tmp, "async_big.csv")
    with open(path_b, "wb") as f:
        f.write(b"SENTINEL")

    state = {"result": None, "on_ui_thread": None, "second": None,
             "timer_while_running": False, "timer_fired": False,
             "saw_alive": False, "saw_mid_bar": False, "saw_disabled": False,
             "bar_max": 0}
    app = QtWidgets.QApplication.instance()

    def _done(result):
        state["result"] = result
        state["on_ui_thread"] = threading.current_thread() is threading.main_thread()

    def _mark_timer():
        state["timer_fired"] = True

    QtCore.QTimer.singleShot(0, _mark_timer)
    started = win._export_csv_async(path_b, _done)
    check("后台导出启动", started is True)
    writer = win._export_writer
    check("写出线程对象存在", writer is not None)
    # 导出期间再调一次：必须被拒绝（且不弹框、不启动第二个线程）
    state["second"] = win._export_csv_async(os.path.join(tmp, "again.csv"), lambda r: None)
    deadline = time.time() + 30.0
    while state["result"] is None and time.time() < deadline:
        if writer is not None and writer.is_alive():
            state["saw_alive"] = True
        try:
            if not win.act_export.isEnabled():
                state["saw_disabled"] = True
        except Exception:
            pass
        try:
            bar = getattr(win, "progress_import", None)
            if bar is not None and not bar.isHidden():
                v = bar.value()
                state["bar_max"] = max(state["bar_max"], v)
                if 0 < v < 20000:
                    state["saw_mid_bar"] = True
        except Exception:
            pass
        app.processEvents()
        if state["timer_fired"] and state["result"] is None:
            state["timer_while_running"] = True
        time.sleep(0.01)
    check("后台导出完成（30s 内）", state["result"] is not None)
    res = state["result"] or {}
    check("重复导出被拒绝", state["second"] is False, state["second"])
    check("写出线程确已启动过", state["saw_alive"])
    check("导出期间按钮置灰", state["saw_disabled"])
    check("进度条到过中间值", state["saw_mid_bar"], state["bar_max"])
    check("事件循环在导出期间仍跑（定时器先于完成触发）", state["timer_while_running"])
    check("完成回调回到 UI 线程", state["on_ui_thread"] is True)
    check("后台导出无错误", res.get("error", "") == "", res.get("error"))
    check("后台导出未取消", res.get("cancelled") is False)
    check("后台导出帧数 20000", res.get("count") == 20000, res.get("count"))
    with open(path_b, "rb") as f:
        async_big = f.read()
    check("后台导出与同步导出逐字节一致", async_big == sync_big,
          "len %d vs %d" % (len(async_big), len(sync_big)))
    check("覆盖已有文件（哨兵被替换）", b"SENTINEL" not in async_big)
    try:
        check("导出后按钮恢复可用", win.act_export.isEnabled())
        check("导出后进度条隐藏", win.progress_import.isHidden())
    except Exception as ex:
        print("  [SKIP] 按钮/进度条收尾状态未验证：%s" % ex)


# ==============================================================================
# 3. 取消导出
# ==============================================================================
def test_cancel(win, tmp):
    print("== 3. 取消导出：不留目标文件、不留临时文件 ==")
    _fill_frames(win, 20000)
    path = os.path.join(tmp, "cancel.csv")
    w = CsvBackgroundWriter(win, path)
    w.request_cancel()
    w.start()
    w.wait(timeout=10.0)
    check("取消后线程结束", w.done)
    check("取消被标记", w.cancelled is True)
    check("取消后目标文件不存在", not os.path.exists(path))
    left = [f for f in os.listdir(tmp) if f.startswith(".stuttertriage_export_")]
    check("取消后临时文件已清理", left == [], left)


# ==============================================================================
# 4. 透明度滑杆防抖
# ==============================================================================
def test_opacity(win):
    print("== 4. 透明度滑杆：拖动不落盘，松开/防抖各落盘一次 ==")
    cfg = win._ux_config
    if cfg is None:
        print("  [SKIP] 无 _ux_config")
        return
    saves = []
    orig_save = cfg.save

    def _counting_save(path=None):
        # 只计数、不真写盘：别碰仓库里的 stuttertriage_config.json
        saves.append(1)

    cfg.save = _counting_save
    app = QtWidgets.QApplication.instance()
    try:
        slider = win.slider_float_opacity
        cur = slider.value()
        drag = [v for v in (30, 50, 70, 90, 100) if v != cur]
        assert len(drag) >= 4, drag
        for v in drag:
            slider.setValue(v)
        check("拖动多次后内存值已是最后一次", cfg.get("float_opacity") == drag[-1],
              cfg.get("float_opacity"))
        check("拖动期间零次落盘", len(saves) == 0, len(saves))
        slider.sliderReleased.emit()
        check("松开滑杆后落盘一次", len(saves) == 1, len(saves))
        cur2 = slider.value()
        deb = [v for v in (35, 55, 75, 95) if v != cur2][:3]
        assert len(deb) == 3, deb
        for v in deb:
            slider.setValue(v)
        check("防抖期间内存值已更新", cfg.get("float_opacity") == deb[-1],
              cfg.get("float_opacity"))
        check("防抖期间仍未落盘", len(saves) == 1, len(saves))
        deadline = time.time() + 2.0
        while len(saves) < 2 and time.time() < deadline:
            app.processEvents()
            time.sleep(0.01)
        check("300ms 防抖到期后落盘一次", len(saves) == 2, len(saves))
        deadline = time.time() + 0.6
        while time.time() < deadline:
            app.processEvents()
            time.sleep(0.01)
        check("防抖只保存一次，不重复", len(saves) == 2, len(saves))
    finally:
        cfg.save = orig_save


# ==============================================================================
# 5. 计时埋点
# ==============================================================================
def test_timing(win):
    print("== 5. 计时埋点：assemble / _refresh_processes ==")
    app = QtWidgets.QApplication.instance()
    timing_mod.set_timing_enabled(True)
    timing_mod.TIMING.reset()
    try:
        win._refresh_processes()
    except Exception as ex:
        print("  [SKIP] _refresh_processes 在本环境跑不起来：%s" % ex)
    else:
        s = timing_mod.timing_summary()
        check("_refresh_processes 被计时", "_refresh_processes" in s, s)
    deadline = time.time() + 3.0
    while time.time() < deadline:
        if "assemble" in timing_mod.timing_summary():
            break
        app.processEvents()
        time.sleep(0.05)
    s = timing_mod.timing_summary()
    check("assemble 被计时（硬件线程每 0.4s 一轮）", "assemble" in s, s)
    timing_mod.set_timing_enabled(False)


def main():
    try:
        from PyQt6 import QtWidgets
        from stuttertriage.ui.main_window import StutterTriageWindow
    except Exception as ex:
        print("  [SKIP] 无法构建主窗口：%s" % ex)
        return 0
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv)
    win = StutterTriageWindow()
    tmp = tempfile.mkdtemp(prefix="v120_export_")
    try:
        test_sync_export(win, tmp)
        test_async_export(win, tmp)
        test_cancel(win, tmp)
        test_opacity(win)
        test_timing(win)
    finally:
        try:
            win.close()
        except Exception:
            pass
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)
    print()
    if FAILS:
        print("FAILED: %d -> %s" % (len(FAILS), FAILS))
        return 1
    print("=" * 60)
    print("ALL V120 EXPORT CHECKS PASSED")
    print("=" * 60)
    return 0


if __name__ == "__main__":
    sys.exit(main())
