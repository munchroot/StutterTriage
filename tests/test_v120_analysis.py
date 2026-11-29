# -*- coding: utf-8 -*-
"""
v1.2.0 数据层优化回归测试（P0-1 / P0-3 + 计时埋点）。

钉住的东西（诊断口径不变）：
  1. 同样输入下 12 维归因判定（inspect 12 行 + session_correlations
     7 项）与改前口径一致 —— 用固定合成会话把每项的命中数/置信度/
     每行 severity 钉死；
  2. 增量尖峰索引 vs 全量计算结果一致 —— 同一会话分段喂（中途调
     session_correlations）与一次性全量喂，结果逐字相等；窗口挤出、
     基线下降重建、基线上升超集过滤三种路径都对照全量；
  3. visible_frames / game_frames 改前改后返回内容一致 —— 尾部切片
     与全量切片等价，summary_metrics() 与显式传全量列表等价；
  4. 一次 inspect 内 _swap_kind 只对每尖峰帧算一次（swapdiag.sample
     调用次数 == 尖峰数，而不是 2× 尖峰数）；
  5. 计时埋点默认关闭、只加装饰器不改逻辑。

运行： python tests/test_v120_analysis.py
（Windows 专属部分无，CI 的 core 套件自动发现本文件。）
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

try:
    sys.stdout.reconfigure(errors="replace")
except Exception:
    pass

from stuttertriage import swapdiag                               # noqa: E402
from stuttertriage.analysis import FrameStore, SnapshotDiffInspector  # noqa: E402
from stuttertriage.models import FrameRecord, HardwareSnapshot   # noqa: E402
from stuttertriage.stats import window_stats                     # noqa: E402
from stuttertriage.timing import TIMING, set_timing_enabled, timing_summary  # noqa: E402

FAILS = []


def check(name, cond, detail=""):
    print("  [%s] %s %s" % ("OK  " if cond else "FAIL", name, detail))
    if not cond:
        FAILS.append(name)


# ==============================================================================
# 合成会话：100 帧，5 个尖峰（j=10/30/50/70/90，ft=60ms），其余平稳 16.67ms
# 每个尖峰同时命中 6 项归因（着色器爆发 / CPU0 拥堵 / 显存溢出 /
# 内存换入压力 / GPU 饥饿 / 内存交换），DWM 不命中 —— 7 项里 6 项 5/5。
# ==============================================================================
def _snap(seq, ts, spike=False):
    s = HardwareSnapshot(seq)
    s.ts = ts
    s.cpu_usage = [20.0, 15.0, 15.0, 15.0]
    s.cpu_freq = [4000.0, 4000.0, 4000.0, 4000.0]
    s.cpu0_usage = 20.0
    s.cpu_total = 25.0
    s.vram_total = 8 * 1024 ** 3
    s.vram_dedicated = 2 * 1024 ** 3
    s.vram_nonlocal = 64 * 1024 * 1024
    s.page_in = 1.0
    s.page_out = 0.5
    s.pf_usage_pct = 10.0
    s.disk_read_ms = 1.0
    s.disk_write_ms = 1.0
    s.disk_queue = 0.0
    s.dwm_cpu = 1.0
    s.cache_new_files = 0
    s.cache_new_mb = 0.0
    s.gpu_clock = 1800.0
    s.gpu_eng = {"engtype_3D": 0.8}
    s.io_read_mb = 10.0
    s.io_by_name = {}
    s.io_top = []
    s.net_rx_mb = 5.0
    s.net_tx_mb = 1.0
    s.pagein_top = []
    if spike:
        s.cpu_usage = [95.0, 10.0, 10.0, 10.0]
        s.cpu0_usage = 95.0
        s.vram_dedicated = int(7.6 * 1024 ** 3)
        s.vram_nonlocal = 300 * 1024 * 1024
        s.page_in = 120.0
        s.page_out = 45.0
        s.pf_usage_pct = 85.0
        s.disk_read_ms = 42.0
        s.disk_write_ms = 15.0
        s.disk_queue = 7.0
        s.dwm_cpu = 2.0
        s.cache_new_files = 20
        s.cache_new_mb = 3.0
        s.io_read_mb = 150.0
        s.io_by_name = {"game.exe": (150.0, 0.0, 0.0)}
        s.io_top = [("Game.exe", 150.0)]
        s.pagein_top = [("Game.exe", 50.0)]
    return s


def _prime_baseline(store, base_ft=16.67):
    """直接置基线字段（不走 update_baseline，避免 EMA 漂移让对照失真）。"""
    b = store.baseline
    b.base_frametime = base_ft
    b.base_fps = 1000.0 / base_ft if base_ft > 0 else 0.0
    b.base_gpu_busy_ratio = 0.9
    b.base_cpu_busy_ratio = 0.5
    b.base_page_in = 1.0
    b.base_vram_nonlocal = 0.0
    b.base_pf_usage_pct = 10.0
    b.base_disk_read_ms = 1.0
    b.base_disk_write_ms = 1.0
    b.base_dwm_cpu = 1.0
    b.base_cache_files = 0.0
    b.base_gpu_clock = 1800.0
    b.base_io_read_mb = 10.0
    b.base_net_rx_mb = 5.0
    b.base_core_freq = [4000.0, 4000.0, 4000.0, 4000.0]


def _session_frames():
    """返回 (frames, snaps)：frames 是待喂的 FrameRecord，snaps 是同 ts 快照。"""
    frames = []
    snaps = []
    for j in range(100):
        ts = 1000.0 + j * 0.1
        spike = j in (10, 30, 50, 70, 90)
        ft = 60.0 if spike else 16.67
        gpu_busy = 5.0 if spike else 15.0
        frames.append(FrameRecord(j + 1, j * 0.1, ts, "Game.exe", 1, ft,
                                  gpu_busy, 8.0))
        snaps.append(_snap(j + 1, ts, spike=spike))
    return frames, snaps


def _build(store, frames, snaps, settle=True):
    """按顺序喂快照+帧；settle=True 时补一条收尾快照，让快照覆盖最晚
    尖峰的 ±1s 证据窗口（归因缓存的 settled 条件）。"""
    for f, s in zip(frames, snaps):
        store.add_snapshot(s)
        store.add_frame(f)
    if settle:
        tail = _snap(10000, snaps[-1].ts + 1.5)
        store.add_snapshot(tail)
    return store


def _new_store(base_ft=16.67, **kw):
    st = FrameStore(**kw)
    _prime_baseline(st, base_ft)
    return st


def _spike_frame(store):
    for f in store.frames:
        if f.frametime >= 30.0:
            return f
    return None


# ==============================================================================
# 1. 诊断口径钉死：7 项归因 + inspect 12 行
# ==============================================================================
def test_correlation_values():
    print("== 1. 会话级归因 7 项口径（5 个尖峰，6 项全中）==")
    frames, snaps = _session_frames()
    st = _build(_new_store(), frames, snaps)
    corr = st.session_correlations()
    check("尖峰总数 5", corr.get("着色器编译爆发", {}).get("total") == 5, str(corr))
    for name in ("着色器编译爆发", "CPU0 拥堵", "显存溢出", "内存换入压力",
                 "GPU 饥饿", "内存交换(磁盘)"):
        c = corr.get(name)
        check("%s 5/5 置信度高" % name,
              c is not None and c["hits"] == 5 and abs(c["rate"] - 1.0) < 1e-9
              and c["confidence"] == "高", str(c))
    check("桌面合成 DWM 不命中（不在结果里）", "桌面合成 DWM" not in corr, str(corr))
    check("增量尖峰索引恰好 5 个", len(st._spike_index) == 5, len(st._spike_index))
    check("帧数 <30 返回空", FrameStore().session_correlations() == {})


def test_inspect_rows():
    print("== 2. inspect 12 行判定口径 ==")
    frames, snaps = _session_frames()
    st = _build(_new_store(), frames, snaps)
    f = _spike_frame(st)
    rows = SnapshotDiffInspector.inspect(f, st)
    check("12 行", len(rows) == 12, len(rows))
    dims = [r.dim for r in rows]
    check("维度顺序不变",
          dims[0].startswith("帧表现") and dims[3].startswith("显存溢出")
          and dims[5].startswith("着色器编译活动")
          and dims[10].startswith("会话级归因置信度")
          and dims[11].startswith("内存-磁盘交换"), str(dims))
    expect_sev = ["DANGER", "DANGER", "DANGER", "DANGER", "DANGER", "DANGER",
                  "DANGER", "NORMAL", "NORMAL", "DANGER", "NORMAL", "DANGER"]
    got_sev = [r.severity for r in rows]
    check("每行 severity 与口径一致", got_sev == expect_sev, str(got_sev))
    check("第 11 行含会话级证据 6 项",
          "会话级证据" in rows[10].verdict and "5/5" in rows[10].verdict,
          rows[10].verdict[:80])
    check("第 11 行尖峰总数 5", "共 5 次卡顿" in rows[10].cur, rows[10].cur)
    check("第 12 行指向内存交换", "内存-磁盘交换" in rows[11].verdict,
          rows[11].verdict[:60])


def _rows_sig(rows):
    return [(r.dim, r.cur, r.base, r.delta, r.verdict, r.severity) for r in rows]


# ==============================================================================
# 2. 增量索引 vs 全量：分段喂 / 挤出 / 基线升降
# ==============================================================================
def test_segmented_vs_full():
    print("== 3. 分段喂 vs 一次全量喂（增量索引与全量一致）==")
    frames, snaps = _session_frames()
    # 分段：每喂一段就调一次 session_correlations（走增量路径）
    seg = _new_store()
    for lo, hi in ((0, 35), (35, 66), (66, 100)):
        for f, s in zip(frames[lo:hi], snaps[lo:hi]):
            seg.add_snapshot(s)
            seg.add_frame(f)
        seg.session_correlations()
    seg.add_snapshot(_snap(10000, 1000.0 + 99 * 0.1 + 1.5))  # 只补收尾快照
    full = _build(_new_store(), frames, snaps)
    check("分段算 == 全量算", seg.session_correlations() == full.session_correlations(),
          "%s vs %s" % (seg.session_correlations(), full.session_correlations()))
    fs = _spike_frame(seg)
    ff = _spike_frame(full)
    check("分段 inspect 12 行 == 全量 inspect 12 行",
          _rows_sig(SnapshotDiffInspector.inspect(fs, seg))
          == _rows_sig(SnapshotDiffInspector.inspect(ff, full)))


def test_eviction_vs_reference():
    print("== 4. 窗口挤出 vs 只喂尾部 60 帧的对照 ==")
    frames, snaps = _session_frames()
    evict = _build(_new_store(max_frames=60), frames, snaps)
    ref = _new_store(max_frames=60)
    for s in snaps:
        ref.add_snapshot(s)
    for f in frames[40:]:
        ref.add_frame(f)
    ref.add_snapshot(_snap(10000, snaps[-1].ts + 1.5))
    check("挤出后尖峰索引剩 3 个", len(evict._spike_index) == 3,
          len(evict._spike_index))
    check("挤出算 == 尾部对照算",
          evict.session_correlations() == ref.session_correlations(),
          "%s vs %s" % (evict.session_correlations(), ref.session_correlations()))
    check("挤出后 visible 全量仍是最后 60 帧",
          len(evict.visible_frames(None)) == 60
          and evict.visible_frames(None)[0].idx == 41)


def test_baseline_drop_rebuild():
    print("== 5. 基线下降重建索引 vs 预置低基线全量 ==")
    frames, snaps = _session_frames()
    low = _build(_new_store(base_ft=8.33), frames, snaps)
    drop = _build(_new_store(), frames, snaps)
    drop.baseline.base_frametime = 8.33
    drop.baseline.base_fps = 1000.0 / 8.33
    drop._corr_cache = None  # 模拟 update_baseline 清缓存
    check("基线下降后 == 预置低基线",
          drop.session_correlations() == low.session_correlations(),
          "%s vs %s" % (drop.session_correlations(), low.session_correlations()))
    check("下降后索引全量重建（100 个尖峰）", len(drop._spike_index) == 100,
          len(drop._spike_index))
    check("下降后尖峰总数 100",
          drop.session_correlations().get("着色器编译爆发", {}).get("total") == 100)


def test_baseline_rise_superset():
    print("== 6. 基线上升超集过滤（不重建也精确）==")
    frames, snaps = _session_frames()
    high = _build(_new_store(base_ft=33.34), frames, snaps)
    rise = _build(_new_store(), frames, snaps)
    rise.baseline.base_frametime = 33.34
    rise.baseline.base_fps = 1000.0 / 33.34
    rise._corr_cache = None
    check("基线上升后无尖峰", rise.session_correlations() == {},
          str(rise.session_correlations()))
    check("上升后 == 预置高基线",
          rise.session_correlations() == high.session_correlations())


def test_cache_hit_on_plain_frames():
    print("== 7. 普通帧只追加不重算（缓存命中）==")
    frames, snaps = _session_frames()
    st = _build(_new_store(), frames, snaps)
    out1 = st.session_correlations()
    out2 = st.session_correlations()
    check("无变化时返回同一缓存对象", out1 is out2)
    ver = st._spike_version
    for i in range(10):  # 追加 10 帧平稳帧：版本号不变、结果不变
        ts = 1010.0 + i * 0.1
        st.add_snapshot(_snap(20000 + i, ts))
        st.add_frame(FrameRecord(1000 + i, 10.0 + i * 0.1, ts, "Game.exe", 1,
                                 16.67, 15.0, 8.0))
    check("平稳帧不碰尖峰版本号", st._spike_version == ver,
          "%d vs %d" % (st._spike_version, ver))
    check("追加平稳帧后仍命中同一缓存", st.session_correlations() is out1)
    # 追加一个尖峰帧：缓存失效，结果变化
    ts = 1011.5
    st.add_snapshot(_snap(30000, ts, spike=True))
    st.add_frame(FrameRecord(2000, 11.5, ts, "Game.exe", 1, 60.0, 5.0, 8.0))
    out3 = st.session_correlations()
    check("新尖峰进入后重算（总数 6）",
          out3.get("着色器编译爆发", {}).get("total") == 6, str(out3))
    check("重算结果是新对象", out3 is not out1)


def test_swap_kind_cached_per_call():
    print("== 8. 一次 inspect 内 _swap_kind 每尖峰帧只算一次 ==")
    frames, snaps = _session_frames()
    st = _build(_new_store(), frames, snaps)
    orig_sample = swapdiag.sample
    calls = {"n": 0}

    def counting(snaps_arg, *a, **kw):
        calls["n"] += 1
        return orig_sample(snaps_arg, *a, **kw)

    swapdiag.sample = counting
    try:
        st._corr_cache = None
        st.session_correlations()
    finally:
        swapdiag.sample = orig_sample
    check("sample 调用次数 == 尖峰数 5（改前是 10）", calls["n"] == 5,
          "calls=%d" % calls["n"])


# ==============================================================================
# 3. visible_frames / game_frames / 尾部切片等价
# ==============================================================================
def test_tail_equivalence():
    print("== 9. visible/game 尾部切片与全量等价 ==")
    st = FrameStore()
    for i in range(60):
        app = ["Game.exe", "dwm.exe", "Other.exe"][i % 3]
        st.add_frame(FrameRecord(i + 1, i * 0.016, 1000.0 + i * 0.016, app, 1,
                                 16.67, 10.0, 5.0))
    full = st.visible_frames(None)
    check("tail 全量 == 全量", st.tail_frames(None, 1000) == full)
    check("tail 10 == 全量[-10:]", st.tail_frames(None, 10) == full[-10:])
    check("tail 单进程 == 全量[-5:]",
          st.tail_frames("Game.exe", 5) == st.visible_frames("Game.exe")[-5:])
    check("tail 多选 == 合并[-5:]",
          st.tail_frames(["Game.exe", "Other.exe"], 5)
          == st.visible_frames(["Game.exe", "Other.exe"])[-5:])
    check("game 尾部 == game 全量[-7:]",
          st.game_frames_tail(7) == st.game_frames()[-7:])
    check("game 剔除 dwm", all(f.app != "dwm.exe" for f in st.game_frames())
          and len(st.game_frames()) == 40, len(st.game_frames()))
    check("tail 空目标为空", st.tail_frames("Nope.exe", 5) == [])
    check("tail n=0 为空", st.tail_frames(None, 0) == [])
    check("多选排序缓存：两次结果相等",
          st.visible_frames(["Game.exe", "Other.exe"])
          == st.visible_frames(["Other.exe", "Game.exe"]))
    # 多选缓存失效：新帧进入后必须出现在结果里
    before = len(st.visible_frames(["Game.exe", "Other.exe"]))
    st.add_frame(FrameRecord(61, 1.0, 1001.0, "Game.exe", 1, 16.67, 10.0, 5.0))
    after = st.visible_frames(["Game.exe", "Other.exe"])
    check("多选缓存随分片变化失效", len(after) == before + 1, len(after))
    # 返回的是新 list：调用方改动不得污染内部
    v = st.visible_frames("Game.exe")
    v.append("junk")
    check("改动返回列表不污染内部", len(st.visible_frames("Game.exe")) == len(v) - 1)
    # summary_metrics：None 与显式全量列表等价
    m_none = st.summary_metrics()
    m_full = st.summary_metrics(st.visible_frames(None))
    check("summary_metrics() == summary_metrics(全量)",
          m_none == m_full, "%s vs %s" % (m_none, m_full))


# ==============================================================================
# 4. 计时埋点：默认关闭，只加装饰器
# ==============================================================================
def test_timing_probe():
    print("== 10. 计时埋点（默认关、开启后计数、不改结果）==")
    frames, snaps = _session_frames()
    st = _build(_new_store(), frames, snaps)
    was = TIMING.enabled
    try:
        set_timing_enabled(False)
        check("默认关闭（未设环境变量时）", not TIMING.enabled
              or os.environ.get("STUTTERTRIAGE_TIMING", "").strip().lower()
              in ("1", "true", "yes", "on"))
        plain = [FrameRecord(i, i * 0.01, 1000.0 + i * 0.01, "g.exe", 1, 16.67)
                 for i in range(50)]
        off = window_stats(plain)
        TIMING.reset()
        set_timing_enabled(True)
        on = window_stats(plain)
        f = _spike_frame(st)
        SnapshotDiffInspector.inspect(f, st)
        s = timing_summary()
        check("开启后 window_stats 被计数",
              s.get("window_stats", {}).get("calls", 0) >= 1, str(s))
        check("开启后 inspect 被计数",
              s.get("inspect", {}).get("calls", 0) >= 1, str(s))
        check("埋点不改变 window_stats 结果",
              off["avg_fps"] == on["avg_fps"] and off["dropped"] == on["dropped"])
    finally:
        set_timing_enabled(was)
        TIMING.reset()


def main():
    test_correlation_values()
    test_inspect_rows()
    test_segmented_vs_full()
    test_eviction_vs_reference()
    test_baseline_drop_rebuild()
    test_baseline_rise_superset()
    test_cache_hit_on_plain_frames()
    test_swap_kind_cached_per_call()
    test_tail_equivalence()
    test_timing_probe()
    print()
    if FAILS:
        print("FAILED: %d -> %s" % (len(FAILS), FAILS))
        return 1
    print("=" * 60)
    print("ALL V1.2.0 ANALYSIS CHECKS PASSED")
    print("=" * 60)
    return 0


if __name__ == "__main__":
    sys.exit(main())
