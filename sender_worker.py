"""
纯后台静默发送子进程（统一由已授权的同一个 Python.app 运行）。
严禁切前台、严禁移动鼠标、严禁 Cmd+F 全局搜索。
通过 target_window_context 锁定微信主聊天窗口，避免被公众号/弹窗等副窗口截走后台输入。
内置三项窗口边界自愈：
  1. 放宽微信主窗口最小识别尺寸至 320x220，若高度 < 400 则通过 AX 在后台静默增高至 >= 420（不切前台）；
  2. 放宽后台侧栏滚动步数，覆盖置顶会话后的联系人；
  3. 当会话暂时不在当前侧栏视野（如切到非聊天标签或列表下滚）时，后台静默点击「聊天」图标并将列表滚回顶部后再试。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from typing import Any

# 硬编码锁死纯后台模式，绝不允许回退到 auto 或 foreground
os.environ["WECHAT_MCP_DELIVERY_MODE"] = "background"

from wechat_mcp import mcp_server  # noqa: E402
from wechat_mcp import wechat_accessibility  # noqa: E402
from wechat_mcp import wechat_input  # noqa: E402
from wechat_mcp import wechat_vision  # noqa: E402
from wechat_mcp.wechat_errors import WeChatOperationError, find_wechat_operation_error  # noqa: E402

RELAXED_MIN_WIDTH = 320.0
RELAXED_MIN_HEIGHT = 220.0
SAFE_MIN_OPERABLE_WIDTH = 480.0
SAFE_MIN_OPERABLE_HEIGHT = 420.0


def _ax_resize_main_window_if_small(pid: int, win: dict[str, Any]) -> bool:
    """
    若微信主窗口被缩得过小（例如 height < 400 导致侧栏或输入框不可见），
    纯后台通过 AXUIElementSetAttributeValue(kAXSizeAttribute) 微调尺寸，不激活前台、不抢焦点。
    """
    bounds = win.get("bounds")
    if bounds is None:
        return False
    cur_w = float(getattr(bounds, "width", 0.0))
    cur_h = float(getattr(bounds, "height", 0.0))
    if cur_w >= 460.0 and cur_h >= 400.0:
        return False

    target_w = max(cur_w, SAFE_MIN_OPERABLE_WIDTH)
    target_h = max(cur_h, SAFE_MIN_OPERABLE_HEIGHT)
    try:
        from ApplicationServices import (
            AXUIElementCopyAttributeValue,
            AXUIElementCreateApplication,
            AXUIElementSetAttributeValue,
            AXValueCreate,
            AXValueGetValue,
            kAXValueCGPointType,
            kAXValueCGSizeType,
        )
        from CoreFoundation import CGSize

        app = AXUIElementCreateApplication(int(pid))
        err, ax_wins = AXUIElementCopyAttributeValue(app, "AXWindows", None)
        if err != 0 or not ax_wins:
            return False

        best_ax_win = None
        best_dist = float("inf")
        wx_x = float(getattr(bounds, "x", 0.0))
        wx_y = float(getattr(bounds, "y", 0.0))
        wx_title = str(win.get("title") or "")

        for ax_w in ax_wins:
            _, t = AXUIElementCopyAttributeValue(ax_w, "AXTitle", None)
            _, p_val = AXUIElementCopyAttributeValue(ax_w, "AXPosition", None)
            _, s_val = AXUIElementCopyAttributeValue(ax_w, "AXSize", None)
            if p_val is None or s_val is None:
                continue
            ok_p, pt = AXValueGetValue(p_val, kAXValueCGPointType, None)
            ok_s, sz = AXValueGetValue(s_val, kAXValueCGSizeType, None)
            if not ok_p or not ok_s:
                continue
            dist = abs(float(pt.x) - wx_x) + abs(float(pt.y) - wx_y) + abs(float(sz.width) - cur_w) + abs(float(sz.height) - cur_h)
            if wx_title and str(t or "") == wx_title:
                dist -= 50.0
            if dist < best_dist:
                best_dist = dist
                best_ax_win = ax_w

        if best_ax_win is None:
            return False
        new_size_val = AXValueCreate(kAXValueCGSizeType, CGSize(target_w, target_h))
        if new_size_val is None:
            return False
        set_err = AXUIElementSetAttributeValue(best_ax_win, "AXSize", new_size_val)
        return int(set_err) == 0
    except Exception:
        return False


def _find_main_wechat_window_relaxed(pid: int) -> dict[str, Any]:
    """
    放宽微信主窗口最小尺寸阈值（320x220）的查找器，避免用户临时把微信窗口拖矮/拖窄时误报找不到主窗口；
    若主窗口高度低于 400pt，后台静默通过 AX 调高至 >=420pt（不激活前台）。
    """
    windows = wechat_vision.list_wechat_windows(pid)
    titled_std = [
        w
        for w in windows
        if w["title"] in wechat_vision.MAIN_WINDOW_TITLES
        and w["bounds"].width >= 450.0
        and w["bounds"].height >= 320.0
    ]
    if titled_std:
        win = max(titled_std, key=lambda w: w["bounds"].width * w["bounds"].height)
        if win["bounds"].height < 400.0 and _ax_resize_main_window_if_small(pid, win):
            time.sleep(0.22)
            refreshed = [w for w in wechat_vision.list_wechat_windows(pid) if w.get("window_id") == win.get("window_id")]
            if refreshed:
                return refreshed[0]
        return win

    titled_relaxed = [
        w
        for w in windows
        if w["title"] in wechat_vision.MAIN_WINDOW_TITLES
        and w["bounds"].width >= RELAXED_MIN_WIDTH
        and w["bounds"].height >= RELAXED_MIN_HEIGHT
    ]
    if titled_relaxed:
        win = max(titled_relaxed, key=lambda w: w["bounds"].width * w["bounds"].height)
        if _ax_resize_main_window_if_small(pid, win):
            time.sleep(0.25)
            refreshed = [w for w in wechat_vision.list_wechat_windows(pid) if w.get("window_id") == win.get("window_id")]
            if refreshed:
                return refreshed[0]
        return win

    diag_err = wechat_vision.diagnose_missing_main_window(pid)
    if diag_err is not None:
        raise diag_err

    if not windows:
        raise WeChatOperationError(
            "main_window_too_small_or_missing",
            "No visible WeChat windows found on screen",
        )

    candidates = [
        w
        for w in windows
        if not wechat_vision.is_excluded_main_window_title(w["title"])
        and w["bounds"].width >= RELAXED_MIN_WIDTH
        and w["bounds"].height >= RELAXED_MIN_HEIGHT
    ]
    if candidates:
        win = max(candidates, key=lambda w: w["bounds"].width * w["bounds"].height)
        if _ax_resize_main_window_if_small(pid, win):
            time.sleep(0.25)
            refreshed = [w for w in wechat_vision.list_wechat_windows(pid) if w.get("window_id") == win.get("window_id")]
            if refreshed:
                return refreshed[0]
        return win

    raise WeChatOperationError(
        "main_window_too_small_or_missing",
        f"Could not find main WeChat window (>={int(RELAXED_MIN_WIDTH)}x{int(RELAXED_MIN_HEIGHT)}); "
        f"visible windows: {[(w['title'], w['bounds']) for w in windows]}",
    )


def _install_relaxed_window_finder() -> None:
    """将放宽后的主窗口查找器注入 wechat_mcp 相关模块，不修改第三方包源码。"""
    wechat_vision.find_main_wechat_window = _find_main_wechat_window_relaxed
    for mod_name, mod in list(sys.modules.items()):
        if not mod_name.startswith("wechat_mcp") or mod is None:
            continue
        if hasattr(mod, "find_main_wechat_window"):
            setattr(mod, "find_main_wechat_window", _find_main_wechat_window_relaxed)


_install_relaxed_window_finder()

# 适度放宽纯后台侧栏滚动步数（默认 6 步仅覆盖约前 20~30 位），让排在置顶群后的联系人也能纯后台找得到，绝不切前台
_ORIG_BG_SCROLL = getattr(wechat_accessibility, "_open_chat_via_background_sidebar_scroll", None)
if callable(_ORIG_BG_SCROLL):
    def _expanded_bg_scroll(chat_name: str, max_scrolls: int = 16):
        return _ORIG_BG_SCROLL(chat_name, max_scrolls=max(16, int(max_scrolls)))
    wechat_accessibility._open_chat_via_background_sidebar_scroll = _expanded_bg_scroll


def _ax_press_chat_tab_button(pid: int, win_bounds: Any) -> bool:
    """尝试通过 AX 树纯后台点击微信最左侧导航栏的「聊天」按钮（不切前台、不移动鼠标）。"""
    try:
        from ApplicationServices import (
            AXUIElementCopyAttributeValue,
            AXUIElementCreateApplication,
            AXUIElementPerformAction,
            AXValueGetValue,
            kAXValueCGPointType,
        )

        app = AXUIElementCreateApplication(int(pid))
        err, ax_wins = AXUIElementCopyAttributeValue(app, "AXWindows", None)
        if err != 0 or not ax_wins:
            return False

        wx_x = float(getattr(win_bounds, "x", 0.0))
        wx_y = float(getattr(win_bounds, "y", 0.0))

        # 有限深度 BFS 避免在复杂 AX 树中耗时过长
        queue: list[tuple[Any, int]] = [(ax_wins[0], 0)]
        visited = 0
        while queue and visited < 160:
            node, depth = queue.pop(0)
            visited += 1
            if depth > 6:
                continue
            _, role = AXUIElementCopyAttributeValue(node, "AXRole", None)
            role_s = str(role or "")
            if role_s in ("AXButton", "AXRadioButton", "AXCheckBox"):
                _, title = AXUIElementCopyAttributeValue(node, "AXTitle", None)
                _, desc = AXUIElementCopyAttributeValue(node, "AXDescription", None)
                label = f"{title or ''} {desc or ''}".strip().lower()
                if any(k in label for k in ("聊天", "chats", "chat", "消息", "weixin", "微信")):
                    _, p_val = AXUIElementCopyAttributeValue(node, "AXPosition", None)
                    if p_val is not None:
                        ok_p, pt = AXValueGetValue(p_val, kAXValueCGPointType, None)
                        if ok_p and (float(pt.x) - wx_x) <= 80.0 and 50.0 <= (float(pt.y) - wx_y) <= 200.0:
                            if int(AXUIElementPerformAction(node, "AXPress")) == 0:
                                return True
            _, children = AXUIElementCopyAttributeValue(node, "AXChildren", None)
            if children:
                for ch in list(children)[:25]:
                    queue.append((ch, depth + 1))
    except Exception:
        return False
    return False


def _detect_chat_tab_point(snapshot: Any, layout: Any) -> tuple[float, float]:
    """
    从左侧 nav_rail 截图动态定位头像下方第一个图标（「聊天」气泡图标）的屏幕坐标。
    适配不同微信 4.x 版本与窗口缩放，若检测失败则回落到默认经验偏移 (nav_rail 中心, +118pt)。
    """
    bounds = snapshot.bounds
    nav = getattr(layout, "nav_rail", None)
    nav_x0 = float(getattr(nav, "x", 0.0)) if nav is not None else 0.0
    nav_w = float(getattr(nav, "width", 60.0)) if nav is not None else 60.0
    if nav_w < 30.0 or nav_w > 120.0:
        nav_x0, nav_w = 0.0, 60.0
    cx_local = nav_x0 + nav_w * 0.5
    default_pt = (float(bounds.x) + cx_local, float(bounds.y) + 118.0)

    try:
        img = snapshot.image_1x
        sample_x = max(2, min(int(nav_x0 + 5), img.width - 1))
        sample_y = min(max(300, img.height - 60), img.height - 1)
        bg = img.getpixel((sample_x, sample_y))[:3]

        x_start = max(0, int(nav_x0 + nav_w * 0.18))
        x_end = min(img.width, int(nav_x0 + nav_w * 0.82))
        y_limit = min(320, img.height)

        active_rows: list[int] = []
        for y in range(0, y_limit):
            diff_cnt = 0
            for x in range(x_start, x_end):
                px = img.getpixel((x, y))[:3]
                if abs(px[0] - bg[0]) + abs(px[1] - bg[1]) + abs(px[2] - bg[2]) > 32:
                    diff_cnt += 1
            if diff_cnt >= 6:
                active_rows.append(y)

        blocks: list[list[int]] = []
        for y in active_rows:
            if not blocks or y > blocks[-1][1] + 5:
                blocks.append([y, y])
            else:
                blocks[-1][1] = y

        # 典型垂直顺序：红黄绿窗口按钮 (y<40) -> 个人头像 (y≈50..92, 高约 34~44) -> 第一个「聊天」图标 (y≈98..148)
        icon_candidates = [b for b in blocks if b[0] >= 40]
        if len(icon_candidates) >= 2:
            # 第 0 块是头像，第 1 块即是「聊天」标签图标
            chat_blk = icon_candidates[1]
            cy_local = (chat_blk[0] + chat_blk[1]) * 0.5
            if 90.0 <= cy_local <= 170.0:
                return (float(bounds.x) + cx_local, float(bounds.y) + cy_local)
    except Exception:
        pass
    return default_pt


def _ensure_chat_tab_and_scroll_top(pid: int, main_wid: int) -> bool:
    """
    后台静默恢复微信「聊天」标签页并将左侧会话列表滚回最顶部（不切前台、不移动鼠标）。
    因为刚收到对方新消息时，该会话必然位于「聊天」列表最上方，此操作可把切错标签/下滚侧栏一键拉回正轨。
    """
    try:
        main_win = _find_main_wechat_window_relaxed(pid)
        bounds = main_win["bounds"]
    except Exception:
        return False

    try:
        wechat_accessibility.invalidate_main_window_cache()
        _, snap0, layout0 = wechat_accessibility.get_or_capture_main_window()
        # 1. 先尝试通过 AX 按钮点「聊天」，失败则动态定位左侧 nav_rail「聊天」图标纯后台点击
        pressed = _ax_press_chat_tab_button(pid, bounds)
        if not pressed:
            nav_x, nav_y = _detect_chat_tab_point(snap0, layout0)
            wechat_input.post_routed_click(pid, nav_x, nav_y)
        time.sleep(0.35)
        wechat_accessibility.invalidate_main_window_cache()

        # 2. 检测会话列表区域并后台连续向上滚回最顶部
        _, snapshot, layout = wechat_accessibility.get_or_capture_main_window()
        sb = layout.sidebar_list
        if sb.width >= 110.0:
            upward_sign = wechat_accessibility.get_upward_scroll_sign(main_win, sb)
            center = snapshot.rect_to_screen_center(sb)
            for _ in range(5):
                for burst_i in range(3):
                    wechat_accessibility.post_scroll(center, upward_sign * 90)
                    if burst_i < 2:
                        time.sleep(0.015)
                time.sleep(0.08)
            wechat_accessibility.invalidate_main_window_cache()
        return True
    except Exception:
        return False


def _enforce_background_lock() -> str:
    mode = mcp_server.set_delivery_mode("background")
    actual = mcp_server.get_delivery_mode()
    if mode != "background" or actual != "background":
        raise RuntimeError(f"安全锁定失败：期望 background，实际 {actual}")
    return actual


def _get_wechat_pid_and_main_wid() -> tuple[int, int]:
    proc = subprocess.run(["pgrep", "-x", "WeChat"], capture_output=True, text=True, timeout=5, check=False)
    pids = [int(x) for x in proc.stdout.split() if x.strip().isdigit()]
    if not pids:
        raise RuntimeError("未检测到 WeChat 主进程")
    pid = pids[0]
    main_win = _find_main_wechat_window_relaxed(pid)
    return pid, int(main_win["window_id"])


def _extract_window_error(exc: Exception, fallback_code: str = "wechat_window_unavailable") -> tuple[str, str]:
    op_err = find_wechat_operation_error(exc)
    if op_err is not None:
        return str(op_err.error_code or fallback_code), str(op_err.message or exc)
    code = getattr(exc, "error_code", None)
    if code:
        return str(code), str(exc)
    msg = str(exc)
    if "未检测到 WeChat 主进程" in msg:
        return "wechat_not_running", msg
    if "Could not find main WeChat window" in msg or "No visible WeChat windows found" in msg:
        return "main_window_too_small_or_missing", msg
    return fallback_code, msg


def _cmd_health(chat_name: str | None) -> dict:
    mode = _enforce_background_lock()
    try:
        pid, main_wid = _get_wechat_pid_and_main_wid()
    except Exception as exc:
        err_code, err_msg = _extract_window_error(exc)
        return {
            "ok": False,
            "delivery_mode": mode,
            "error_code": err_code,
            "error": err_msg,
        }
    with wechat_input.target_window_context(pid, main_wid):
        res = mcp_server.list_recent_chats(limit=20, unread_only=False)
    recent = res.get("recent_chats", []) if res.get("ok") else []
    target_info = None
    if chat_name:
        for item in recent:
            if mcp_server.is_same_chat_name(item.get("chat_name"), chat_name):
                target_info = item
                break
    return {
        "ok": bool(res.get("ok")),
        "delivery_mode": mode,
        "main_window_id": main_wid,
        "current_chat": res.get("current_chat"),
        "sidebar_collapsed": res.get("sidebar_collapsed", False),
        "visible_chat_count": len(recent),
        "target_in_sidebar": target_info is not None,
        "target_has_draft": bool(target_info.get("has_draft")) if target_info else False,
        "error_code": res.get("error_code", ""),
        "error": res.get("error", ""),
    }


def _cmd_send(chat_name: str, text: str) -> dict:
    mode = _enforce_background_lock()
    clean_chat = (chat_name or "").strip()
    clean_text = (text or "").strip()
    if not clean_chat or not clean_text:
        return {
            "ok": False,
            "delivery_mode": mode,
            "error_code": "invalid_argument",
            "error": "chat_name 与 text 均不能为空",
        }

    try:
        pid, main_wid = _get_wechat_pid_and_main_wid()
    except Exception as exc:
        err_code, err_msg = _extract_window_error(exc)
        return {
            "ok": False,
            "delivery_mode": mode,
            "chat_name": clean_chat,
            "error_code": err_code,
            "error": err_msg,
        }

    # 第一层草稿检查：后台扫描侧栏是否标有 [草稿]
    with wechat_input.target_window_context(pid, main_wid):
        sidebar = mcp_server.list_recent_chats(limit=25, unread_only=False)
    if sidebar.get("ok"):
        for item in sidebar.get("recent_chats", []):
            if mcp_server.is_same_chat_name(item.get("chat_name"), clean_chat):
                if item.get("has_draft"):
                    return {
                        "ok": False,
                        "delivery_mode": mode,
                        "chat_name": clean_chat,
                        "error_code": "composer_has_draft",
                        "error": f"侧栏检测到「{clean_chat}」已有未发草稿，放弃自动发送",
                    }
                break

    try:
        with mcp_server._run_serialized(), wechat_input.target_window_context(pid, main_wid):
            # 严格在 background 模式下定位并打开会话；若不在侧栏则先后台切回「聊天」标签+滚回顶部再重试一次，绝不切前台
            resolved_chat, err_payload = mcp_server._resolve_or_open_chat(clean_chat)
            if err_payload is not None or resolved_chat is None:
                first_code = str((err_payload or {}).get("error_code") or "chat_not_found")
                if first_code in ("foreground_required", "chat_not_found"):
                    if _ensure_chat_tab_and_scroll_top(pid, main_wid):
                        resolved_chat, err_payload = mcp_server._resolve_or_open_chat(clean_chat)

            if err_payload is not None or resolved_chat is None:
                err_dict = err_payload or {}
                return {
                    "ok": False,
                    "delivery_mode": mode,
                    "chat_name": clean_chat,
                    "error_code": str(err_dict.get("error_code") or "chat_not_found"),
                    "error": str(err_dict.get("error") or f"后台模式未能打开会话 {clean_chat}"),
                }

            # 第二层草稿检查：打开会话后检查输入框是否有未发文字或残留引用条
            try:
                mcp_server.ensure_composer_ready_for_files(preserve_quote_chip_for_quote_reply=False)
            except Exception as draft_exc:
                op_err = find_wechat_operation_error(draft_exc)
                code = getattr(draft_exc, "error_code", None) or (
                    op_err.error_code if op_err else "composer_has_draft"
                )
                return {
                    "ok": False,
                    "delivery_mode": mode,
                    "chat_name": resolved_chat,
                    "error_code": str(code),
                    "error": str(draft_exc),
                }

            # 再次断言仍处于纯后台模式并固定投递至主聊天窗口
            _enforce_background_lock()
            sent_messages = mcp_server.send_messages([clean_text])
            return {
                "ok": True,
                "delivery_mode": mode,
                "main_window_id": main_wid,
                "chat_name": resolved_chat,
                "sent_count": len(sent_messages),
                "sent_messages": sent_messages,
            }
    except Exception as exc:
        code, msg = _extract_window_error(exc, fallback_code="unexpected_error")
        return {
            "ok": False,
            "delivery_mode": mode,
            "chat_name": clean_chat,
            "error_code": str(code),
            "error": msg,
        }


def _cmd_transcribe(chat_name: str, limit: int = 10) -> dict:
    """
    兜底方案：严格在纯后台模式 + 固定主窗口下调用微信原生「转文字」，绝不切前台、绝不移动用户鼠标。
    """
    mode = _enforce_background_lock()
    clean_chat = (chat_name or "").strip()
    if not clean_chat:
        return {
            "ok": False,
            "delivery_mode": mode,
            "error_code": "invalid_argument",
            "error": "chat_name 不能为空",
        }
    try:
        pid, main_wid = _get_wechat_pid_and_main_wid()
    except Exception as exc:
        err_code, err_msg = _extract_window_error(exc)
        return {
            "ok": False,
            "delivery_mode": mode,
            "chat_name": clean_chat,
            "error_code": err_code,
            "error": err_msg,
        }

    try:
        with wechat_input.target_window_context(pid, main_wid):
            _enforce_background_lock()
            res = mcp_server.fetch_messages_by_chat(
                chat_name=clean_chat,
                limit=max(1, min(30, int(limit))),
                offset=0,
                expand_forwarded=False,
                transcribe_voice=True,
            )
        return {
            **res,
            "delivery_mode": mode,
            "main_window_id": main_wid,
        }
    except Exception as exc:
        code, msg = _extract_window_error(exc, fallback_code="unexpected_error")
        return {
            "ok": False,
            "delivery_mode": mode,
            "chat_name": clean_chat,
            "error_code": str(code),
            "error": msg,
        }


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_health = sub.add_parser("health")
    p_health.add_argument("--chat", default="")

    p_send = sub.add_parser("send")
    p_send.add_argument("--chat", required=True)
    p_send.add_argument("--text", required=True)

    p_tr = sub.add_parser("transcribe")
    p_tr.add_argument("--chat", required=True)
    p_tr.add_argument("--limit", type=int, default=10)

    args = parser.parse_args()
    if args.cmd == "health":
        out = _cmd_health(args.chat)
    elif args.cmd == "transcribe":
        out = _cmd_transcribe(args.chat, args.limit)
    else:
        out = _cmd_send(args.chat, args.text)

    sys.stdout.write("\n__WECHAT_RESULT_JSON__" + json.dumps(out, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
