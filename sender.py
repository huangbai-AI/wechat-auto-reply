from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from typing import Any

import config

_RESULT_MARKER = "__WECHAT_RESULT_JSON__"


def is_wechat_running() -> dict[str, Any]:
    try:
        proc = subprocess.run(
            ["pgrep", "-x", "WeChat"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        pids = [int(x) for x in proc.stdout.split() if x.strip().isdigit()]
        return {"running": bool(pids), "pids": pids}
    except Exception as exc:
        return {"running": False, "pids": [], "error": str(exc)}


class BackgroundWeChatSender:
    """
    统一使用已授权的同一个 Python.app 运行 wechat-mcp-server，严格锁死纯后台模式发送。
    严禁再通过 uvx 启动其他未授权版本 Python。
    """

    def __init__(
        self,
        python_bin: str | None = None,
        worker_py: str = config.SENDER_WORKER_PY,
        timeout: float = 35.0,
    ):
        self.python_bin = python_bin or config.get_authorized_python()
        self.worker_py = worker_py
        self.timeout = timeout
        self._lock = threading.Lock()
        self._health_state_lock = threading.Lock()
        self._health_refreshing = False
        self._health_cache: dict[str, Any] | None = None
        self._health_cached_at: float = 0.0

    def _run_worker(self, args: list[str], timeout: float | None = None) -> dict[str, Any]:
        env = config.build_py314_env({"WECHAT_MCP_DELIVERY_MODE": "background"})
        with self._lock:
            proc = subprocess.run(
                [self.python_bin, self.worker_py, *args],
                cwd=str(config.BASE_DIR),
                capture_output=True,
                text=True,
                timeout=timeout if timeout is not None else self.timeout,
                env=env,
                check=False,
            )
        combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
        for line in reversed(combined.splitlines()):
            if _RESULT_MARKER in line:
                payload = line.split(_RESULT_MARKER, 1)[1].strip()
                return json.loads(payload)
        return {
            "ok": False,
            "delivery_mode": "background",
            "error_code": "worker_no_output",
            "error": f"发送子进程未返回结构化结果 (rc={proc.returncode}): {combined[-300:]}",
        }

    def get_cached_health(self, chat_name: str | None = None, trigger_async_refresh: bool = True) -> dict[str, Any]:
        """
        非阻塞读取健康状态（供 HTTP /api/status 毫秒级返回，绝不与慢速 uvx 或发送锁阻塞）。
        若缓存过期则仅在后台单线程异步刷新一次。
        """
        now = time.time()
        with self._health_state_lock:
            cached = self._health_cache
            age = now - self._health_cached_at
            need_refresh = (cached is None) or (age >= 25.0)
            should_spawn = trigger_async_refresh and need_refresh and (not self._health_refreshing)
            if should_spawn:
                self._health_refreshing = True

        if should_spawn:
            def _bg_refresh() -> None:
                try:
                    # 若发送锁正忙（正在执行后台发送），跳过本轮健康探测避免排队抢锁
                    if self._lock.locked():
                        return
                    self.check_health(chat_name=chat_name, force=True)
                except Exception:
                    pass
                finally:
                    with self._health_state_lock:
                        self._health_refreshing = False

            threading.Thread(target=_bg_refresh, name="wechat-health-refresh", daemon=True).start()

        if cached is not None:
            return cached

        proc_info = is_wechat_running()
        return {
            "ok": bool(proc_info["running"]),
            "checking": True,
            "wechat_running": bool(proc_info["running"]),
            "wechat_pids": proc_info["pids"],
            "delivery_mode": "background",
            "checked_at": now,
        }

    def check_health(self, chat_name: str | None = None, force: bool = False) -> dict[str, Any]:
        now = time.time()
        if not force and self._health_cache and (now - self._health_cached_at) < 25.0:
            return self._health_cache
        proc_info = is_wechat_running()
        if not proc_info["running"]:
            result = {
                "ok": False,
                "wechat_running": False,
                "wechat_pids": [],
                "delivery_mode": "background",
                "error_code": "wechat_not_running",
                "error": "未检测到 WeChat 进程在线",
                "checked_at": now,
            }
            self._health_cache = result
            self._health_cached_at = now
            return result

        try:
            args = ["health"]
            if chat_name:
                args.extend(["--chat", chat_name])
            worker_res = self._run_worker(args)
        except Exception as exc:
            worker_res = {
                "ok": False,
                "delivery_mode": "background",
                "error_code": "health_check_exception",
                "error": str(exc),
            }

        # 若微信主窗口位于其他桌面 Space，通过 CGS 核实主窗口正常挂载且空闲自动切桌面闭环就绪
        if not worker_res.get("ok") and worker_res.get("error_code") == "window_on_other_space":
            try:
                import spaces

                probe = spaces._run_cgs_probe(int(proc_info["pids"][0]))
                wx_win = probe.get("wechat_window") if probe.get("ok") else None
                if wx_win and wx_win.get("spaces"):
                    worker_res = {
                        **worker_res,
                        "ok": True,
                        "window_on_other_space": True,
                        "main_window_id": int(wx_win["window_id"]),
                        "active_space": int(probe.get("active_space") or 0),
                        "wechat_space": int(wx_win["spaces"][0]),
                        "auto_space_switch_ready": True,
                        "error_code": "",
                        "error": "",
                    }
            except Exception:
                pass

        result = {
            **worker_res,
            "wechat_running": True,
            "wechat_pids": proc_info["pids"],
            "checked_at": now,
        }
        self._health_cache = result
        self._health_cached_at = now
        return result

    def send_text(self, chat_name: str, text: str) -> dict[str, Any]:
        proc_info = is_wechat_running()
        if not proc_info["running"]:
            return {
                "ok": False,
                "delivery_mode": "background",
                "chat_name": chat_name,
                "error_code": "wechat_not_running",
                "error": "微信进程未运行，取消发送",
            }
        try:
            res = self._run_worker(["send", "--chat", chat_name, "--text", text])
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "delivery_mode": "background",
                "chat_name": chat_name,
                "error_code": "send_timeout",
                "error": "纯后台发送超时，请检查微信窗口状态",
            }
        except Exception as exc:
            return {
                "ok": False,
                "delivery_mode": "background",
                "chat_name": chat_name,
                "error_code": "send_exception",
                "error": str(exc),
            }
        # 发送成功后刷新健康缓存时间，避免旧缓存误导
        self._health_cached_at = 0.0
        return res

    def send_text_with_space_switch(
        self,
        chat_name: str,
        text: str,
        *,
        idle_fn,
        min_idle_seconds: float = config.SPACE_SWITCH_IDLE_MIN_SECONDS,
    ) -> dict[str, Any]:
        """
        当微信主窗口处于另一个桌面 Space 且键鼠连续空闲满 min_idle_seconds 时：
        短暂切往微信所在桌面完成纯后台发送（不激活微信前台），完成后若键鼠仍空闲则自动切回原桌面。
        """
        import spaces

        proc_info = is_wechat_running()
        if not proc_info["running"]:
            return {
                "ok": False,
                "delivery_mode": "background",
                "chat_name": chat_name,
                "error_code": "wechat_not_running",
                "error": "微信进程未运行，取消发送",
            }
        wechat_pid = int(proc_info["pids"][0])
        res = spaces.run_in_wechat_space_while_idle(
            wechat_pid=wechat_pid,
            idle_fn=idle_fn,
            min_idle_seconds=min_idle_seconds,
            action_fn=lambda: self.send_text(chat_name, text),
        )
        self._health_cached_at = 0.0
        return res

    def transcribe_recent_voices(self, chat_name: str, limit: int = 10) -> dict[str, Any]:
        """
        兜底方案：在锁死纯后台模式与主窗口上下文的前提下，调用微信自带「转文字」读取近期语音转写结果。
        """
        proc_info = is_wechat_running()
        if not proc_info["running"]:
            return {
                "ok": False,
                "delivery_mode": "background",
                "chat_name": chat_name,
                "error_code": "wechat_not_running",
                "error": "微信进程未运行，无法执行后台语音转文字",
            }
        try:
            return self._run_worker(
                ["transcribe", "--chat", chat_name, "--limit", str(max(1, min(30, int(limit))))],
                timeout=max(self.timeout, 45.0),
            )
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "delivery_mode": "background",
                "chat_name": chat_name,
                "error_code": "transcribe_timeout",
                "error": "微信后台转文字超时",
            }
        except Exception as exc:
            return {
                "ok": False,
                "delivery_mode": "background",
                "chat_name": chat_name,
                "error_code": "transcribe_exception",
                "error": str(exc),
            }
