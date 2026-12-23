"""
纯后台静默发送一次指定通知消息，并同步登记到 send_log 与水位线，
确保监听服务不会把本条系统发出的通知误判为对方消息或干扰后续回复。
"""
from __future__ import annotations

import argparse
import json
import time

import config
from db import StateDB
from reader import WeChatLocalReader
from sender import BackgroundWeChatSender


def main() -> int:
    parser = argparse.ArgumentParser(description="纯后台静默发送单条微信文本消息并同步本地游标水位线")
    parser.add_argument("--chat", required=True, help="微信联系人备注或昵称")
    parser.add_argument("--text", required=True, help="要发送的纯文本内容")
    args = parser.parse_args()

    db = StateDB(config.DB_PATH)
    reader = WeChatLocalReader()
    sender = BackgroundWeChatSender()

    contact = db.get_contact_by_name(args.chat)
    if contact:
        talker_id = contact["talker_id"]
    else:
        resolved = reader.resolve_chat(args.chat)
        if not resolved:
            raise SystemExit(f"找不到联系人: {args.chat}")
        talker_id = resolved["talker_id"]

    # 先发消息（纯后台模式锁死在 sender_worker.py 中）
    res = sender.send_text(args.chat, args.text)
    if not res.get("ok"):
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 1

    # 立刻以 system_notice 写入 send_log（不计入每分钟/每小时自动回复配额，且能被 poller 识别为己方系统发送）
    db.log_send(talker_id, args.chat, args.text, source="system_notice", status="sent", sent_at=time.time())
    db.add_event("system", args.chat, f"已通过纯后台模式发送测试通知：「{args.text}」", level="success", detail=res)

    # 等待本地微信数据库落盘（最多等待 6 秒），核对并推进游标水位线
    synced_msg = None
    for _ in range(6):
        time.sleep(1.0)
        msgs = reader.fetch_timeline(talker_id, limit=5)
        for m in reversed(msgs):
            if m["from_me"] and m["text"].strip() == args.text.strip():
                synced_msg = m
                break
        if synced_msg:
            cur = db.get_cursor(talker_id)
            cur_key = (int(cur["last_sort_seq"]), int(cur["last_local_id"])) if cur else (0, 0)
            # 仅推进到本条系统通知本身，绝不跳过紧随其后对方发来的新消息
            if (int(synced_msg["sort_seq"]), int(synced_msg["local_id"])) > cur_key:
                db.set_cursor(
                    talker_id,
                    args.chat,
                    synced_msg["local_id"],
                    synced_msg["sort_seq"],
                    synced_msg["create_time"],
                )
            break

    cursor_now = db.get_cursor(talker_id)
    out = {
        "ok": True,
        "send_result": res,
        "matched_in_local_db": synced_msg is not None,
        "matched_local_id": synced_msg["local_id"] if synced_msg else None,
        "cursor_after": cursor_now,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
