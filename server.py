from __future__ import annotations

import fcntl
import json
import os
import signal
import sys
import threading
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import config
import permissions
from db import StateDB
from engine import AutoReplyEngine
from guard import AntiBanGuard
from llm import ReplyGenerator
from reader import WeChatLocalReader
from sender import BackgroundWeChatSender
from voice import VoiceTranscriber

STATIC_INDEX = Path(__file__).resolve().parent / "static" / "index.html"


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def _acquire_single_instance_lock(lock_path: Path):
    """
    进程级排他文件锁（flock），保证同一时刻绝不会有两个轮询/发送实例同时在线。
    进程异常退出或被 kill -9 时，内核会自动释放文件锁，不会留下死锁。
    """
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
        raise RuntimeError(
            f"检测到已有微信自动回复服务实例正在运行 (PID={existing_pid or '未知'})，单实例锁拒绝重复启动"
        )
    try:
        os.fchmod(fd, 0o600)
    except OSError:
        pass
    os.ftruncate(fd, 0)
    os.lseek(fd, 0, os.SEEK_SET)
    os.write(fd, f"{os.getpid()}\n".encode("utf-8"))
    return fd


def make_handler(engine: AutoReplyEngine):
    class DashboardHandler(BaseHTTPRequestHandler):
        server_version = "WeChatAutoReplyLocal/1.0"

        def log_message(self, format: str, *args: Any) -> None:
            # 保持日志简洁，避免轮询刷屏
            return

        def _send_json(self, payload: dict[str, Any], status: int = HTTPStatus.OK) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0:
                return {}
            body = self.rfile.read(min(length, 256 * 1024))
            return json.loads(body.decode("utf-8"))

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path in ("/", "/index.html"):
                if not STATIC_INDEX.exists():
                    self.send_error(HTTPStatus.NOT_FOUND, "index.html not found")
                    return
                html = STATIC_INDEX.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(html)
                return

            if path == "/api/health":
                refresh_perms = qs.get("refresh_permissions", ["0"])[0] in ("1", "true", "yes")
                perms = engine.get_permissions_snapshot(refresh=refresh_perms)
                ppid = os.getppid()
                self._send_json(
                    {
                        "ok": True,
                        "pid": os.getpid(),
                        "ppid": ppid,
                        "running_under_launchd": ppid == 1,
                        "executable": sys.executable,
                        "host": config.HOST,
                        "port": config.PORT,
                        "paused": bool(engine.db.get_setting("paused", False)),
                        "permission_blocked": bool(getattr(engine, "_permission_blocked", False)),
                        "permissions": perms,
                        "delay_profile": engine.db.get_setting("delay_profile", config.DEFAULT_DELAY_PROFILE),
                        "global_mode": engine.db.get_setting("global_mode", config.DEFAULT_GLOBAL_MODE),
                    }
                )
                return

            if path == "/api/status":
                refresh = qs.get("refresh", ["0"])[0] in ("1", "true", "yes")
                self._send_json({"ok": True, "data": engine.get_status_snapshot(refresh_health=refresh)})
                return

            self._send_json({"ok": False, "error": "接口不存在"}, status=HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            try:
                body = self._read_json()
            except Exception as exc:
                self._send_json({"ok": False, "error": f"请求格式无效：{exc}"}, status=HTTPStatus.BAD_REQUEST)
                return

            try:
                if path == "/api/pause":
                    reason = str(body.get("reason") or "在看板点击一键急停")
                    engine.pause(reason)
                    self._send_json({"ok": True})
                    return

                if path == "/api/resume":
                    synced = engine.resume()
                    self._send_json({"ok": True, "synced": synced})
                    return

                if path == "/api/settings":
                    updated = {}
                    if "delay_profile" in body and body["delay_profile"] in config.DELAY_PROFILES:
                        engine.db.set_setting("delay_profile", body["delay_profile"])
                        updated["delay_profile"] = body["delay_profile"]
                    if "global_mode" in body and body["global_mode"] in ("whitelist_auto", "draft_only"):
                        engine.db.set_setting("global_mode", body["global_mode"])
                        updated["global_mode"] = body["global_mode"]
                    if "quiet_hours_enabled" in body:
                        val = bool(body["quiet_hours_enabled"])
                        engine.db.set_setting("quiet_hours_enabled", val)
                        updated["quiet_hours_enabled"] = val
                    if updated:
                        engine.db.add_event("system", "系统", f"已更新运行配置：{updated}", level="info", detail=updated)
                    self._send_json({"ok": True, "updated": updated})
                    return

                if path == "/api/contacts":
                    chat_name = str(body.get("chat_name") or "").strip()
                    policy = str(body.get("policy") or "draft_only").strip()
                    if not chat_name:
                        self._send_json({"ok": False, "error": "请输入联系人备注或微信昵称"}, status=HTTPStatus.BAD_REQUEST)
                        return
                    if policy not in ("auto_reply", "draft_only", "disabled"):
                        self._send_json({"ok": False, "error": "无效的策略类型"}, status=HTTPStatus.BAD_REQUEST)
                        return
                    existing = engine.db.get_contact_by_name(chat_name)
                    talker_id = existing["talker_id"] if existing else ""
                    resolved_name = chat_name
                    if not talker_id:
                        resolved = engine.reader.resolve_chat(chat_name)
                        if not resolved:
                            self._send_json(
                                {"ok": False, "error": f"在本地微信联系人中未找到「{chat_name}」"},
                                status=HTTPStatus.NOT_FOUND,
                            )
                            return
                        talker_id = resolved["talker_id"]
                        resolved_name = resolved["chat_name"]
                    engine.db.upsert_contact(resolved_name, talker_id, policy)
                    # 新增或切换策略时立即对齐基线，防止翻旧账
                    if not existing:
                        msgs = engine.reader.fetch_timeline(talker_id, limit=5)
                        if msgs:
                            last = msgs[-1]
                            engine.db.set_cursor(
                                talker_id, resolved_name, last["local_id"], last["sort_seq"], last["create_time"]
                            )
                    policy_cn = {"auto_reply": "自动回复", "draft_only": "仅拟稿待确认", "disabled": "暂停监听"}[policy]
                    engine.db.add_event(
                        "system",
                        resolved_name,
                        f"已更新联系人策略为「{policy_cn}」（已对齐最新水位线）",
                        level="info",
                    )
                    self._send_json({"ok": True, "chat_name": resolved_name, "talker_id": talker_id, "policy": policy})
                    return

                if path == "/api/contacts/delete":
                    chat_name = str(body.get("chat_name") or "").strip()
                    if not chat_name:
                        self._send_json({"ok": False, "error": "缺少 chat_name"}, status=HTTPStatus.BAD_REQUEST)
                        return
                    deleted = engine.db.delete_contact(chat_name)
                    if deleted:
                        engine.db.add_event("system", chat_name, f"已从监听名单移除「{chat_name}」", level="info")
                    self._send_json({"ok": deleted})
                    return

                if path == "/api/pending/cancel":
                    talker_id = str(body.get("talker_id") or "").strip()
                    move_to_draft = bool(body.get("move_to_draft", False))
                    res = engine.cancel_pending(talker_id, move_to_draft=move_to_draft)
                    self._send_json(res)
                    return

                if path == "/api/simulate":
                    chat_name = str(body.get("chat_name") or "").strip()
                    message = str(body.get("message") or "").strip()
                    res = engine.simulate_reply(chat_name, message)
                    self._send_json(res, status=HTTPStatus.OK if res.get("ok") else HTTPStatus.BAD_REQUEST)
                    return

                if path.startswith("/api/drafts/"):
                    parts = [p for p in path.split("/") if p]
                    if len(parts) == 4 and parts[2].isdigit():
                        draft_id = int(parts[2])
                        action = parts[3]
                        if action == "send":
                            edited = body.get("text")
                            res = engine.approve_draft(draft_id, edited_text=edited)
                            self._send_json(res)
                            return
                        if action == "dismiss":
                            res = engine.dismiss_draft(draft_id)
                            self._send_json(res)
                            return

                self._send_json({"ok": False, "error": "接口不存在"}, status=HTTPStatus.NOT_FOUND)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

    return DashboardHandler


def run_server() -> None:
    # 严禁绑定 0.0.0.0
    assert config.HOST in ("127.0.0.1", "localhost"), "安全约束：看板仅允许绑定本机回环地址 (127.0.0.1)"
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    config.LOG_DIR.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(config.DATA_DIR, 0o700)
    except OSError:
        pass

    # 1. 先抢占单实例排他文件锁，防止同时跑起两个轮询/发送进程
    try:
        lock_fd = _acquire_single_instance_lock(config.LOCK_FILE)
    except RuntimeError as exc:
        print(f"[wechat-auto-reply] {exc}", file=sys.stderr, flush=True)
        sys.exit(1)

    db = StateDB(config.DB_PATH)
    reader = WeChatLocalReader()
    sender = BackgroundWeChatSender()
    llm = ReplyGenerator()
    guard = AntiBanGuard(db)
    voice_transcriber = VoiceTranscriber(db=db, sender=sender, idle_fn=guard.idle_fn)
    engine = AutoReplyEngine(
        db=db,
        reader=reader,
        sender=sender,
        llm=llm,
        guard=guard,
        voice_transcriber=voice_transcriber,
        permission_checker=lambda: permissions.check_all_permissions(run_reader_doctor=True, save_snapshot=True),
        permission_recheck_interval=config.PERMISSION_RECHECK_INTERVAL_SECONDS,
    )

    # 2. 先绑定 127.0.0.1:18660 端口完成端口互斥检查，再启动轮询线程，避免“半启动”双实例
    try:
        httpd = ReusableThreadingHTTPServer((config.HOST, config.PORT), make_handler(engine))
    except OSError as exc:
        print(
            f"[wechat-auto-reply] 端口 {config.HOST}:{config.PORT} 已被占用或无法绑定，拒绝启动：{exc}",
            file=sys.stderr,
            flush=True,
        )
        db.close()
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)
        except OSError:
            pass
        sys.exit(1)

    engine.start(async_init=True)
    config.PID_FILE.write_text(str(os.getpid()), encoding="utf-8")

    def _shutdown(sig, _frame):
        try:
            sig_name = signal.Signals(sig).name
        except Exception:
            sig_name = str(sig)
        print(f"[wechat-auto-reply] 收到终止信号 {sig_name} (PID={os.getpid()})，准备优雅停止", flush=True)
        engine.stop()
        threading_close = getattr(httpd, "shutdown", None)
        if threading_close:
            threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    print(f"[wechat-auto-reply] 看板已启动：http://{config.HOST}:{config.PORT} (PID={os.getpid()})", flush=True)
    try:
        httpd.serve_forever()
    finally:
        engine.stop()
        try:
            httpd.server_close()
        except OSError:
            pass
        db.close()
        try:
            if config.PID_FILE.exists() and config.PID_FILE.read_text(encoding="utf-8").strip() == str(os.getpid()):
                config.PID_FILE.unlink()
        except OSError:
            pass
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)
        except OSError:
            pass


if __name__ == "__main__":
    run_server()
