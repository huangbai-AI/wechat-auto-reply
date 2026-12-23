from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import config


def normalize_for_hash(text: str) -> str:
    return " ".join((text or "").strip().split())


def text_hash(text: str) -> str:
    return hashlib.sha256(normalize_for_hash(text).encode("utf-8")).hexdigest()[:32]


class StateDB:
    def __init__(self, db_path: str | Path = config.DB_PATH):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.db_path.parent, 0o700)
        except OSError:
            pass
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()
        self._enforce_permissions()
        self._seed_defaults()

    def _enforce_permissions(self) -> None:
        if self.db_path.exists():
            try:
                os.chmod(self.db_path, 0o600)
            except OSError:
                pass

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.executescript(
                """
                PRAGMA journal_mode=WAL;

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS contacts (
                    chat_name TEXT PRIMARY KEY,
                    talker_id TEXT NOT NULL,
                    policy TEXT NOT NULL DEFAULT 'auto_reply',
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS cursors (
                    talker_id TEXT PRIMARY KEY,
                    chat_name TEXT NOT NULL,
                    last_local_id INTEGER NOT NULL DEFAULT 0,
                    last_sort_seq INTEGER NOT NULL DEFAULT 0,
                    last_create_time INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS chat_state (
                    talker_id TEXT PRIMARY KEY,
                    consecutive_ai_turns INTEGER NOT NULL DEFAULT 0,
                    last_ai_sent_at REAL NOT NULL DEFAULT 0,
                    last_human_out_seq INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS send_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    talker_id TEXT NOT NULL,
                    chat_name TEXT NOT NULL,
                    reply_text TEXT NOT NULL,
                    text_hash TEXT NOT NULL,
                    source TEXT NOT NULL,
                    sent_at REAL NOT NULL,
                    status TEXT NOT NULL,
                    error_code TEXT DEFAULT '',
                    error_msg TEXT DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_send_log_sent_at ON send_log(sent_at);
                CREATE INDEX IF NOT EXISTS idx_send_log_talker_sent ON send_log(talker_id, sent_at);

                CREATE TABLE IF NOT EXISTS drafts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    talker_id TEXT NOT NULL,
                    chat_name TEXT NOT NULL,
                    trigger_messages_json TEXT NOT NULL,
                    draft_text TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    level TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    chat_name TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    detail_json TEXT NOT NULL DEFAULT '{}'
                );

                CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts DESC);

                CREATE TABLE IF NOT EXISTS voice_transcripts (
                    cache_key TEXT PRIMARY KEY,
                    talker_id TEXT NOT NULL,
                    server_id INTEGER NOT NULL DEFAULT 0,
                    local_id INTEGER NOT NULL DEFAULT 0,
                    duration_sec INTEGER NOT NULL DEFAULT 0,
                    transcript TEXT NOT NULL DEFAULT '',
                    method TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'ok',
                    error_msg TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL
                );
                """
            )
            self._conn.commit()

    def _seed_defaults(self) -> None:
        defaults = {
            "paused": False,
            "pause_reason": "",
            "global_mode": config.DEFAULT_GLOBAL_MODE,
            "delay_profile": config.DEFAULT_DELAY_PROFILE,
            "quiet_hours_enabled": config.DEFAULT_QUIET_HOURS_ENABLED,
            "quiet_hours_start": config.DEFAULT_QUIET_START,
            "quiet_hours_end": config.DEFAULT_QUIET_END,
            "consecutive_send_failures": 0,
        }
        now = time.time()
        with self._lock:
            for k, v in defaults.items():
                self._conn.execute(
                    "INSERT OR IGNORE INTO settings(key, value_json, updated_at) VALUES (?, ?, ?)",
                    (k, json.dumps(v, ensure_ascii=False), now),
                )
            existing = self._conn.execute("SELECT COUNT(*) AS c FROM contacts").fetchone()["c"]
            if existing == 0:
                for item in config.get_default_whitelist_contacts():
                    self._conn.execute(
                        "INSERT OR IGNORE INTO contacts(chat_name, talker_id, policy, updated_at) VALUES (?, ?, ?, ?)",
                        (item["chat_name"], item["talker_id"], item["policy"], now),
                    )
            self._conn.commit()
        self._enforce_permissions()

    # ---------- Settings ----------
    def get_setting(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._conn.execute("SELECT value_json FROM settings WHERE key = ?", (key,)).fetchone()
            if not row:
                return default
            return json.loads(row["value_json"])

    def set_setting(self, key: str, value: Any) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO settings(key, value_json, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json=excluded.value_json, updated_at=excluded.updated_at
                """,
                (key, json.dumps(value, ensure_ascii=False), time.time()),
            )
            self._conn.commit()

    def get_all_settings(self) -> dict[str, Any]:
        with self._lock:
            rows = self._conn.execute("SELECT key, value_json FROM settings").fetchall()
            return {r["key"]: json.loads(r["value_json"]) for r in rows}

    # ---------- Contacts ----------
    def list_contacts(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT chat_name, talker_id, policy, updated_at FROM contacts ORDER BY updated_at ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_contact_by_name(self, chat_name: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT chat_name, talker_id, policy, updated_at FROM contacts WHERE chat_name = ?",
                (chat_name,),
            ).fetchone()
            return dict(row) if row else None

    def get_contact_by_talker(self, talker_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT chat_name, talker_id, policy, updated_at FROM contacts WHERE talker_id = ?",
                (talker_id,),
            ).fetchone()
            return dict(row) if row else None

    def upsert_contact(self, chat_name: str, talker_id: str, policy: str) -> None:
        if policy not in ("auto_reply", "draft_only", "disabled"):
            raise ValueError(f"Invalid policy: {policy}")
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO contacts(chat_name, talker_id, policy, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(chat_name) DO UPDATE SET
                    talker_id=excluded.talker_id,
                    policy=excluded.policy,
                    updated_at=excluded.updated_at
                """,
                (chat_name.strip(), talker_id.strip(), policy, time.time()),
            )
            self._conn.commit()

    def delete_contact(self, chat_name: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM contacts WHERE chat_name = ?", (chat_name,))
            self._conn.commit()
            return cur.rowcount > 0

    # ---------- Cursors ----------
    def get_cursor(self, talker_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT talker_id, chat_name, last_local_id, last_sort_seq, last_create_time, updated_at FROM cursors WHERE talker_id = ?",
                (talker_id,),
            ).fetchone()
            return dict(row) if row else None

    def list_cursors(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT talker_id, chat_name, last_local_id, last_sort_seq, last_create_time, updated_at FROM cursors ORDER BY chat_name"
            ).fetchall()
            return [dict(r) for r in rows]

    def set_cursor(
        self,
        talker_id: str,
        chat_name: str,
        last_local_id: int,
        last_sort_seq: int,
        last_create_time: int,
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO cursors(talker_id, chat_name, last_local_id, last_sort_seq, last_create_time, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(talker_id) DO UPDATE SET
                    chat_name=excluded.chat_name,
                    last_local_id=excluded.last_local_id,
                    last_sort_seq=excluded.last_sort_seq,
                    last_create_time=excluded.last_create_time,
                    updated_at=excluded.updated_at
                """,
                (talker_id, chat_name, int(last_local_id), int(last_sort_seq), int(last_create_time), time.time()),
            )
            self._conn.commit()

    # ---------- Chat State (anti-loop) ----------
    def get_chat_state(self, talker_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT talker_id, consecutive_ai_turns, last_ai_sent_at, last_human_out_seq, updated_at FROM chat_state WHERE talker_id = ?",
                (talker_id,),
            ).fetchone()
            if row:
                return dict(row)
            return {
                "talker_id": talker_id,
                "consecutive_ai_turns": 0,
                "last_ai_sent_at": 0.0,
                "last_human_out_seq": 0,
                "updated_at": 0.0,
            }

    def increment_ai_turns(self, talker_id: str, now: float | None = None) -> int:
        ts = now if now is not None else time.time()
        with self._lock:
            st = self.get_chat_state(talker_id)
            new_turns = int(st["consecutive_ai_turns"]) + 1
            self._conn.execute(
                """
                INSERT INTO chat_state(talker_id, consecutive_ai_turns, last_ai_sent_at, last_human_out_seq, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(talker_id) DO UPDATE SET
                    consecutive_ai_turns=excluded.consecutive_ai_turns,
                    last_ai_sent_at=excluded.last_ai_sent_at,
                    updated_at=excluded.updated_at
                """,
                (talker_id, new_turns, ts, st["last_human_out_seq"], ts),
            )
            self._conn.commit()
            return new_turns

    def reset_ai_turns(self, talker_id: str, human_out_seq: int = 0) -> None:
        ts = time.time()
        with self._lock:
            st = self.get_chat_state(talker_id)
            seq = max(int(st["last_human_out_seq"]), int(human_out_seq))
            self._conn.execute(
                """
                INSERT INTO chat_state(talker_id, consecutive_ai_turns, last_ai_sent_at, last_human_out_seq, updated_at)
                VALUES (?, 0, ?, ?, ?)
                ON CONFLICT(talker_id) DO UPDATE SET
                    consecutive_ai_turns=0,
                    last_human_out_seq=excluded.last_human_out_seq,
                    updated_at=excluded.updated_at
                """,
                (talker_id, st["last_ai_sent_at"], seq, ts),
            )
            self._conn.commit()

    # ---------- Send Log & Quota Queries ----------
    def log_send(
        self,
        talker_id: str,
        chat_name: str,
        reply_text: str,
        source: str,
        status: str,
        error_code: str = "",
        error_msg: str = "",
        sent_at: float | None = None,
    ) -> int:
        ts = sent_at if sent_at is not None else time.time()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO send_log(talker_id, chat_name, reply_text, text_hash, source, sent_at, status, error_code, error_msg)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (talker_id, chat_name, reply_text, text_hash(reply_text), source, ts, status, error_code, error_msg),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def get_quota_counts(self, now: float | None = None) -> dict[str, int]:
        ts = now if now is not None else time.time()
        # Only count real sent messages (exclude system_notice from quota? Actually count all sent auto+manual)
        with self._lock:
            per_min = self._conn.execute(
                "SELECT COUNT(*) AS c FROM send_log WHERE status='sent' AND source IN ('auto','manual_approve') AND sent_at >= ?",
                (ts - 60.0,),
            ).fetchone()["c"]
            per_hour = self._conn.execute(
                "SELECT COUNT(*) AS c FROM send_log WHERE status='sent' AND source IN ('auto','manual_approve') AND sent_at >= ?",
                (ts - 3600.0,),
            ).fetchone()["c"]
            # Today since local midnight
            lt = time.localtime(ts)
            midnight = ts - (lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec)
            per_day = self._conn.execute(
                "SELECT COUNT(*) AS c FROM send_log WHERE status='sent' AND source IN ('auto','manual_approve') AND sent_at >= ?",
                (midnight,),
            ).fetchone()["c"]
            return {"minute": int(per_min), "hour": int(per_hour), "day": int(per_day)}

    def get_last_sent_time(self, talker_id: str) -> float:
        with self._lock:
            row = self._conn.execute(
                "SELECT MAX(sent_at) AS t FROM send_log WHERE status='sent' AND source IN ('auto','manual_approve') AND talker_id = ?",
                (talker_id,),
            ).fetchone()
            return float(row["t"]) if row and row["t"] is not None else 0.0

    def get_oldest_sent_in_window(self, window_sec: float, now: float | None = None) -> float:
        ts = now if now is not None else time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT MIN(sent_at) AS t FROM send_log WHERE status='sent' AND source IN ('auto','manual_approve') AND sent_at >= ?",
                (ts - window_sec,),
            ).fetchone()
            return float(row["t"]) if row and row["t"] is not None else 0.0

    def has_recent_duplicate(self, talker_id: str, reply_text: str, window_sec: float, now: float | None = None) -> bool:
        ts = now if now is not None else time.time()
        h = text_hash(reply_text)
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS c FROM send_log WHERE status='sent' AND talker_id = ? AND text_hash = ? AND sent_at >= ?",
                (talker_id, h, ts - window_sec),
            ).fetchone()
            return int(row["c"]) > 0

    def get_auto_sent_texts(self, talker_id: str, limit: int = 80) -> set[str]:
        """返回本系统通过 auto 自动发出的历史回复文本集合，用于从真人风格样本中剔除，防止 AI 腔自我污染。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT reply_text FROM send_log WHERE status='sent' AND source='auto' AND talker_id = ? ORDER BY sent_at DESC LIMIT ?",
                (talker_id, limit),
            ).fetchall()
            return {normalize_for_hash(str(r["reply_text"] or "")) for r in rows if r["reply_text"]}

    def match_recent_system_sent(self, talker_id: str, text: str, window_sec: float = 120.0, now: float | None = None) -> str | None:
        """Check if an observed outgoing message matches something our system recently sent."""
        ts = now if now is not None else time.time()
        h = text_hash(text)
        with self._lock:
            row = self._conn.execute(
                "SELECT source FROM send_log WHERE status='sent' AND talker_id = ? AND text_hash = ? AND sent_at >= ? ORDER BY sent_at DESC LIMIT 1",
                (talker_id, h, ts - window_sec),
            ).fetchone()
            return str(row["source"]) if row else None

    # ---------- Drafts ----------
    def create_draft(
        self,
        talker_id: str,
        chat_name: str,
        trigger_messages: list[dict[str, Any]],
        draft_text: str,
        reason: str,
    ) -> int:
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO drafts(talker_id, chat_name, trigger_messages_json, draft_text, reason, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (talker_id, chat_name, json.dumps(trigger_messages, ensure_ascii=False), draft_text, reason, now, now),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def list_drafts(self, status: str | None = "pending", limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            if status:
                rows = self._conn.execute(
                    "SELECT * FROM drafts WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM drafts ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            result = []
            for r in rows:
                item = dict(r)
                item["trigger_messages"] = json.loads(item.pop("trigger_messages_json", "[]"))
                result.append(item)
            return result

    def has_draft_for_local_id(self, talker_id: str, local_id: int, limit: int = 30) -> bool:
        """检查是否已为该条入站消息生成过草稿（含待确认/已忽略/已发），避免重启时反复重复建草稿。"""
        target = int(local_id or 0)
        if target <= 0:
            return False
        with self._lock:
            rows = self._conn.execute(
                "SELECT trigger_messages_json FROM drafts WHERE talker_id = ? ORDER BY id DESC LIMIT ?",
                (talker_id, limit),
            ).fetchall()
        for r in rows:
            try:
                items = json.loads(r["trigger_messages_json"] or "[]")
            except Exception:
                continue
            for m in items:
                if int(m.get("local_id") or 0) == target:
                    return True
        return False

    def get_draft(self, draft_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM drafts WHERE id = ?", (draft_id,)).fetchone()
            if not row:
                return None
            item = dict(row)
            item["trigger_messages"] = json.loads(item.pop("trigger_messages_json", "[]"))
            return item

    def update_draft(self, draft_id: int, status: str, draft_text: str | None = None) -> None:
        with self._lock:
            if draft_text is not None:
                self._conn.execute(
                    "UPDATE drafts SET status = ?, draft_text = ?, updated_at = ? WHERE id = ?",
                    (status, draft_text, time.time(), draft_id),
                )
            else:
                self._conn.execute(
                    "UPDATE drafts SET status = ?, updated_at = ? WHERE id = ?",
                    (status, time.time(), draft_id),
                )
            self._conn.commit()

    # ---------- Events ----------
    def add_event(
        self,
        stage: str,
        chat_name: str,
        summary: str,
        level: str = "info",
        detail: dict[str, Any] | None = None,
    ) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO events(ts, level, stage, chat_name, summary, detail_json) VALUES (?, ?, ?, ?, ?, ?)",
                (time.time(), level, stage, chat_name, summary, json.dumps(detail or {}, ensure_ascii=False)),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def list_events(self, limit: int = 80) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, ts, level, stage, chat_name, summary, detail_json FROM events ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["detail"] = json.loads(d.pop("detail_json", "{}"))
                out.append(d)
            return out

    # ---------- Voice Transcript Cache ----------
    @staticmethod
    def _voice_cache_key(talker_id: str, server_id: int, local_id: int) -> str:
        if int(server_id or 0) > 0:
            return f"{talker_id}:svr:{int(server_id)}"
        return f"{talker_id}:loc:{int(local_id or 0)}"

    def get_voice_transcript(self, talker_id: str, server_id: int = 0, local_id: int = 0) -> dict[str, Any] | None:
        key = self._voice_cache_key(talker_id, server_id, local_id)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM voice_transcripts WHERE cache_key = ?",
                (key,),
            ).fetchone()
            if not row and int(server_id or 0) > 0 and int(local_id or 0) > 0:
                alt_key = f"{talker_id}:loc:{int(local_id)}"
                row = self._conn.execute(
                    "SELECT * FROM voice_transcripts WHERE cache_key = ?",
                    (alt_key,),
                ).fetchone()
            return dict(row) if row else None

    def save_voice_transcript(
        self,
        *,
        talker_id: str,
        server_id: int = 0,
        local_id: int = 0,
        duration_sec: int = 0,
        transcript: str = "",
        method: str = "",
        status: str = "ok",
        error_msg: str = "",
    ) -> None:
        key = self._voice_cache_key(talker_id, server_id, local_id)
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO voice_transcripts(
                    cache_key, talker_id, server_id, local_id, duration_sec,
                    transcript, method, status, error_msg, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    duration_sec=excluded.duration_sec,
                    transcript=excluded.transcript,
                    method=excluded.method,
                    status=excluded.status,
                    error_msg=excluded.error_msg,
                    updated_at=excluded.updated_at
                """,
                (
                    key,
                    talker_id,
                    int(server_id or 0),
                    int(local_id or 0),
                    int(duration_sec or 0),
                    transcript,
                    method,
                    status,
                    error_msg,
                    time.time(),
                ),
            )
            self._conn.commit()
