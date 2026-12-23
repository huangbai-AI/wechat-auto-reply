from __future__ import annotations

import datetime
import random
import time
from dataclasses import dataclass, field
from typing import Any, Callable

import config
from db import StateDB
from idle import get_hid_idle_seconds, is_wechat_frontmost


@dataclass
class GateCheck:
    gate_id: int
    name: str
    passed: bool
    action: str  # allow | queue_draft | cancel | defer | block
    reason: str
    defer_seconds: float = 0.0
    defer_kind: str = ""  # rate_limit | quiet_hours | min_delay | hid_idle


@dataclass
class GuardDecision:
    allowed: bool
    action: str  # allow_send | queue_draft | cancel | defer | block
    gate: str
    reason: str
    delay_seconds: float = 0.0
    defer_seconds: float = 0.0
    defer_kind: str = ""
    checks: list[GateCheck] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "action": self.action,
            "gate": self.gate,
            "reason": self.reason,
            "delay_seconds": round(self.delay_seconds, 2),
            "defer_seconds": round(self.defer_seconds, 2),
            "defer_kind": self.defer_kind,
            "checks": [
                {
                    "gate_id": c.gate_id,
                    "name": c.name,
                    "passed": c.passed,
                    "action": c.action,
                    "reason": c.reason,
                    "defer_seconds": round(c.defer_seconds, 2),
                    "defer_kind": c.defer_kind,
                }
                for c in self.checks
            ],
        }


def _parse_hhmm(hhmm: str) -> tuple[int, int]:
    parts = (hhmm or "00:00").strip().split(":")
    h = max(0, min(23, int(parts[0])))
    m = max(0, min(59, int(parts[1]) if len(parts) > 1 else 0))
    return h, m


def is_in_quiet_hours(now_dt: datetime.datetime, start_str: str, end_str: str) -> bool:
    sh, sm = _parse_hhmm(start_str)
    eh, em = _parse_hhmm(end_str)
    cur = now_dt.hour * 60 + now_dt.minute
    start = sh * 60 + sm
    end = eh * 60 + em
    if start <= end:
        return start <= cur < end
    # Crosses midnight, e.g. 23:30 -> 08:30
    return cur >= start or cur < end


def seconds_until_quiet_end(now_dt: datetime.datetime, start_str: str, end_str: str) -> float:
    eh, em = _parse_hhmm(end_str)
    target = now_dt.replace(hour=eh, minute=em, second=0, microsecond=0)
    if target <= now_dt:
        target = target + datetime.timedelta(days=1)
    return max(60.0, round((target - now_dt).total_seconds(), 1))


class AntiBanGuard:
    """
    代码级六道防封控护栏（白名单自动回复遇节奏/限流/夜间静默一律自动顺延排队发送，不转草稿干等）：
      1. 严格白名单与全局模式控制
      2. 真人反应+打字延迟（硬下限>=6秒）+ 连发合并 + 真人已回自动取消
      3. 硬性频率配额（单会话>=25秒，全局每分<=2/每时<=15/每日<=60，触发时自动顺延排队）+ 300秒去重
      4. 夜间静默时段（默认关闭；开启后在静默时段自动顺延至结束时间发送）
      5. 人机键鼠避让（Quartz 空闲>=3秒）+ 微信输入框草稿保护
      6. 极高连续轮次防死循环（上限 100 轮）+ 连续失败2次熔断 + 一键急停
    """

    def __init__(
        self,
        db: StateDB,
        idle_fn: Callable[[], float] = get_hid_idle_seconds,
        now_fn: Callable[[], float] = time.time,
        rng: random.Random | None = None,
        frontmost_is_wechat_fn: Callable[[], bool] = is_wechat_frontmost,
    ):
        self.db = db
        self.idle_fn = idle_fn
        self.now_fn = now_fn
        self.rng = rng or random.Random()
        self.frontmost_is_wechat_fn = frontmost_is_wechat_fn

    def compute_human_delay(self, reply_text: str, profile_key: str | None = None) -> float:
        key = profile_key or self.db.get_setting("delay_profile", config.DEFAULT_DELAY_PROFILE)
        profile = config.DELAY_PROFILES.get(key) or config.DELAY_PROFILES[config.DEFAULT_DELAY_PROFILE]
        reaction = self.rng.uniform(float(profile["min_reaction"]), float(profile["max_reaction"]))
        typing = len((reply_text or "").strip()) / float(profile["chars_per_sec"])
        total = reaction + typing
        return max(config.MIN_DELAY_FLOOR_SECONDS, round(total, 1))

    def evaluate(
        self,
        *,
        chat_name: str,
        talker_id: str,
        reply_text: str,
        human_already_replied: bool = False,
        composer_has_draft: bool = False,
        check_hid_idle: bool = True,
        frontmost_is_wechat: bool | None = None,
        elapsed_wait_seconds: float | None = None,
        now_ts: float | None = None,
        now_dt: datetime.datetime | None = None,
        is_manual_approve: bool = False,
    ) -> GuardDecision:
        ts = now_ts if now_ts is not None else self.now_fn()
        dt = now_dt if now_dt is not None else datetime.datetime.fromtimestamp(ts)
        settings = self.db.get_all_settings()
        checks: list[GateCheck] = []

        # -------- 闸门 6（前置急停/熔断与防死循环检查） --------
        paused = bool(settings.get("paused", False))
        pause_reason = str(settings.get("pause_reason") or "")
        failures = int(settings.get("consecutive_send_failures", 0))
        chat_state = self.db.get_chat_state(talker_id)
        consec_turns = int(chat_state.get("consecutive_ai_turns", 0))

        if paused and not is_manual_approve:
            checks.append(
                GateCheck(6, "急停/熔断与防死循环", False, "block", f"系统处于急停/暂停状态：{pause_reason or '已手动急停'}")
            )
        elif failures >= config.MAX_CONSECUTIVE_SEND_FAILURES and not is_manual_approve:
            checks.append(
                GateCheck(6, "急停/熔断与防死循环", False, "block", f"连续发送失败已达 {failures} 次，触发自动熔断暂停")
            )
        elif (not is_manual_approve) and consec_turns >= config.MAX_CONSECUTIVE_AI_TURNS:
            checks.append(
                GateCheck(
                    6,
                    "急停/熔断与防死循环",
                    False,
                    "queue_draft",
                    f"已连续自动回复 {consec_turns} 轮（上限 {config.MAX_CONSECUTIVE_AI_TURNS} 轮）且期间本人未手动发言，触发防死循环转人工确认",
                )
            )
        else:
            checks.append(
                GateCheck(
                    6,
                    "急停/熔断与防死循环",
                    True,
                    "allow",
                    f"运行正常，连续AI轮次 {consec_turns}/{config.MAX_CONSECUTIVE_AI_TURNS}，连续失败 {failures}/{config.MAX_CONSECUTIVE_SEND_FAILURES}",
                )
            )

        # -------- 闸门 1：严格白名单与模式 --------
        global_mode = str(settings.get("global_mode", config.DEFAULT_GLOBAL_MODE))
        contact = self.db.get_contact_by_name(chat_name) or self.db.get_contact_by_talker(talker_id)
        if is_manual_approve:
            checks.append(GateCheck(1, "严格白名单与模式", True, "allow", "人工在看板点击确认发送"))
        elif global_mode == "draft_only":
            checks.append(GateCheck(1, "严格白名单与模式", False, "queue_draft", "当前处于「全局仅拟稿人工点发」模式"))
        elif not contact:
            checks.append(GateCheck(1, "严格白名单与模式", False, "block", f"「{chat_name}」不在白名单中，严禁自动发送"))
        elif contact["policy"] == "draft_only":
            checks.append(GateCheck(1, "严格白名单与模式", False, "queue_draft", f"「{chat_name}」当前策略为仅拟稿待确认"))
        elif contact["policy"] != "auto_reply":
            checks.append(GateCheck(1, "严格白名单与模式", False, "block", f"「{chat_name}」自动回复已关闭"))
        else:
            checks.append(GateCheck(1, "严格白名单与模式", True, "allow", f"「{chat_name}」在自动回复白名单内"))

        # -------- 闸门 2：真人延迟 + 真人已回自动取消 --------
        planned_delay = self.compute_human_delay(reply_text, settings.get("delay_profile"))
        if human_already_replied and not is_manual_approve:
            checks.append(
                GateCheck(2, "拟人延迟与真人优先", False, "cancel", "检测到本人已手动回复，自动取消本次 AI 发送")
            )
        elif (
            not is_manual_approve
            and elapsed_wait_seconds is not None
            and elapsed_wait_seconds < config.MIN_DELAY_FLOOR_SECONDS
        ):
            remain_floor = max(1.0, round(config.MIN_DELAY_FLOOR_SECONDS - elapsed_wait_seconds, 1))
            checks.append(
                GateCheck(
                    2,
                    "拟人延迟与真人优先",
                    False,
                    "defer",
                    f"已等待 {elapsed_wait_seconds:.1f} 秒，低于最低防秒回下限 {config.MIN_DELAY_FLOOR_SECONDS:.0f} 秒（自动顺延 {remain_floor:.0f} 秒）",
                    defer_seconds=remain_floor,
                    defer_kind="min_delay",
                )
            )
        else:
            profile_label = config.DELAY_PROFILES.get(
                settings.get("delay_profile", config.DEFAULT_DELAY_PROFILE), {}
            ).get("label", "默认档")
            checks.append(
                GateCheck(
                    2,
                    "拟人延迟与真人优先",
                    True,
                    "allow",
                    f"档位：{profile_label}，计划拟人延迟 {planned_delay:.1f} 秒（硬下限 ≥{config.MIN_DELAY_FLOOR_SECONDS:.0f} 秒），本人未提前手动回复",
                )
            )

        # -------- 闸门 3：硬性频率配额与 300 秒去重（触发间隔/限流自动顺延排队，不卡草稿） --------
        quotas = self.db.get_quota_counts(now=ts)
        last_sent_at = self.db.get_last_sent_time(talker_id)
        since_last_chat = (ts - last_sent_at) if last_sent_at > 0 else 999999.0
        is_dup = self.db.has_recent_duplicate(talker_id, reply_text, config.DEDUP_WINDOW_SECONDS, now=ts)

        if (not is_manual_approve) and is_dup:
            checks.append(
                GateCheck(3, "频率配额与300秒去重", False, "cancel", f"{int(config.DEDUP_WINDOW_SECONDS)}秒内已向该会话发送过相同内容，禁止重复发送")
            )
        elif (not is_manual_approve) and since_last_chat < config.PER_CHAT_MIN_INTERVAL_SECONDS:
            remain = max(1.0, round(config.PER_CHAT_MIN_INTERVAL_SECONDS - since_last_chat + 1.0, 1))
            checks.append(
                GateCheck(
                    3,
                    "频率配额与300秒去重",
                    False,
                    "defer",
                    f"距上次向「{chat_name}」发送仅 {since_last_chat:.1f} 秒，低于单会话最小间隔 {int(config.PER_CHAT_MIN_INTERVAL_SECONDS)} 秒，自动顺延 {remain:.0f} 秒后发送",
                    defer_seconds=remain,
                    defer_kind="rate_limit",
                )
            )
        elif (not is_manual_approve) and quotas["minute"] >= config.GLOBAL_MAX_PER_MINUTE:
            oldest = self.db.get_oldest_sent_in_window(60.0, now=ts)
            remain = max(2.0, round((oldest + 61.0 - ts) if oldest > 0 else 15.0, 1))
            checks.append(
                GateCheck(
                    3,
                    "频率配额与300秒去重",
                    False,
                    "defer",
                    f"触发全局每分钟限流（{quotas['minute']}/{config.GLOBAL_MAX_PER_MINUTE}），自动顺延 {remain:.0f} 秒后发送",
                    defer_seconds=remain,
                    defer_kind="rate_limit",
                )
            )
        elif (not is_manual_approve) and quotas["hour"] >= config.GLOBAL_MAX_PER_HOUR:
            oldest = self.db.get_oldest_sent_in_window(3600.0, now=ts)
            remain = max(15.0, min(300.0, round((oldest + 3601.0 - ts) if oldest > 0 else 60.0, 1)))
            checks.append(
                GateCheck(
                    3,
                    "频率配额与300秒去重",
                    False,
                    "defer",
                    f"触发全局每小时限流（{quotas['hour']}/{config.GLOBAL_MAX_PER_HOUR}），自动顺延 {remain:.0f} 秒后复检发送",
                    defer_seconds=remain,
                    defer_kind="rate_limit",
                )
            )
        elif (not is_manual_approve) and quotas["day"] >= config.GLOBAL_MAX_PER_DAY:
            checks.append(
                GateCheck(
                    3,
                    "频率配额与300秒去重",
                    False,
                    "defer",
                    f"触发全局每日限流（{quotas['day']}/{config.GLOBAL_MAX_PER_DAY}），自动顺延等待次日配额刷新",
                    defer_seconds=300.0,
                    defer_kind="rate_limit",
                )
            )
        else:
            checks.append(
                GateCheck(
                    3,
                    "频率配额与300秒去重",
                    True,
                    "allow",
                    f"配额充足（分 {quotas['minute']}/{config.GLOBAL_MAX_PER_MINUTE} · 时 {quotas['hour']}/{config.GLOBAL_MAX_PER_HOUR} · 日 {quotas['day']}/{config.GLOBAL_MAX_PER_DAY}），无重复",
                )
            )

        # -------- 闸门 4：夜间静默时段（默认关闭；开启时也仅自动顺延至结束时刻，不卡草稿） --------
        quiet_enabled = bool(settings.get("quiet_hours_enabled", config.DEFAULT_QUIET_HOURS_ENABLED))
        quiet_start = str(settings.get("quiet_hours_start", config.DEFAULT_QUIET_START))
        quiet_end = str(settings.get("quiet_hours_end", config.DEFAULT_QUIET_END))
        if (not is_manual_approve) and quiet_enabled and is_in_quiet_hours(dt, quiet_start, quiet_end):
            wait_sec = seconds_until_quiet_end(dt, quiet_start, quiet_end)
            checks.append(
                GateCheck(
                    4,
                    "夜间静默时段",
                    False,
                    "defer",
                    f"当前时间 {dt.strftime('%H:%M')} 处于夜间静默时段（{quiet_start}~{quiet_end}），自动顺延至 {quiet_end} 发送",
                    defer_seconds=wait_sec,
                    defer_kind="quiet_hours",
                )
            )
        else:
            status_txt = f"已开启（{quiet_start}~{quiet_end}，当前非静默时段）" if quiet_enabled else "已关闭（全天自动回复）"
            checks.append(GateCheck(4, "夜间静默时段", True, "allow", status_txt))

        # -------- 闸门 5：人机键鼠避让与草稿保护 --------
        # 同桌面纯后台发送（CGEventPostToPid）不碰鼠标也不抢焦点：
        # 只有当前前台应用本身就是微信（防止本人正在微信输入框打字串字）时，才需要等键鼠空闲 ≥3 秒；
        # 本人在浏览器、编辑器或其他应用里正常办公移动鼠标时直接静默放行。
        wx_frontmost = (
            bool(frontmost_is_wechat)
            if frontmost_is_wechat is not None
            else (bool(self.frontmost_is_wechat_fn()) if check_hid_idle else False)
        )
        idle_secs = self.idle_fn() if (check_hid_idle and wx_frontmost) else config.HID_IDLE_MIN_SECONDS + 1.0
        if composer_has_draft:
            checks.append(
                GateCheck(5, "键鼠避让与草稿保护", False, "queue_draft", "微信输入框已有未发完的草稿，放弃自动发送并转草稿箱")
            )
        elif check_hid_idle and wx_frontmost and (not is_manual_approve) and idle_secs < config.HID_IDLE_MIN_SECONDS:
            checks.append(
                GateCheck(
                    5,
                    "键鼠避让与草稿保护",
                    False,
                    "defer",
                    f"检测到本人正在微信前台操作键鼠（{idle_secs:.1f} 秒前活跃，需空闲 ≥{config.HID_IDLE_MIN_SECONDS:.0f} 秒防串字），顺延等待",
                    defer_seconds=config.HID_DEFER_SECONDS,
                    defer_kind="hid_idle",
                )
            )
        elif check_hid_idle and not wx_frontmost:
            checks.append(
                GateCheck(
                    5,
                    "键鼠避让与草稿保护",
                    True,
                    "allow",
                    "当前前台非微信，同桌面纯后台发送不抢焦点不碰鼠标，直接放行（发送前仍复核微信输入框草稿）",
                )
            )
        else:
            checks.append(
                GateCheck(
                    5,
                    "键鼠避让与草稿保护",
                    True,
                    "allow",
                    f"键鼠已空闲 {idle_secs:.1f} 秒，发送前会二次复核微信输入框草稿",
                )
            )

        # 汇总最终决策：优先级 block > cancel > queue_draft > defer > allow_send
        priority = {"block": 4, "cancel": 3, "queue_draft": 2, "defer": 1}
        failed = [c for c in checks if not c.passed]
        if not failed:
            return GuardDecision(
                allowed=True,
                action="allow_send",
                gate="全部通过",
                reason="六道防封控闸门全部放行",
                delay_seconds=planned_delay,
                checks=sorted(checks, key=lambda x: x.gate_id),
            )

        top = max(failed, key=lambda c: (priority.get(c.action, 0), c.defer_seconds, -c.gate_id))
        defer_sec = 0.0
        defer_kind = ""
        if top.action == "defer":
            defer_checks = [c for c in failed if c.action == "defer"]
            longest = max(defer_checks, key=lambda c: c.defer_seconds)
            defer_sec = longest.defer_seconds
            defer_kind = longest.defer_kind
        return GuardDecision(
            allowed=False,
            action=top.action,
            gate=f"闸门{top.gate_id}·{top.name}",
            reason=top.reason,
            delay_seconds=planned_delay,
            defer_seconds=defer_sec,
            defer_kind=defer_kind,
            checks=sorted(checks, key=lambda x: x.gate_id),
        )
