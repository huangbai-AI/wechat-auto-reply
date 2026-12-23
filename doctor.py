#!/usr/bin/env python3
"""
微信自动回复系统 · 三项 macOS 隐私权限快速验收脚本（2 秒内出结果）。

用法：
  ./doctor.py                # 自动优先读取运行中 LaunchAgent 的真实权限，否则检测当前会话并提示切换方式
  ./doctor.py --local        # 仅检测当前执行环境的 3 项权限
  ./doctor.py --launchd      # 强制读取运行中 LaunchAgent 进程自身的三项权限结果
  ./doctor.py --json         # 输出结构化 JSON
  ./doctor.py --open         # 打开访达高亮 Python.app + 打开「完全磁盘访问权限」设置页
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

import config  # noqa: E402
import permissions  # noqa: E402

LABEL = config.LAUNCHD_LABEL
SERVICE = f"gui/{os.getuid()}/{LABEL}"
PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def _is_launchd_loaded() -> bool:
    proc = subprocess.run(
        ["launchctl", "print", SERVICE],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    return proc.returncode == 0


def _fetch_live_server_health(refresh_permissions: bool = True) -> dict[str, Any] | None:
    qs = "?refresh_permissions=1" if refresh_permissions else ""
    url = f"http://{config.HOST}:{config.PORT}/api/health{qs}"
    try:
        with urllib.request.urlopen(url, timeout=6.0) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description="检查微信自动回复所需的 3 项 macOS 隐私权限")
    parser.add_argument("--local", action="store_true", help="仅检测当前终端/会话进程的权限")
    parser.add_argument("--launchd", action="store_true", help="仅验收运行中 LaunchAgent 进程的真实权限")
    parser.add_argument("--from-status", action="store_true", help="由 status.sh 调用时的紧凑输出模式")
    parser.add_argument("--fast", action="store_true", help="跳过 reader.sh doctor 实时库探测（仅目录权限）")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出结果")
    parser.add_argument("--open", action="store_true", help="打开访达高亮 Python.app 与系统隐私设置页")
    args = parser.parse_args()

    if args.open:
        res = permissions.open_authorization_windows(allow_interactive=True)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(f"已在访达高亮选中：{res['python_app']}")
            print("已打开系统设置：隐私与安全性 -> 完全磁盘访问权限")
            print("请在以下三处为 Python.app 开启开关：1. 完全磁盘访问权限  2. 辅助功能  3. 屏幕录制")
            print("勾选完毕后执行：./start.sh --launchd  （自动切换并 2 秒内验收三项权限）")
        return 0 if res["ok"] else 1

    launchd_loaded = _is_launchd_loaded()
    live_health = None if args.local else _fetch_live_server_health(refresh_permissions=True)
    live_perms = (live_health or {}).get("permissions") if isinstance(live_health, dict) else None
    live_is_launchd = bool((live_health or {}).get("running_under_launchd"))

    if args.launchd:
        if not launchd_loaded or not live_perms or not live_is_launchd:
            out = {
                "ok": False,
                "mode": "launchd_not_running",
                "launchd_loaded": launchd_loaded,
                "plist": str(PLIST),
                "python_app": permissions.resolve_python_app_paths()["python_app"],
                "error": "LaunchAgent 当前未运行。请先在系统设置中为 Python.app 开启三项权限，再运行 ./start.sh --launchd 启动并自动验收。",
            }
            if args.json:
                print(json.dumps(out, ensure_ascii=False, indent=2))
            else:
                print(out["error"])
                print(f"Python.app 路径：{out['python_app']}")
            return 2
        if args.json:
            print(json.dumps({"mode": "launchd_live", "permissions": live_perms}, ensure_ascii=False, indent=2))
        else:
            print(
                permissions.format_permission_report(
                    live_perms,
                    header=f"=== 三项隐私权限验收（LaunchAgent 真实进程 PID={live_perms.get('pid')}） ===",
                )
            )
        return 0 if live_perms.get("all_ok") else 1

    # 默认模式 / status.sh 模式
    if live_perms and live_is_launchd and not args.local:
        if args.json:
            print(json.dumps({"mode": "launchd_live", "permissions": live_perms}, ensure_ascii=False, indent=2))
        else:
            print(
                permissions.format_permission_report(
                    live_perms,
                    header=f"=== 三项隐私权限实时验收（LaunchAgent · PID={live_perms.get('pid')}） ===",
                )
            )
            if not live_perms.get("all_ok"):
                print("提示：勾选缺失项后无需重启，后台服务每 5 秒零弹窗自动预检并无感恢复运行。")
        return 0 if live_perms.get("all_ok") else 1

    local_perms = permissions.check_all_permissions(run_reader_doctor=not args.fast, save_snapshot=False)
    py_app = local_perms["python_app_path"]

    if args.json:
        print(
            json.dumps(
                {
                    "mode": "current_shell",
                    "launchd_loaded": launchd_loaded,
                    "live_is_launchd": live_is_launchd,
                    "permissions": local_perms,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0 if local_perms["all_ok"] else 1

    header = "=== 三项隐私权限自检（当前终端/会话环境） ==="
    print(permissions.format_permission_report(local_perms, header=header))
    if not live_is_launchd:
        print(f"LaunchAgent 目标程序：{py_app}")
        print(
            "说明：当前检测反映本终端继承权限；为 Python.app 勾完三项权限后，执行 ./start.sh --launchd 即可一键切到系统常驻守护并自动验收 Python.app 自身权限。"
        )
    return 0 if local_perms["all_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
