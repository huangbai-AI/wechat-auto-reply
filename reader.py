from __future__ import annotations

import html
import json
import os
import re
import subprocess
from typing import Any, Callable

import config

_APPMSG_BLOCK_RE = re.compile(r"<appmsg\b[^>]*>(.*?)</appmsg>", re.DOTALL | re.IGNORECASE)
_REFERMSG_BLOCK_RE = re.compile(r"<refermsg\b[^>]*>.*?</refermsg>", re.DOTALL | re.IGNORECASE)
_TITLE_RE = re.compile(r"<title>(.*?)</title>", re.DOTALL | re.IGNORECASE)
_DES_RE = re.compile(r"<des>(.*?)</des>", re.DOTALL | re.IGNORECASE)
_APPNAME_RE = re.compile(r"<appname>(.*?)</appname>", re.DOTALL | re.IGNORECASE)
_CDATA_RE = re.compile(r"^\s*<!\[CDATA\[(.*?)\]\]>\s*$", re.DOTALL)
_SHARE_COUNT_LINE_RE = re.compile(r"^\d+\s*人(?:分享|转发|点赞|收藏|在看|看过)$")
_VOICELEN_RE = re.compile(r'voicelength\s*=\s*"(\d+)"', re.IGNORECASE)
_XML_NOISE_PREFIXES = ("<?xml", "<msg>", "<msg ", "<sysmsg")


def _clean_xml_value(raw: str) -> str:
    val = (raw or "").strip()
    m = _CDATA_RE.match(val)
    if m:
        val = m.group(1)
    val = html.unescape(val)
    return val.strip()


def _clean_des_text(raw_des: str, title: str = "") -> str:
    val = _clean_xml_value(raw_des)
    if not val:
        return ""
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in val.splitlines()]
    lines = [ln for ln in lines if ln]
    if not lines:
        return ""
    # 去掉纯“38人分享”之类尾巴行，保留作者/笔记来源等有效摘要
    filtered = [ln for ln in lines if not _SHARE_COUNT_LINE_RE.match(ln)]
    chosen = filtered if filtered else lines
    joined = " · ".join(chosen)
    if title and joined == title:
        return ""
    return joined[:100]


def _extract_appmsg_summary(text: str) -> tuple[str, bool] | None:
    lower = text.lower()
    m_block = _APPMSG_BLOCK_RE.search(text)
    scope = m_block.group(1) if m_block else text
    # 剔除 refermsg 嵌套块后再提取外层 title/des，避免把被引用消息里的标签误读成主标题
    outer_scope = _REFERMSG_BLOCK_RE.sub("", scope)

    m_title = _TITLE_RE.search(outer_scope)
    title = re.sub(r"\s+", " ", _clean_xml_value(m_title.group(1))).strip() if m_title else ""

    if "<refermsg" in lower and title:
        return title, True

    m_des = _DES_RE.search(outer_scope)
    des = _clean_des_text(m_des.group(1), title=title) if m_des else ""

    m_app = _APPNAME_RE.search(text)
    appname = re.sub(r"\s+", " ", _clean_xml_value(m_app.group(1))).strip() if m_app else ""

    if title and des:
        return f"[分享：{title[:80]} | {des}]", False
    if title and appname and appname not in title:
        return f"[分享：{title[:80]} | {appname}]", False
    if title:
        return f"[分享：{title[:80]}]", False
    if des:
        return f"[分享：{des}]", False
    return None


def _parse_voice_duration_sec(raw_text: str) -> int:
    m = _VOICELEN_RE.search(raw_text or "")
    if not m:
        return 0
    try:
        ms = int(m.group(1))
        if ms <= 0:
            return 0
        return max(1, int(round(ms / 1000.0)))
    except ValueError:
        return 0


def _clean_message_text(raw_text: str, kind_name: str, local_type: int = 0) -> tuple[str, bool, bool, int]:
    """
    Return (display_text, is_pure_text_sample, is_voice, voice_duration_sec).
    Cleans raw WeChat XML blobs (voice/stickers/appmsg/quotes/images) into readable labels.
    """
    text = (raw_text or "").strip()
    kind = (kind_name or "").lower()
    lower = text.lower()

    is_voice = kind == "voice" or int(local_type or 0) == 34 or "<voicemsg" in lower
    if is_voice:
        dur = _parse_voice_duration_sec(text)
        label = f'[语音 {dur}"]' if dur > 0 else "[语音]"
        return label, False, True, dur

    if not text:
        kind_map = {
            "image": "[图片]",
            "voice": "[语音]",
            "video": "[视频]",
            "emoji": "[表情包]",
            "sticker": "[表情包]",
            "file": "[文件]",
            "location": "[位置]",
            "link": "[分享链接]",
            "revoke": "[撤回了一条消息]",
            "system": "[系统消息]",
        }
        return kind_map.get(kind, f"[{kind or '消息'}]"), False, False, 0

    is_xml = lower.startswith(_XML_NOISE_PREFIXES) or "<appmsg" in lower or "<msg>" in lower or "<emoji" in lower
    if kind in ("link", "appmsg", "miniapp", "miniprogram", "share", "card") or "<appmsg" in lower:
        parsed = _extract_appmsg_summary(text)
        if parsed is not None:
            summary, is_plain = parsed
            return summary, is_plain, False, 0
        if not is_xml:
            return f"[分享：{text[:100]}]", False, False, 0
        return "[分享链接]", False, False, 0

    if is_xml:
        if "<emoji" in lower or kind in ("emoji", "sticker"):
            return "[表情包]", False, False, 0
        parsed = _extract_appmsg_summary(text)
        if parsed is not None:
            summary, is_plain = parsed
            return summary, is_plain, False, 0
        if "<img" in lower or kind == "image":
            return "[图片]", False, False, 0
        if "<videomsg" in lower or kind == "video":
            return "[视频]", False, False, 0
        return "[富媒体消息]", False, False, 0

    if kind == "image":
        return "[图片]", False, False, 0
    if kind in ("emoji", "sticker"):
        return "[表情包]", False, False, 0
    if kind == "video":
        return "[视频]", False, False, 0

    if kind not in ("text", ""):
        return (f"[{kind}] {text}" if len(text) < 80 else f"[{kind}]"), False, False, 0

    return text, True, False, 0


def normalize_message(msg: dict[str, Any]) -> dict[str, Any]:
    raw_text = msg.get("text") or msg.get("content") or ""
    if not isinstance(raw_text, str):
        raw_text = ""
    kind_name = str(msg.get("kind_name") or "")
    local_type = int(msg.get("local_type") or 0)
    display_text, is_plain_text, is_voice, voice_duration_sec = _clean_message_text(
        raw_text, kind_name, local_type=local_type
    )
    return {
        "local_id": int(msg.get("local_id") or 0),
        "server_id": int(msg.get("server_id") or 0),
        "local_type": local_type,
        "sort_seq": int(msg.get("sort_seq") or 0),
        "create_time": int(msg.get("create_time") or 0),
        "from_me": bool(msg.get("from_me")),
        "sender": str(msg.get("sender") or ""),
        "sender_wxid": str(msg.get("sender_wxid") or ""),
        "talker": str(msg.get("talker") or ""),
        "chat": str(msg.get("chat") or ""),
        "text": display_text,
        "is_plain_text": is_plain_text,
        "kind_name": "voice" if is_voice else kind_name,
        "is_voice": is_voice,
        "voice_duration_sec": voice_duration_sec,
        "voice_transcribed": False,
        "voice_transcript": "",
        "voice_method": "",
        "voice_error": "",
        "time": str(msg.get("time") or ""),
    }


class WeChatLocalReader:
    def __init__(
        self,
        reader_py: str = config.RION_READER_PY,
        python_bin: str | None = None,
        timeout: float = 15.0,
    ):
        self.reader_py = reader_py
        self.python_bin = python_bin or config.get_authorized_python()
        self.timeout = timeout

    def _run_json(self, args: list[str]) -> dict[str, Any]:
        # 硬前置门禁：未获完全磁盘访问权限时严禁触碰微信容器目录，物理杜绝 AppData 弹窗
        if not os.access(config.TCC_FDA_PROBE_PATH, os.R_OK):
            raise PermissionError("未开启完全磁盘访问权限（FDA 零弹窗前置门禁拦截，禁止读取微信数据库）")
        proc = subprocess.run(
            [self.python_bin, self.reader_py, *args],
            capture_output=True,
            text=True,
            timeout=self.timeout,
            env=config.build_py314_env(include_rion=True),
            check=False,
        )
        stdout = (proc.stdout or "").strip()
        if not stdout:
            raise RuntimeError(f"rion_wechat_reader 无输出 (rc={proc.returncode}): {(proc.stderr or '').strip()[:300]}")
        data = json.loads(stdout)
        if not data.get("ok"):
            raise RuntimeError(f"rion_wechat_reader 调用失败: {data}")
        return data

    def doctor(self) -> dict[str, Any]:
        data = self._run_json(["doctor"])
        st = data.get("data", {}).get("status", {}).get("status", {})
        return {
            "ok": bool(st.get("live_database_read_ok")),
            "readiness": st.get("readiness", "unknown"),
            "live_database_read_ok": bool(st.get("live_database_read_ok")),
            "warnings": st.get("warnings", []),
        }

    def resolve_chat(self, query: str) -> dict[str, Any] | None:
        data = self._run_json(["resolve-chat", query, "--type-filter", "private"])
        candidates = data.get("data", {}).get("candidates", [])
        if not candidates:
            return None
        q = query.strip()
        for c in candidates:
            if c.get("display_name") == q or c.get("remark") == q or c.get("nick_name") == q:
                return {
                    "talker_id": c["username"],
                    "chat_name": c.get("display_name") or c.get("remark") or c.get("nick_name") or q,
                    "remark": c.get("remark") or "",
                    "nick_name": c.get("nick_name") or "",
                }
        c0 = candidates[0]
        return {
            "talker_id": c0["username"],
            "chat_name": c0.get("display_name") or c0.get("remark") or c0.get("nick_name") or q,
            "remark": c0.get("remark") or "",
            "nick_name": c0.get("nick_name") or "",
        }

    def fetch_timeline(self, talker_id: str, limit: int = 30) -> list[dict[str, Any]]:
        data = self._run_json(
            [
                "timeline",
                talker_id,
                "--limit",
                str(limit),
                "--display-order",
                "asc",
                "--include-media-paths",
                "false",
            ]
        )
        raw_msgs = data.get("data", {}).get("messages", [])
        return [normalize_message(m) for m in raw_msgs]

    def extract_style_and_context(
        self,
        talker_id: str,
        history_limit: int = 120,
        context_count: int = 14,
        voice_lookup: Callable[[str, int, int], dict[str, Any] | None] | None = None,
        exclude_texts: set[str] | None = None,
    ) -> dict[str, Any]:
        msgs = self.fetch_timeline(talker_id, limit=history_limit)
        me_samples: list[str] = []
        skip_markers = ("AI测试消息", "现在可以试验一下", "http://", "https://")
        excluded_norm = {" ".join(x.strip().split()) for x in (exclude_texts or set()) if x}
        for m in msgs:
            if not m["from_me"] or not m["is_plain_text"]:
                continue
            t = m["text"].strip()
            if not t or len(t) > 60:
                continue
            if any(mark in t for mark in skip_markers):
                continue
            if excluded_norm and (" ".join(t.split()) in excluded_norm):
                continue
            if t not in me_samples:
                me_samples.append(t)
        # Keep most recent 30 genuine outgoing utterances
        me_samples = me_samples[-30:]

        owner_name = config.get_env("OWNER_DISPLAY_NAME", config.OWNER_DISPLAY_NAME) or "本人"
        recent_context = []
        for m in msgs[-context_count:]:
            ctx_text = m["text"]
            if m.get("is_voice") and voice_lookup is not None:
                cached = voice_lookup(talker_id, int(m.get("server_id") or 0), int(m.get("local_id") or 0))
                if cached and cached.get("status") == "ok" and cached.get("transcript"):
                    dur = int(m.get("voice_duration_sec") or cached.get("duration_sec") or 0)
                    who_tag = "我方语音" if m["from_me"] else "对方语音"
                    dur_tag = f' {dur}"' if dur > 0 else ""
                    ctx_text = f"[{who_tag}{dur_tag}]: {cached['transcript']}"
            recent_context.append(
                {
                    "role": "me" if m["from_me"] else "other",
                    "sender": owner_name if m["from_me"] else (m["sender"] or "对方"),
                    "text": ctx_text,
                    "time": m["time"][11:19] if len(m["time"]) >= 19 else m["time"],
                }
            )
        return {
            "me_samples": me_samples,
            "recent_context": recent_context,
            "latest_message": msgs[-1] if msgs else None,
        }
