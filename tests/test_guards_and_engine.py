from __future__ import annotations

import datetime
import os
import random
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import config  # noqa: E402
from db import StateDB  # noqa: E402
from engine import AutoReplyEngine  # noqa: E402
from guard import AntiBanGuard  # noqa: E402
from reader import normalize_message  # noqa: E402
from voice import VoiceTranscriber, VoiceTranscriptionResult  # noqa: E402

DEMO_CHAT = "测试好友"
DEMO_TALKER = "wxid_demo_friend_01"


class FakeClock:
    def __init__(self, start_ts: float):
        self.t = start_ts

    def __call__(self) -> float:
        return self.t

    def advance(self, secs: float) -> None:
        self.t += secs


class FakeReader:
    def __init__(self, messages_by_talker: dict[str, list[dict]]):
        self.messages_by_talker = messages_by_talker

    def fetch_timeline(self, talker_id: str, limit: int = 30) -> list[dict]:
        msgs = self.messages_by_talker.get(talker_id, [])
        return list(msgs[-limit:])

    def extract_style_and_context(self, talker_id: str, history_limit: int = 120, context_count: int = 14) -> dict:
        msgs = self.fetch_timeline(talker_id, limit=history_limit)
        me = [m["text"] for m in msgs if m["from_me"]]
        ctx = [{"role": "me" if m["from_me"] else "other", "text": m["text"], "time": "20:00:00"} for m in msgs[-context_count:]]
        return {"me_samples": me, "recent_context": ctx, "latest_message": msgs[-1] if msgs else None}


class FakeLLM:
    def __init__(self):
        self.calls: list[list[str]] = []

    def health_info(self) -> dict:
        return {"ok": True, "provider": "mock", "model": "mock-chat"}

    def generate_reply(self, chat_name: str, incoming_messages: list[str], me_samples: list[str], recent_context: list[dict]) -> dict:
        self.calls.append(list(incoming_messages))
        return {
            "reply": f"收到啦({'+'.join(incoming_messages)})",
            "provider": "mock",
            "model": "mock-chat",
            "sample_count": len(me_samples),
        }


class FakeSender:
    def __init__(self, next_result: dict | None = None):
        self.sent: list[tuple[str, str]] = []
        self.next_result = next_result or {"ok": True, "delivery_mode": "background"}

    def check_health(self, chat_name: str | None = None, force: bool = False) -> dict:
        return {"ok": True, "wechat_running": True, "delivery_mode": "background"}

    def send_text(self, chat_name: str, text: str) -> dict:
        if callable(self.next_result):
            return self.next_result(chat_name, text)
        if self.next_result.get("ok"):
            self.sent.append((chat_name, text))
        return dict(self.next_result)


def _mk_msg(local_id: int, sort_seq: int, text: str, from_me: bool, talker: str = DEMO_TALKER) -> dict:
    return {
        "local_id": local_id,
        "server_id": local_id * 100,
        "local_type": 1,
        "sort_seq": sort_seq,
        "create_time": sort_seq // 1000,
        "from_me": from_me,
        "sender": "本人" if from_me else DEMO_CHAT,
        "sender_wxid": "wxid_demo_self" if from_me else talker,
        "talker": talker,
        "chat": DEMO_CHAT,
        "text": text,
        "is_plain_text": True,
        "kind_name": "text",
        "is_voice": False,
        "voice_duration_sec": 0,
        "voice_transcribed": False,
        "voice_transcript": "",
        "voice_method": "",
        "voice_error": "",
        "time": "2026-12-22T20:00:00+08:00",
    }


def _mk_voice_msg(
    local_id: int,
    sort_seq: int,
    duration_sec: int = 3,
    from_me: bool = False,
    talker: str = DEMO_TALKER,
) -> dict:
    m = _mk_msg(local_id, sort_seq, f'[语音 {duration_sec}"]', from_me, talker=talker)
    m["local_type"] = 34
    m["is_plain_text"] = False
    m["kind_name"] = "voice"
    m["is_voice"] = True
    m["voice_duration_sec"] = duration_sec
    return m


class FakeVoiceTranscriber:
    def __init__(self, results_by_local_id: dict[int, VoiceTranscriptionResult]):
        self.results = results_by_local_id
        self.calls: list[int] = []

    def health_info(self) -> dict:
        return {"ok": True, "zero_ui_ready": True, "fallback_ready": True}

    def transcribe_message(self, msg: dict, chat_name: str) -> VoiceTranscriptionResult:
        lid = int(msg.get("local_id") or 0)
        self.calls.append(lid)
        return self.results.get(
            lid,
            VoiceTranscriptionResult(ok=False, method="failed", duration_sec=int(msg.get("voice_duration_sec") or 0), error="未命中模拟转写"),
        )


class TestSixAntiBanGates(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "state.db"
        with mock.patch.dict(os.environ, {"DEFAULT_AUTO_REPLY_CONTACTS": ""}, clear=False):
            self.db = StateDB(self.db_path)
        self.db.upsert_contact(DEMO_CHAT, DEMO_TALKER, "auto_reply")
        # 固定在一个白天的正常时间点（2026-12-22 20:00:00 本地时间）
        self.base_ts = datetime.datetime(2026, 12, 22, 20, 0, 0).timestamp()
        self.clock = FakeClock(self.base_ts)
        self.idle_value = 10.0
        self.wechat_frontmost = False
        self.guard = AntiBanGuard(
            self.db,
            idle_fn=lambda: self.idle_value,
            now_fn=self.clock,
            rng=random.Random(42),
            frontmost_is_wechat_fn=lambda: self.wechat_frontmost,
        )

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_00_db_permissions_0600_and_empty_default_whitelist(self):
        """新库必须为 0600 权限；未配置环境变量时默认白名单为空，配置后可预置"""
        mode = stat.S_IMODE(os.stat(self.db_path).st_mode)
        self.assertEqual(mode, 0o600, "SQLite 状态库必须为 0600 权限")

        # 全新空库默认白名单为空
        fresh_path = Path(self.tmp.name) / "fresh_empty.db"
        with mock.patch.object(config, "get_env", return_value=""):
            fresh_db = StateDB(fresh_path)
            try:
                self.assertEqual(fresh_db.list_contacts(), [], "新库默认白名单必须为空")
            finally:
                fresh_db.close()

        # 通过环境变量 DEFAULT_AUTO_REPLY_CONTACTS 可预置默认白名单
        seeded_path = Path(self.tmp.name) / "fresh_seeded.db"
        with mock.patch.dict(
            os.environ,
            {"DEFAULT_AUTO_REPLY_CONTACTS": "示例好友A:wxid_demo_a:auto_reply,示例好友B:wxid_demo_b:draft_only"},
            clear=False,
        ):
            seeded_db = StateDB(seeded_path)
            try:
                contacts = seeded_db.list_contacts()
                self.assertEqual(len(contacts), 2)
                self.assertEqual(contacts[0]["chat_name"], "示例好友A")
                self.assertEqual(contacts[0]["policy"], "auto_reply")
                self.assertEqual(contacts[1]["chat_name"], "示例好友B")
                self.assertEqual(contacts[1]["policy"], "draft_only")
            finally:
                seeded_db.close()

    def test_01_baseline_cursor_replies_unreplied_tail_but_never_repeats_replied_history(self):
        """启动基线：末尾已回复（from_me=True）或超24小时旧消息绝不重复回；24小时内未回尾部自动补回"""
        talker = DEMO_TALKER
        now_ts = int(self.clock())

        def _mk_ts_msg(lid: int, ts: int, text: str, from_me: bool) -> dict:
            m = _mk_msg(lid, ts * 1000, text, from_me, talker=talker)
            m["create_time"] = ts
            return m

        # 场景 A：历史对话末尾已是己方回复 -> 绝不重复回
        history_replied = [
            _mk_ts_msg(100, now_ts - 600, "之前的旧消息1", False),
            _mk_ts_msg(101, now_ts - 500, "我早就回过啦", True),
        ]
        reader_a = FakeReader({talker: history_replied})
        sender_a = FakeSender()
        llm_a = FakeLLM()
        engine_a = AutoReplyEngine(self.db, reader_a, sender_a, llm_a, self.guard)
        engine_a.sync_baselines("测试启动A")
        self.clock.advance(60)
        engine_a.process_due_batches()
        self.assertEqual(len(llm_a.calls), 0, "末尾已回复的历史消息绝不应重复拟稿")
        self.assertEqual(len(sender_a.sent), 0, "末尾已回复的历史消息绝不能重复发")

        # 场景 B：冷启动无游标，末尾有 24 小时内未回复消息（如 1 小时前）-> 自动合并补回，且重启绝不重复发
        self.db._conn.execute("DELETE FROM cursors")
        self.db._conn.commit()
        now_ts2 = int(self.clock())
        history_unreplied = [
            _mk_ts_msg(200, now_ts2 - 7200, "更早聊完的", False),
            _mk_ts_msg(201, now_ts2 - 7000, "早回过了", True),
            _mk_ts_msg(202, now_ts2 - 3600, "周末想去郊区露营看日落", False),
            _mk_ts_msg(203, now_ts2 - 3600, "[分享：城市周边露营地推荐清单 | @户外生活志 的笔记]", False),
        ]
        reader_b = FakeReader({talker: history_unreplied})
        sender_b = FakeSender()
        llm_b = FakeLLM()
        engine_b = AutoReplyEngine(self.db, reader_b, sender_b, llm_b, self.guard)
        engine_b.sync_baselines("冷启动B")
        self.assertEqual(len(engine_b.get_pending_list()), 1, "冷启动24h内未回尾部应进入排队")
        self.clock.advance(30)
        engine_b.process_due_batches()
        self.assertEqual(len(sender_b.sent), 1, "应合并自动回复一次")
        self.assertIn("郊区露营", sender_b.sent[0][1])
        self.assertIn("露营地推荐", sender_b.sent[0][1])
        self.assertNotIn("更早聊完的", sender_b.sent[0][1], "已回复过的更早历史绝不能混入")

        # 再次重启：游标已对齐且 send_log 已有记录，绝不重复发第二条
        engine_b2 = AutoReplyEngine(self.db, reader_b, sender_b, llm_b, self.guard)
        engine_b2.sync_baselines("再次重启B2")
        self.clock.advance(30)
        engine_b2.process_due_batches()
        self.assertEqual(len(sender_b.sent), 1, "重启后绝不能重复发送同一条未回消息")

    def test_02_gate1_non_whitelist_blocked(self):
        """闸门 1：非白名单联系人一律禁止自动发出"""
        dec = self.guard.evaluate(
            chat_name="陌生联系人",
            talker_id="wxid_demo_stranger_01",
            reply_text="好的收到",
            now_ts=self.clock(),
        )
        self.assertFalse(dec.allowed)
        self.assertEqual(dec.action, "block")
        self.assertIn("不在白名单", dec.reason)

        # draft_only 联系人转草稿
        self.db.upsert_contact("测试同事", "wxid_demo_colleague_01", "draft_only")
        dec2 = self.guard.evaluate(
            chat_name="测试同事",
            talker_id="wxid_demo_colleague_01",
            reply_text="明天聊",
            now_ts=self.clock(),
        )
        self.assertFalse(dec2.allowed)
        self.assertEqual(dec2.action, "queue_draft")

    def test_03_gate2_burst_coalescing_and_min_delay_floor(self):
        """闸门 2：连发多条合并为一次统一回复，且严格遵守 >= 6秒 防秒回下限"""
        talker = DEMO_TALKER
        msgs = [_mk_msg(100, 100000, "旧消息", True)]
        reader = FakeReader({talker: msgs})
        sender = FakeSender()
        llm = FakeLLM()
        engine = AutoReplyEngine(self.db, reader, sender, llm, self.guard)
        engine.sync_baselines("启动")

        # 第 1 条连发消息到达
        msgs.append(_mk_msg(101, 101000, "你在干嘛呀", False))
        engine.poll_once()
        self.assertEqual(len(engine.get_pending_list()), 1)
        first_delay = engine.get_pending_list()[0]["planned_delay"]
        self.assertGreaterEqual(first_delay, config.MIN_DELAY_FLOOR_SECONDS)
        self.assertEqual(len(sender.sent), 0)

        # 3 秒后对方又连发了 2 条
        self.clock.advance(3.0)
        msgs.append(_mk_msg(102, 102000, "吃饭了没", False))
        msgs.append(_mk_msg(103, 103000, "我想喝奶茶", False))
        engine.poll_once()
        pend = engine.get_pending_list()
        self.assertEqual(len(pend), 1)
        self.assertEqual(pend[0]["message_count"], 3, "3 条连发消息应合并到同一个待发批次")

        # 还没到刷新后的倒计时，不应发送
        self.clock.advance(2.0)
        engine.process_due_batches()
        self.assertEqual(len(sender.sent), 0)

        # 倒计时结束 -> 重新拟稿并合并发送一次
        self.clock.advance(30.0)
        engine.process_due_batches()
        self.assertEqual(len(sender.sent), 1, "连发 3 条只应统一发送 1 条合并回复")
        self.assertIn("你在干嘛呀+吃饭了没+我想喝奶茶", sender.sent[0][1])

    def test_04_gate2_human_already_replied_auto_cancel(self):
        """闸门 2：等待期间本人已手动回复，自动取消 AI 发送"""
        talker = DEMO_TALKER
        msgs = [_mk_msg(100, 100000, "旧消息", True)]
        reader = FakeReader({talker: msgs})
        sender = FakeSender()
        llm = FakeLLM()
        engine = AutoReplyEngine(self.db, reader, sender, llm, self.guard)
        engine.sync_baselines("启动")

        # 好友发来新消息
        msgs.append(_mk_msg(101, 101000, "到家了吗", False))
        engine.poll_once()
        self.assertEqual(len(engine.get_pending_list()), 1)

        # 5 秒后本人在手机上手动回了（不触发 poll_once，直接测发送前复核也能拦住！）
        self.clock.advance(5.0)
        msgs.append(_mk_msg(102, 102000, "刚进门哈哈", True))

        # 倒计时结束，发送前复核发现本人已经回过 -> 自动取消！
        self.clock.advance(25.0)
        engine.process_due_batches()
        self.assertEqual(len(sender.sent), 0, "本人手动回复后必须自动取消 AI 发送")
        self.assertEqual(len(engine.get_pending_list()), 0)

    def test_05_gate3_rate_limits_defer_and_dedup(self):
        """闸门 3：单会话 25 秒最小间隔与每分钟 2 条上限改为顺延排队自动发（不卡草稿）；300 秒去重仍取消"""
        talker = DEMO_TALKER
        # 1) 刚发过一条，10 秒后再发 -> 触发 25 秒单会话间隔，返回 defer 自动顺延
        self.db.log_send(talker, DEMO_CHAT, "晚点回家", source="auto", status="sent", sent_at=self.clock())
        self.clock.advance(10.0)
        dec_interval = self.guard.evaluate(
            chat_name=DEMO_CHAT, talker_id=talker, reply_text="路上堵车了", now_ts=self.clock()
        )
        self.assertFalse(dec_interval.allowed)
        self.assertEqual(dec_interval.action, "defer")
        self.assertEqual(dec_interval.defer_kind, "rate_limit")
        self.assertGreaterEqual(dec_interval.defer_seconds, 15.0)
        self.assertIn("最小间隔", dec_interval.reason)

        # 端到端验证引擎：遇单会话 25 秒间隔时不转草稿，而是顺延排队到满足间隔后自动发出
        msgs = [_mk_msg(150, 150000, "旧消息", True)]
        reader = FakeReader({talker: msgs})
        sender = FakeSender()
        llm = FakeLLM()
        engine = AutoReplyEngine(self.db, reader, sender, llm, self.guard)
        engine.sync_baselines("启动")
        msgs.append(_mk_msg(151, 151000, "快到了吗", False))
        engine.poll_once()
        self.assertEqual(len(self.db.list_drafts(status="pending")), 0, "单会话间隔限流绝不能打进草稿箱")
        self.assertEqual(len(engine.get_pending_list()), 1, "应顺延进入 pending 队列自动等待")
        self.clock.advance(25.0)
        engine.process_due_batches()
        self.assertEqual(len(sender.sent), 1, "满足单会话 25 秒间隔后应自动发出")

        # 2) 发相同内容 -> 触发 300 秒去重拦截
        self.clock.advance(40.0)
        dec_dup = self.guard.evaluate(
            chat_name=DEMO_CHAT, talker_id=talker, reply_text="晚点回家", now_ts=self.clock()
        )
        self.assertFalse(dec_dup.allowed)
        self.assertEqual(dec_dup.action, "cancel")
        self.assertIn("相同内容", dec_dup.reason)

        # 3) 全局每分钟已发 2 条 -> 触发每分钟限流，改为 defer 顺延排队（不转草稿）
        self.db.log_send("wxid_demo_other_a", "测试A", "哈哈1", source="auto", status="sent", sent_at=self.clock() - 5)
        self.db.log_send("wxid_demo_other_b", "测试B", "哈哈2", source="auto", status="sent", sent_at=self.clock() - 2)
        dec_min = self.guard.evaluate(
            chat_name=DEMO_CHAT, talker_id=talker, reply_text="马上到家", now_ts=self.clock()
        )
        self.assertFalse(dec_min.allowed)
        self.assertEqual(dec_min.action, "defer")
        self.assertEqual(dec_min.defer_kind, "rate_limit")
        self.assertGreater(dec_min.defer_seconds, 0.0)
        self.assertIn("每分钟限流", dec_min.reason)

    def test_06_gate4_quiet_hours_default_off_and_defer_when_enabled(self):
        """闸门 4：夜间静默默认关闭；手动开启后在夜间时段自动顺延至静默结束，不转草稿干等"""
        night_dt = datetime.datetime(2026, 12, 23, 2, 15, 0)
        # 默认关闭：直接放行
        dec_default = self.guard.evaluate(
            chat_name=DEMO_CHAT,
            talker_id=DEMO_TALKER,
            reply_text="早点睡呀",
            now_ts=night_dt.timestamp(),
            now_dt=night_dt,
        )
        self.assertTrue(dec_default.allowed)

        # 手动开启夜间静默后：返回 defer 顺延至 08:30，不转草稿
        self.db.set_setting("quiet_hours_enabled", True)
        dec_quiet = self.guard.evaluate(
            chat_name=DEMO_CHAT,
            talker_id=DEMO_TALKER,
            reply_text="早点睡呀",
            now_ts=night_dt.timestamp(),
            now_dt=night_dt,
        )
        self.assertFalse(dec_quiet.allowed)
        self.assertEqual(dec_quiet.action, "defer")
        self.assertEqual(dec_quiet.defer_kind, "quiet_hours")
        self.assertGreater(dec_quiet.defer_seconds, 3600.0)
        self.assertIn("夜间静默", dec_quiet.reason)

    def test_07_gate5_hid_idle_defer_and_draft_fallback(self):
        """闸门 5：前台非微信时同桌面纯后台直接放行；前台为微信且键鼠活跃 (<3秒) 自动顺延；遇草稿/前台需求转草稿"""
        talker = DEMO_TALKER
        # 1) 用户在浏览器/编辑器等其他应用里操作键鼠（idle=0.0, frontmost!=WeChat）-> 直接放行
        self.wechat_frontmost = False
        self.idle_value = 0.0
        dec_other_app = self.guard.evaluate(
            chat_name=DEMO_CHAT, talker_id=talker, reply_text="好的呀", check_hid_idle=True, now_ts=self.clock()
        )
        self.assertTrue(dec_other_app.allowed, "用户在其他应用操作键鼠时，同桌面纯后台发送不应被顺延卡住")

        # 2) 用户焦点本身就在微信里操作键鼠（idle=1.2, frontmost==WeChat）-> 顺延防串字
        self.wechat_frontmost = True
        self.idle_value = 1.2
        dec = self.guard.evaluate(
            chat_name=DEMO_CHAT, talker_id=talker, reply_text="好的呀", check_hid_idle=True, now_ts=self.clock()
        )
        self.assertFalse(dec.allowed)
        self.assertEqual(dec.action, "defer")
        self.assertIn("微信前台操作键鼠", dec.reason)
        self.wechat_frontmost = False

        # 测试 composer_has_draft 自动转草稿箱而非强发；foreground_required 保留在待发队列退避重试而非直接丢草稿
        self.idle_value = 12.0
        msgs_draft = [_mk_msg(200, 200000, "旧", True)]
        reader_d = FakeReader({talker: msgs_draft})
        sender_d = FakeSender(next_result={"ok": False, "error_code": "composer_has_draft", "error": "mock composer_has_draft"})
        llm_d = FakeLLM()
        engine_d = AutoReplyEngine(self.db, reader_d, sender_d, llm_d, self.guard)
        engine_d.sync_baselines("启动")
        msgs_draft.append(_mk_msg(201, 201000, "测试composer_has_draft", False))
        engine_d.poll_once()
        self.clock.advance(25.0)
        engine_d.process_due_batches()
        drafts = self.db.list_drafts(status="pending")
        self.assertTrue(any("composer_has_draft" in d["reason"] for d in drafts), "composer_has_draft 必须落入待确认草稿箱")
        self.assertFalse(self.db.get_setting("paused", False), "composer_has_draft 属于保护转草稿，不误触发失败熔断")

    def test_08_gate6_high_turn_limit_and_circuit_breaker(self):
        """闸门 6：连续自动回复放宽上限（聊满 10 轮正常放行）；连续发送失败 2 次自动熔断"""
        talker = DEMO_TALKER
        for _ in range(10):
            self.db.increment_ai_turns(talker, now=self.clock())
        dec_10 = self.guard.evaluate(
            chat_name=DEMO_CHAT, talker_id=talker, reply_text="哈哈哈", now_ts=self.clock()
        )
        self.assertTrue(dec_10.allowed, "连续聊 10 轮必须继续正常放行")

        # 达到极高上限（100 轮）才兜底
        for _ in range(config.MAX_CONSECUTIVE_AI_TURNS - 10):
            self.db.increment_ai_turns(talker, now=self.clock())
        dec_loop = self.guard.evaluate(
            chat_name=DEMO_CHAT, talker_id=talker, reply_text="哈哈哈", now_ts=self.clock()
        )
        self.assertFalse(dec_loop.allowed)
        self.assertEqual(dec_loop.action, "queue_draft")
        self.assertIn("死循环", dec_loop.reason)

        # 本人发言后重置连续轮次
        self.db.reset_ai_turns(talker, human_out_seq=999999)
        dec_ok = self.guard.evaluate(
            chat_name=DEMO_CHAT, talker_id=talker, reply_text="哈哈哈", now_ts=self.clock()
        )
        self.assertTrue(dec_ok.allowed)

        # 连续 2 次真实发送失败 -> 第 1 次保留在队列重试不丢消息，第 2 次仍失败才自动急停熔断并转草稿保底
        msgs = [_mk_msg(300, 300000, "旧", True)]
        reader = FakeReader({talker: msgs})
        sender = FakeSender(next_result={"ok": False, "error_code": "send_timeout", "error": "模拟超时"})
        llm = FakeLLM()
        engine = AutoReplyEngine(self.db, reader, sender, llm, self.guard)
        engine.sync_baselines("启动")

        msgs.append(_mk_msg(301, 301000, "触发连续超时", False))
        engine.poll_once()
        # 第 1 次超时：不丢消息，保留在 pending_queue 等待退避重试
        self.clock.advance(40.0)
        engine.process_due_batches()
        self.assertFalse(self.db.get_setting("paused", False))
        self.assertEqual(self.db.get_setting("consecutive_send_failures", 0), 1)
        self.assertEqual(len(engine.get_pending_list()), 1, "首次发送失败必须保留在待发队列退避重试，绝不丢弃消息")

        # 第 2 次重试仍超时：触发全局熔断急停，并把未发消息保底转入草稿箱
        self.clock.advance(20.0)
        engine.process_due_batches()
        self.assertTrue(self.db.get_setting("paused", False), "连续 2 次发送失败后必须自动急停熔断")
        self.assertIn("熔断", self.db.get_setting("pause_reason", ""))
        self.assertGreaterEqual(len(self.db.list_drafts(status="pending")), 1, "熔断时应把未发批次保底转草稿")

    def test_09_reader_normalizes_voice_xml(self):
        """语音 XML 必须被识别为 is_voice=True 并解析时长，绝不能误判为 [富媒体消息]"""
        raw = {
            "local_id": 1840,
            "server_id": 1000000000000000001,
            "local_type": 34,
            "sort_seq": 1797950402000,
            "create_time": 1797950402,
            "from_me": False,
            "sender": DEMO_CHAT,
            "sender_wxid": DEMO_TALKER,
            "talker": DEMO_TALKER,
            "chat": DEMO_CHAT,
            "text": '<msg><voicemsg endflag="1" voiceformat="4" voicelength="1960" length="3530" /></msg>',
            "kind_name": "voice",
            "time": "2026-12-22T22:40:02+08:00",
        }
        norm = normalize_message(raw)
        self.assertTrue(norm["is_voice"])
        self.assertEqual(norm["kind_name"], "voice")
        self.assertEqual(norm["voice_duration_sec"], 2)
        self.assertEqual(norm["text"], '[语音 2"]')
        self.assertFalse(norm["is_plain_text"])

    def test_10_voice_incoming_transcribed_and_auto_replied(self):
        """收到语音消息 -> 转写为文字 -> 走拟稿与六道护栏 -> 纯后台自然回复"""
        talker = DEMO_TALKER
        msgs = [_mk_msg(400, 400000, "旧消息", True)]
        reader = FakeReader({talker: msgs})
        sender = FakeSender()
        llm = FakeLLM()
        vt = FakeVoiceTranscriber(
            {
                401: VoiceTranscriptionResult(
                    ok=True, text="晚上吃啥呀", method="local_silk_asr", duration_sec=4
                )
            }
        )
        engine = AutoReplyEngine(self.db, reader, sender, llm, self.guard, voice_transcriber=vt)
        engine.sync_baselines("启动")

        msgs.append(_mk_voice_msg(401, 401000, duration_sec=4))
        engine.poll_once()

        self.assertEqual(vt.calls, [401])
        self.assertEqual(len(engine.get_pending_list()), 1)
        self.assertIn('[对方语音 4"]: 晚上吃啥呀', engine.get_pending_list()[0]["texts"][0])

        self.clock.advance(25.0)
        engine.process_due_batches()

        self.assertEqual(len(sender.sent), 1)
        self.assertIn('[对方语音 4"]: 晚上吃啥呀', sender.sent[0][1])
        events = self.db.list_events(limit=20)
        self.assertTrue(any(e["stage"] == "voice" and "晚上吃啥呀" in e["summary"] for e in events))

    def test_11_voice_plus_text_burst_coalescing(self):
        """语音 + 语音 + 文字连发合并：全部转写后合并成一次统一回复"""
        talker = DEMO_TALKER
        msgs = [_mk_msg(500, 500000, "旧消息", True)]
        reader = FakeReader({talker: msgs})
        sender = FakeSender()
        llm = FakeLLM()
        vt = FakeVoiceTranscriber(
            {
                501: VoiceTranscriptionResult(
                    ok=True, text="你现在在干什么呢", method="local_silk_asr", duration_sec=2
                ),
                502: VoiceTranscriptionResult(
                    ok=True, text="你能听得到语音吗", method="local_silk_asr", duration_sec=3
                ),
            }
        )
        engine = AutoReplyEngine(self.db, reader, sender, llm, self.guard, voice_transcriber=vt)
        engine.sync_baselines("启动")

        msgs.append(_mk_voice_msg(501, 501000, duration_sec=2))
        engine.poll_once()
        self.assertEqual(len(engine.get_pending_list()), 1)

        # 3 秒后连发第二条语音和一条文字
        self.clock.advance(3.0)
        msgs.append(_mk_voice_msg(502, 502000, duration_sec=3))
        msgs.append(_mk_msg(503, 503000, "快回我呀", False))
        engine.poll_once()

        pend = engine.get_pending_list()
        self.assertEqual(len(pend), 1)
        self.assertEqual(pend[0]["message_count"], 3)

        self.clock.advance(30.0)
        engine.process_due_batches()

        self.assertEqual(len(sender.sent), 1, "语音+文字连发 3 条必须合并为 1 条统一回复")
        sent_text = sender.sent[0][1]
        self.assertIn("你现在在干什么呢", sent_text)
        self.assertIn("你能听得到语音吗", sent_text)
        self.assertIn("快回我呀", sent_text)

    def test_12_voice_failure_safe_degrades_to_draft_box(self):
        """语音转写失败时绝不胡编乱回，直接安全降级入草稿箱；连发中遇失败语音也会中止自动发送转草稿"""
        talker = DEMO_TALKER
        msgs = [_mk_msg(600, 600000, "旧消息", True)]
        reader = FakeReader({talker: msgs})
        sender = FakeSender()
        llm = FakeLLM()
        vt = FakeVoiceTranscriber(
            {
                601: VoiceTranscriptionResult(
                    ok=False, method="failed", duration_sec=5, error="语音听不清或背景太吵"
                ),
                602: VoiceTranscriptionResult(
                    ok=False, method="failed", duration_sec=4, error="语音数据暂未落盘"
                ),
            }
        )
        engine = AutoReplyEngine(self.db, reader, sender, llm, self.guard, voice_transcriber=vt)
        engine.sync_baselines("启动")

        # 场景 A：单条语音转写失败
        msgs.append(_mk_voice_msg(601, 601000, duration_sec=5))
        engine.poll_once()
        self.clock.advance(30.0)
        engine.process_due_batches()

        self.assertEqual(len(llm.calls), 0, "语音未转出文字时绝不能让大模型瞎编回复")
        self.assertEqual(len(sender.sent), 0, "语音未转出文字时绝不能自动发微信")
        drafts = self.db.list_drafts(status="pending")
        self.assertEqual(len(drafts), 1)
        self.assertEqual(drafts[0]["draft_text"], "")
        self.assertIn("未能转出文字", drafts[0]["reason"])
        self.assertEqual(drafts[0]["trigger_messages"][0]["is_voice"], True)
        self.assertEqual(drafts[0]["trigger_messages"][0]["voice_transcribed"], False)

        # 场景 B：先发文字进入倒计时，接着补发一条转写失败的语音 -> 取消倒计时并整批转草稿箱
        msgs.append(_mk_msg(6020, 602000, "我跟你说个事", False))
        engine.poll_once()
        self.assertEqual(len(engine.get_pending_list()), 1)

        self.clock.advance(2.0)
        msgs.append(_mk_voice_msg(602, 603000, duration_sec=4))
        engine.poll_once()
        self.assertEqual(len(engine.get_pending_list()), 0, "连发中包含未转出文字的语音，必须中止自动发送")

        self.clock.advance(30.0)
        engine.process_due_batches()
        self.assertEqual(len(sender.sent), 0)
        drafts2 = self.db.list_drafts(status="pending")
        self.assertEqual(len(drafts2), 2)
        self.assertEqual(len(drafts2[0]["trigger_messages"]), 2)

    def test_13_voice_bg_fallback_respects_hid_idle_guard(self):
        """兜底纯后台微信转文字必须检查键鼠空闲 >= 3秒，用户正在操作时绝不触碰微信窗口"""
        called_bg = []

        class SpySender(FakeSender):
            def transcribe_recent_voices(self, chat_name: str, limit: int = 10) -> dict:
                called_bg.append((chat_name, limit))
                return {
                    "ok": True,
                    "delivery_mode": "background",
                    "messages": [
                        {
                            "sender": "OTHER",
                            "is_voice": True,
                            "voice_transcribed": True,
                            "voice_duration_sec": 3,
                            "text": "兜底转出来的语音",
                        }
                    ],
                }

        spy = SpySender()
        # 情况 1：键鼠持续活跃 (0.5s < 3s) -> 绝不调用后台转文字
        vt_busy = VoiceTranscriber(
            db=self.db,
            sender=spy,
            idle_fn=lambda: 0.5,
            sleep_fn=lambda _s: None,
        )
        res_busy = vt_busy._try_wechat_background_fallback(DEMO_CHAT, duration_sec=3)
        self.assertFalse(res_busy.ok)
        self.assertEqual(len(called_bg), 0, "键鼠活跃期间绝不能调用微信后台转文字")

        # 情况 2：键鼠空闲 >= 3s -> 允许纯后台兜底并正确提取文本
        vt_idle = VoiceTranscriber(
            db=self.db,
            sender=spy,
            idle_fn=lambda: 5.0,
            sleep_fn=lambda _s: None,
        )
        res_ok = vt_idle._try_wechat_background_fallback(DEMO_CHAT, duration_sec=3)
        self.assertTrue(res_ok.ok)
        self.assertEqual(res_ok.method, "wechat_bg_native")
        self.assertEqual(res_ok.text, "兜底转出来的语音")
        self.assertEqual(len(called_bg), 1)

    def test_14_reconnect_auto_replies_unreplied_within_24h_and_skips_over_24h(self):
        """停机重连补回：24 小时内未回消息自动补回；超过 24 小时陈旧历史不翻旧账"""
        talker = DEMO_TALKER
        now_ts = int(self.clock())

        def _mk_real_msg(local_id: int, create_ts: int, text: str, from_me: bool) -> dict:
            m = _mk_msg(local_id, create_ts * 1000, text, from_me, talker=talker)
            m["create_time"] = create_ts
            return m

        # 场景 A：停机前水位线在 #1844，停机期间本人手动发过消息，随后好友发了 10 分钟前未回消息
        self.db.set_cursor(talker, DEMO_CHAT, 1844, (now_ts - 7200) * 1000, now_ts - 7200)
        self.db.increment_ai_turns(talker, now=now_ts - 7200)
        self.db.increment_ai_turns(talker, now=now_ts - 7100)
        msgs = [
            _mk_real_msg(1844, now_ts - 7200, "昨晚消息", False),
            _mk_real_msg(1910, now_ts - 1800, "你觉得怎么样", True),  # 停机期间本人手动发过消息
            _mk_real_msg(1915, now_ts - 600, "这家新开的咖啡店挺有意思", False),
            _mk_real_msg(1916, now_ts - 599, "[分享：城市独立咖啡馆打卡合集 | @探店笔记 的笔记]", False),
        ]

        # 模拟启动瞬间读库暂时失败，随后首次轮询恢复读库
        class FlakyReader(FakeReader):
            def __init__(self, data):
                super().__init__(data)
                self.fail_next = True

            def fetch_timeline(self, talker_id: str, limit: int = 30) -> list[dict]:
                if self.fail_next:
                    self.fail_next = False
                    raise RuntimeError("模拟启动瞬间微信数据库未就绪")
                return super().fetch_timeline(talker_id, limit=limit)

        reader = FlakyReader({talker: msgs})
        sender = FakeSender()
        llm = FakeLLM()
        engine = AutoReplyEngine(self.db, reader, sender, llm, self.guard)

        engine.sync_baselines("模拟停机重连")
        self.assertIn(talker, engine._pending_baseline_sync)

        # 首次轮询恢复读库 -> 推进水位线，自动合并补回 10 分钟前的 #1915+#1916，同时归零旧 AI 轮次
        engine.poll_once()
        self.assertEqual(self.db.get_cursor(talker)["last_local_id"], 1916)
        self.assertEqual(len(engine.get_pending_list()), 1)
        self.clock.advance(40.0)
        engine.process_due_batches()

        self.assertEqual(len(sender.sent), 1, "24 小时内的停机未回消息必须自动合并回复")
        self.assertIn("咖啡店", sender.sent[0][1])
        self.assertIn("独立咖啡馆", sender.sent[0][1])

        # 场景 B：运行中遇到超过 24 小时（如 30 小时前）但 sort_seq 较新的极陈旧积压 -> 超过安全上限不翻旧账，但推进游标
        now_ts2 = int(self.clock())
        stale_delayed = _mk_real_msg(1917, now_ts2 - 30 * 3600, "30小时前超龄旧消息", False)
        stale_delayed["sort_seq"] = (now_ts2 + 1) * 1000
        msgs.append(stale_delayed)
        engine.poll_once()
        self.clock.advance(30.0)
        engine.process_due_batches()

        self.assertEqual(len(sender.sent), 1, "超过 24 小时安全上限的陈旧消息不应补回")
        self.assertEqual(self.db.get_cursor(talker)["last_local_id"], 1917)

        # 场景 C：收到 15 分钟前（仍在 24h 内）的新消息 -> 正常自动回复
        now_ts3 = int(self.clock())
        m1918 = _mk_real_msg(1918, now_ts3 - 900, "中午吃什么呀", False)
        m1918["sort_seq"] = (now_ts3 + 10) * 1000
        msgs.append(m1918)
        engine.poll_once()
        self.assertEqual(len(engine.get_pending_list()), 1)
        self.clock.advance(40.0)
        engine.process_due_batches()
        self.assertEqual(len(sender.sent), 2)
        self.assertIn("中午吃什么呀", sender.sent[1][1])

    def test_16_reader_parses_rich_link_cards_and_engine_replies_image_sticker(self):
        """富文本分享卡片提取标题与摘要；纯图片/表情包结合上下文自动回应不吞不卡草稿"""
        share_xml = (
            '<?xml version="1.0"?>\n<msg>\n'
            '\t<appmsg appid="wx0000000000000000" sdkver="0">\n'
            '\t\t<title>城市独立咖啡馆打卡合集</title>\n'
            '\t\t<des>@探店笔记 的笔记\n38人分享</des>\n'
            '\t\t<type>5</type>\n'
            '\t</appmsg>\n'
            '\t<appinfo><appname>小红书</appname></appinfo>\n</msg>'
        )
        norm_link = normalize_message({
            "local_id": 1916,
            "server_id": 999,
            "local_type": 21474836529,
            "sort_seq": 1797997416001,
            "create_time": 1797997416,
            "from_me": False,
            "sender": DEMO_CHAT,
            "talker": DEMO_TALKER,
            "text": share_xml,
            "kind_name": "link",
            "time": "2026-12-23T11:43:36+08:00",
        })
        self.assertEqual(
            norm_link["text"],
            "[分享：城市独立咖啡馆打卡合集 | @探店笔记 的笔记]",
        )

        # 纯图片 & 表情包也正常进入自动回复链路，不丢弃不卡草稿
        norm_img = normalize_message({
            "local_id": 1913,
            "sort_seq": 1797996939000,
            "create_time": int(self.clock()) - 5,
            "from_me": False,
            "talker": DEMO_TALKER,
            "text": '<?xml version="1.0"?><msg><img length="1234" /></msg>',
            "kind_name": "image",
        })
        norm_emoji = normalize_message({
            "local_id": 1914,
            "sort_seq": 1797996943000,
            "create_time": int(self.clock()) - 3,
            "from_me": False,
            "talker": DEMO_TALKER,
            "text": '<msg><emoji md5="abc" /></msg>',
            "kind_name": "sticker",
        })
        self.assertEqual(norm_img["text"], "[图片]")
        self.assertEqual(norm_emoji["text"], "[表情包]")

        talker = DEMO_TALKER
        msgs = [_mk_msg(1910, 1797996000000, "看这个", True)]
        reader = FakeReader({talker: msgs})
        sender = FakeSender()
        llm = FakeLLM()
        engine = AutoReplyEngine(self.db, reader, sender, llm, self.guard)
        engine.sync_baselines("启动")

        msgs.extend([norm_img, norm_emoji])
        engine.poll_once()
        self.assertEqual(len(self.db.list_drafts(status="pending")), 0)
        self.clock.advance(30.0)
        engine.process_due_batches()
        self.assertEqual(len(sender.sent), 1)
        self.assertIn("[图片]+[表情包]", sender.sent[0][1])

    def test_17_transient_window_other_space_defers_without_breaker(self):
        """微信主窗口临时在另一个桌面 Space（window_on_other_space）时，自动顺延排队重试，不熔断不丢消息"""
        talker = DEMO_TALKER
        msgs = [_mk_msg(1920, 1797998000000, "旧", True)]
        reader = FakeReader({talker: msgs})
        state = {"fail": True}

        def _sender_fn(chat_name: str, text: str) -> dict:
            if state["fail"]:
                return {
                    "ok": False,
                    "delivery_mode": "background",
                    "error_code": "window_on_other_space",
                    "error": "WeChat's main window is on another macOS Desktop Space",
                }
            sender.sent.append((chat_name, text))
            return {"ok": True, "delivery_mode": "background"}

        sender = FakeSender(next_result=_sender_fn)
        llm = FakeLLM()
        engine = AutoReplyEngine(self.db, reader, sender, llm, self.guard)
        engine.sync_baselines("启动")

        msgs.append(_mk_msg(1921, 1797998010000, "你在哪呢", False))
        engine.poll_once()
        self.clock.advance(25.0)
        engine.process_due_batches()

        self.assertFalse(self.db.get_setting("paused", False), "临时不在当前桌面绝不应触发失败熔断")
        self.assertEqual(self.db.get_setting("consecutive_send_failures", 0), 0)
        self.assertEqual(len(self.db.list_drafts(status="pending")), 0, "临时不在当前桌面应顺延排队而非卡草稿")
        self.assertEqual(len(engine.get_pending_list()), 1, "消息必须留在待发队列自动重试")

        # 切回微信所在桌面后，顺延到点自动发送成功
        state["fail"] = False
        self.clock.advance(20.0)
        engine.process_due_batches()
        self.assertEqual(len(sender.sent), 1)
        self.assertEqual(len(engine.get_pending_list()), 0)

    def test_18_window_other_space_auto_switches_only_when_idle_30s(self):
        """window_on_other_space 防复发闭环：键鼠空闲 <30s 绝不抢切桌面；满 30s 自动短暂切桌面纯后台发送并还原"""
        talker = DEMO_TALKER
        msgs = [_mk_msg(1930, 1797999000000, "旧", True)]
        reader = FakeReader({talker: msgs})
        space_switch_calls: list[tuple[str, str]] = []

        class SpaceAwareSender(FakeSender):
            def send_text(self, chat_name: str, text: str) -> dict:
                return {
                    "ok": False,
                    "delivery_mode": "background",
                    "error_code": "window_on_other_space",
                    "error": "WeChat's main window is on another macOS Desktop Space",
                }

            def send_text_with_space_switch(self, chat_name: str, text: str, *, idle_fn, min_idle_seconds: float = 30.0) -> dict:
                space_switch_calls.append((chat_name, text))
                self.sent.append((chat_name, text))
                return {
                    "ok": True,
                    "delivery_mode": "background",
                    "space_switched": True,
                    "origin_space": 5,
                    "wechat_space": 1,
                    "restored_origin_space": True,
                }

        sender = SpaceAwareSender()
        llm = FakeLLM()
        engine = AutoReplyEngine(self.db, reader, sender, llm, self.guard)
        engine.sync_baselines("启动")

        # 键鼠仅空闲 10 秒 (< 30 秒) -> 绝不抢切桌面，留在待发队列顺延
        self.idle_value = 10.0
        msgs.append(_mk_msg(1931, 1797999010000, "在忙吗", False))
        engine.poll_once()
        self.clock.advance(25.0)
        engine.process_due_batches()

        self.assertEqual(len(space_switch_calls), 0, "空闲未满 30 秒绝不能自动切桌面")
        self.assertEqual(len(sender.sent), 0)
        self.assertEqual(len(engine.get_pending_list()), 1)
        self.assertFalse(self.db.get_setting("paused", False))

        # 键鼠空闲满 35 秒 (>= 30 秒) -> 自动短暂切桌面纯后台发送并还原原桌面
        self.idle_value = 35.0
        self.clock.advance(20.0)
        engine.process_due_batches()

        self.assertEqual(len(space_switch_calls), 1, "空闲满 30 秒应自动触发短暂切桌面纯后台发送")
        self.assertEqual(len(sender.sent), 1)
        self.assertEqual(len(engine.get_pending_list()), 0)
        events = self.db.list_events(limit=10)
        self.assertTrue(any("已自动切回原桌面" in e["summary"] for e in events))

    def test_15_single_instance_file_lock(self):
        """单实例文件锁：已持锁时拒绝第二个进程启动，释放后恢复可获取"""
        import fcntl
        import server

        lock_path = Path(self.tmp.name) / "server.lock"
        fd1 = server._acquire_single_instance_lock(lock_path)
        try:
            with self.assertRaises(RuntimeError) as ctx:
                server._acquire_single_instance_lock(lock_path)
            self.assertIn("拒绝重复启动", str(ctx.exception))
        finally:
            fcntl.flock(fd1, fcntl.LOCK_UN)
            os.close(fd1)

        fd2 = server._acquire_single_instance_lock(lock_path)
        try:
            self.assertGreaterEqual(fd2, 0)
        finally:
            fcntl.flock(fd2, fcntl.LOCK_UN)
            os.close(fd2)

    def test_19_missing_permissions_pause_silently_without_log_spam(self):
        """未获完整 macOS 隐私权限时自动静默暂停，不反复读库报错刷日志；权限恢复后自动对齐基线恢复运行"""
        msgs = [_mk_msg(2001, 1798000001000, "已回旧消息", True)]
        reader_calls = []

        class CountingReader(FakeReader):
            def fetch_timeline(self, talker_id: str, limit: int = 30):
                reader_calls.append(talker_id)
                return super().fetch_timeline(talker_id, limit=limit)

        reader = CountingReader({DEMO_TALKER: msgs})
        sender = FakeSender()
        llm = FakeLLM()
        perm_state = {"all_ok": False}

        def fake_perm_checker():
            if perm_state["all_ok"]:
                return {
                    "all_ok": True,
                    "missing_keys": [],
                    "missing_labels": [],
                    "ordered_items": [],
                }
            return {
                "all_ok": False,
                "missing_keys": ["full_disk_access", "accessibility"],
                "missing_labels": ["完全磁盘访问权限（读微信库）", "辅助功能（AX 后台控窗）"],
                "ordered_items": [],
            }

        engine = AutoReplyEngine(
            self.db,
            reader,
            sender,
            llm,
            self.guard,
            permission_checker=fake_perm_checker,
            permission_recheck_interval=5.0,
        )
        engine._refresh_permissions(log_on_change=True)
        self.assertTrue(engine._permission_blocked)
        self.assertEqual(len(reader_calls), 0)

        # 重复检测相同缺失权限时，不重复写入告警事件（杜绝刷屏）
        events_before = len(self.db.list_events(limit=50))
        engine._refresh_permissions(log_on_change=True)
        engine._refresh_permissions(log_on_change=True)
        events_after = len(self.db.list_events(limit=50))
        self.assertEqual(events_before, events_after, "相同缺失权限重复复查绝不能刷屏写事件")

        # 权限恢复后自动解除阻塞
        perm_state["all_ok"] = True
        engine._refresh_permissions(log_on_change=True)
        self.assertFalse(engine._permission_blocked)
        events_final = self.db.list_events(limit=50)
        self.assertTrue(any("已全部就绪" in e["summary"] for e in events_final))

    def test_20_zero_popup_static_and_runtime_audit(self):
        """零弹窗无感化硬约束：运行时核心模块严禁 osascript / System Events / 弹窗授权 / 强激活"""
        import permissions

        runtime_files = [
            "permissions.py",
            "spaces.py",
            "sender_worker.py",
            "sender.py",
            "voice.py",
            "engine.py",
            "server.py",
            "idle.py",
            "guard.py",
        ]
        forbidden_tokens = [
            "osascript",
            "System Events",
            "display dialog",
            "display notification",
            "AXIsProcessTrustedWithOptions",
            "CGRequestScreenCaptureAccess",
            "activateWithOptions",
        ]
        for fname in runtime_files:
            content = (ROOT / fname).read_text(encoding="utf-8")
            code_lines = [
                ln for ln in content.splitlines()
                if not ln.lstrip().startswith("#")
            ]
            for tok in forbidden_tokens:
                if fname in ("spaces.py", "permissions.py") and tok in ("osascript", "System Events"):
                    for ln in code_lines:
                        if '"""' not in ln and "严禁" not in ln and "杜绝" not in ln:
                            self.assertNotIn(tok, ln, f"{fname} 禁止出现 {tok}: {ln}")
                else:
                    self.assertNotIn(tok, content, f"{fname} 禁止出现 {tok}")

        # 运行时默认调用 open_authorization_windows() 必须被拦截，不触发 open 命令
        res = permissions.open_authorization_windows()
        self.assertFalse(res.get("ok"))
        self.assertTrue(res.get("blocked"))

    def test_21_same_space_background_sends_while_user_active_in_other_app(self):
        """用户在浏览器/编辑器等非微信应用移动鼠标（idle=0.0）时，同桌面纯后台到点直接发出；切回微信打字时才顺延"""
        talker = DEMO_TALKER
        msgs = [_mk_msg(2100, 1798010000000, "旧", True)]
        reader = FakeReader({talker: msgs})
        sender = FakeSender()
        llm = FakeLLM()
        engine = AutoReplyEngine(self.db, reader, sender, llm, self.guard)
        engine.sync_baselines("启动")

        # 场景 1：用户在非微信应用高频操作键鼠（idle=0.0），但前台不是微信 -> 到点直接静默发出
        self.wechat_frontmost = False
        self.idle_value = 0.0
        msgs.append(_mk_msg(2101, 1798010010000, "在忙工作吗", False))
        engine.poll_once()
        self.clock.advance(25.0)
        engine.process_due_batches()
        self.assertEqual(len(sender.sent), 1, "前台非微信时即使键鼠活跃也应直接静默发出")

        # 场景 2：用户切换到微信前台正在打字（idle=0.2）-> 顺延等待，防止串字
        self.clock.advance(40.0)
        self.wechat_frontmost = True
        self.idle_value = 0.2
        msgs.append(_mk_msg(2102, 1798010060000, "哈哈", False))
        engine.poll_once()
        self.clock.advance(25.0)
        engine.process_due_batches()
        self.assertEqual(len(sender.sent), 1, "微信在前台且用户刚操作键鼠时必须顺延")
        self.assertEqual(len(engine.get_pending_list()), 1)

        # 用户切回其他应用后立刻放行发出
        self.wechat_frontmost = False
        self.idle_value = 0.0
        self.clock.advance(5.0)
        engine.process_due_batches()
        self.assertEqual(len(sender.sent), 2)
        self.assertEqual(len(engine.get_pending_list()), 0)

    def test_22_restart_recovers_unreplied_tail_even_when_cursor_already_advanced(self):
        """修复崩溃丢待发消息漏洞：即使旧 cursor 已推进，只要微信尾部仍是对方未回消息（24h内），重启自动补发"""
        talker = DEMO_TALKER
        now_ts = int(self.clock())

        def _mk_ts(lid: int, ts: int, text: str, from_me: bool) -> dict:
            m = _mk_msg(lid, ts * 1000, text, from_me, talker=talker)
            m["create_time"] = ts
            return m

        self.db.log_send(talker, DEMO_CHAT, "上一条回复", source="auto", status="sent", sent_at=float(now_ts - 120))
        self.db.set_cursor(talker, DEMO_CHAT, 1932, (now_ts - 60) * 1000, now_ts - 60)

        msgs = [
            _mk_ts(1930, now_ts - 120, "上一条回复", True),
            _mk_ts(1931, now_ts - 65, "你回得也太准时了", False),
            _mk_ts(1932, now_ts - 60, "是不是机器人哈哈", False),
        ]
        reader = FakeReader({talker: msgs})
        sender = FakeSender()
        llm = FakeLLM()
        engine = AutoReplyEngine(self.db, reader, sender, llm, self.guard)

        synced = engine.sync_baselines("崩溃后重启对齐基线")
        self.assertEqual(synced[0]["triggered_unreplied"], 2, "必须以微信实际尾部为准，补回 #1931+#1932")
        self.assertEqual(len(engine.get_pending_list()), 1)

        self.clock.advance(25.0)
        engine.process_due_batches()
        self.assertEqual(len(sender.sent), 1)
        self.assertIn("太准时了+是不是机器人哈哈", sender.sent[0][1])

        # 发出后再重启一次：send_log 已有更晚发送时间，绝不重复发
        engine2 = AutoReplyEngine(self.db, reader, sender, llm, self.guard)
        synced2 = engine2.sync_baselines("发出后再次重启")
        self.assertEqual(synced2[0]["triggered_unreplied"], 0)
        self.clock.advance(25.0)
        engine2.process_due_batches()
        self.assertEqual(len(sender.sent), 1)

    def test_23_clean_reply_and_auto_sent_excluded_from_style_samples(self):
        """llm 回复清理去掉句尾僵硬句号；reader 风格样本自动排除历史 AI 自动回复避免自我污染"""
        import llm as llm_mod
        from reader import WeChatLocalReader

        self.assertEqual(llm_mod._clean_reply("哪有那么夸张哈哈。"), "哪有那么夸张哈哈")
        self.assertEqual(llm_mod._clean_reply("“真的假的”"), "真的假的")
        self.assertEqual(llm_mod._clean_reply("本人：行啊待会见"), "行啊待会见")

        # 构造 reader 实例，替换 fetch_timeline 验证 exclude_texts 生效
        reader = WeChatLocalReader()
        fake_msgs = [
            _mk_msg(1, 1000, "哈哈", True),
            _mk_msg(2, 2000, "晚点看下", True),
            _mk_msg(3, 3000, "注意休息 记得多喝水 慢慢来别太累了", True),
        ]
        reader.fetch_timeline = lambda _tid, limit=120: fake_msgs
        st = reader.extract_style_and_context(
            DEMO_TALKER,
            exclude_texts={"注意休息 记得多喝水 慢慢来别太累了"},
        )
        self.assertIn("哈哈", st["me_samples"])
        self.assertIn("晚点看下", st["me_samples"])
        self.assertNotIn("注意休息 记得多喝水 慢慢来别太累了", st["me_samples"])

    def test_24_non_blocking_startup_and_fast_status_snapshot(self):
        """engine.start(async_init=True) 与 get_status_snapshot(refresh_health=False) 必须毫秒级返回，不被慢权限探测或慢健康检查阻塞"""
        import threading
        import time as _time

        talker = DEMO_TALKER
        msgs = [_mk_msg(2400, 1798020000000, "旧消息", True)]
        reader = FakeReader({talker: msgs})
        llm = FakeLLM()

        gate_ev = threading.Event()

        def slow_perm_checker():
            gate_ev.wait(timeout=3.0)
            return {
                "all_ok": True,
                "passed_count": 3,
                "total_count": 3,
                "missing_keys": [],
                "missing_labels": [],
                "items": {},
                "ordered_items": [],
            }

        class SlowHealthSender(FakeSender):
            def check_health(self, chat_name: str | None = None, force: bool = False) -> dict:
                _time.sleep(2.0)
                return {"ok": True, "wechat_running": True, "delivery_mode": "background"}

            def get_cached_health(self, chat_name: str | None = None, trigger_async_refresh: bool = True) -> dict:
                return {"ok": True, "checking": True, "wechat_running": True, "delivery_mode": "background"}

        sender = SlowHealthSender()
        engine = AutoReplyEngine(
            self.db,
            reader,
            sender,
            llm,
            self.guard,
            permission_checker=slow_perm_checker,
        )

        t0 = _time.monotonic()
        engine.start(async_init=True)
        start_elapsed = _time.monotonic() - t0
        self.assertLess(start_elapsed, 0.3, "engine.start(async_init=True) 绝不能同步阻塞 HTTP 启动")

        t1 = _time.monotonic()
        snap = engine.get_status_snapshot(refresh_health=False)
        status_elapsed = _time.monotonic() - t1
        self.assertLess(status_elapsed, 0.3, "get_status_snapshot 必须毫秒级返回，绝不被慢健康/权限探测阻塞")
        self.assertIn("permissions", snap)
        self.assertIn("health", snap)

        gate_ev.set()
        engine.stop()

    def test_25_fda_preflight_gate_blocks_containers_and_unified_python_app(self):
        """无完全磁盘访问权限时零弹窗预检必须硬拦截，严禁触碰 Containers 目录；所有子模块统一使用授权 Python"""
        import permissions
        from reader import WeChatLocalReader
        from sender import BackgroundWeChatSender

        # 1) 模拟无 FDA：os.access(TCC_FDA_PROBE_PATH, R_OK) == False
        with mock.patch("os.access", return_value=False), \
             mock.patch("os.listdir", side_effect=AssertionError("绝不能在无 FDA 时触碰 Containers 目录")), \
             mock.patch("subprocess.run", side_effect=AssertionError("绝不能在无 FDA 时派生子进程")):
            fda = permissions.check_full_disk_access(run_reader_doctor=True)
            self.assertFalse(fda["ok"])
            self.assertIn("零弹窗预检拦截", fda["detail"])

            reader = WeChatLocalReader()
            with self.assertRaises(PermissionError):
                reader.doctor()

            vt = VoiceTranscriber(db=self.db, sender=None)
            vres = vt._try_local_extract_and_asr("wxid_demo_test", 1, 1, 3)
            self.assertFalse(vres.ok)
            self.assertIn("完全磁盘访问权限", vres.error)

        # 2) 验证所有子模块统一指向已授权 Python.app，绝不调用 reader.sh / uvx / cpython-3.12
        self.assertEqual(WeChatLocalReader().python_bin, config.get_authorized_python())
        self.assertEqual(BackgroundWeChatSender().python_bin, config.get_authorized_python())
        env = config.build_py314_env()
        self.assertIn(str(config.PY314_DEPS_DIR), env["PYTHONPATH"])
        for fname in ("config.py", "reader.py", "sender.py", "spaces.py", "voice.py"):
            src = (ROOT / fname).read_text(encoding="utf-8")
            for ln in src.splitlines():
                if ln.lstrip().startswith("#") or "严禁" in ln or "消灭" in ln:
                    continue
                self.assertNotIn("reader.sh", ln, f"{fname} 不应再调用 reader.sh")
                self.assertNotIn("cpython-3.12", ln, f"{fname} 不应再引用 cpython-3.12")
                self.assertNotIn("UVX_BIN", ln, f"{fname} 不应再使用 UVX_BIN")

    def test_26_small_window_and_sidebar_miss_retry_without_dropping_or_breaking(self):
        """小窗口 (main_window_too_small_or_missing) 与侧栏暂不可见 (foreground_required) 自动保留退避重试，不丢草稿不熔断"""
        talker = DEMO_TALKER
        msgs = [_mk_msg(2600, 1798030000000, "旧", True)]
        reader = FakeReader({talker: msgs})
        outcomes = [
            {"ok": False, "delivery_mode": "background", "error_code": "main_window_too_small_or_missing", "error": "window too small"},
            {"ok": False, "delivery_mode": "background", "error_code": "foreground_required", "error": "sidebar scrolled away"},
            {"ok": True, "delivery_mode": "background"},
        ]

        def _sender_fn(chat_name: str, text: str) -> dict:
            res = outcomes.pop(0)
            if res.get("ok"):
                sender.sent.append((chat_name, text))
            return res

        sender = FakeSender(next_result=_sender_fn)
        llm = FakeLLM()
        engine = AutoReplyEngine(self.db, reader, sender, llm, self.guard)
        engine.sync_baselines("启动")

        msgs.append(_mk_msg(2601, 1798030010000, "刚发了消息能看到吗", False))
        engine.poll_once()

        # 第 1 次：窗口过小 -> 顺延重试，不熔断不丢草稿
        self.clock.advance(25.0)
        engine.process_due_batches()
        self.assertEqual(len(sender.sent), 0)
        self.assertEqual(len(engine.get_pending_list()), 1)
        self.assertEqual(len(self.db.list_drafts(status="pending")), 0)
        self.assertEqual(self.db.get_setting("consecutive_send_failures", 0), 0)
        self.assertFalse(self.db.get_setting("paused", False))

        # 第 2 次：侧栏不在视野 -> 继续顺延重试，不丢进草稿箱
        self.clock.advance(15.0)
        engine.process_due_batches()
        self.assertEqual(len(sender.sent), 0)
        self.assertEqual(len(engine.get_pending_list()), 1)
        self.assertEqual(len(self.db.list_drafts(status="pending")), 0)
        self.assertEqual(self.db.get_setting("consecutive_send_failures", 0), 0)

        # 第 3 次：窗口和侧栏恢复 -> 自动发出成功
        self.clock.advance(15.0)
        engine.process_due_batches()
        self.assertEqual(len(sender.sent), 1)
        self.assertEqual(len(engine.get_pending_list()), 0)

    def test_27_first_unexpected_error_retries_and_succeeds_after_recovery(self):
        """偶发 unexpected_error 第 1 次绝不丢弃待发消息，窗口恢复后自动补发成功并清零失败计数"""
        talker = DEMO_TALKER
        msgs = [_mk_msg(2700, 1798040000000, "旧", True)]
        reader = FakeReader({talker: msgs})
        state = {"count": 0}

        def _sender_fn(chat_name: str, text: str) -> dict:
            state["count"] += 1
            if state["count"] == 1:
                return {"ok": False, "delivery_mode": "background", "error_code": "unexpected_error", "error": "transient glitch"}
            sender.sent.append((chat_name, text))
            return {"ok": True, "delivery_mode": "background"}

        sender = FakeSender(next_result=_sender_fn)
        llm = FakeLLM()
        engine = AutoReplyEngine(self.db, reader, sender, llm, self.guard)
        engine.sync_baselines("启动")

        msgs.append(_mk_msg(2701, 1798040010000, "测试偶发失败重试", False))
        engine.poll_once()
        self.clock.advance(25.0)
        engine.process_due_batches()

        self.assertEqual(len(sender.sent), 0)
        self.assertEqual(len(engine.get_pending_list()), 1, "偶发失败第 1 次绝不能丢弃待发消息")
        self.assertEqual(self.db.get_setting("consecutive_send_failures", 0), 1)
        self.assertFalse(self.db.get_setting("paused", False))

        # 退避 12 秒后重试 -> 恢复成功并清零连续失败计数
        self.clock.advance(15.0)
        engine.process_due_batches()
        self.assertEqual(len(sender.sent), 1)
        self.assertEqual(len(engine.get_pending_list()), 0)
        self.assertEqual(self.db.get_setting("consecutive_send_failures", 0), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
