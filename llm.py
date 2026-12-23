from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from typing import Any

import config


def _load_private_env() -> dict[str, str]:
    """兼容导出：从项目根目录 .env.local / .env 加载本地密钥配置。"""
    return config.load_env_files()


def resolve_llm_credentials() -> dict[str, str]:
    """
    严格从当前进程环境变量或项目根目录 .env 读取大模型 API 配置，绝不在代码中硬编码密钥。
    """
    def _get(name: str) -> str:
        return config.get_env(name, "")

    custom_key = _get("WECHAT_REPLY_LLM_API_KEY") or _get("LLM_API_KEY")
    if custom_key:
        return {
            "provider": "custom",
            "api_key": custom_key,
            "base_url": _get("WECHAT_REPLY_LLM_BASE_URL") or _get("LLM_BASE_URL") or config.DEFAULT_LLM_BASE_URL,
            "model": _get("WECHAT_REPLY_LLM_MODEL") or _get("LLM_MODEL") or config.DEFAULT_LLM_MODEL,
        }

    ds_key = _get("DEEPSEEK_API_KEY")
    if ds_key:
        return {
            "provider": "deepseek",
            "api_key": ds_key,
            "base_url": _get("DEEPSEEK_BASE_URL") or "https://api.deepseek.com/v1/chat/completions",
            "model": _get("DEEPSEEK_MODEL") or "deepseek-chat",
        }

    openai_key = _get("OPENAI_API_KEY")
    if openai_key:
        return {
            "provider": "openai",
            "api_key": openai_key,
            "base_url": _get("OPENAI_BASE_URL") or "https://api.openai.com/v1/chat/completions",
            "model": _get("OPENAI_MODEL") or "gpt-4o-mini",
        }

    raise RuntimeError("未在环境变量或项目 .env 中找到可用的大模型 API Key（如 DEEPSEEK_API_KEY / OPENAI_API_KEY）")


def _clean_reply(text: str) -> str:
    s = (text or "").strip()
    owner = config.get_env("OWNER_DISPLAY_NAME", config.OWNER_DISPLAY_NAME) or "本人"
    prefix_pat = rf"^(?:{re.escape(owner)}|本人|我|回复)\s*[:：]\s*"
    s = re.sub(prefix_pat, "", s)
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "“" and s[-1] == "”")):
        s = s[1:-1].strip()
    # Keep single clean bubble without excessive newlines or stiff trailing period
    lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
    joined = " ".join(lines).rstrip("。.")
    return joined[:160]


class ReplyGenerator:
    def __init__(self, timeout: float = 20.0):
        self.timeout = timeout

    def health_info(self) -> dict[str, Any]:
        try:
            creds = resolve_llm_credentials()
            return {"ok": True, "provider": creds["provider"], "model": creds["model"]}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def generate_reply(
        self,
        chat_name: str,
        incoming_messages: list[str],
        me_samples: list[str],
        recent_context: list[dict[str, str]],
    ) -> dict[str, Any]:
        creds = resolve_llm_credentials()
        owner = config.get_env("OWNER_DISPLAY_NAME", config.OWNER_DISPLAY_NAME) or "本人"
        extra_style = config.get_env("OWNER_STYLE_HINT", config.OWNER_STYLE_HINT)

        samples_block = (
            "\n".join(f"- {s}" for s in me_samples[-25:])
            if me_samples
            else "（暂无足够样本，采用自然简短的中文日常口语）"
        )
        context_lines = []
        for item in recent_context[-14:]:
            who = f"{owner}(我)" if item.get("role") == "me" else chat_name
            t = item.get("time", "")
            context_lines.append(f"[{t}] {who}: {item.get('text', '')}")
        context_block = "\n".join(context_lines) if context_lines else "（无近期对话）"

        merged_incoming = "\n".join(f"- {m}" for m in incoming_messages if m.strip())
        extra_style_block = f"\n补充口吻要求：{extra_style}\n" if extra_style else ""

        system_prompt = (
            f"你现在要帮「{owner}」在微信上给「{chat_name}」随手回一条消息。\n"
            "【核心要求】\n"
            f"1. 严格学下面「{owner}」的真实聊天口吻：简短自然的大白话、随口一说（如「哈哈」「真的假的」「等下看」「行啊」这类日常节奏），一般控制在 4~14 个字以内（最多不超过 20 个字），句尾不加句号，按样本习惯自然带口语词。\n"
            "2. 严禁逐句复述、逐点照顾、总结安慰！就算对方连发两三条说了好几件事，也只挑其中最有趣或最有梗的一个点随口接一句就行，绝不要像 AI 客服一样把对方说的每件事挨个回应一遍（例如绝不要写「注意休息 记得多喝水 慢慢来别太累了」这类把几件事挨个安抚的保姆句）。\n"
            "3. 严禁客服腔、说教、端着安慰、分点列表或书面语（不要说「好的收到」「慢慢来」「注意休息」「别太累了」这类万金油套话）。\n"
            "4. 熟人之间轻松自然就行，别肉麻；如果对方开玩笑吐槽你回复像机器人，别急着辩解或发长文证明，顺着当下语境随口幽默反问或自嘲一句即可。\n"
            "5. 只输出最终要发出去的那一条微信文字本身，不要引号、不要前缀、不要解释、不要换行。\n"
            "6. 如果对方发来「[对方语音 ...]」，按日常口语直接顺着接话即可，别说「我收到你的语音了」。\n"
            "7. 如果对方发来「[分享：...]」链接或笔记卡片，只挑标题里最有意思的一个点随口聊半句，不要机械复述完整标题，也不要编造没给的正文细节。\n"
            "8. 如果包含「[图片]」或「[表情包]」，不要说「我看不到图」，也别瞎猜画面细节，结合附带文字和上下文简短接一句。\n"
            f"9. 如果对方问到需要「{owner}」本人拍板的事项（转账、具体行程承诺、重要决定），随口说「回头看下」「忙完跟你说」，绝不乱编事实。\n"
            f"{extra_style_block}\n"
            f"【「{owner}」平时发给「{chat_name}」的真实消息样本】\n{samples_block}"
        )

        user_prompt = (
            f"【刚才的聊天上下文】\n{context_block}\n\n"
            f"【「{chat_name}」最新发来的消息（需要你现在回复）】\n{merged_incoming}\n\n"
            f"请直接写出「{owner}」这一刻最自然、最简短的一句微信回复（4~14字，只接一个点，不加句号）："
        )

        payload = {
            "model": creds["model"],
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.78,
            "max_tokens": 60,
        }
        req = urllib.request.Request(
            creds["base_url"],
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {creds['api_key']}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="ignore")[:240]
            raise RuntimeError(f"大模型接口返回 HTTP {e.code}: {err_body}") from e
        except Exception as e:
            raise RuntimeError(f"大模型请求失败: {e}") from e

        raw_reply = body["choices"][0]["message"]["content"]
        cleaned = _clean_reply(raw_reply)
        if not cleaned:
            raise RuntimeError("大模型返回空回复")
        return {
            "reply": cleaned,
            "provider": creds["provider"],
            "model": creds["model"],
            "sample_count": len(me_samples),
        }
