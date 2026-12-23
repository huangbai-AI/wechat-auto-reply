"""
只读本地微信语音音频提取器（由 rion-wechat-cli 虚拟环境 python 运行）。
严禁修改任何微信数据库，严禁触碰微信窗口，严禁打印任何密钥。
从已配置的 message 目录下的 media_*.db（SQLCipher 只读）按 svr_id 或 (talker, local_id) 提取语音原始字节。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import config  # noqa: E402

TCC_FDA_PROBE_PATH = config.TCC_FDA_PROBE_PATH
RION_READER_DIR = config.RION_READER_DIR
if RION_READER_DIR not in sys.path:
    sys.path.insert(0, RION_READER_DIR)

import rion_wechat_reader as r  # noqa: E402


def _detect_codec(blob: bytes) -> str:
    if blob.startswith(b"\x02#!SILK_V3") or blob.startswith(b"#!SILK_V3"):
        return "silk_v3"
    if blob.startswith(b"#!AMR"):
        return "amr"
    if blob.startswith(b"#!OPUS_RAW"):
        return "opus_raw"
    if blob.startswith(b"OggS"):
        return "ogg"
    if blob.startswith(b"RIFF"):
        return "wav"
    if blob.startswith(b"ID3") or (len(blob) >= 2 and blob[0] == 0xFF and (blob[1] & 0xE0) == 0xE0):
        return "mp3"
    return "unknown"


def _db_mtime(path: Path) -> float:
    mt = path.stat().st_mtime if path.exists() else 0.0
    wal = Path(str(path) + "-wal")
    if wal.exists():
        mt = max(mt, wal.stat().st_mtime)
    return mt


def _discover_media_dbs(db_set: r.DatabaseSet) -> list[Path]:
    dirs: set[Path] = set()
    for p in getattr(db_set, "message_dbs", []) or []:
        dirs.add(Path(p).parent)
    candidates: list[Path] = []
    for d in dirs:
        if not d.is_dir():
            continue
        for f in d.glob("media_*.db"):
            if f.is_file():
                candidates.append(f)
    candidates.sort(key=_db_mtime, reverse=True)
    return candidates


def extract_voice(talker: str, local_id: int, server_id: int, out_path: Path) -> dict:
    # 硬前置门禁：未获完全磁盘访问权限时严禁触碰微信容器目录
    if not os.access(TCC_FDA_PROBE_PATH, os.R_OK):
        return {
            "ok": False,
            "error_code": "fda_required",
            "error": "未开启完全磁盘访问权限（FDA 零弹窗前置门禁拦截，禁止读取微信本地语音库）",
        }
    db_set = r.DatabaseSet(r.DEFAULT_CONFIG)
    media_dbs = _discover_media_dbs(db_set)
    if not media_dbs:
        return {"ok": False, "error_code": "no_media_db", "error": "未找到本地微信 media_*.db 语音数据库"}

    last_err = ""
    for media_db in media_dbs:
        if not db_set.key_for(media_db):
            continue
        try:
            with db_set.connect(media_db) as conn:
                chunks: list[bytes] = []
                matched_by = ""

                if server_id > 0:
                    rows = conn.execute(
                        "SELECT voice_data FROM VoiceInfo WHERE svr_id = ? ORDER BY CAST(data_index AS INTEGER) ASC",
                        (server_id,),
                    ).fetchall()
                    if rows:
                        chunks = [bytes(row[0]) for row in rows if row[0]]
                        matched_by = "svr_id"

                if not chunks and talker and local_id > 0:
                    name_row = conn.execute(
                        "SELECT rowid FROM Name2Id WHERE user_name = ?",
                        (talker,),
                    ).fetchone()
                    if name_row is not None:
                        chat_name_id = int(name_row[0])
                        rows = conn.execute(
                            "SELECT voice_data FROM VoiceInfo WHERE chat_name_id = ? AND local_id = ? ORDER BY CAST(data_index AS INTEGER) ASC",
                            (chat_name_id, local_id),
                        ).fetchall()
                        if rows:
                            chunks = [bytes(row[0]) for row in rows if row[0]]
                            matched_by = "chat_local_id"

                if chunks:
                    blob = b"".join(chunks)
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                    out_path.write_bytes(blob)
                    codec = _detect_codec(blob)
                    return {
                        "ok": True,
                        "db_file": media_db.name,
                        "matched_by": matched_by,
                        "chunk_count": len(chunks),
                        "byte_len": len(blob),
                        "codec": codec,
                        "out_path": str(out_path),
                    }
        except Exception as exc:
            last_err = f"{media_db.name}: {exc}"
            continue

    return {
        "ok": False,
        "error_code": "voice_not_found_in_local_db",
        "error": f"本地语音库暂未查到该条语音数据（{last_err or '可能尚未落盘'}）",
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--talker", default="")
    parser.add_argument("--local-id", type=int, default=0)
    parser.add_argument("--server-id", type=int, default=0)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()

    res = extract_voice(args.talker, args.local_id, args.server_id, Path(args.out))
    sys.stdout.write(json.dumps(res, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
