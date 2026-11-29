# -*- coding: utf-8 -*-
"""时钟回拨防护：记住"见过的最晚日期"。

授权有效期按本机日期判断。用户把系统时间调回上月，就能让一份已到期的
授权"复活"。这里把见过的最晚日期记两处（文件 + 注册表），校验时取
「系统日期」与「最晚日期」中较晚者 —— 回拨不会让时间倒流。

局限（如实说明）
----------------
把两处记录都删掉、且一直冻结时钟，纯离线方案无法识破。这需要联网校时，
与"断网可用"冲突，因此不做。这里挡的是"临时调一下时间"的普通用户。
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import sys

from . import paths
from .store import atomic_write

__all__ = ["effective_today", "last_seen", "reset"]

_FILENAME = "clock.json"
_REG_PATH = r"Software\ZTi"
_REG_VALUE = "clock"


def _parse_day(value) -> _dt.date | None:
    if not isinstance(value, str):
        return None
    try:
        return _dt.date.fromisoformat(value)
    except ValueError:
        return None


def _read_candidates() -> list[_dt.date]:
    found: list[_dt.date] = []
    try:
        path = os.path.join(paths.appdata_dir(), _FILENAME)
    except Exception:
        path = None
    if path:
        try:
            with open(path, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
            day = _parse_day((data or {}).get("last_seen"))
            if day:
                found.append(day)
        except (OSError, ValueError, TypeError):
            pass
    if sys.platform == "win32":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _REG_PATH) as key:
                raw, _kind = winreg.QueryValueEx(key, _REG_VALUE)
            day = _parse_day(json.loads(raw).get("last_seen"))
            if day:
                found.append(day)
        except Exception:
            pass
    return found


def _write(day: _dt.date) -> None:
    text = json.dumps({"last_seen": day.isoformat()}, ensure_ascii=False)
    try:
        atomic_write(os.path.join(paths.appdata_dir(), _FILENAME), text)
    except Exception:
        pass
    if sys.platform == "win32":
        try:
            import winreg
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, _REG_PATH, 0,
                                    winreg.KEY_WRITE) as key:
                winreg.SetValueEx(key, _REG_VALUE, 0, winreg.REG_SZ, text)
        except Exception:
            pass


def last_seen() -> _dt.date | None:
    days = _read_candidates()
    return max(days) if days else None


def effective_today(today: _dt.date | None = None) -> _dt.date:
    """返回用于授权判定的"有效今天"：不会早于见过的最晚日期。"""
    now = today or _dt.date.today()
    seen = last_seen()
    effective = now if seen is None or seen <= now else seen
    if seen is None or effective > seen:
        try:
            _write(effective)
        except Exception:
            pass
    return effective


def reset() -> None:
    """仅供测试：清掉两处记录。"""
    try:
        path = os.path.join(paths.appdata_dir(), _FILENAME)
        if os.path.isfile(path):
            os.unlink(path)
    except Exception:
        pass
    if sys.platform == "win32":
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _REG_PATH, 0,
                                winreg.KEY_WRITE) as key:
                winreg.DeleteValue(key, _REG_VALUE)
        except Exception:
            pass
