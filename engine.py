from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import config
import permissions
from db import StateDB
from guard import AntiBanGuard
from llm import ReplyGenerator
from reader import WeChatLocalReader
from sender import BackgroundWeChatSender
from voice import VoiceTranscriber, VoiceTranscriptionResult, format_voice_display

# 仅输入框已有未发完草稿时直接转草稿箱（保护用户正在打的字，绝不覆盖）
DRAFT_FALLBACK_ERROR_CODES = {"composer_has_draft"}

# 临时窗口/侧栏可恢复状态（微信窗口暂时在另一桌面 / 隐藏 / 最小化 / 缩得过小 / 切到非聊天标签或侧栏滚出视野）：
# 绝不切前台、不熔断停服、不丢弃消息，保留在 pending_queue 顺延退避自动重试
TRANSIENT_DEFER_ERROR_CODES = {
    "window_on_other_space",
    "app_hidden",
    "window_minimized",
    "main_window_too_small_or_missing",
    "foreground_required",
    "chat_not_found",
}
SIDEBAR_RETRY_ERROR_CODES = {"foreground_required", "chat_not_found"}
TRANSIENT_DEFER_SECONDS = config.TRANSIENT_DEFER_SECONDS


@dataclass
class PendingBatch:
    talker_id: str
    chat_name: str
    messages: list[dict[str, Any]] = field(default_factory=list)
    created_at: float = 0.0
    send_at: float = 0.0
    planned_delay: float = 0.0
    draft_text: str = ""
    needs_redraft: bool = False
    defer_count: int = 0
    sidebar_retry_count: int = 0
    transient_retry_count: int = 0
    latest_incoming_seq: int = 0
    latest_incoming_local_id: int = 0

    def to_dict(self, now: float) -> dict[str, Any]:
        return {
            "talker_id": self.talker_id,
            "chat_name": self.chat_name,
            "message_count": len(self.messages),
            "texts": [m.get("text", "") for m in self.messages],
            "messages": [
                {
                    "text": m.get("text", ""),
                    "is_voice": bool(m.get("is_voice")),
                    "voice_duration_sec": int(m.get("voice_duration_sec") or 0),
                    "voice_transcribed": bool(m.get("voice_transcribed")),
                    "voice_transcript": str(m.get("voice_transcript") or ""),
                    "voice_method": str(m.get("voice_method") or ""),
                }
                for m in self.messages
            ],
            "draft_text": self.draft_text,
            "planned_delay": round(self.planned_delay, 1),
            "remaining_seconds": max(0.0, round(self.send_at - now, 1)),
            "defer_count": self.defer_count,
            "created_at": self.created_at,
            "send_at": self.send_at,
        }


def _msg_key(m: dict[str, Any]) -> tuple[int, int]:
    return (int(m.get("sort_seq") or 0), int(m.get("local_id") or 0))


def _is_stale_message(
    msg: dict[str, Any],
    now: float,
    max_age_seconds: float = config.MAX_INCOMING_MESSAGE_AGE_SECONDS,
) -> tuple[bool, float]:
    """
    判断入站消息是否为停机/休眠/延迟积压的历史旧消息。
    仅对有效 Unix 秒级时间戳（>= 1_000_000_000）执行时效校验，避免误伤测试中的小整数序号。
    返回 (是否超龄, 距今秒数)。
    """
    create_time = int(msg.get("create_time") or 0)
    if create_time < 1_000_000_000:
        return False, 0.0
    age = float(now) - float(create_time)
    return age > float(max_age_seconds), max(0.0, age)


def _extract_unreplied_tail(
    msgs: list[dict[str, Any]],
    now: float,
    max_age_seconds: float,
) -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], float]]]:
    """
    提取会话末尾最新连续来自对方（from_me=False）的未回复消息批次。
    若最后一条消息已是我方发出（from_me=True），返回空列表，绝不重复回更早历史。
    返回 (有效未回复尾部消息, 超过安全上限的超龄消息列表)。
    """
    if not msgs:
        return [], []
    last_me_idx = -1
    for i, m in enumerate(msgs):
        if m.get("from_me"):
            last_me_idx = i
    tail = msgs[last_me_idx + 1 :]
    if not tail:
        return [], []

    fresh: list[dict[str, Any]] = []
    stale: list[tuple[dict[str, Any], float]] = []
    for m in tail:
        is_stale, age = _is_stale_message(m, now, max_age_seconds)
        if is_stale:
            stale.append((m, age))
        else:
            fresh.append(m)
    return fresh, stale


class AutoReplyEngine:
    def __init__(
        self,
        db: StateDB,
        reader: WeChatLocalReader,
        sender: BackgroundWeChatSender,
        llm: ReplyGenerator,
        guard: AntiBanGuard,
        voice_transcriber: VoiceTranscriber | None = None,
        poll_interval: float = config.POLL_INTERVAL_SECONDS,
        max_incoming_age_seconds: float = config.MAX_INCOMING_MESSAGE_AGE_SECONDS,
        permission_checker: Callable[[], dict[str, Any]] | None = None,
        permission_recheck_interval: float = config.PERMISSION_RECHECK_INTERVAL_SECONDS,
    ):
        self.db = db
        self.reader = reader
        self.sender = sender
        self.llm = llm
        self.guard = guard
        self.voice_transcriber = voice_transcriber
        self.poll_interval = poll_interval
        self.max_incoming_age_seconds = float(max_incoming_age_seconds)
        self.permission_checker = permission_checker
        self.permission_recheck_interval = max(2.0, float(permission_recheck_interval))

        self._lock = threading.RLock()
        self._perm_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._pending: dict[str, PendingBatch] = {}
        self._pending_baseline_sync: set[str] = set()
        self._stopped_once: bool = False
        self._async_init_pending: bool = False
        self._last_poll_at: float = 0.0
        self._last_poll_error: str = ""
        self._permission_blocked: bool = False
        self._last_permission_result: dict[str, Any] | None = None
        self._last_permission_missing_sig: tuple[str, ...] | None = None
        self._last_permission_checked_at: float = 0.0

    # ---------- 生命周期与基线对齐 ----------
    def _sync_human_turns_from_history(self, talker_id: str, msgs: list[dict[str, Any]], now: float) -> None:
        """
        停机期间如果本人在手机或电脑上手动给对方发过消息，重启对齐基线时自动归零连续 AI 轮次。
        """
        chat_state = self.db.get_chat_state(talker_id)
        last_human_seq = int(chat_state.get("last_human_out_seq") or 0)
        newest_human_seq = last_human_seq
        for m in msgs:
            if not m.get("from_me"):
                continue
            seq = int(m.get("sort_seq") or 0)
            if seq <= newest_human_seq:
                continue
            if self.db.match_recent_system_sent(talker_id, m.get("text", ""), window_sec=180.0, now=now):
                continue
            newest_human_seq = seq
        if newest_human_seq > last_human_seq and int(chat_state.get("consecutive_ai_turns") or 0) > 0:
            self.db.reset_ai_turns(talker_id, human_out_seq=newest_human_seq)

    def _already_replied_in_send_log(self, talker_id: str, tail: list[dict[str, Any]]) -> bool:
        """
        防重保护：若 send_log 中最近一次成功发送时间晚于等于尾部最后一条对方消息的 create_time，
        说明我们已针对该批消息成功发出过回复（可能微信库落盘略延迟），绝不重复补发。
        """
        if not tail:
            return False
        latest_ts = int(tail[-1].get("create_time") or 0)
        if latest_ts < 1_000_000_000:
            return False
        last_sent_at = self.db.get_last_sent_time(talker_id)
        return last_sent_at >= float(latest_ts)

    def _sync_single_contact_baseline(
        self,
        contact: dict[str, Any],
        msgs: list[dict[str, Any]],
        now: float,
        reason: str,
    ) -> dict[str, Any]:
        """
        对齐单个联系人水位线：直接以微信聊天记录实际尾部为准。
        只要会话最后一条消息是对方发出（from_me == False，24 小时安全上限内），
        且 send_log 中尚无更晚的成功发送记录，即使旧 state.db 游标曾提前推进到该 local_id
        （例如在待发倒计时期间被 kill -9 或重启），也会自动补回待发队列回复一次。
        只有实际尾部已是己方消息（from_me == True）或已发出成功，才算已回。
        """
        talker_id = contact["talker_id"]
        chat_name = contact["chat_name"]
        prev_cursor = self.db.get_cursor(talker_id)
        self._sync_human_turns_from_history(talker_id, msgs, now)
        latest = msgs[-1]

        self.db.set_cursor(
            talker_id=talker_id,
            chat_name=chat_name,
            last_local_id=latest["local_id"],
            last_sort_seq=latest["sort_seq"],
            last_create_time=latest["create_time"],
        )
        self._pending_baseline_sync.discard(talker_id)

        unreplied_to_trigger: list[dict[str, Any]] = []
        stale_skipped = 0
        trigger_kind = ""

        # 直接以微信真实聊天尾部为准提取所有连续未回复消息（24 小时内）
        fresh_tail, stale_tail = _extract_unreplied_tail(msgs, now, self.max_incoming_age_seconds)
        stale_skipped = len(stale_tail)
        has_delta = False
        if prev_cursor is not None:
            prev_key = (int(prev_cursor["last_sort_seq"]), int(prev_cursor["last_local_id"]))
            has_delta = any(_msg_key(m) > prev_key for m in msgs)

        if fresh_tail:
            latest_tail_lid = int(fresh_tail[-1].get("local_id") or 0)
            already_drafted = (not has_delta) and self.db.has_draft_for_local_id(talker_id, latest_tail_lid)
            if contact["policy"] == "auto_reply":
                if not already_drafted:
                    unreplied_to_trigger = fresh_tail
                    if prev_cursor is None:
                        trigger_kind = "冷启动尾部未回检测"
                    elif has_delta:
                        trigger_kind = "停机重连"
                    else:
                        trigger_kind = "重启尾部未回补发"
            elif has_delta:
                # 非 auto_reply（如 draft_only）仅在确实有新增消息时补建草稿
                unreplied_to_trigger = fresh_tail
                trigger_kind = "停机重连"

        paused = bool(self.db.get_setting("paused", False))
        triggered_count = 0
        if unreplied_to_trigger and not paused and not self._already_replied_in_send_log(talker_id, unreplied_to_trigger):
            triggered_count = len(unreplied_to_trigger)
            self.db.add_event(
                "system",
                chat_name,
                f"{reason}：{trigger_kind}发现末尾有 {triggered_count} 条未回复消息（至 #{latest['local_id']}），已自动合并拟稿并进入排队回复",
                level="info",
                detail={
                    "local_id": latest["local_id"],
                    "sort_seq": latest["sort_seq"],
                    "triggered_unreplied": triggered_count,
                    "stale_skipped": stale_skipped,
                },
            )
            self._handle_incoming_messages(contact, unreplied_to_trigger)
        else:
            stale_note = f"（已跳过超过安全上限的 {stale_skipped} 条陈旧消息）" if stale_skipped > 0 else ""
            self.db.add_event(
                "system",
                chat_name,
                f"{reason}：水位线已对齐至最新消息 #{latest['local_id']}（{latest['time'][11:19]}）{stale_note}，当前末尾无待补回消息",
                level="info",
                detail={
                    "local_id": latest["local_id"],
                    "sort_seq": latest["sort_seq"],
                    "triggered_unreplied": 0,
                    "stale_skipped": stale_skipped,
                },
            )

        return {
            "chat_name": chat_name,
            "talker_id": talker_id,
            "last_local_id": latest["local_id"],
            "last_sort_seq": latest["sort_seq"],
            "last_time": latest["time"],
            "triggered_unreplied": triggered_count,
            "skipped_backlog": stale_skipped,
        }

    def sync_baselines(self, reason: str = "服务启动对齐基线") -> list[dict[str, Any]]:
        """
        同步每个监听联系人的水位线；若存在未回复的尾部消息批次（24 小时安全上限内），
        自动合并拟稿并排队回复，已回复过的历史消息绝不重复回。
        """
        if self._permission_blocked:
            return []
        now = self.guard.now_fn()
        synced = []
        contacts = self.db.list_contacts()
        for c in contacts:
            if c["policy"] == "disabled":
                continue
            talker_id = c["talker_id"]
            chat_name = c["chat_name"]
            try:
                msgs = self.reader.fetch_timeline(talker_id, limit=25)
                if msgs:
                    synced.append(self._sync_single_contact_baseline(c, msgs, now, reason))
                else:
                    self.db.set_cursor(talker_id, chat_name, 0, 0, 0)
                    self._pending_baseline_sync.discard(talker_id)
            except Exception as exc:
                self._pending_baseline_sync.add(talker_id)
                self.db.add_event(
                    "system",
                    chat_name,
                    f"对齐基线失败（首次读库恢复后将自动补齐水位线并检测未回复消息）：{exc}",
                    level="error",
                )
        return synced

    def _refresh_permissions(self, *, log_on_change: bool = True) -> dict[str, Any] | None:
        if self.permission_checker is None:
            return None
        with self._perm_lock:
            res = self.permission_checker()
            now = self.guard.now_fn()
            missing_sig = tuple(sorted(str(k) for k in (res.get("missing_keys") or [])))
            was_blocked = self._permission_blocked
            prev_sig = self._last_permission_missing_sig

            self._last_permission_result = res
            self._last_permission_checked_at = now
            self._permission_blocked = not bool(res.get("all_ok"))
            self._last_permission_missing_sig = missing_sig

            if log_on_change:
                if self._permission_blocked:
                    if (not was_blocked) or (prev_sig != missing_sig):
                        missing_cn = "、".join(res.get("missing_labels") or missing_sig)
                        msg = (
                            f"系统隐私权限未完整授予（缺少：{missing_cn}），"
                            "已自动进入零弹窗静默待命（每 5 秒纯只读预检，绝不触碰微信容器目录、不弹窗不刷屏）；"
                            "在系统设置勾选 Python.app 后 5 秒内自动无感恢复，无需重启"
                        )
                        print(f"[wechat-auto-reply] {msg}", flush=True)
                        self.db.add_event("system", "系统", msg, level="warn", detail={"missing_keys": list(missing_sig)})
                elif was_blocked:
                    msg = "三项系统隐私权限已全部就绪，自动恢复后台静默监听"
                    print(f"[wechat-auto-reply] {msg}", flush=True)
                    self.db.add_event("system", "系统", msg, level="success")
            return res

    def get_permissions_snapshot(self, refresh: bool = False) -> dict[str, Any] | None:
        if self.permission_checker is None:
            return None
        if refresh:
            return self._refresh_permissions(log_on_change=False)
        if self._last_permission_result is not None:
            return self._last_permission_result
        saved = permissions.load_saved_snapshot()
        if saved is not None:
            return {**saved, "initializing": True}
        return {
            "all_ok": not self._permission_blocked,
            "initializing": True,
            "passed_count": 0,
            "total_count": 3,
            "missing_keys": [],
            "missing_labels": [],
            "items": {},
            "ordered_items": [],
        }

    def _finish_startup_init(self) -> None:
        self._refresh_permissions(log_on_change=True)
        if not self._permission_blocked:
            self.sync_baselines("服务启动对齐基线")
            age_hours = max(1, int(round(self.max_incoming_age_seconds / 3600.0)))
            self.db.add_event(
                "system",
                "系统",
                f"后台静默监听已启动（轮询间隔 {self.poll_interval:.0f} 秒，纯后台发送，未回消息自动补回上限 {age_hours} 小时，限流自动顺延排队）",
                level="success",
            )

    def start(self, *, async_init: bool = True) -> None:
        self._stopped_once = False
        self._pending_baseline_sync.clear()
        self._stop_event.clear()
        self._async_init_pending = bool(async_init)
        if not async_init:
            self._finish_startup_init()
        self._thread = threading.Thread(target=self._run_loop, name="wechat-auto-reply-loop", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        with self._lock:
            if self._stopped_once:
                return
            self._stopped_once = True
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=5.0)
        self.db.add_event("system", "系统", "后台监听服务已停止", level="info")

    def pause(self, reason: str = "在看板点击一键急停") -> None:
        with self._lock:
            self.db.set_setting("paused", True)
            self.db.set_setting("pause_reason", reason)
            cancelled = len(self._pending)
            self._pending.clear()
        self.db.add_event(
            "system",
            "系统",
            f"已急停：{reason}" + (f"（同时清空了 {cancelled} 条待发倒计时）" if cancelled else ""),
            level="warn",
        )

    def resume(self) -> list[dict[str, Any]]:
        with self._lock:
            self.db.set_setting("paused", False)
            self.db.set_setting("pause_reason", "")
            self.db.set_setting("consecutive_send_failures", 0)
            self._pending.clear()
        synced = self.sync_baselines("恢复运行重新对齐基线")
        self.db.add_event("system", "系统", "已恢复运行，连续失败计数清零并重新对齐最新水位线", level="success")
        return synced

    def _run_loop(self) -> None:
        if self._async_init_pending and not self._stop_event.is_set():
            self._async_init_pending = False
            try:
                self._finish_startup_init()
            except Exception as exc:
                self._last_poll_error = str(exc)
                self.db.add_event("system", "系统", f"后台启动初始化异常：{exc}", level="error")

        next_poll = self.guard.now_fn() + self.poll_interval
        next_perm_check = self.guard.now_fn() + self.permission_recheck_interval
        while not self._stop_event.is_set():
            now = self.guard.now_fn()
            if self._permission_blocked:
                if now >= next_perm_check:
                    try:
                        self._refresh_permissions(log_on_change=True)
                        if not self._permission_blocked:
                            self.sync_baselines("系统隐私权限就绪自动对齐基线")
                            next_poll = now + self.poll_interval
                    except Exception:
                        pass
                    next_perm_check = now + self.permission_recheck_interval
                self._stop_event.wait(timeout=1.0)
                continue

            if now >= next_poll:
                try:
                    self.poll_once()
                    self._last_poll_at = now
                    self._last_poll_error = ""
                except Exception as exc:
                    self._last_poll_error = str(exc)
                    # 若运行中因权限被系统回收导致读库被拒，自动切回静默等待模式，避免死循环刷日志
                    if self.permission_checker is not None:
                        try:
                            perm = self._refresh_permissions(log_on_change=True)
                            if perm is not None and not perm.get("all_ok"):
                                next_perm_check = now + self.permission_recheck_interval
                                self._stop_event.wait(timeout=1.0)
                                continue
                        except Exception:
                            pass
                    self.db.add_event("system", "系统", f"轮询异常：{exc}", level="error")
                next_poll = now + self.poll_interval

            try:
                self.process_due_batches()
            except Exception as exc:
                self.db.add_event("system", "系统", f"处理待发队列异常：{exc}", level="error")

            self._stop_event.wait(timeout=1.0)

    # ---------- 只读轮询与连发合并 ----------
    def poll_once(self) -> None:
        if self._permission_blocked or self.db.get_setting("paused", False):
            return

        contacts = self.db.list_contacts()
        for c in contacts:
            if c["policy"] == "disabled":
                continue
            self._poll_contact(c)

    def _poll_contact(self, contact: dict[str, Any]) -> None:
        talker_id = contact["talker_id"]
        chat_name = contact["chat_name"]
        cursor = self.db.get_cursor(talker_id)
        msgs = self.reader.fetch_timeline(talker_id, limit=25)
        if not msgs:
            return

        # 若尚无游标，或本次冷启动尚未成功对齐该联系人基线（例如启动瞬间读库短暂失败），走统一基线同步并补回未回尾部消息
        now = self.guard.now_fn()
        if cursor is None or talker_id in self._pending_baseline_sync:
            reason_prefix = "首次初始化水位线" if cursor is None else "冷启动恢复读库补齐基线"
            self._sync_single_contact_baseline(contact, msgs, now, reason_prefix)
            return

        cursor_key = (int(cursor["last_sort_seq"]), int(cursor["last_local_id"]))
        new_msgs = [m for m in msgs if _msg_key(m) > cursor_key]
        if not new_msgs:
            return

        # 立即推进水位线，避免重复触发
        newest = new_msgs[-1]
        self.db.set_cursor(talker_id, chat_name, newest["local_id"], newest["sort_seq"], newest["create_time"])

        human_replied_seq = 0
        latest_incoming_after_me: list[dict[str, Any]] = []

        for m in new_msgs:
            if m["from_me"]:
                matched_source = self.db.match_recent_system_sent(talker_id, m["text"], window_sec=180.0, now=now)
                if matched_source:
                    # 我们系统自己发出去的消息（AI 回复或测试通知），绝不误判为对方消息或人工介入
                    continue
                # 本人在手机或电脑上手动发了消息！
                human_replied_seq = max(human_replied_seq, int(m["sort_seq"]))
                self.db.reset_ai_turns(talker_id, human_out_seq=human_replied_seq)
                latest_incoming_after_me.clear()
                with self._lock:
                    pending = self._pending.pop(talker_id, None)
                if pending:
                    self.db.add_event(
                        "cancelled",
                        chat_name,
                        f"检测到本人已手动回复「{m['text'][:24]}」，自动取消待发送的 AI 回复",
                        level="info",
                        detail={"cancelled_draft": pending.draft_text, "human_msg": m["text"]},
                    )
            else:
                latest_incoming_after_me.append(m)

        if not latest_incoming_after_me:
            return

        # 超龄陈旧消息安全上限保护（默认 24 小时）：24 小时内未回复消息一律自动回复，超过上限的极陈旧记录不翻旧账
        fresh_incoming: list[dict[str, Any]] = []
        stale_incoming: list[tuple[dict[str, Any], float]] = []
        for m in latest_incoming_after_me:
            is_stale, age_sec = _is_stale_message(m, now, self.max_incoming_age_seconds)
            if is_stale:
                stale_incoming.append((m, age_sec))
            else:
                fresh_incoming.append(m)

        if stale_incoming:
            max_age_hr = max(age for _, age in stale_incoming) / 3600.0
            limit_hr = self.max_incoming_age_seconds / 3600.0
            self.db.add_event(
                "guard",
                chat_name,
                f"超龄历史保护：跳过 {len(stale_incoming)} 条超过安全上限的陈旧消息（距今 {max_age_hr:.1f} 小时，上限 {limit_hr:.1f} 小时）",
                level="warn",
                detail={
                    "skipped_count": len(stale_incoming),
                    "skipped_local_ids": [m.get("local_id") for m, _ in stale_incoming],
                    "max_age_seconds": round(max(age for _, age in stale_incoming), 1),
                    "threshold_seconds": self.max_incoming_age_seconds,
                },
            )

        if not fresh_incoming:
            return

        self._handle_incoming_messages(contact, fresh_incoming)

    def _prepare_incoming_messages(
        self, chat_name: str, incoming: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """
        预处理入站消息：若包含微信语音，自动执行转文字（优先零点击本地解码+ASR，失败走纯后台兜底）。
        返回 (enriched_messages, failed_voice_messages)。
        """
        enriched: list[dict[str, Any]] = []
        failed_voices: list[dict[str, Any]] = []

        for orig in incoming:
            m = dict(orig)
            if not m.get("is_voice"):
                enriched.append(m)
                continue

            dur = int(m.get("voice_duration_sec") or 0)
            dur_tag = f' · {dur}"' if dur > 0 else ""

            if m.get("voice_transcribed") and str(m.get("voice_transcript") or "").strip():
                transcript = str(m["voice_transcript"]).strip()
                m["text"] = format_voice_display(transcript, dur, ok=True)
                enriched.append(m)
                continue

            if self.voice_transcriber is None:
                res = VoiceTranscriptionResult(
                    ok=False,
                    method="failed",
                    duration_sec=dur,
                    error="未启用语音转文字模块",
                )
            else:
                try:
                    res = self.voice_transcriber.transcribe_message(m, chat_name)
                except Exception as exc:
                    res = VoiceTranscriptionResult(
                        ok=False,
                        method="failed",
                        duration_sec=dur,
                        error=f"语音转写异常：{exc}",
                    )

            final_dur = res.duration_sec or dur
            final_dur_tag = f' · {final_dur}"' if final_dur > 0 else dur_tag

            if res.ok and res.text.strip():
                m["voice_duration_sec"] = final_dur
                m["voice_transcribed"] = True
                m["voice_transcript"] = res.text.strip()
                m["voice_method"] = res.method
                m["voice_error"] = ""
                m["text"] = format_voice_display(res.text.strip(), final_dur, ok=True)

                method_cn = {
                    "local_silk_asr": "零点击本地转写",
                    "wechat_bg_native": "微信纯后台转文字",
                }.get(res.method, res.method or "语音转写")
                if (res.detail or {}).get("from_cache"):
                    method_cn += "·缓存"

                self.db.add_event(
                    "voice",
                    chat_name,
                    f"语音转写成功（{method_cn}{final_dur_tag}）：「{m['voice_transcript']}」",
                    level="success",
                    detail={
                        "local_id": m.get("local_id"),
                        "server_id": m.get("server_id"),
                        "duration_sec": final_dur,
                        "method": res.method,
                        "transcript": m["voice_transcript"],
                    },
                )
                enriched.append(m)
            else:
                err_reason = res.error or "未能识别出有效语音文字"
                m["voice_duration_sec"] = final_dur
                m["voice_transcribed"] = False
                m["voice_transcript"] = ""
                m["voice_method"] = "failed"
                m["voice_error"] = err_reason
                m["text"] = format_voice_display("", final_dur, ok=False)
                self.db.add_event(
                    "voice",
                    chat_name,
                    f"语音转写失败（{final_dur_tag.lstrip(' ·') or '语音'}）：{err_reason}，安全转入草稿箱待人工处理",
                    level="warn",
                    detail={
                        "local_id": m.get("local_id"),
                        "server_id": m.get("server_id"),
                        "duration_sec": final_dur,
                        "error": err_reason,
                    },
                )
                enriched.append(m)
                failed_voices.append(m)

        return enriched, failed_voices

    def _handle_incoming_messages(self, contact: dict[str, Any], incoming: list[dict[str, Any]]) -> None:
        talker_id = contact["talker_id"]
        chat_name = contact["chat_name"]
        enriched, failed_voices = self._prepare_incoming_messages(chat_name, incoming)
        now = self.guard.now_fn()

        # 若任意一条语音未能转出文字：绝不胡编乱回，直接将本批消息安全转入草稿箱待人工处理
        if failed_voices:
            with self._lock:
                existing = self._pending.pop(talker_id, None)
            combined_msgs = (list(existing.messages) if existing else []) + enriched
            err_summary = "；".join(
                dict.fromkeys(str(v.get("voice_error") or "未转出文字") for v in failed_voices)
            )
            reason = f"收到语音消息但未能转出文字（{err_summary}），为避免答非所问已安全转入草稿箱待人工处理"
            draft_id = self.db.create_draft(talker_id, chat_name, combined_msgs, "", reason)
            self.db.add_event(
                "guard",
                chat_name,
                f"语音未转出文字安全降级转草稿 #{draft_id}：{err_summary}",
                level="warn",
                detail={"draft_id": draft_id, "failed_voice_count": len(failed_voices)},
            )
            return

        joined_preview = " / ".join(m["text"] for m in enriched)[:120]

        with self._lock:
            existing = self._pending.get(talker_id)
            if existing is not None:
                # 闸门 2：等待窗口内连发多条消息 -> 自动合并并刷新等待窗口
                existing.messages.extend(enriched)
                existing.latest_incoming_seq = max(existing.latest_incoming_seq, max(int(m["sort_seq"]) for m in enriched))
                existing.latest_incoming_local_id = max(
                    existing.latest_incoming_local_id, max(int(m["local_id"]) for m in enriched)
                )
                existing.needs_redraft = True
                new_delay = self.guard.compute_human_delay(existing.draft_text or joined_preview)
                target_send_at = max(existing.send_at, now + new_delay)
                existing.send_at = target_send_at
                existing.planned_delay = max(new_delay, round(target_send_at - now, 1))
                self.db.add_event(
                    "waiting",
                    chat_name,
                    f"对方连发新消息「{joined_preview}」，已合并为 {len(existing.messages)} 条统一回复，刷新倒计时 {existing.planned_delay:.1f} 秒",
                    level="info",
                    detail={"merged_count": len(existing.messages), "delay_seconds": existing.planned_delay},
                )
                return

        self.db.add_event(
            "incoming",
            chat_name,
            f"收到新消息：{joined_preview}",
            level="info",
            detail={"messages": [m["text"] for m in enriched], "has_voice": any(m.get("is_voice") for m in enriched)},
        )

        # 读取本人真实风格样本 + 最近上下文，生成拟人回复
        try:
            draft_res = self._generate_contextual_reply(talker_id, chat_name, [m["text"] for m in enriched])
            reply_text = draft_res["reply"]
        except Exception as exc:
            self.db.add_event("drafted", chat_name, f"AI 拟稿失败：{exc}", level="error")
            return

        self.db.add_event(
            "drafted",
            chat_name,
            f"已拟好回复：「{reply_text}」（参考 {draft_res['sample_count']} 条历史口吻样本）",
            level="info",
            detail=draft_res,
        )

        # 初次护栏预检（此时不检查键鼠空闲，键鼠空闲留到真正发送前检查）
        decision = self.guard.evaluate(
            chat_name=chat_name,
            talker_id=talker_id,
            reply_text=reply_text,
            check_hid_idle=False,
            now_ts=now,
        )

        if not decision.allowed:
            if decision.action == "defer":
                wait_delay = max(decision.delay_seconds, decision.defer_seconds, config.MIN_DELAY_FLOOR_SECONDS)
                batch = PendingBatch(
                    talker_id=talker_id,
                    chat_name=chat_name,
                    messages=list(enriched),
                    created_at=now,
                    send_at=now + wait_delay,
                    planned_delay=wait_delay,
                    draft_text=reply_text,
                    needs_redraft=False,
                    latest_incoming_seq=max(int(m["sort_seq"]) for m in enriched),
                    latest_incoming_local_id=max(int(m["local_id"]) for m in enriched),
                )
                with self._lock:
                    self._pending[talker_id] = batch
                self.db.add_event(
                    "waiting",
                    chat_name,
                    f"节奏护栏顺延排队（{decision.gate}）：{decision.reason}，预计 {wait_delay:.0f} 秒后自动后台发送",
                    level="info",
                    detail={"delay_seconds": wait_delay, "draft_text": reply_text, "decision": decision.to_dict()},
                )
                return
            if decision.action == "queue_draft":
                draft_id = self.db.create_draft(talker_id, chat_name, enriched, reply_text, decision.reason)
                self.db.add_event(
                    "guard",
                    chat_name,
                    f"护栏转草稿（{decision.gate}）：{decision.reason}",
                    level="warn",
                    detail={"draft_id": draft_id, "decision": decision.to_dict()},
                )
            else:
                self.db.add_event(
                    "guard",
                    chat_name,
                    f"护栏拦截（{decision.gate}）：{decision.reason}",
                    level="warn",
                    detail={"decision": decision.to_dict()},
                )
            return

        delay = decision.delay_seconds
        batch = PendingBatch(
            talker_id=talker_id,
            chat_name=chat_name,
            messages=list(enriched),
            created_at=now,
            send_at=now + delay,
            planned_delay=delay,
            draft_text=reply_text,
            needs_redraft=False,
            latest_incoming_seq=max(int(m["sort_seq"]) for m in enriched),
            latest_incoming_local_id=max(int(m["local_id"]) for m in enriched),
        )
        with self._lock:
            self._pending[talker_id] = batch
        self.db.add_event(
            "waiting",
            chat_name,
            f"护栏初检通过，进入拟人倒计时 {delay:.1f} 秒后后台静默发送",
            level="info",
            detail={"delay_seconds": delay, "draft_text": reply_text},
        )

    def _generate_contextual_reply(self, talker_id: str, chat_name: str, incoming_texts: list[str]) -> dict[str, Any]:
        auto_sent_texts = self.db.get_auto_sent_texts(talker_id)
        try:
            style = self.reader.extract_style_and_context(
                talker_id,
                voice_lookup=self.db.get_voice_transcript,
                exclude_texts=auto_sent_texts,
            )
        except TypeError:
            try:
                style = self.reader.extract_style_and_context(
                    talker_id, voice_lookup=self.db.get_voice_transcript
                )
            except TypeError:
                style = self.reader.extract_style_and_context(talker_id)
        return self.llm.generate_reply(
            chat_name=chat_name,
            incoming_messages=incoming_texts,
            me_samples=style["me_samples"],
            recent_context=style["recent_context"],
        )

    # ---------- 到点复核与纯后台发送 ----------
    def process_due_batches(self) -> None:
        now = self.guard.now_fn()
        with self._lock:
            due_ids = [tid for tid, b in self._pending.items() if now >= b.send_at]
        for tid in due_ids:
            self._execute_batch(tid)

    def _execute_batch(self, talker_id: str) -> None:
        with self._lock:
            batch = self._pending.get(talker_id)
            if batch is None:
                return

        now = self.guard.now_fn()
        chat_name = batch.chat_name

        # 1. 发送前再次读库：核对对方是否刚刚又补发，或本人是否已经手动回过！
        human_replied = False
        try:
            latest_msgs = self.reader.fetch_timeline(talker_id, limit=12)
            # 先推进游标避免下轮重复
            if latest_msgs:
                last_m = latest_msgs[-1]
                cur = self.db.get_cursor(talker_id)
                if cur is None or _msg_key(last_m) > (int(cur["last_sort_seq"]), int(cur["last_local_id"])):
                    self.db.set_cursor(talker_id, chat_name, last_m["local_id"], last_m["sort_seq"], last_m["create_time"])

            after_batch = [
                m
                for m in latest_msgs
                if _msg_key(m) > (batch.latest_incoming_seq, batch.latest_incoming_local_id)
            ]
            newer_incoming = []
            for m in after_batch:
                if m["from_me"]:
                    if not self.db.match_recent_system_sent(talker_id, m["text"], window_sec=180.0, now=now):
                        human_replied = True
                        self.db.reset_ai_turns(talker_id, human_out_seq=int(m["sort_seq"]))
                        newer_incoming.clear()
                else:
                    newer_incoming.append(m)

            if not human_replied and newer_incoming:
                fresh_newer = [
                    m for m in newer_incoming if not _is_stale_message(m, now, self.max_incoming_age_seconds)[0]
                ]
                if not fresh_newer:
                    newer_incoming = []
                else:
                    newer_incoming = fresh_newer

            if not human_replied and newer_incoming:
                enriched_newer, failed_voices = self._prepare_incoming_messages(chat_name, newer_incoming)
                if failed_voices:
                    with self._lock:
                        self._pending.pop(talker_id, None)
                    combined = list(batch.messages) + enriched_newer
                    err_summary = "；".join(
                        dict.fromkeys(str(v.get("voice_error") or "未转出文字") for v in failed_voices)
                    )
                    reason = f"发送前补发消息包含未转出文字的语音（{err_summary}），安全转入草稿箱待人工处理"
                    draft_id = self.db.create_draft(talker_id, chat_name, combined, "", reason)
                    self.db.add_event(
                        "guard",
                        chat_name,
                        f"发送前补发语音未转出文字，安全转草稿 #{draft_id}：{err_summary}",
                        level="warn",
                    )
                    return

                with self._lock:
                    batch.messages.extend(enriched_newer)
                    batch.latest_incoming_seq = max(int(m["sort_seq"]) for m in enriched_newer)
                    batch.latest_incoming_local_id = max(int(m["local_id"]) for m in enriched_newer)
                    batch.needs_redraft = True
                    extend = max(config.MIN_DELAY_FLOOR_SECONDS, 6.0)
                    batch.send_at = now + extend
                self.db.add_event(
                    "waiting",
                    chat_name,
                    f"发送前复核发现对方又补发了 {len(enriched_newer)} 条消息，合并并顺延 {extend:.0f} 秒",
                    level="info",
                )
                return
        except Exception as exc:
            self.db.add_event("guard", chat_name, f"发送前复核读库失败，转草稿箱保底：{exc}", level="warn")
            with self._lock:
                self._pending.pop(talker_id, None)
            self.db.create_draft(talker_id, chat_name, batch.messages, batch.draft_text, f"发送前读库复核异常：{exc}")
            return

        # 2. 若合并过连发消息，用完整上下文重新拟一条统一回复
        if not human_replied and batch.needs_redraft:
            try:
                draft_res = self._generate_contextual_reply(
                    talker_id, chat_name, [m["text"] for m in batch.messages]
                )
                batch.draft_text = draft_res["reply"]
                batch.needs_redraft = False
                self.db.add_event(
                    "drafted",
                    chat_name,
                    f"合并 {len(batch.messages)} 条连发消息重新拟稿：「{batch.draft_text}」",
                    level="info",
                )
            except Exception as exc:
                with self._lock:
                    self._pending.pop(talker_id, None)
                self.db.create_draft(talker_id, chat_name, batch.messages, batch.draft_text, f"合并重拟失败：{exc}")
                return

        # 3. 最终六道闸门全检（包含真人已回取消 + 键鼠空闲 >= 3 秒 + 延迟硬下限 >= 6 秒）
        elapsed = now - batch.created_at
        decision = self.guard.evaluate(
            chat_name=chat_name,
            talker_id=talker_id,
            reply_text=batch.draft_text,
            human_already_replied=human_replied,
            check_hid_idle=True,
            elapsed_wait_seconds=elapsed,
            now_ts=now,
        )

        if not decision.allowed:
            if decision.action == "defer":
                # 节奏/频率/静默/防秒回顺延：自动将 send_at 顺延至满足间隔的时刻继续自动发，绝不卡草稿
                if decision.defer_kind != "hid_idle":
                    wait_sec = max(2.0, decision.defer_seconds or config.HID_DEFER_SECONDS)
                    with self._lock:
                        batch.send_at = now + wait_sec
                        batch.planned_delay = wait_sec
                    self.db.add_event(
                        "waiting",
                        chat_name,
                        f"节奏保护自动顺延（{decision.gate}）：{decision.reason}，将在 {wait_sec:.0f} 秒后自动发送",
                        level="info",
                        detail={"defer_seconds": wait_sec, "defer_kind": decision.defer_kind},
                    )
                    return

                # 键鼠活跃避让顺延
                batch.defer_count += 1
                if batch.defer_count <= config.HID_MAX_DEFERS:
                    wait_sec = max(config.HID_DEFER_SECONDS, decision.defer_seconds or config.HID_DEFER_SECONDS)
                    batch.send_at = now + wait_sec
                    self.db.add_event(
                        "guard",
                        chat_name,
                        f"{decision.reason}（第 {batch.defer_count}/{config.HID_MAX_DEFERS} 次顺延 {wait_sec:.0f} 秒）",
                        level="info",
                    )
                    return
                # 连续顺延超限仍未空闲，转草稿箱不撞车
                with self._lock:
                    self._pending.pop(talker_id, None)
                self.db.create_draft(talker_id, chat_name, batch.messages, batch.draft_text, "本机键鼠持续活跃，顺延超限，已转草稿箱避免撞车")
                self.db.add_event("guard", chat_name, "本机键鼠持续活跃，已转草稿箱待确认", level="warn")
                return

            with self._lock:
                self._pending.pop(talker_id, None)

            if decision.action == "cancel":
                self.db.add_event("cancelled", chat_name, f"自动取消发送（{decision.gate}）：{decision.reason}", level="info")
            elif decision.action == "queue_draft":
                draft_id = self.db.create_draft(talker_id, chat_name, batch.messages, batch.draft_text, decision.reason)
                self.db.add_event(
                    "guard",
                    chat_name,
                    f"发送前拦截转草稿（{decision.gate}）：{decision.reason}",
                    level="warn",
                    detail={"draft_id": draft_id},
                )
            else:
                self.db.add_event("guard", chat_name, f"发送前拦截（{decision.gate}）：{decision.reason}", level="warn")
            return

        # 4. 放行 -> 从待发队列移除并调用纯后台发送器
        with self._lock:
            self._pending.pop(talker_id, None)

        self._deliver_background(
            talker_id=talker_id,
            chat_name=chat_name,
            text=batch.draft_text,
            source="auto",
            trigger_messages=batch.messages,
            pending_batch=batch,
        )

    def _deliver_background(
        self,
        *,
        talker_id: str,
        chat_name: str,
        text: str,
        source: str,
        trigger_messages: list[dict[str, Any]] | None = None,
        pending_batch: PendingBatch | None = None,
    ) -> dict[str, Any]:
        # 先把即将发送的文本记入时间点前的匹配窗口？不，发完立刻记录，并且发完后若读库出现该条会匹配 send_log
        res = self.sender.send_text(chat_name, text)
        now = self.guard.now_fn()

        # 防复发闭环：若微信主窗口暂时在另一个桌面 Space（window_on_other_space），
        # 当且仅当检测到键鼠已连续空闲满 30 秒时，短暂切到微信所在桌面完成纯后台发送再切回原桌面；
        # 若用户仍在活跃操作键鼠，则绝不抢切桌面，继续留在待发队列自动顺延等待。
        if (
            not res.get("ok")
            and str(res.get("error_code") or "") == "window_on_other_space"
            and source == "auto"
        ):
            idle_secs = float(self.guard.idle_fn())
            if (
                idle_secs >= config.SPACE_SWITCH_IDLE_MIN_SECONDS
                and hasattr(self.sender, "send_text_with_space_switch")
            ):
                self.db.add_event(
                    "waiting",
                    chat_name,
                    f"微信主窗口在另一桌面且键鼠已空闲 {idle_secs:.0f} 秒（≥{int(config.SPACE_SWITCH_IDLE_MIN_SECONDS)} 秒），自动短暂切往微信桌面纯后台发送并还原原桌面",
                    level="info",
                )
                res = self.sender.send_text_with_space_switch(
                    chat_name,
                    text,
                    idle_fn=self.guard.idle_fn,
                    min_idle_seconds=config.SPACE_SWITCH_IDLE_MIN_SECONDS,
                )
                now = self.guard.now_fn()

        if res.get("ok"):
            self.db.log_send(talker_id, chat_name, text, source=source, status="sent", sent_at=now)
            self.db.set_setting("consecutive_send_failures", 0)
            space_note = ""
            if res.get("space_switched"):
                back_txt = "并已自动切回原桌面" if res.get("restored_origin_space") else "（期间检测到用户操作，保持当前桌面）"
                space_note = f" [空闲切桌面 Space {res.get('origin_space')}→{res.get('wechat_space')} 纯后台发送{back_txt}]"
            if source == "auto":
                turns = self.db.increment_ai_turns(talker_id, now=now)
                self.db.add_event(
                    "sent",
                    chat_name,
                    f"纯后台发送成功：「{text}」（当前连续 AI 回复 {turns}/{config.MAX_CONSECUTIVE_AI_TURNS} 轮）{space_note}",
                    level="success",
                    detail=res,
                )
            else:
                self.db.reset_ai_turns(talker_id)
                self.db.add_event(
                    "sent",
                    chat_name,
                    f"人工确认后台发送成功：「{text}」{space_note}",
                    level="success",
                    detail=res,
                )
            return {"ok": True, **res}

        err_code = str(res.get("error_code") or "send_failed")
        err_msg = str(res.get("error") or "后台发送失败")

        # 临时窗口/侧栏状态（另一桌面 / 隐藏 / 最小化 / 窗口缩太小 / 侧栏暂不可见）：
        # 绝不切前台、不熔断停服、不丢弃消息，保留在 pending_queue 自动顺延重试
        if err_code in TRANSIENT_DEFER_ERROR_CODES and source == "auto" and pending_batch is not None:
            if err_code in SIDEBAR_RETRY_ERROR_CODES:
                pending_batch.sidebar_retry_count += 1
                if pending_batch.sidebar_retry_count > config.MAX_SIDEBAR_RETRY_DEFERS:
                    reason = (
                        f"连续 {pending_batch.sidebar_retry_count - 1} 次在后台尝试恢复「聊天」列表并定位会话均未果"
                        f"（{err_code}），为避免无限等待已安全转入草稿箱"
                    )
                    self.db.create_draft(talker_id, chat_name, trigger_messages or pending_batch.messages, text, reason)
                    self.db.add_event("guard", chat_name, reason, level="warn", detail=res)
                    return {"ok": False, "fallback_to_draft": True, **res}

            pending_batch.transient_retry_count += 1
            wait_sec = TRANSIENT_DEFER_SECONDS
            with self._lock:
                if talker_id not in self._pending:
                    pending_batch.send_at = now + wait_sec
                    pending_batch.planned_delay = wait_sec
                    self._pending[talker_id] = pending_batch

            if err_code == "window_on_other_space":
                cur_idle = float(self.guard.idle_fn())
                hint = (
                    f"微信主窗口暂时不在当前桌面（当前键鼠空闲 {cur_idle:.0f} 秒，"
                    f"满 {int(config.SPACE_SWITCH_IDLE_MIN_SECONDS)} 秒空闲后将自动短暂切桌面发送）"
                )
            elif err_code in SIDEBAR_RETRY_ERROR_CODES:
                hint = (
                    f"目标会话暂时不在后台侧栏视野内（{err_code}，第 {pending_batch.sidebar_retry_count}/"
                    f"{config.MAX_SIDEBAR_RETRY_DEFERS} 次保留重试，已自动尝试后台切回聊天页滚顶）"
                )
            elif err_code == "main_window_too_small_or_missing":
                hint = f"微信主窗口暂时过小或不可见（{err_code}），等待窗口恢复后自动补发"
            else:
                hint = f"微信窗口暂时不可投递（{err_code}）"

            self.db.add_event(
                "waiting",
                chat_name,
                f"{hint}，不切前台不熔断不丢消息，已顺延 {wait_sec:.0f} 秒后自动重试",
                level="warn",
                detail=res,
            )
            return {"ok": False, "deferred": True, **res}

        self.db.log_send(
            talker_id, chat_name, text, source=source, status="failed", error_code=err_code, error_msg=err_msg, sent_at=now
        )

        # 若触发 composer_has_draft：绝不覆盖用户正在输入的草稿，立刻转草稿箱！
        if err_code in DRAFT_FALLBACK_ERROR_CODES:
            reason = "检测到微信输入框已有未发完草稿（composer_has_draft），放弃自动发送并转草稿箱"
            if source == "auto":
                self.db.create_draft(talker_id, chat_name, trigger_messages or [], text, reason)
            self.db.add_event("guard", chat_name, reason, level="warn", detail=res)
            return {"ok": False, "fallback_to_draft": True, **res}

        # 其他偶发真实发送异常：累计失败计数；未达熔断上限前保留在 pending_queue 退避重试，绝不丢消息！
        failures = int(self.db.get_setting("consecutive_send_failures", 0)) + 1
        self.db.set_setting("consecutive_send_failures", failures)
        if failures >= config.MAX_CONSECUTIVE_SEND_FAILURES:
            if source == "auto" and pending_batch is not None:
                self.db.create_draft(
                    talker_id,
                    chat_name,
                    trigger_messages or pending_batch.messages,
                    text,
                    f"后台发送连续失败达到 {failures} 次（最近错误：{err_code}），触发熔断并保底转入草稿箱",
                )
            self.db.add_event(
                "guard",
                chat_name,
                f"后台发送失败（{err_code}）：{err_msg}（连续失败 {failures}/{config.MAX_CONSECUTIVE_SEND_FAILURES}）",
                level="error",
                detail=res,
            )
            self.pause(f"发送连续失败达到 {failures} 次（最近错误：{err_code}），已自动触发全局熔断急停")
            return {"ok": False, **res}

        if source == "auto" and pending_batch is not None:
            wait_sec = TRANSIENT_DEFER_SECONDS
            with self._lock:
                if talker_id not in self._pending:
                    pending_batch.send_at = now + wait_sec
                    pending_batch.planned_delay = wait_sec
                    self._pending[talker_id] = pending_batch
            self.db.add_event(
                "waiting",
                chat_name,
                f"后台发送偶发异常（{err_code}，连续失败 {failures}/{config.MAX_CONSECUTIVE_SEND_FAILURES}）：{err_msg}，已保留待发消息并顺延 {wait_sec:.0f} 秒后自动重试",
                level="warn",
                detail=res,
            )
            return {"ok": False, "deferred": True, **res}

        self.db.add_event(
            "guard",
            chat_name,
            f"后台发送失败（{err_code}）：{err_msg}（连续失败 {failures}/{config.MAX_CONSECUTIVE_SEND_FAILURES}）",
            level="error",
            detail=res,
        )
        return {"ok": False, **res}

    # ---------- 人工操作接口（草稿箱 / 待发队列 / 演练测试） ----------
    def approve_draft(self, draft_id: int, edited_text: str | None = None) -> dict[str, Any]:
        draft = self.db.get_draft(draft_id)
        if not draft:
            return {"ok": False, "error": "草稿不存在"}
        if draft["status"] != "pending":
            return {"ok": False, "error": f"草稿当前状态为 {draft['status']}，无需重复发送"}
        final_text = (edited_text if edited_text is not None else draft["draft_text"]).strip()
        if not final_text:
            return {"ok": False, "error": "回复内容不能为空"}

        decision = self.guard.evaluate(
            chat_name=draft["chat_name"],
            talker_id=draft["talker_id"],
            reply_text=final_text,
            check_hid_idle=False,
            is_manual_approve=True,
        )
        if not decision.allowed:
            return {"ok": False, "error": decision.reason, "decision": decision.to_dict()}

        res = self._deliver_background(
            talker_id=draft["talker_id"],
            chat_name=draft["chat_name"],
            text=final_text,
            source="manual_approve",
            trigger_messages=draft.get("trigger_messages"),
        )
        if res.get("ok"):
            self.db.update_draft(draft_id, "sent", final_text)
        return res

    def dismiss_draft(self, draft_id: int) -> dict[str, Any]:
        draft = self.db.get_draft(draft_id)
        if not draft:
            return {"ok": False, "error": "草稿不存在"}
        self.db.update_draft(draft_id, "dismissed")
        self.db.add_event("system", draft["chat_name"], f"已忽略草稿 #{draft_id}", level="info")
        return {"ok": True}

    def cancel_pending(self, talker_id: str, move_to_draft: bool = False) -> dict[str, Any]:
        with self._lock:
            batch = self._pending.pop(talker_id, None)
        if not batch:
            return {"ok": False, "error": "该会话当前没有倒计时中的回复"}
        if move_to_draft:
            draft_id = self.db.create_draft(
                batch.talker_id, batch.chat_name, batch.messages, batch.draft_text, "在看板手动转为草稿"
            )
            self.db.add_event("guard", batch.chat_name, f"已将待发回复转入草稿箱 #{draft_id}", level="info")
            return {"ok": True, "draft_id": draft_id}
        self.db.add_event("cancelled", batch.chat_name, f"在看板手动取消待发回复：「{batch.draft_text}」", level="info")
        return {"ok": True}

    def _primary_contact_name(self) -> str | None:
        contacts = self.db.list_contacts()
        for c in contacts:
            if c.get("policy") == "auto_reply":
                return str(c.get("chat_name") or "") or None
        for c in contacts:
            if c.get("policy") != "disabled":
                return str(c.get("chat_name") or "") or None
        return None

    def simulate_reply(self, chat_name: str, simulated_message: str) -> dict[str, Any]:
        """
        演练测试（绝不真发微信）：基于真实聊天风格生成回复，并跑完六道护栏判定。
        """
        clean_chat = (chat_name or self._primary_contact_name() or "").strip()
        clean_msg = (simulated_message or "").strip()
        if not clean_chat:
            return {"ok": False, "error": "请先输入联系人备注或昵称（或先在右侧添加白名单联系人）"}
        if not clean_msg:
            return {"ok": False, "error": "请输入一句模拟对方发来的消息"}

        contact = self.db.get_contact_by_name(clean_chat)
        talker_id = contact["talker_id"] if contact else ""
        if not talker_id:
            try:
                resolved = self.reader.resolve_chat(clean_chat)
                if resolved:
                    talker_id = resolved["talker_id"]
            except Exception:
                pass

        me_samples: list[str] = []
        recent_context: list[dict[str, str]] = []
        if talker_id:
            try:
                auto_sent_texts = self.db.get_auto_sent_texts(talker_id)
                try:
                    style = self.reader.extract_style_and_context(talker_id, exclude_texts=auto_sent_texts)
                except TypeError:
                    style = self.reader.extract_style_and_context(talker_id)
                me_samples = style["me_samples"]
                recent_context = style["recent_context"]
            except Exception:
                pass

        llm_res = self.llm.generate_reply(
            chat_name=clean_chat,
            incoming_messages=[clean_msg],
            me_samples=me_samples,
            recent_context=recent_context,
        )
        decision = self.guard.evaluate(
            chat_name=clean_chat,
            talker_id=talker_id or f"sim:{clean_chat}",
            reply_text=llm_res["reply"],
            check_hid_idle=True,
        )
        self.db.add_event(
            "system",
            clean_chat,
            f"演练测试（不真发）：模拟来信「{clean_msg[:30]}」→ 拟稿「{llm_res['reply']}」→ {decision.gate}",
            level="info",
            detail={"simulated": True, "decision": decision.to_dict()},
        )
        return {
            "ok": True,
            "simulated_only": True,
            "chat_name": clean_chat,
            "talker_id": talker_id,
            "incoming": clean_msg,
            "reply": llm_res["reply"],
            "model": llm_res["model"],
            "provider": llm_res["provider"],
            "sample_count": llm_res["sample_count"],
            "guard": decision.to_dict(),
        }

    def get_pending_list(self) -> list[dict[str, Any]]:
        now = self.guard.now_fn()
        with self._lock:
            return [b.to_dict(now) for b in self._pending.values()]

    def get_status_snapshot(self, refresh_health: bool = False) -> dict[str, Any]:
        settings = self.db.get_all_settings()
        quotas = self.db.get_quota_counts()
        primary_chat = self._primary_contact_name()
        if self._permission_blocked and not refresh_health:
            health = {
                "ok": False,
                "permission_blocked": True,
                "delivery_mode": "background",
                "error_code": "permission_blocked",
                "error": "等待系统设置开启完全磁盘访问权限（每 5 秒自动无感复检，零弹窗）",
            }
        elif not refresh_health and hasattr(self.sender, "get_cached_health"):
            health = self.sender.get_cached_health(chat_name=primary_chat, trigger_async_refresh=True)
        else:
            health = self.sender.check_health(chat_name=primary_chat, force=refresh_health)
        llm_health = self.llm.health_info()
        voice_health = (
            self.voice_transcriber.health_info()
            if self.voice_transcriber is not None
            else {"ok": False, "zero_ui_ready": False, "fallback_ready": False}
        )
        return {
            "settings": settings,
            "delay_profiles": config.DELAY_PROFILES,
            "quotas": {
                "minute": quotas["minute"],
                "minute_limit": config.GLOBAL_MAX_PER_MINUTE,
                "hour": quotas["hour"],
                "hour_limit": config.GLOBAL_MAX_PER_HOUR,
                "day": quotas["day"],
                "day_limit": config.GLOBAL_MAX_PER_DAY,
                "per_chat_min_interval": int(config.PER_CHAT_MIN_INTERVAL_SECONDS),
                "max_consecutive_failures": config.MAX_CONSECUTIVE_SEND_FAILURES,
                "max_consecutive_ai_turns": config.MAX_CONSECUTIVE_AI_TURNS,
            },
            "health": health,
            "permissions": self.get_permissions_snapshot(refresh=refresh_health),
            "permission_blocked": bool(self._permission_blocked),
            "llm": llm_health,
            "voice": voice_health,
            "contacts": self.db.list_contacts(),
            "cursors": self.db.list_cursors(),
            "pending_queue": self.get_pending_list(),
            "drafts": self.db.list_drafts(status="pending", limit=30),
            "events": self.db.list_events(limit=60),
            "poll": {
                "interval_seconds": self.poll_interval,
                "last_poll_at": self._last_poll_at,
                "last_poll_error": self._last_poll_error,
            },
        }
