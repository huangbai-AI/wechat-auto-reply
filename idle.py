from __future__ import annotations

import ctypes
import re
import subprocess
from typing import Any

_CG = None
_K_CG_EVENT_SOURCE_COMBINED_SESSION_STATE = 0
_K_CG_ANY_INPUT_EVENT_TYPE = 0xFFFFFFFF
_WECHAT_BUNDLE_ID = "com.tencent.xinWeChat"
_WECHAT_NAMES = {"微信", "WeChat", "Weixin"}
_BUNDLE_RE = re.compile(r'"CFBundleIdentifier"\s*=\s*"([^"]*)"')
_NAME_RE = re.compile(r'"LSDisplayName"\s*=\s*"([^"]*)"')
_PID_RE = re.compile(r'"pid"\s*=\s*(\d+)')


def _load_cg():
    global _CG
    if _CG is None:
        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        cg.CGEventSourceSecondsSinceLastEventType.argtypes = [ctypes.c_int32, ctypes.c_uint32]
        cg.CGEventSourceSecondsSinceLastEventType.restype = ctypes.c_double
        _CG = cg
    return _CG


def get_hid_idle_seconds() -> float:
    """Return seconds since the last keyboard/mouse/HID event on macOS via Quartz CoreGraphics."""
    try:
        cg = _load_cg()
        secs = float(
            cg.CGEventSourceSecondsSinceLastEventType(
                _K_CG_EVENT_SOURCE_COMBINED_SESSION_STATE,
                _K_CG_ANY_INPUT_EVENT_TYPE,
            )
        )
        return max(0.0, secs)
    except Exception:
        # 无法读取时保守返回 0（视为正在操作，防止误撞车）
        return 0.0


def get_frontmost_app() -> dict[str, Any]:
    """
    通过 macOS 原生 lsappinfo 只读获取当前前台应用信息（纯只读、~8ms、零弹窗、零 AppleEvents）。
    """
    try:
        front_proc = subprocess.run(
            ["/usr/bin/lsappinfo", "front"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        asn = (front_proc.stdout or "").strip()
        if front_proc.returncode != 0 or not asn:
            return {"bundle_id": "", "name": "", "pid": 0, "is_wechat": True, "error": "lsappinfo_front_empty"}

        info_proc = subprocess.run(
            ["/usr/bin/lsappinfo", "info", "-only", "bundleid", "-only", "name", "-only", "pid", asn],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
        out = info_proc.stdout or ""
        m_bid = _BUNDLE_RE.search(out)
        m_name = _NAME_RE.search(out)
        m_pid = _PID_RE.search(out)
        bundle_id = m_bid.group(1).strip() if m_bid else ""
        name = m_name.group(1).strip() if m_name else ""
        pid = int(m_pid.group(1)) if m_pid else 0
        is_wx = (bundle_id == _WECHAT_BUNDLE_ID) or (name in _WECHAT_NAMES)
        return {
            "bundle_id": bundle_id,
            "name": name,
            "pid": pid,
            "is_wechat": is_wx,
        }
    except Exception as exc:
        # 探测异常时保守视为微信在前台，走键鼠空闲避让防撞车
        return {"bundle_id": "", "name": "", "pid": 0, "is_wechat": True, "error": str(exc)}


def is_wechat_frontmost() -> bool:
    """判断当前前台焦点应用是否为微信（仅微信在前台时才需担心后台输入与本人打字串字）。"""
    return bool(get_frontmost_app().get("is_wechat", True))
