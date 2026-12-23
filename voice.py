from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import config
from db import StateDB
from idle import get_hid_idle_seconds
from sender import BackgroundWeChatSender

_UNINTELLIGIBLE_MARKERS = (
    "[UNINTELLIGIBLE]",
    "UNINTELLIGIBLE",
    "无法识别",
    "听不清",
    "只有静音",
    "没有说话声",
)


@dataclass
class VoiceTranscriptionResult:
    ok: bool
    text: str = ""
    method: str = ""  # cache | local_silk_asr | wechat_bg_native | failed
    duration_sec: int = 0
    error: str = ""
    detail: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "text": self.text,
            "method": self.method,
            "duration_sec": self.duration_sec,
            "error": self.error,
            "detail": self.detail or {},
        }


def resolve_asr_credentials() -> dict[str, Any]:
    """
    严格从环境变量或项目根目录 .env 读取多模态语音识别 API 配置，绝不在代码中硬编码密钥。
    """
    def _get(name: str) -> str:
        return config.get_env(name, "")

    custom_key = _get("WECHAT_VOICE_ASR_API_KEY")
    if custom_key:
        model = _get("WECHAT_VOICE_ASR_MODEL")
        models = (model,) if model else config.VOICE_ASR_MODELS
        return {
            "provider": "custom_asr",
            "api_key": custom_key,
            "base_url": (_get("WECHAT_VOICE_ASR_BASE_URL") or "https://dashscope.aliyuncs.com/compatible-mode/v1").rstrip("/"),
            "models": models,
        }

    payg_key = _get("DASHSCOPE_PAYG_API_KEY")
    payg_url = _get("DASHSCOPE_PAYG_BASE_URL")
    if payg_key and payg_url:
        return {
            "provider": "dashscope_payg",
            "api_key": payg_key,
            "base_url": payg_url.rstrip("/"),
            "models": config.VOICE_ASR_MODELS,
        }

    ds_key = _get("DASHSCOPE_API_KEY")
    ds_url = _get("DASHSCOPE_BASE_URL")
    if ds_key and ds_url:
        return {
            "provider": "dashscope",
            "api_key": ds_key,
            "base_url": ds_url.rstrip("/"),
            "models": config.VOICE_ASR_MODELS,
        }

    raise RuntimeError("未找到可用的语音识别模型密钥（DASHSCOPE_PAYG_API_KEY / WECHAT_VOICE_ASR_API_KEY）")


def format_voice_display(transcript: str, duration_sec: int = 0, ok: bool = True) -> str:
    dur_part = f' {duration_sec}"' if int(duration_sec or 0) > 0 else ""
    if ok and transcript.strip():
        return f"[对方语音{dur_part}]: {transcript.strip()}"
    return f"收到一条语音（未转出文字{f'，约 {duration_sec} 秒' if int(duration_sec or 0) > 0 else ''}）"


def _clean_asr_text(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    s = re.sub(r"^(转写结果|语音内容|识别结果|原话)\s*[:：]\s*", "", s).strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "“" and s[-1] == "”")):
        s = s[1:-1].strip()
    lines = [ln.strip() for ln in s.splitlines() if ln.strip()]
    joined = " ".join(lines).strip()
    if not joined:
        return ""
    upper = joined.upper()
    if "[UNINTELLIGIBLE]" in upper or upper == "UNINTELLIGIBLE":
        return ""
    if len(joined) <= 16 and any(m in joined for m in _UNINTELLIGIBLE_MARKERS):
        return ""
    return joined


class VoiceTranscriber:
    """
    微信语音安全转文字器：
      - 优先方案（零窗口点击）：只读解密本地 media_*.db -> pilk/ffmpeg 解码 WAV -> 多模态 ASR 转写；
      - 兜底方案（纯后台静默）：检查键鼠空闲 >= 3秒 后，通过 background 锁死通道调用微信原生「转文字」；
      - 失败保底：绝不胡编，返回失败状态，由引擎直接转入草稿箱待人工处理。
    """

    def __init__(
        self,
        db: StateDB | None = None,
        sender: BackgroundWeChatSender | None = None,
        idle_fn: Callable[[], float] = get_hid_idle_seconds,
        sleep_fn: Callable[[float], None] = time.sleep,
        asr_timeout: float = 25.0,
    ):
        self.db = db
        self.sender = sender
        self.idle_fn = idle_fn
        self.sleep_fn = sleep_fn
        self.asr_timeout = asr_timeout

    def health_info(self) -> dict[str, Any]:
        py_ready = Path(config.get_authorized_python()).exists()
        local_extractor_ready = (
            py_ready
            and Path(config.VOICE_EXTRACT_WORKER_PY).exists()
            and Path(config.RION_READER_PY).exists()
        )
        try:
            creds = resolve_asr_credentials()
            asr_ok = True
            asr_provider = creds["provider"]
            asr_model = creds["models"][0]
            asr_err = ""
        except Exception as exc:
            asr_ok = False
            asr_provider = ""
            asr_model = ""
            asr_err = str(exc)

        return {
            "ok": bool((local_extractor_ready and asr_ok) or self.sender is not None),
            "zero_ui_ready": bool(local_extractor_ready and asr_ok),
            "fallback_ready": self.sender is not None,
            "asr_provider": asr_provider,
            "asr_model": asr_model,
            "error": asr_err,
        }

    def transcribe_message(self, msg: dict[str, Any], chat_name: str) -> VoiceTranscriptionResult:
        talker_id = str(msg.get("talker") or "")
        server_id = int(msg.get("server_id") or 0)
        local_id = int(msg.get("local_id") or 0)
        duration_sec = int(msg.get("voice_duration_sec") or 0)

        # 0. 命中本地缓存，直接复用（零耗时、零点击）
        if self.db is not None and talker_id:
            cached = self.db.get_voice_transcript(talker_id, server_id=server_id, local_id=local_id)
            if cached and cached.get("status") == "ok" and cached.get("transcript"):
                return VoiceTranscriptionResult(
                    ok=True,
                    text=str(cached["transcript"]),
                    method=str(cached.get("method") or "local_silk_asr"),
                    duration_sec=duration_sec or int(cached.get("duration_sec") or 0),
                    detail={"from_cache": True},
                )

        # 1. 优先方案：零 UI 点击 — 本地音频提取 + 解码 + ASR 转写
        local_res = self._try_local_extract_and_asr(talker_id, local_id, server_id, duration_sec)
        if local_res.ok:
            self._cache_result(talker_id, server_id, local_id, local_res)
            return local_res

        # 2. 兜底方案：纯后台静默调用微信自带「转文字」（严格锁死 background + 主窗口 + 键鼠空闲 >= 3s）
        bg_res = self._try_wechat_background_fallback(chat_name, duration_sec)
        if bg_res.ok:
            self._cache_result(talker_id, server_id, local_id, bg_res)
            return bg_res

        # 3. 均失败：绝不编造，清晰合并失败原因返回
        reasons = [r for r in (local_res.error, bg_res.error) if r]
        return VoiceTranscriptionResult(
            ok=False,
            text="",
            method="failed",
            duration_sec=duration_sec,
            error="；".join(reasons) or "未能转出语音文字",
            detail={"local_attempt": local_res.to_dict(), "bg_attempt": bg_res.to_dict()},
        )

    def _cache_result(
        self, talker_id: str, server_id: int, local_id: int, res: VoiceTranscriptionResult
    ) -> None:
        if self.db is None or not talker_id:
            return
        try:
            self.db.save_voice_transcript(
                talker_id=talker_id,
                server_id=server_id,
                local_id=local_id,
                duration_sec=res.duration_sec,
                transcript=res.text,
                method=res.method,
                status="ok" if res.ok else "failed",
                error_msg=res.error,
            )
        except Exception:
            pass

    def _try_local_extract_and_asr(
        self, talker_id: str, local_id: int, server_id: int, duration_sec: int
    ) -> VoiceTranscriptionResult:
        # 硬前置门禁：未获完全磁盘访问权限时严禁触碰微信容器目录
        if not os.access(config.TCC_FDA_PROBE_PATH, os.R_OK):
            return VoiceTranscriptionResult(
                ok=False, method="failed", duration_sec=duration_sec, error="未开启完全磁盘访问权限，禁止读取微信本地语音库"
            )
        if not Path(config.get_authorized_python()).exists() or not Path(config.VOICE_EXTRACT_WORKER_PY).exists():
            return VoiceTranscriptionResult(
                ok=False, method="failed", duration_sec=duration_sec, error="本地语音提取组件不可用"
            )

        with tempfile.TemporaryDirectory(prefix="wx_voice_") as tmp_dir:
            try:
                os.chmod(tmp_dir, 0o700)
            except OSError:
                pass
            raw_path = Path(tmp_dir) / "voice.raw"
            wav_path = Path(tmp_dir) / "voice.wav"

            # 微信收到新语音时 media_*.db WAL 可能有 1~2 秒落盘延迟，做短重试
            extract_res: dict[str, Any] = {}
            for wait_sec in config.VOICE_LOCAL_DB_RETRIES:
                if wait_sec > 0:
                    self.sleep_fn(wait_sec)
                extract_res = self._extract_raw_blob(talker_id, local_id, server_id, raw_path)
                if extract_res.get("ok"):
                    break

            if not extract_res.get("ok"):
                return VoiceTranscriptionResult(
                    ok=False,
                    method="failed",
                    duration_sec=duration_sec,
                    error=str(extract_res.get("error") or "本地语音库未找到该条语音"),
                    detail=extract_res,
                )

            codec = str(extract_res.get("codec") or "unknown")
            decode_err = self._decode_to_wav(raw_path, wav_path, codec)
            if decode_err or not wav_path.exists() or wav_path.stat().st_size < 100:
                return VoiceTranscriptionResult(
                    ok=False,
                    method="failed",
                    duration_sec=duration_sec,
                    error=decode_err or f"本地语音解码失败（格式 {codec}）",
                    detail=extract_res,
                )

            try:
                asr_text, asr_meta = self._transcribe_wav_via_api(wav_path)
            except Exception as exc:
                return VoiceTranscriptionResult(
                    ok=False,
                    method="failed",
                    duration_sec=duration_sec,
                    error=f"语音识别接口失败：{exc}",
                    detail=extract_res,
                )

            if not asr_text:
                return VoiceTranscriptionResult(
                    ok=False,
                    method="failed",
                    duration_sec=duration_sec,
                    error="语音内容听不清或无有效说话声",
                    detail={**extract_res, **asr_meta},
                )

            return VoiceTranscriptionResult(
                ok=True,
                text=asr_text,
                method="local_silk_asr",
                duration_sec=duration_sec,
                detail={**extract_res, **asr_meta},
            )

    def _extract_raw_blob(
        self, talker_id: str, local_id: int, server_id: int, out_path: Path
    ) -> dict[str, Any]:
        if not os.access(config.TCC_FDA_PROBE_PATH, os.R_OK):
            return {"ok": False, "error": "未开启完全磁盘访问权限，禁止读取微信本地语音库"}
        try:
            proc = subprocess.run(
                [
                    config.get_authorized_python(),
                    config.VOICE_EXTRACT_WORKER_PY,
                    "--talker",
                    talker_id,
                    "--local-id",
                    str(local_id),
                    "--server-id",
                    str(server_id),
                    "--out",
                    str(out_path),
                ],
                capture_output=True,
                text=True,
                timeout=12.0,
                env=config.build_py314_env(include_rion=True),
                check=False,
            )
            stdout = (proc.stdout or "").strip()
            if not stdout:
                return {"ok": False, "error": f"本地提取无输出 (rc={proc.returncode})"}
            return json.loads(stdout.splitlines()[-1])
        except Exception as exc:
            return {"ok": False, "error": f"本地提取异常：{exc}"}

    def _decode_to_wav(self, raw_path: Path, wav_path: Path, codec: str) -> str:
        if codec == "silk_v3":
            code = (
                "import sys, pilk; "
                "pilk.silk_to_wav(sys.argv[1], sys.argv[2], rate=16000)"
            )
            try:
                proc = subprocess.run(
                    [config.get_authorized_python(), "-c", code, str(raw_path), str(wav_path)],
                    capture_output=True,
                    text=True,
                    timeout=20.0,
                    env=config.build_py314_env(),
                    check=False,
                )
                if proc.returncode == 0 and wav_path.exists() and wav_path.stat().st_size > 44:
                    return ""
            except Exception as exc:
                return f"SILK 解码异常：{exc}"
            return "SILK v3 本地解码失败"

        if codec in ("amr", "ogg", "wav", "mp3"):
            try:
                proc = subprocess.run(
                    [
                        config.FFMPEG_BIN,
                        "-y",
                        "-loglevel",
                        "error",
                        "-i",
                        str(raw_path),
                        "-ar",
                        "16000",
                        "-ac",
                        "1",
                        str(wav_path),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=15.0,
                    check=False,
                )
                if proc.returncode == 0 and wav_path.exists() and wav_path.stat().st_size > 44:
                    return ""
                return f"ffmpeg 解码失败：{(proc.stderr or '').strip()[:120]}"
            except Exception as exc:
                return f"ffmpeg 解码异常：{exc}"

        return f"暂不支持本地直解的语音格式（{codec}）"

    def _transcribe_wav_via_api(self, wav_path: Path) -> tuple[str, dict[str, Any]]:
        creds = resolve_asr_credentials()
        b64_wav = base64.b64encode(wav_path.read_bytes()).decode("ascii")
        endpoint = creds["base_url"].rstrip("/") + "/chat/completions"

        last_err = ""
        for model in creds["models"]:
            payload = {
                "model": model,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "input_audio",
                                "input_audio": {
                                    "data": f"data:audio/wav;base64,{b64_wav}",
                                    "format": "wav",
                                },
                            },
                            {
                                "type": "text",
                                "text": (
                                    "请原样准确转写这段中文微信语音的原话内容，保留自然口语和必要标点，"
                                    "不要补充、不要回复、不要解释。如果完全听不清或只有静音杂音，只输出 [UNINTELLIGIBLE]。"
                                ),
                            },
                        ],
                    }
                ],
                "temperature": 0.0,
                "max_tokens": 300,
            }
            req = urllib.request.Request(
                endpoint,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {creds['api_key']}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=self.asr_timeout) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                content = body["choices"][0]["message"]["content"]
                cleaned = _clean_asr_text(content)
                return cleaned, {"provider": creds["provider"], "model": model}
            except urllib.error.HTTPError as exc:
                err_txt = exc.read().decode("utf-8", errors="ignore")[:180]
                last_err = f"{model} HTTP {exc.code}: {err_txt}"
            except Exception as exc:
                last_err = f"{model}: {exc}"

        raise RuntimeError(last_err or "所有语音识别候选模型均调用失败")

    def _try_wechat_background_fallback(self, chat_name: str, duration_sec: int) -> VoiceTranscriptionResult:
        if self.sender is None:
            return VoiceTranscriptionResult(
                ok=False, method="failed", duration_sec=duration_sec, error="未配置纯后台微信转文字兜底通道"
            )

        # 安全铁律：走 UI 兜底前必须检查键鼠空闲 >= 3 秒，绝不与用户抢操作
        idle_secs = self.idle_fn()
        waits = 0
        while idle_secs < config.HID_IDLE_MIN_SECONDS and waits < config.VOICE_BG_FALLBACK_MAX_HID_WAITS:
            self.sleep_fn(config.VOICE_BG_FALLBACK_HID_WAIT_SECONDS)
            idle_secs = self.idle_fn()
            waits += 1
        if idle_secs < config.HID_IDLE_MIN_SECONDS:
            return VoiceTranscriptionResult(
                ok=False,
                method="failed",
                duration_sec=duration_sec,
                error=f"键鼠正在操作中（空闲 {idle_secs:.1f} 秒 < {config.HID_IDLE_MIN_SECONDS:.0f} 秒），跳过微信后台转文字兜底避免干扰",
            )

        res = self.sender.transcribe_recent_voices(chat_name, limit=10)
        if not res.get("ok"):
            err_code = str(res.get("error_code") or "")
            err_msg = str(res.get("error") or "微信后台转文字失败")
            return VoiceTranscriptionResult(
                ok=False,
                method="failed",
                duration_sec=duration_sec,
                error=f"微信后台转文字未成功（{err_code or err_msg}）",
                detail=res,
            )

        # 从底向上匹配最新一条对方已转写的语音气泡（优先匹配时长接近的）
        messages = res.get("messages") or []
        other_voices = [
            m
            for m in reversed(messages)
            if m.get("is_voice") and str(m.get("sender") or "").upper() == "OTHER"
        ]
        matched = None
        if duration_sec > 0:
            for vm in other_voices:
                v_dur = int(vm.get("voice_duration_sec") or 0)
                if vm.get("voice_transcribed") and v_dur > 0 and abs(v_dur - duration_sec) <= 1:
                    matched = vm
                    break
        if matched is None:
            for vm in other_voices:
                if vm.get("voice_transcribed") and str(vm.get("text") or "").strip():
                    matched = vm
                    break

        if matched is not None:
            text = _clean_asr_text(str(matched.get("text") or ""))
            if text:
                return VoiceTranscriptionResult(
                    ok=True,
                    text=text,
                    method="wechat_bg_native",
                    duration_sec=duration_sec or int(matched.get("voice_duration_sec") or 0),
                    detail={"delivery_mode": res.get("delivery_mode", "background")},
                )

        voice_err = ""
        if other_voices:
            voice_err = str(other_voices[0].get("voice_error") or "")
        return VoiceTranscriptionResult(
            ok=False,
            method="failed",
            duration_sec=duration_sec,
            error=f"微信后台转文字未返回可用文本{f'（{voice_err}）' if voice_err else ''}",
            detail=res,
        )
