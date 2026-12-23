from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import config
from reader import WeChatLocalReader

WECHAT_FILES_DIR = Path.home() / "Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files"
PERMISSION_SNAPSHOT_FILE = config.DATA_DIR / "permission_check.json"

PRIVACY_URLS = {
    "full_disk_access": "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles",
    "accessibility": "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
    "screen_recording": "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture",
}


def resolve_python_app_paths(python_bin: str | None = None) -> dict[str, str]:
    """动态解析当前 Python 对应的真实 Python.app 路径及内部可执行文件路径。"""
    return config.resolve_python_app_paths(python_bin)


def has_full_disk_access_preflight() -> bool:
    """
    零弹窗真·完全磁盘访问权限（kTCCServiceSystemPolicyAllFiles）前置检测。
    检测 /Library/Application Support/com.apple.TCC/TCC.db 可读性：
    - 未授予完全磁盘访问权限时毫秒级返回 False，绝不触发 macOS「访问其他 App 的数据」弹窗；
    - 仅在系统设置中真正为当前程序开启「完全磁盘访问权限」后才返回 True。
    """
    try:
        return bool(os.access(config.TCC_FDA_PROBE_PATH, os.R_OK))
    except OSError:
        return False


def check_full_disk_access(run_reader_doctor: bool = True) -> dict[str, Any]:
    """
    1. 完全磁盘访问权限 / 读微信本地数据库。
    硬性铁律：必须先通过 has_full_disk_access_preflight() 零弹窗预检，
    返回 False 时严禁触碰 ~/Library/Containers/com.tencent.xinWeChat 目录，
    物理杜绝 macOS 弹出「“Python”想要访问其他 App 的数据」对话框！
    """
    t0 = time.time()
    item: dict[str, Any] = {
        "key": "full_disk_access",
        "label": "完全磁盘访问权限（读微信库）",
        "ok": False,
        "detail": "",
        "settings_url": PRIVACY_URLS["full_disk_access"],
    }

    if not has_full_disk_access_preflight():
        item["detail"] = (
            "未开启「完全磁盘访问权限」（零弹窗预检拦截，绝不触碰微信容器目录；"
            "在系统设置勾选 Python.app 后 5 秒内自动无感恢复，无需重启）"
        )
        item["elapsed_ms"] = round((time.time() - t0) * 1000.0, 1)
        return item

    if not WECHAT_FILES_DIR.exists():
        item["detail"] = f"未找到微信数据目录：{WECHAT_FILES_DIR}"
        item["elapsed_ms"] = round((time.time() - t0) * 1000.0, 1)
        return item

    try:
        entries = os.listdir(WECHAT_FILES_DIR)
    except PermissionError:
        item["detail"] = "系统拒绝读取微信数据目录（未勾选「完全磁盘访问权限」）"
        item["elapsed_ms"] = round((time.time() - t0) * 1000.0, 1)
        return item
    except OSError as exc:
        item["detail"] = f"读取微信数据目录失败：{exc}"
        item["elapsed_ms"] = round((time.time() - t0) * 1000.0, 1)
        return item

    if not run_reader_doctor:
        item["ok"] = True
        item["detail"] = f"完全磁盘访问权限已就绪，微信数据目录可读（共 {len(entries)} 项）"
        item["elapsed_ms"] = round((time.time() - t0) * 1000.0, 1)
        return item

    try:
        doc = WeChatLocalReader(timeout=8.0).doctor()
        if doc.get("live_database_read_ok"):
            item["ok"] = True
            item["detail"] = f"完全磁盘访问权限已就绪，微信本地实时库可读（readiness={doc.get('readiness', 'ready')}）"
        else:
            warns = doc.get("warnings") or []
            warn_txt = "；".join(str(w) for w in warns[:2]) if warns else "live_database_read_ok=False"
            item["detail"] = f"目录可读但微信实时库未就绪（{warn_txt}）"
    except Exception as exc:
        msg = str(exc)
        if "Operation not permitted" in msg or "PermissionError" in msg:
            item["detail"] = "微信读库被系统拦截（未勾选「完全磁盘访问权限」）"
        else:
            item["detail"] = f"微信只读自检失败：{msg[:160]}"

    item["elapsed_ms"] = round((time.time() - t0) * 1000.0, 1)
    return item


def check_accessibility() -> dict[str, Any]:
    """
    2. 辅助功能 / AX 后台控窗权限（纯只读探测，不弹窗、不抢焦点）。
    """
    t0 = time.time()
    item: dict[str, Any] = {
        "key": "accessibility",
        "label": "辅助功能（AX 后台控窗）",
        "ok": False,
        "detail": "",
        "settings_url": PRIVACY_URLS["accessibility"],
    }
    try:
        app_services = ctypes.CDLL(
            "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
        )
        app_services.AXIsProcessTrusted.restype = ctypes.c_bool
        trusted = bool(app_services.AXIsProcessTrusted())
        item["ok"] = trusted
        item["detail"] = (
            "AXIsProcessTrusted=True（后台控窗与发送已授权）"
            if trusted
            else "AXIsProcessTrusted=False（未勾选「辅助功能」）"
        )
    except Exception as exc:
        item["detail"] = f"辅助功能权限检测异常：{exc}"
    item["elapsed_ms"] = round((time.time() - t0) * 1000.0, 1)
    return item


def check_screen_recording() -> dict[str, Any]:
    """
    3. 屏幕录制 / 窗口与 Space 检测权限（纯只读探测，使用 CGPreflightScreenCaptureAccess，不弹窗）。
    """
    t0 = time.time()
    item: dict[str, Any] = {
        "key": "screen_recording",
        "label": "屏幕录制（窗口与 Space 检测）",
        "ok": False,
        "detail": "",
        "settings_url": PRIVACY_URLS["screen_recording"],
    }
    try:
        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        cg.CGPreflightScreenCaptureAccess.restype = ctypes.c_bool
        granted = bool(cg.CGPreflightScreenCaptureAccess())
        item["ok"] = granted
        item["detail"] = (
            "CGPreflightScreenCaptureAccess=True（窗口识别与 Space 检测已授权）"
            if granted
            else "CGPreflightScreenCaptureAccess=False（未勾选「屏幕录制」）"
        )
    except Exception as exc:
        item["detail"] = f"屏幕录制权限检测异常：{exc}"
    item["elapsed_ms"] = round((time.time() - t0) * 1000.0, 1)
    return item


def check_all_permissions(
    *,
    run_reader_doctor: bool = True,
    save_snapshot: bool = False,
) -> dict[str, Any]:
    t0 = time.time()
    fda = check_full_disk_access(run_reader_doctor=run_reader_doctor)
    ax = check_accessibility()
    sr = check_screen_recording()
    items = [fda, ax, sr]
    missing = [it for it in items if not it["ok"]]
    py_paths = resolve_python_app_paths()

    ppid = os.getppid()
    result: dict[str, Any] = {
        "all_ok": len(missing) == 0,
        "passed_count": len(items) - len(missing),
        "total_count": len(items),
        "missing_keys": [it["key"] for it in missing],
        "missing_labels": [it["label"] for it in missing],
        "items": {
            "full_disk_access": fda,
            "accessibility": ax,
            "screen_recording": sr,
        },
        "ordered_items": items,
        "pid": os.getpid(),
        "ppid": ppid,
        "running_under_launchd": ppid == 1,
        "executable": sys.executable,
        "python_app_path": py_paths["python_app"],
        "python_exec_path": py_paths["python_exec"],
        "checked_at": time.time(),
        "elapsed_ms": round((time.time() - t0) * 1000.0, 1),
    }

    if save_snapshot:
        try:
            config.DATA_DIR.mkdir(parents=True, exist_ok=True)
            tmp_path = PERMISSION_SNAPSHOT_FILE.with_suffix(".tmp")
            tmp_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            os.chmod(tmp_path, 0o600)
            tmp_path.replace(PERMISSION_SNAPSHOT_FILE)
        except OSError:
            pass

    return result


def load_saved_snapshot() -> dict[str, Any] | None:
    try:
        if PERMISSION_SNAPSHOT_FILE.exists():
            return json.loads(PERMISSION_SNAPSHOT_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None
    return None


def format_permission_report(result: dict[str, Any], header: str | None = None) -> str:
    lines: list[str] = []
    if header:
        lines.append(header)
    ordered = result.get("ordered_items") or [
        (result.get("items") or {}).get(k, {})
        for k in ("full_disk_access", "accessibility", "screen_recording")
    ]
    for idx, it in enumerate(ordered, 1):
        ok = bool(it.get("ok"))
        badge = "✅ 已通过" if ok else "❌ 未勾选"
        label = it.get("label") or it.get("key") or f"权限{idx}"
        detail = it.get("detail") or ""
        lines.append(f"  {idx}. {label}：{badge} — {detail}")
    if result.get("all_ok"):
        lines.append(
            f"结论：全部 {result.get('total_count', 3)} 项权限均已通过"
            f"（耗时 {result.get('elapsed_ms', 0):.0f}ms）"
        )
    else:
        missing = "、".join(result.get("missing_labels") or [])
        lines.append(f"结论：尚缺 {len(result.get('missing_keys') or [])} 项权限（{missing}）")
        lines.append("请将下方程序拖入「系统设置 -> 隐私与安全性」对应页面并开启开关：")
        lines.append(f"  {result.get('python_app_path') or resolve_python_app_paths()['python_app']}")
    return "\n".join(lines)


def open_authorization_windows(*, allow_interactive: bool = False) -> dict[str, Any]:
    """
    仅允许在人工手动执行交互式命令（如 `./doctor.py --open`）时打开访达与系统设置。
    严禁后台服务或 LaunchAgent 在运行时调用，杜绝一切运行期弹窗或抢焦点行为。
    """
    py_paths = resolve_python_app_paths()
    app_path = py_paths["python_app"]
    if (not allow_interactive) or os.getppid() == 1:
        return {
            "ok": False,
            "blocked": True,
            "python_app": app_path,
            "error": "安全策略禁止后台服务自动打开访达或系统设置窗口",
        }
    r1 = subprocess.run(["open", "-R", app_path], capture_output=True, text=True, timeout=5.0, check=False)
    r2 = subprocess.run(
        ["open", PRIVACY_URLS["full_disk_access"]],
        capture_output=True,
        text=True,
        timeout=5.0,
        check=False,
    )
    return {
        "ok": r1.returncode == 0 and r2.returncode == 0,
        "python_app": app_path,
        "finder_rc": r1.returncode,
        "settings_rc": r2.returncode,
    }
