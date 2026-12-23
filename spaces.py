from __future__ import annotations

import ctypes
import subprocess
import time
from typing import Any, Callable

import config


def _run_cgs_probe(wechat_pid: int) -> dict[str, Any]:
    """
    使用统一授权的同一个 Python.app（PyObjC/Quartz）只读查询 macOS Spaces 与微信主窗口所在桌面。
    """
    code = r"""
import ctypes, json, sys, Quartz, objc
from Foundation import NSArray

pid = int(sys.argv[1])
cgs = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
cgs.CGSMainConnectionID.restype = ctypes.c_uint32
cgs.CGSGetActiveSpace.argtypes = [ctypes.c_uint32]
cgs.CGSGetActiveSpace.restype = ctypes.c_uint64
cgs.CGSCopyManagedDisplaySpaces.argtypes = [ctypes.c_uint32]
cgs.CGSCopyManagedDisplaySpaces.restype = ctypes.c_void_p
cgs.CGSCopySpacesForWindows.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_void_p]
cgs.CGSCopySpacesForWindows.restype = ctypes.c_void_p

cid = cgs.CGSMainConnectionID()
active_space = int(cgs.CGSGetActiveSpace(cid))

displays = []
ptr = cgs.CGSCopyManagedDisplaySpaces(cid)
if ptr:
    spaces_info = objc.objc_object(c_void_p=ptr)
    for disp in spaces_info:
        cur_sp = int((disp.get("Current Space") or {}).get("ManagedSpaceID") or 0)
        sp_list = []
        for s in (disp.get("Spaces") or []):
            sp_list.append({
                "id": int(s.get("ManagedSpaceID") or 0),
                "type": int(s.get("type") or 0),
            })
        displays.append({
            "display_id": str(disp.get("Display Identifier") or ""),
            "current_space": cur_sp,
            "spaces": sp_list,
        })

# 定位微信主窗口（layer=0, 标题为微信/Weixin, 尺寸 >= 320x220）
all_w = Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionAll, Quartz.kCGNullWindowID) or []
on_w = Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionOnScreenOnly, Quartz.kCGNullWindowID) or []
on_ids = {int(w.get("kCGWindowNumber")) for w in on_w if w.get("kCGWindowNumber") is not None}

candidates = []
for w in all_w:
    if w.get("kCGWindowOwnerPID") != pid:
        continue
    if int(w.get("kCGWindowLayer", -1)) != 0:
        continue
    b = w.get("kCGWindowBounds") or {}
    width = float(b.get("Width", 0.0))
    height = float(b.get("Height", 0.0))
    title = str(w.get("kCGWindowName") or "")
    if title in ("微信", "Weixin") and width >= 320.0 and height >= 220.0:
        wid = int(w.get("kCGWindowNumber"))
        arr = NSArray.arrayWithArray_([wid])
        sp_ptr = cgs.CGSCopySpacesForWindows(cid, 0x7, objc.pyobjc_id(arr))
        w_spaces = [int(x) for x in objc.objc_object(c_void_p=sp_ptr)] if sp_ptr else []
        candidates.append({
            "window_id": wid,
            "title": title,
            "area": width * height,
            "onscreen": wid in on_ids,
            "spaces": w_spaces,
        })

wechat_win = max(candidates, key=lambda x: x["area"]) if candidates else None
print(json.dumps({
    "ok": True,
    "active_space": active_space,
    "displays": displays,
    "wechat_window": wechat_win,
}, ensure_ascii=False))
"""
    import json

    proc = subprocess.run(
        [config.get_authorized_python(), "-c", code, str(int(wechat_pid))],
        capture_output=True,
        text=True,
        timeout=12.0,
        env=config.build_py314_env(),
        check=False,
    )
    out = (proc.stdout or "").strip()
    if not out:
        return {"ok": False, "error": f"查询桌面 Space 失败 (rc={proc.returncode}): {(proc.stderr or '')[-200:]}"}
    for line in reversed(out.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            return json.loads(line)
    return {"ok": False, "error": f"无法解析 Space 信息: {out[-200:]}"}


def get_active_space_id() -> int:
    try:
        cgs = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        cgs.CGSMainConnectionID.restype = ctypes.c_uint32
        cgs.CGSGetActiveSpace.argtypes = [ctypes.c_uint32]
        cgs.CGSGetActiveSpace.restype = ctypes.c_uint64
        cid = cgs.CGSMainConnectionID()
        return int(cgs.CGSGetActiveSpace(cid))
    except Exception:
        return 0


def _is_ax_trusted_readonly() -> bool:
    """纯只读探测辅助功能权限（绝不弹窗）。"""
    try:
        app_services = ctypes.CDLL(
            "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
        )
        app_services.AXIsProcessTrusted.restype = ctypes.c_bool
        return bool(app_services.AXIsProcessTrusted())
    except Exception:
        return False


def _step_space_hotkey(direction: str) -> bool:
    """
    通过纯 Quartz/CoreGraphics CGEvent 发送系统级桌面切换快捷键（Control+Left / Control+Right）。
    严禁调用 osascript 或 System Events（杜绝 macOS 弹出 AppleEvents 自动化授权框），
    也不会激活任何应用窗口，避免微信抢前台焦点。
    若无辅助功能权限或 CGEvent 构造失败，直接返回 False 顺延等待，绝不弹窗。
    """
    if not _is_ax_trusted_readonly():
        return False

    keycode = 123 if direction == "left" else 124
    # kCGEventFlagMaskControl (0x00040000) | kCGEventFlagMaskSecondaryFn (0x00800000)
    flags = 0x00040000 | 0x00800000
    k_cg_hid_event_tap = 0
    k_cg_event_source_hid = 1

    cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")

    cg.CGEventSourceCreate.argtypes = [ctypes.c_int32]
    cg.CGEventSourceCreate.restype = ctypes.c_void_p
    cg.CGEventCreateKeyboardEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint16, ctypes.c_bool]
    cg.CGEventCreateKeyboardEvent.restype = ctypes.c_void_p
    cg.CGEventSetFlags.argtypes = [ctypes.c_void_p, ctypes.c_uint64]
    cg.CGEventSetFlags.restype = None
    cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
    cg.CGEventPost.restype = None
    cf.CFRelease.argtypes = [ctypes.c_void_p]
    cf.CFRelease.restype = None

    source = None
    ev_down = None
    ev_up = None
    try:
        source = cg.CGEventSourceCreate(k_cg_event_source_hid)
        ev_down = cg.CGEventCreateKeyboardEvent(source, keycode, True)
        ev_up = cg.CGEventCreateKeyboardEvent(source, keycode, False)
        if not ev_down or not ev_up:
            return False
        cg.CGEventSetFlags(ev_down, flags)
        cg.CGEventSetFlags(ev_up, flags)
        cg.CGEventPost(k_cg_hid_event_tap, ev_down)
        time.sleep(0.04)
        cg.CGEventPost(k_cg_hid_event_tap, ev_up)
        return True
    except Exception:
        return False
    finally:
        for obj in (ev_up, ev_down, source):
            if obj:
                try:
                    cf.CFRelease(obj)
                except Exception:
                    pass


def switch_to_space(
    target_space_id: int,
    displays: list[dict[str, Any]],
    *,
    step_wait: float = 0.65,
    max_extra_steps: int = 2,
) -> dict[str, Any]:
    """
    从当前桌面平滑步进切换到目标 target_space_id，不激活微信前台。
    """
    cur_space = get_active_space_id()
    if cur_space == target_space_id:
        return {"ok": True, "switched": False, "from_space": cur_space, "to_space": target_space_id}

    # 找到包含 target_space_id 的显示器及其桌面顺序
    target_order: list[int] = []
    for d in displays:
        ids = [int(s["id"]) for s in d.get("spaces", []) if int(s.get("id") or 0) > 0]
        if target_space_id in ids and cur_space in ids:
            target_order = ids
            break

    if not target_order:
        return {
            "ok": False,
            "error": f"当前桌面 {cur_space} 与目标桌面 {target_space_id} 不在同一显示器桌面列表中",
        }

    cur_idx = target_order.index(cur_space)
    tgt_idx = target_order.index(target_space_id)
    delta = tgt_idx - cur_idx
    direction = "right" if delta > 0 else "left"
    planned_steps = abs(delta)

    steps_done = 0
    max_steps = planned_steps + max_extra_steps
    while steps_done < max_steps:
        if get_active_space_id() == target_space_id:
            return {
                "ok": True,
                "switched": True,
                "from_space": cur_space,
                "to_space": target_space_id,
                "steps": steps_done,
            }
        # 动态重算方向，避免中途漂移
        now_sp = get_active_space_id()
        if now_sp in target_order:
            now_idx = target_order.index(now_sp)
            if now_idx == tgt_idx:
                return {
                    "ok": True,
                    "switched": True,
                    "from_space": cur_space,
                    "to_space": target_space_id,
                    "steps": steps_done,
                }
            direction = "right" if tgt_idx > now_idx else "left"

        if not _step_space_hotkey(direction):
            return {"ok": False, "error": f"系统桌面切换快捷键执行失败 (direction={direction})"}
        steps_done += 1

        deadline = time.time() + step_wait
        while time.time() < deadline:
            if get_active_space_id() == target_space_id:
                time.sleep(0.25)
                return {
                    "ok": True,
                    "switched": True,
                    "from_space": cur_space,
                    "to_space": target_space_id,
                    "steps": steps_done,
                }
            time.sleep(0.08)

    final_sp = get_active_space_id()
    return {
        "ok": final_sp == target_space_id,
        "switched": final_sp != cur_space,
        "from_space": cur_space,
        "to_space": final_sp,
        "steps": steps_done,
        "error": "" if final_sp == target_space_id else f"切换后停留在 Space {final_sp}，未到达目标 Space {target_space_id}",
    }


def run_in_wechat_space_while_idle(
    *,
    wechat_pid: int,
    idle_fn: Callable[[], float],
    min_idle_seconds: float,
    action_fn: Callable[[], dict[str, Any]],
) -> dict[str, Any]:
    """
    防复发闭环：
      1. 再次核实当前键鼠空闲 >= min_idle_seconds，否则立即放弃切换，绝不打扰用户；
      2. 查出原桌面 origin_space 与微信主窗口所在桌面 wechat_space；
      3. 不激活微信前台，仅短暂切换到 wechat_space；
      4. 执行纯后台发送 action_fn()；
      5. 若整个发送期间用户未触碰键鼠，自动切回 origin_space 还原桌面现场。
    """
    idle_before = float(idle_fn())
    if idle_before < float(min_idle_seconds):
        return {
            "ok": False,
            "error_code": "window_on_other_space",
            "error": f"键鼠空闲仅 {idle_before:.1f} 秒（需满 {min_idle_seconds:.0f} 秒才允许自动切桌面），继续顺延等待",
            "space_switched": False,
        }

    probe = _run_cgs_probe(wechat_pid)
    if not probe.get("ok"):
        return {
            "ok": False,
            "error_code": "window_on_other_space",
            "error": probe.get("error") or "无法探测微信所在桌面空间",
            "space_switched": False,
        }

    origin_space = int(probe.get("active_space") or 0)
    displays = probe.get("displays") or []
    wx_win = probe.get("wechat_window")
    if not wx_win or not wx_win.get("spaces"):
        return {
            "ok": False,
            "error_code": "window_on_other_space",
            "error": "未找到可映射的微信主窗口桌面空间",
            "space_switched": False,
        }

    # 如果已经在当前桌面，直接执行
    wx_spaces = [int(s) for s in wx_win["spaces"]]
    if origin_space in wx_spaces:
        res = action_fn()
        return {**res, "space_switched": False, "origin_space": origin_space, "wechat_space": origin_space}

    wechat_space = wx_spaces[0]
    sw_to = switch_to_space(wechat_space, displays)
    if not sw_to.get("ok"):
        return {
            "ok": False,
            "error_code": "window_on_other_space",
            "error": f"尝试切往微信桌面 Space {wechat_space} 失败：{sw_to.get('error')}",
            "space_switched": False,
            "origin_space": origin_space,
            "wechat_space": wechat_space,
        }

    # 等待 WindowServer 完成该 Space 窗口表面映射
    time.sleep(0.45)
    settled_at = time.time()
    restored_origin = False
    try:
        res = action_fn()
    finally:
        # 判断发送期间用户是否动过键鼠：
        # 纯后台发送不触发物理 HID 事件，因此若用户未动键鼠，idle_after 应接近 (now - settled_at)
        elapsed_since_switch = max(0.0, time.time() - settled_at)
        idle_after = float(idle_fn())
        user_remained_idle = idle_after >= max(1.5, elapsed_since_switch - 1.2)
        if origin_space > 0 and origin_space != wechat_space and user_remained_idle:
            sw_back = switch_to_space(origin_space, displays)
            restored_origin = bool(sw_back.get("ok"))

    return {
        **res,
        "space_switched": True,
        "origin_space": origin_space,
        "wechat_space": wechat_space,
        "restored_origin_space": restored_origin,
    }
