# -*- coding: utf-8 -*-
"""运行环境自检：调试器、跟踪器、注入痕迹。

设计原则
--------
1. **永不抛异常**：这是启动路径上的代码，任何一条检测失败都只算"没检测到"；
2. **不弹窗、不退出**：检测结果只影响字体密钥的推导（见 fonts.py），
   程序本身照常启动。误判的最坏后果是"这次没有手写字体"，不是打不开；
3. **源码态放行**：开发时开着调试器跑测试是常态，只有打包态才严格。
   需要强制严格时设 `ZTI_HARDEN_STRICT=1`。

为什么要做
----------
AI 辅助破解的典型流程是：附加调试器 / 用 frida 挂进程 → dump 解密后的 TTF
或密钥。反调试挡不住高手，但能把"一键脚本"变成"要专门写注入器"，成本差一个
数量级。它与完整性自检、密钥封套叠加，构成三道独立的门槛。
"""

from __future__ import annotations

import sys
import threading

__all__ = ["report", "runtime_ok", "reset_cache", "STRICT_ENV"]

STRICT_ENV = "ZTI_HARDEN_STRICT"

# 只在"被注入/被调试"时才出现的模块名。保持精简，宁可漏报不误报。
_WATCHED_MODULES = (
    "pdb", "bdb", "debugpy", "pydevd", "pydevd_frame_eval",
    "ptvsd", "frida", "frida_tools", "coverage", "pyinstrument",
    "line_profiler", "memory_profiler",
)

_CACHE: dict | None = None
_LOCK = threading.Lock()


def _windows_debugger() -> bool:
    """Win32 调试器检测：本进程被调试、或存在远程调试器。"""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        from ctypes import wintypes as wt
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        if k32.IsDebuggerPresent():
            return True
        present = wt.BOOL(0)
        if k32.CheckRemoteDebuggerPresent(
                k32.GetCurrentProcess(), ctypes.byref(present)) and present.value:
            return True
    except Exception:
        return False
    return False


def _tracing_flags() -> list[str]:
    """Python 层的跟踪器 / 性能分析器 / sys.monitoring 工具。"""
    flags: list[str] = []
    try:
        if sys.gettrace() is not None:
            flags.append("settrace")
    except Exception:
        pass
    try:
        if sys.getprofile() is not None:
            flags.append("setprofile")
    except Exception:
        pass
    try:
        if threading.gettrace() is not None:      # 3.10+
            flags.append("thread_settrace")
    except Exception:
        pass
    try:
        if threading.getprofile() is not None:
            flags.append("thread_setprofile")
    except Exception:
        pass
    try:
        monitoring = sys.monitoring                # 3.12+
        for tool_id in range(6):
            try:
                if monitoring.get_tool(tool_id) is not None:
                    flags.append("monitoring:%d" % tool_id)
            except Exception:
                continue
    except Exception:
        pass
    return flags


def _module_flags() -> list[str]:
    flags = []
    for name in _WATCHED_MODULES:
        if name in sys.modules:
            flags.append("module:" + name)
    return flags


def _environment_flags() -> list[str]:
    import os
    flags = []
    if os.environ.get("PYTHONINSPECT"):
        flags.append("env:PYTHONINSPECT")
    if os.environ.get("ZTI_DEBUG_ATTACH"):        # 作者自己排障用，默认不设
        flags.append("env:ZTI_DEBUG_ATTACH")
    return flags


def report(refresh: bool = False) -> dict:
    """汇总一次环境自检结果（进程内缓存）。

    返回 {"ok": 是否干净, "flags": 命中项, "debugger": 是否检测到调试器}
    """
    global _CACHE
    with _LOCK:
        if _CACHE is not None and not refresh:
            return dict(_CACHE)

        flags: list[str] = []
        try:
            if _windows_debugger():
                flags.append("win32_debugger")
        except Exception:
            pass
        for collector in (_tracing_flags, _module_flags, _environment_flags):
            try:
                flags.extend(collector())
            except Exception:
                continue

        result = {
            "ok": not flags,
            "flags": sorted(set(flags)),
            "debugger": "win32_debugger" in flags,
        }
        _CACHE = result
        return dict(result)


def runtime_ok(force: bool = False) -> bool:
    """当前环境是否可信。

    · 源码态 → True（开发/测试不受影响），除非显式设置严格模式；
    · 打包态 → 没有任何命中项才算 True；
    · force=True → 连源码态也做真实检测（后台看门狗用）。
    """
    import os
    try:
        from . import paths
        frozen = paths.is_frozen()
    except Exception:
        frozen = bool(getattr(sys, "frozen", False))
    strict = os.environ.get(STRICT_ENV) == "1"
    if not frozen and not strict and not force:
        return True
    try:
        # 刷新一次：防止启动后才附加调试器/注入脚本
        return bool(report(refresh=True)["ok"])
    except Exception:
        return False


def reset_cache() -> None:
    global _CACHE
    with _LOCK:
        _CACHE = None
