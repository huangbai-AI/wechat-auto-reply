#!/usr/bin/env python3
"""
后台独立会话自动重拉守护进程（watchdog）。
用于在当前已获 macOS 隐私授权的环境中，脱离父终端/worker 持续运行并守护 server.py：
  - 自带排他文件锁（data/watchdog.lock），绝不同时存在两个守护进程；
  - 忽略 SIGHUP，随独立会话在后台持久存活；
  - 监控 server.py，若异常崩溃或被意外终止，2 秒内自动重新拉起；
  - 收到 stop.sh 的 SIGTERM/SIGINT 时，优雅停止子进程并退出，绝不重新顶起。
"""
from __future__ import annotations

import datetime
import fcntl
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

import config  # noqa: E402


def _now_str() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _log(msg: str) -> None:
    print(f"[{_now_str()}] [watchdog] {msg}", flush=True)


def _acquire_watchdog_lock(lock_path: Path) -> int:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        existing_pid = ""
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            existing_pid = os.read(fd, 64).decode("utf-8", errors="ignore").strip()
        except OSError:
            pass
        os.close(fd)
        raise RuntimeError(f"守护进程已在运行中 (PID={existing_pid or '未知'})，拒绝重复启动")
    try:
        os.fchmod(fd, 0o600)
    except OSError:
        pass
    os.ftruncate(fd, 0)
    os.lseek(fd, 0, os.SEEK_SET)
    os.write(fd, f"{os.getpid()}\n".encode("utf-8"))
    return fd


def main() -> None:
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    config.LOG_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(config.DATA_DIR, 0o700)
    except OSError:
        pass

    # 脱离终端/父会话挂断信号，保证 worker 结束后继续存活
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, signal.SIG_IGN)

    try:
        lock_fd = _acquire_watchdog_lock(config.WATCHDOG_LOCK_FILE)
    except RuntimeError as exc:
        _log(str(exc))
        sys.exit(0)

    config.WATCHDOG_PID_FILE.write_text(str(os.getpid()), encoding="utf-8")

    stopping = False
    current_proc: subprocess.Popen | None = None

    def _handle_stop(sig, _frame) -> None:
        nonlocal stopping
        stopping = True
        try:
            sig_name = signal.Signals(sig).name
        except Exception:
            sig_name = str(sig)
        _log(f"收到停止信号 {sig_name}，正在停止主服务并退出守护")
        if current_proc is not None and current_proc.poll() is None:
            try:
                current_proc.terminate()
            except OSError:
                pass

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    python_bin = config.get_authorized_python()
    server_py = str(BASE_DIR / "server.py")
    log_path = config.LOG_DIR / "server.log"

    _log(f"独立守护进程已启动 (watchdog PID={os.getpid()})，开始守护 {server_py}")
    rapid_failures = 0

    try:
        while not stopping:
            start_ts = time.time()
            env = os.environ.copy()
            env["PYTHONUNBUFFERED"] = "1"
            env["WECHAT_MCP_DELIVERY_MODE"] = "background"

            with open(log_path, "ab", buffering=0) as log_f:
                current_proc = subprocess.Popen(
                    [python_bin, server_py],
                    cwd=str(BASE_DIR),
                    stdin=subprocess.DEVNULL,
                    stdout=log_f,
                    stderr=log_f,
                    env=env,
                    close_fds=True,
                )
            child_pid = current_proc.pid
            _log(f"已拉起主服务进程 (PID={child_pid})")

            while not stopping:
                rc = current_proc.poll()
                if rc is not None:
                    break
                time.sleep(0.25)

            if stopping:
                if current_proc.poll() is None:
                    try:
                        current_proc.terminate()
                    except OSError:
                        pass
                    try:
                        current_proc.wait(timeout=8.0)
                    except subprocess.TimeoutExpired:
                        _log(f"主服务 (PID={child_pid}) 优雅退出超时，强制终止")
                        try:
                            current_proc.kill()
                            current_proc.wait(timeout=3.0)
                        except OSError:
                            pass
                break

            rc = current_proc.returncode
            lived = time.time() - start_ts
            if lived < 10.0:
                rapid_failures += 1
            else:
                rapid_failures = 0

            backoff = 2.0 if rapid_failures < 3 else 5.0
            _log(f"检测到主服务意外退出 (PID={child_pid}, rc={rc}, 存活 {lived:.1f}s)，{backoff:.0f} 秒后自动重新拉起")

            deadline = time.time() + backoff
            while not stopping and time.time() < deadline:
                time.sleep(0.2)
    finally:
        _log(f"独立守护进程已退出 (watchdog PID={os.getpid()})")
        try:
            if (
                config.WATCHDOG_PID_FILE.exists()
                and config.WATCHDOG_PID_FILE.read_text(encoding="utf-8").strip() == str(os.getpid())
            ):
                config.WATCHDOG_PID_FILE.unlink()
        except OSError:
            pass
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)
        except OSError:
            pass


if __name__ == "__main__":
    main()
