# -*- coding: utf-8 -*-
"""
v1.2.0 界面层优化回归测试（P0-2 曲线增量 / P1-3 去重 / 问 AI 不落盘）。

覆盖：
  B1 曲线增量追加 vs 全量计算结果一致（同一帧序列两种路径画出的点一致，
     含窗口滑出 3000 点上限的滑动分支）
  B2 视角切换 / 手动缩放后仍全量正确（切 ms 后曲线与红点和全新全量一致；
     手动缩放后刷新不改视野、数据仍长；再切视角恢复自动轴）
  B3 轴范围节流：峰值变化 ≤5% 时 Y 轴不重设，>5% 时重设；X 轴仍跟随最新帧
  B4 无新帧时 update_series 跳过 setData（只在有新帧进入时刷新）
  B5 KVRow / FpsCard / BottleneckBar / VramSplitBar / _set_cells 去重后
     “值变了必刷、值没变不写”（计数断言）；主题切换时仍强制重刷
  B6 一键问 AI 不再落盘：_on_ask_ai 不调 _write_record_csv，提示词直接由
     内存统计生成，窗口拿到的 csv_path 为空

无显示器环境可跑：先设 QT_QPA_PLATFORM=offscreen 再 import pyqtgraph。
运行：python tests\\test_v120_ui.py
（scripts/test.ps1 自动发现 tests/*.py，无需另行登记。）
"""
import os
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import numpy as np
import pyqtgraph as pg
from PyQt6 import QtWidgets
from PyQt6.QtCore import Qt

from stuttertriage.models import FrameRecord, HardwareSnapshot
from stuttertriage.ui import chart as C

fails = []
skips = []


def check(name, cond, detail=""):
    print("  [%s] %s %s" % ("PASS" if cond else "FAIL", name, detail))
    if not cond:
        fails.append(name)


def skip(name, reason=""):
    print("  [SKIP] %s %s" % (name, reason))
    skips.append(name)


def approx(a, b, tol=1e-6):
    return abs(float(a) - float(b)) <= tol


def frames_fps(fps_list, idx0=0):
    """按每帧帧率造 FrameRecord（frametime = 1000 / fps）。"""
    out = []
    for i, f in enumerate(fps_list):
        ft = 1000.0 / float(f)
        out.append(FrameRecord(idx0 + i, i * ft, 1700000000.0 + i * ft,
                               "game.exe", 1234, ft, hw_seq=i))
    return out


def ranges(chart):
    """(xmin, xmax, ymin, ymax) 实测视野。"""
    vb = chart.plot_widget.getPlotItem().getViewBox()
    r = vb.viewRange()
    return (r[0][0], r[0][1], r[1][0], r[1][1])


def curve_xy(chart):
    x = chart.curve.xData
    y = chart.curve.yData
    if x is None or y is None:
        return None, None
    return np.asarray(x, dtype=np.float64), np.asarray(y, dtype=np.float64)


def count_calls(obj, method_name):
    """给实例方法包一层计数器，返回 (calls_dict, restore_fn)。"""
    orig = getattr(obj, method_name)
    calls = {"n": 0}

    def _counted(*a, **k):
        calls["n"] += 1
        return orig(*a, **k)

    try:
        setattr(obj, method_name, _counted)
    except Exception as ex:
        return None, None, ex
    return calls, (lambda: setattr(obj, method_name, orig)), None


app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv)
print("pyqtgraph %s / Qt offscreen" % pg.__version__)

# ==============================================================================
# B1) 增量追加 vs 全量：同一帧序列两种路径画出的点一致
# ==============================================================================
print("=" * 72)
print("B1) 增量追加 vs 全量计算结果一致")
print("=" * 72)
# 320 帧：100fps 基线，每 50 帧一次 20fps 真顿挫（应打红点）
seq = []
for i in range(320):
    seq.append(20.0 if (i % 50 == 49) else 100.0)
frames = frames_fps(seq)

ch_full = C.FpsChart()
ch_full.resize(900, 400)
ch_full.update_series(frames, 90.0, None)

ch_inc = C.FpsChart()
ch_inc.resize(900, 400)
for cut in (100, 160, 240, 320):
    ch_inc.update_series(frames[:cut], 90.0, None)

fx, fy = curve_xy(ch_full)
ix, iy = curve_xy(ch_inc)
check("增量 vs 全量：曲线 x 一致", fx is not None and ix is not None
      and fx.shape == ix.shape and np.array_equal(fx, ix),
      "full=%s inc=%s" % (None if fx is None else fx.shape,
                          None if ix is None else ix.shape))
check("增量 vs 全量：曲线 y 一致（平滑值逐点一致，允 1e-9 浮点舍入）",
      fy is not None and iy is not None
      and fy.shape == iy.shape and np.allclose(fy, iy, atol=1e-9, rtol=0),
      "max|dy|=%.6g" % (float(np.max(np.abs(fy - iy))) if fy is not None and iy is not None and fy.shape == iy.shape else -1))
check("增量 vs 全量：红点坐标一致",
      ch_full.drop_points() == ch_inc.drop_points(),
      "full=%d inc=%d" % (len(ch_full.drop_points()), len(ch_inc.drop_points())))
check("增量 vs 全量：红点确实打出来了", len(ch_full.drop_points()) >= 5,
      "n=%d" % len(ch_full.drop_points()))
check("增量 vs 全量：轴范围一致", ranges(ch_full) == ranges(ch_inc),
      "full=%s inc=%s" % (ranges(ch_full), ranges(ch_inc)))

# 滑动分支：3200 帧分 8 批喂，窗口滑出 3000 点上限；与一次全量对比
seq2 = []
for i in range(3200):
    seq2.append(25.0 if (i % 211 == 210) else 120.0)
frames2 = frames_fps(seq2)
ch_full2 = C.FpsChart()
ch_full2.resize(900, 400)
ch_full2.update_series(frames2, 110.0, None)
ch_inc2 = C.FpsChart()
ch_inc2.resize(900, 400)
for cut in range(400, 3201, 400):
    ch_inc2.update_series(frames2[:cut], 110.0, None)
fx2, fy2 = curve_xy(ch_full2)
ix2, iy2 = curve_xy(ch_inc2)
check("滑动窗口：曲线点数一致（上限 3000）",
      fx2 is not None and ix2 is not None and fx2.shape == ix2.shape == (3000,),
      "full=%s inc=%s" % (None if fx2 is None else fx2.shape,
                          None if ix2 is None else ix2.shape))
check("滑动窗口：曲线 x 一致",
      fx2 is not None and ix2 is not None and np.array_equal(fx2, ix2))
check("滑动窗口：曲线 y 一致（允 1e-9 浮点舍入）",
      fy2 is not None and iy2 is not None and np.allclose(fy2, iy2, atol=1e-9, rtol=0),
      "max|dy|=%.6g" % (float(np.max(np.abs(fy2 - iy2))) if fy2 is not None and iy2 is not None and fy2.shape == iy2.shape else -1))
check("滑动窗口：红点坐标一致",
      ch_full2.drop_points() == ch_inc2.drop_points(),
      "full=%d inc=%d" % (len(ch_full2.drop_points()), len(ch_inc2.drop_points())))
check("滑动窗口：轴范围一致", ranges(ch_full2) == ranges(ch_inc2),
      "full=%s inc=%s" % (ranges(ch_full2), ranges(ch_inc2)))
ch_full.close()
ch_inc.close()
ch_full2.close()
ch_inc2.close()

# ==============================================================================
# B2) 视角切换 / 手动缩放后仍全量正确
# ==============================================================================
print()
print("=" * 72)
print("B2) 视角切换 / 手动缩放后仍全量正确")
print("=" * 72)
ch_a = C.FpsChart()
ch_a.resize(900, 400)
ch_a.update_series(frames[:100], 90.0, None)
ch_a.update_series(frames[:200], 90.0, None)
ch_a.set_mode(C.MODE_MS)
ch_b = C.FpsChart()
ch_b.resize(900, 400)
ch_b.update_series(frames[:200], 90.0, None)
ch_b.set_mode(C.MODE_MS)
ax, ay = curve_xy(ch_a)
bx, by = curve_xy(ch_b)
check("切 ms：增量喂过再切 vs 全量喂完再切，曲线 y 一致",
      ay is not None and by is not None and ay.shape == by.shape
      and np.array_equal(ay, by))
check("切 ms：红点一致", ch_a.drop_points() == ch_b.drop_points(),
      "a=%d b=%d" % (len(ch_a.drop_points()), len(ch_b.drop_points())))
check("切 ms：Y 扩到 (0,55)（50ms 尖峰，见 A7）", approx(ranges(ch_a)[2], 0.0) and approx(ranges(ch_a)[3], 55.0),
      "r=%s" % (ranges(ch_a),))
check("切 ms：参考虚线可见", all(ln.isVisible() for ln in ch_a.ms_ref_lines))
ch_a.set_mode(C.MODE_FPS)
check("切回 FPS：参考虚线隐藏", not any(ln.isVisible() for ln in ch_a.ms_ref_lines))

ch_z = C.FpsChart()
ch_z.resize(900, 400)
ch_z.update_series(frames[:120], 90.0, None)
vb = ch_z.plot_widget.getPlotItem().getViewBox()
vb.setXRange(20, 40, padding=0.0)
vb.setYRange(30, 70, padding=0.0)
vb.sigRangeChangedManually.emit([True, True])     # 等价于滚轮/拖拽
r_before = ranges(ch_z)
ch_z.update_series(frames[:140], 90.0, None)      # 增量追加 20 帧
r_after = ranges(ch_z)
zx, _zy = curve_xy(ch_z)
check("手动缩放：刷新后视野保持手动范围",
      all(approx(a, b, 1.0) for a, b in zip(r_after, r_before)), "r=%s" % (r_after,))
check("手动缩放：曲线数据仍在长（120→140 点）",
      zx is not None and zx.shape == (140,), None if zx is None else zx.shape)
ch_z.set_mode(C.MODE_MS)
check("手动缩放后切视角：恢复自动轴（Y 0~55，50ms 尖峰）",
      approx(ranges(ch_z)[2], 0.0) and approx(ranges(ch_z)[3], 55.0),
      "r=%s" % (ranges(ch_z),))
ch_a.close()
ch_b.close()
ch_z.close()

# ==============================================================================
# B3) 轴范围节流：峰值变化 ≤5% 不重设 Y，>5% 才重设
# ==============================================================================
print()
print("=" * 72)
print("B3) 轴范围节流（Y 轴 5% 阈值）")
print("=" * 72)
ch_t = C.FpsChart()
ch_t.resize(900, 400)
ch_t.update_series(frames_fps([100.0] * 100), 100.0, peak_fps=130.0)
r1 = ranges(ch_t)
check("峰值 130 → Y 上限 149.5", approx(r1[3], 149.5), "r=%s" % (r1,))
ch_t.update_series(frames_fps([100.0] * 100 + [135.0] * 20), 100.0, peak_fps=135.0)
r2 = ranges(ch_t)
check("峰值 130→135（+3.8% ≤5%）：Y 不重设",
      approx(r2[3], 149.5), "r=%s" % (r2,))
check("峰值变化时 X 轴仍跟随最新帧", approx(r2[1], 119.0), "r=%s" % (r2,))
ch_t.update_series(frames_fps([100.0] * 100 + [135.0] * 20 + [200.0] * 10), 100.0,
                   peak_fps=200.0)
r3 = ranges(ch_t)
check("峰值 135→200（>5%）：Y 重设为 230", approx(r3[3], 230.0), "r=%s" % (r3,))
ch_t.close()

# ==============================================================================
# B4) 无新帧时跳过 setData
# ==============================================================================
print()
print("=" * 72)
print("B4) 无新帧时 update_series 跳过 setData")
print("=" * 72)
ch_s = C.FpsChart()
ch_s.resize(900, 400)
ch_s.update_series(frames[:150], 90.0, None)
cc, restore_c, err_c = count_calls(ch_s.curve, "setData")
sc, restore_s, err_s = count_calls(ch_s.scatter, "setData")
if err_c is not None or err_s is not None:
    skip("计数包装不可用（setData 无法包计数）", "%s / %s" % (err_c, err_s))
else:
    ch_s.update_series(frames[:150], 90.0, None)   # 同样的数据再喂一次
    check("同样帧再喂一次：curve.setData 不调", cc["n"] == 0, "n=%d" % cc["n"])
    check("同样帧再喂一次：scatter.setData 不调", sc["n"] == 0, "n=%d" % sc["n"])
    ch_s.update_series(frames[:160], 90.0, None)   # 有新帧 → 必须刷
    check("追加 10 帧：curve.setData 调了", cc["n"] >= 1, "n=%d" % cc["n"])
    check("追加 10 帧：scatter.setData 调了", sc["n"] >= 1, "n=%d" % sc["n"])
    restore_c()
    restore_s()
ch_s.close()

# ==============================================================================
# B5) 去重：值变了必刷、值没变不写；主题切换时仍强制重刷
# ==============================================================================
print()
print("=" * 72)
print("B5) KVRow / 卡片 / 瓶颈条 / _set_cells 去重")
print("=" * 72)
from stuttertriage.ui.gauge import BottleneckBar, FpsCard, VramSplitBar
from stuttertriage.ui.kv import KVRow
from stuttertriage.ui.pages import _Page, _set_cells
import stuttertriage.theme as TH

row = KVRow("平均帧", size=13, role="val")
tc, restore_tc, err_tc = count_calls(row.lbl_value, "setText")
sc2, restore_sc2, err_sc2 = count_calls(row.lbl_value, "setStyleSheet")
if err_tc is not None or err_sc2 is not None:
    skip("KVRow 计数包装不可用", "%s / %s" % (err_tc, err_sc2))
else:
    row.set_value("88")
    n_text_1, n_css_1 = tc["n"], sc2["n"]
    row.set_value("88")                       # 同值同角色
    check("KVRow 同值再写：setText 不调", tc["n"] == n_text_1,
          "n=%d->%d" % (n_text_1, tc["n"]))
    check("KVRow 同值再写：setStyleSheet 不调", sc2["n"] == n_css_1,
          "n=%d->%d" % (n_css_1, sc2["n"]))
    row.set_value("89")                       # 值变了
    check("KVRow 值变了：setText 调了", tc["n"] == n_text_1 + 1,
          "n=%d" % tc["n"])
    row.set_value("89", role="bad")           # 角色变了（值没变）
    check("KVRow 角色变了：样式重刷", sc2["n"] > n_css_1, "n=%d" % sc2["n"])
    check("KVRow 显示值正确", row.value_text() == "89", row.value_text())
    # 主题切换时强制重刷：找两个数值色不同的预设
    presets = list(TH.THEME_PRESETS.values())
    pair = None
    for i in range(len(presets)):
        for j in range(len(presets)):
            if presets[i].val != presets[j].val:
                pair = (presets[i], presets[j])
                break
        if pair:
            break
    if pair is None:
        skip("主题切换重刷：没有数值色不同的两个预设")
    else:
        row.set_value("42", role="val")
        row.restyle(pair[0])
        css_a = row.lbl_value.styleSheet()
        row.restyle(pair[1])
        css_b = row.lbl_value.styleSheet()
        check("KVRow 主题切换：数值色跟随新主题",
              pair[1].val in css_b and css_a != css_b,
              "a=%s b=%s" % (css_a, css_b))
    restore_tc()
    restore_sc2()

card = FpsCard("平均帧", role="accent")
fc, restore_fc, err_fc = count_calls(card.lbl_value, "setText")
if err_fc is not None:
    skip("FpsCard 计数包装不可用", "%s" % err_fc)
else:
    card.set_value("88", "副文本")
    n1 = fc["n"]
    card.set_value("88", "副文本")
    check("FpsCard 同值再写：setText 不调", fc["n"] == n1, "n=%d->%d" % (n1, fc["n"]))
    card.set_value("89", "副文本")
    check("FpsCard 值变了：setText 调了", fc["n"] == n1 + 1, "n=%d" % fc["n"])
    restore_fc()

bn = BottleneckBar()
bu, restore_bu, err_bu = count_calls(bn, "update")
if err_bu is not None:
    skip("BottleneckBar 计数包装不可用", "%s" % err_bu)
else:
    bn.set_state(50.0, 40.0, "gpu")
    n1 = bu["n"]
    bn.set_state(50.0, 40.0, "gpu")
    check("瓶颈条同值再写：update 不调", bu["n"] == n1, "n=%d->%d" % (n1, bu["n"]))
    bn.set_state(50.2, 40.1, "gpu")          # 变化 ≤0.5 个百分点
    check("瓶颈条微变 ≤0.5：update 不调", bu["n"] == n1, "n=%d" % bu["n"])
    check("瓶颈条微变后存的值是最新的", bn.gpu == 50.2 and bn.cpu == 40.1,
          "gpu=%s cpu=%s" % (bn.gpu, bn.cpu))
    bn.set_state(60.0, 40.0, "gpu")          # 变化 >0.5
    check("瓶颈条变化 >0.5：update 调了", bu["n"] == n1 + 1, "n=%d" % bu["n"])
    bn.set_state(60.0, 40.0, "cpu")          # 方向变了
    check("瓶颈条方向变了：update 调了", bu["n"] == n1 + 2, "n=%d" % bu["n"])
    restore_bu()

sp = VramSplitBar()
su, restore_su, err_su = count_calls(sp, "update")
if err_su is not None:
    skip("VramSplitBar 计数包装不可用", "%s" % err_su)
else:
    sp.set_split(4096.0, 8192.0, 0.0, "ok")
    n1 = su["n"]
    sp.set_split(4096.0, 8192.0, 0.0, "ok")
    check("显存条同值再写：update 不调", su["n"] == n1, "n=%d->%d" % (n1, su["n"]))
    sp.set_split(4096.2, 8192.0, 0.0, "ok")  # 变化 ≤0.5MB
    check("显存条微变 ≤0.5MB：update 不调", su["n"] == n1, "n=%d" % su["n"])
    sp.set_split(5000.0, 8192.0, 0.0, "ok")
    check("显存条变化 >0.5MB：update 调了", su["n"] == n1 + 1, "n=%d" % su["n"])
    restore_su()

# _set_cells：前景色去重
table = QtWidgets.QTableWidget(0, 2)
cells = [[("a", "#ff0000"), ("b", None)], [("c", None), ("d", "#00ff00")]]
_set_cells(table, cells)
item00 = table.item(0, 0)
item01 = table.item(0, 1)
d0, restore_d0, err_d0 = count_calls(item00, "setData")
t0, restore_t0, err_t0 = count_calls(item00, "setText")
if err_d0 is not None or err_t0 is not None:
    skip("_set_cells 计数包装不可用", "%s / %s" % (err_d0, err_t0))
else:
    _set_cells(table, cells)                  # 完全相同的格子再写一次
    check("_set_cells 同值再写：setData 不调", d0["n"] == 0, "n=%d" % d0["n"])
    check("_set_cells 同值再写：setText 不调", t0["n"] == 0, "n=%d" % t0["n"])
    cells2 = [[("a", "#00ff00"), ("b", None)], [("c", None), ("d", "#00ff00")]]
    _set_cells(table, cells2)                 # 只改 (0,0) 的前景色
    check("_set_cells 前景色变了：setData 调了", d0["n"] == 1, "n=%d" % d0["n"])
    check("_set_cells 前景色变了：setText 不调（文本没变）", t0["n"] == 0,
          "n=%d" % t0["n"])
    check("_set_cells 新前景色已写入",
          item00.data(Qt.ItemDataRole.ForegroundRole).name().lower() == "#00ff00",
          "%s" % item00.data(Qt.ItemDataRole.ForegroundRole))
    restore_d0()
    restore_t0()

# _Page.set_verdict：同结论不重刷样式，改级别重刷
page = _Page()
vc, restore_vc, err_vc = count_calls(page.lbl_verdict, "setStyleSheet")
if err_vc is not None:
    skip("_Page 计数包装不可用", "%s" % err_vc)
else:
    page.set_verdict("🟢 正常", "ok", "")
    n1 = vc["n"]
    page.set_verdict("🟢 正常", "ok", "")
    check("set_verdict 同结论再写：样式不重刷", vc["n"] == n1, "n=%d->%d" % (n1, vc["n"]))
    page.set_verdict("🟢 正常", "danger", "")
    check("set_verdict 级别变了：样式重刷", vc["n"] > n1, "n=%d" % vc["n"])
    restore_vc()

# ==============================================================================
# B6) 一键问 AI 不再落盘
# ==============================================================================
print()
print("=" * 72)
print("B6) 一键问 AI 不再落盘（内存统计直出提示词）")
print("=" * 72)
try:
    from stuttertriage.ui.main_window import StutterTriageWindow
    import stuttertriage.ui.main_window as mw
except Exception as ex:
    skip("无法构建主窗口", "%s" % ex)
    mw = None
if mw is not None:
    win = StutterTriageWindow()
    now = time.time()
    s = HardwareSnapshot(1)
    s.ts = now
    s.pf_usage_pct = 77.0
    s.page_in = 90.0
    s.disk_read_ms = 28.0
    s.disk_queue = 3.0
    s.dwm_cpu = 9.0
    s.cpu_total = 55.0
    s.cpu0_usage = 70.0
    s.mem_avail_mb = 1500.0
    s.cpu_freq = [3000.0] * 4
    s.cpu_usage = [55.0] * 4
    win.store.add_snapshot(s)
    for i in range(60):
        ft = 120.0 if i == 30 else 16.7
        win.store.add_frame(FrameRecord(i + 1, i * 0.0167, now + i * 0.0167,
                                        "TslGame.exe", 1234, ft, 10.0, 5.0))
    win._data_source = "real"

    captured = {}
    write_calls = {"n": 0}

    class _FakeDialog(object):
        def __init__(self, parent=None):
            captured["created"] = True

        def set_content(self, p, s, c):
            captured["prompt"] = p
            captured["short"] = s
            captured["csv"] = c

        def exec(self):
            captured["exec"] = True
            return 0

    def _recording_write(path):
        write_calls["n"] += 1
        return 0

    old_dialog = mw.AskAiDialog
    old_write = win._write_record_csv
    mw.AskAiDialog = _FakeDialog
    win._write_record_csv = _recording_write
    try:
        win._on_ask_ai()
    finally:
        mw.AskAiDialog = old_dialog
        win._write_record_csv = old_write
    check("问 AI：窗口弹出来了", captured.get("exec") is True)
    check("问 AI：没有调 _write_record_csv（不落盘）", write_calls["n"] == 0,
          "n=%d" % write_calls["n"])
    check("问 AI：窗口拿到的 csv_path 为空", captured.get("csv") == "",
          "%r" % captured.get("csv"))
    check("问 AI：提示词已生成（含统计数字）",
          bool(captured.get("prompt")) and "平均" in captured["prompt"],
          (captured.get("prompt") or "")[:40])
    check("问 AI：提示词里不再提已导出 CSV",
          "逐帧原始数据已导出" not in (captured.get("prompt") or ""),
          (captured.get("prompt") or "")[:80])
    win.close()

print()
print("=" * 72)
if fails:
    print("FAILED CHECKS: %s" % fails)
    sys.exit(1)
print("ALL V1.2.0 UI TESTS PASSED (skipped: %d)" % len(skips))
print("=" * 72)
