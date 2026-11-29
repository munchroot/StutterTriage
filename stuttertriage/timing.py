# -*- coding: utf-8 -*-

"""轻量耗时埋点（v1.2.0 优化第一步：先跑分，再动手）。

用法：
    from .timing import timed

    @timed("inspect")
    def inspect(...):
        ...

或：
    with timed("update_series"):
        ...

默认关闭：只有环境变量 ``STUTTERTRIAGE_TIMING=1`` 才开启，
正式版不受任何影响。关闭时 ``timed`` 的开销只有一个布尔判断，
不调用计时器、不写日志、不分配统计结构。

开启后，每个热点累计调用次数、总耗时、最大单次耗时，
用 ``timing_summary()`` 取回，或用 ``log_timing_summary()`` 写进
现有的 ``DIAG`` 日志（``%USERPROFILE%\\.stuttertriage\\``），
供 py-spy 实测对照。线程安全（只在开启时加锁）。
"""

import os
import threading
import time

_ENV_KEY = "STUTTERTRIAGE_TIMING"


def _env_enabled():
    return os.environ.get(_ENV_KEY, "").strip().lower() in ("1", "true", "yes", "on")


class _TimingStats:
    """每热点累计统计（仅开启时使用）。"""

    def __init__(self):
        self.enabled = _env_enabled()
        self._lock = threading.Lock()
        self._data = {}

    def set_enabled(self, enabled):
        with self._lock:
            self.enabled = bool(enabled)

    def record(self, name, elapsed_ms):
        with self._lock:
            st = self._data.get(name)
            if st is None:
                st = self._data[name] = {"calls": 0, "total_ms": 0.0, "max_ms": 0.0}
            st["calls"] += 1
            st["total_ms"] += elapsed_ms
            if elapsed_ms > st["max_ms"]:
                st["max_ms"] = elapsed_ms

    def summary(self):
        with self._lock:
            out = {}
            for name, st in self._data.items():
                calls = st["calls"]
                out[name] = {
                    "calls": calls,
                    "total_ms": round(st["total_ms"], 3),
                    "avg_ms": round(st["total_ms"] / calls, 3) if calls else 0.0,
                    "max_ms": round(st["max_ms"], 3),
                }
            return out

    def reset(self):
        with self._lock:
            self._data.clear()


TIMING = _TimingStats()


def set_timing_enabled(enabled):
    """运行期开关埋点（默认关闭；环境变量只决定初始值）。"""
    TIMING.set_enabled(enabled)


def timing_enabled():
    return TIMING.enabled


def timing_summary():
    """返回 {hotspot: {calls, total_ms, avg_ms, max_ms}}，开启时才有内容。"""
    return TIMING.summary()


def log_timing_summary():
    """把累计统计写进现有 DIAG 日志（开启且有数据时才写一行汇总）。"""
    if not TIMING.enabled:
        return
    data = TIMING.summary()
    if not data:
        return
    try:
        from .utils import DIAG

        parts = ["%s: %d 次/avg %.2fms/max %.2fms" % (
            name, st["calls"], st["avg_ms"], st["max_ms"])
            for name, st in sorted(data.items())]
        DIAG.note("timing", " | ".join(parts))
    except Exception:
        pass


class timed:
    """计时上下文管理器 + 装饰器（关闭时零计时器调用）。"""

    def __init__(self, name):
        self._name = name
        self._start = 0.0

    def __enter__(self):
        if TIMING.enabled:
            self._start = time.perf_counter()
        return self

    def __exit__(self, exc_type, exc, tb):
        if TIMING.enabled and self._start:
            TIMING.record(self._name, (time.perf_counter() - self._start) * 1000.0)
        return False

    def __call__(self, func):
        def wrapper(*args, **kwargs):
            if not TIMING.enabled:
                return func(*args, **kwargs)
            start = time.perf_counter()
            try:
                return func(*args, **kwargs)
            finally:
                TIMING.record(self._name, (time.perf_counter() - start) * 1000.0)

        wrapper.__name__ = getattr(func, "__name__", "timed")
        wrapper.__doc__ = getattr(func, "__doc__", None)
        return wrapper
