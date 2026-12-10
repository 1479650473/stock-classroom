# -*- coding: utf-8 -*-
"""内存守卫：在跑重活之前看一眼系统内存，避免被 Windows 直接杀掉（静默死亡）。

**为什么需要（2026-10-30 定位）**
本机物理内存只有 **13.9 GB**。10-29 晚的 run 在 19:13 被
`STATUS_CONTROL_C_EXIT(0xC000013A)` 终止、没有 exit 行、marker 停在 `running` ——
系统日志里同一时段有多条 `Resource-Exhaustion-Detector (2004)`：
```
python.exe (30196) consumed 9,470,935,040 bytes
cs2.exe    (38624) consumed 7,175,540,736 bytes   ← 用户同时在玩游戏
NVIDIA Overlay...  consumed 2,849,525,760 bytes
```
→ 提交内存打满，Windows 开始杀进程。**不是代码 bug，是资源不足被杀**；
但表现为"静默死亡"，非常难查。同类事件在 10-24 也出现过（3 个 python 合计 23 GB）。

本模块提供：
  * `state()`          —— 物理/提交内存快照
  * `log_state(lg,tag)` —— 把内存写进管线日志（便于事故复盘）
  * `require(step)`     —— 内存不足时返回 False，让调用方**优雅跳过**而不是被杀
"""
from __future__ import annotations

import ctypes
import os


class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


GB = 1024.0 ** 3


def state() -> dict:
    """返回物理/提交内存快照（GB）。任何异常都退化为空 dict，绝不抛出。"""
    try:
        st = _MEMORYSTATUSEX()
        st.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
            return {}
        return {
            "total_gb": round(st.ullTotalPhys / GB, 2),
            "avail_gb": round(st.ullAvailPhys / GB, 2),
            "load_pct": int(st.dwMemoryLoad),
            "commit_total_gb": round(st.ullTotalPageFile / GB, 2),
            "commit_avail_gb": round(st.ullAvailPageFile / GB, 2),
            "rss_mb": round(_rss_mb(), 0),
        }
    except Exception:  # noqa: BLE001
        return {}


def _rss_mb() -> float:
    try:
        import psutil  # 可能没装
        return psutil.Process(os.getpid()).memory_info().rss / 1048576
    except Exception:  # noqa: BLE001
        pass
    try:  # Windows: 用 GetProcessMemoryInfo 太啰嗦，退化为 0
        return 0.0
    except Exception:  # noqa: BLE001
        return 0.0


def log_state(lg, tag: str = "") -> dict:
    s = state()
    if s and lg is not None:
        lg.info("内存[%s]: 物理可用 %.2f/%.2f GB (负载 %d%%)｜提交可用 %.2f/%.2f GB｜本进程 %.0f MB",
                tag or "-", s.get("avail_gb", 0), s.get("total_gb", 0), s.get("load_pct", 0),
                s.get("commit_avail_gb", 0), s.get("commit_total_gb", 0), s.get("rss_mb", 0))
    return s


def require(step: str, min_avail_gb: float = 1.2, min_commit_gb: float = 2.0, lg=None) -> bool:
    """内存是否够跑这一步。不够 → 记 WARNING 并返回 False（调用方应跳过而不是硬跑）。"""
    s = state()
    if not s:
        return True
    ok = (s["avail_gb"] >= min_avail_gb) and (s["commit_avail_gb"] >= min_commit_gb)
    if not ok and lg is not None:
        lg.warning("⚠️ 内存不足，跳过 %s：物理可用 %.2f GB(需%.1f) 提交可用 %.2f GB(需%.1f) "
                   "→ 继续跑有被系统 OOM 杀掉的风险（2026-10-29 事故）",
                   step, s["avail_gb"], min_avail_gb, s["commit_avail_gb"], min_commit_gb)
    return ok


if __name__ == "__main__":
    import json
    print(json.dumps(state(), ensure_ascii=False, indent=1))
