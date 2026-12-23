from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "state.db"
LOG_DIR = DATA_DIR / "logs"
PID_FILE = DATA_DIR / "server.pid"
LOCK_FILE = DATA_DIR / "server.lock"
WATCHDOG_PID_FILE = DATA_DIR / "watchdog.pid"
WATCHDOG_LOCK_FILE = DATA_DIR / "watchdog.lock"

# 本地配置文件候选路径（均已加入 .gitignore，仅在运行时本地读取）
ENV_FILE_CANDIDATES = [
    BASE_DIR / ".env.local",
    BASE_DIR / ".env",
]


def load_env_files() -> dict[str, str]:
    """从项目根目录 .env.local / .env 加载本地配置（不修改当前进程环境变量）。"""
    merged: dict[str, str] = {}
    for path in ENV_FILE_CANDIDATES:
        if not isinstance(path, Path) or not path.exists():
            continue
        try:
            for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
                s = line.strip()
                if not s or s.startswith("#") or "=" not in s:
                    continue
                if s.startswith("export "):
                    s = s[len("export "):].strip()
                k, v = s.split("=", 1)
                k = k.strip()
                v = v.strip().strip('"').strip("'")
                if k and v and k not in merged:
                    merged[k] = v
        except OSError:
            continue
    return merged


def get_env(key: str, default: str = "") -> str:
    """优先读取进程环境变量，其次读取项目根目录 .env.local / .env。"""
    val = os.environ.get(key)
    if val is not None and val.strip() != "":
        return val.strip()
    file_val = load_env_files().get(key, "")
    return file_val.strip() if file_val else default


def _get_env_int(key: str, default: int) -> int:
    raw = get_env(key, "")
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


LAUNCHD_LABEL = get_env("LAUNCHD_LABEL", "com.wechat-auto-reply.daemon")
OWNER_DISPLAY_NAME = get_env("OWNER_DISPLAY_NAME", "本人")
OWNER_STYLE_HINT = get_env("OWNER_STYLE_HINT", "")

# 严格仅绑定本机回环地址，禁止暴露到局域网
HOST = get_env("WECHAT_REPLY_HOST", "127.0.0.1")
PORT = _get_env_int("WECHAT_REPLY_PORT", 18660)

# 只读轮询间隔（6~8秒）与缺权限时的零弹窗静默等待重检间隔（5秒）
POLL_INTERVAL_SECONDS = 7.0
PERMISSION_RECHECK_INTERVAL_SECONDS = 5.0

# 零弹窗真·完全磁盘访问权限（kTCCServiceSystemPolicyAllFiles）预检路径
TCC_FDA_PROBE_PATH = "/Library/Application Support/com.apple.TCC/TCC.db"

# 未回复尾部消息安全上限（秒）：24 小时内的未回复消息无论是停机重连还是冷启动都会自动补回；更早的陈旧历史不翻旧账
MAX_INCOMING_MESSAGE_AGE_SECONDS = 86400.0


def resolve_python_app_paths(python_bin: str | None = None) -> dict[str, str]:
    """
    动态解析当前 Python（优先 Homebrew Framework Python）对应的真实 Python.app 路径与内部可执行文件路径。
    所有后台子进程统一复用同一个 Python.app，避免混用多个 Python 引发 macOS 重复隐私授权弹窗。
    """
    candidates: list[str] = []
    env_py = get_env("AUTHORIZED_PYTHON_BIN", "")
    if python_bin:
        candidates.append(python_bin)
    if env_py:
        candidates.append(env_py)
    if sys.executable:
        candidates.append(sys.executable)
    for fallback in (shutil.which("python3"), "/opt/homebrew/bin/python3", "/usr/local/bin/python3"):
        if fallback and fallback not in candidates:
            candidates.append(fallback)

    resolved_exec = os.path.realpath(sys.executable) if sys.executable else ""
    for cand in candidates:
        try:
            real_bin = Path(os.path.realpath(cand))
        except OSError:
            continue
        if not real_bin.exists():
            continue
        # 情况 1：已在 Python.app/Contents/MacOS/Python 内部
        if real_bin.parent.name == "MacOS" and real_bin.parent.parent.name == "Contents":
            app_dir = real_bin.parent.parent.parent
            if app_dir.name == "Python.app" and app_dir.exists():
                return {
                    "python_app": str(app_dir),
                    "python_exec": str(real_bin),
                    "exists": "True",
                }
        # 情况 2：Framework bin 目录，例如 .../Python.framework/Versions/3.x/bin/python3.x
        if real_bin.parent.name == "bin":
            app_dir = real_bin.parent.parent / "Resources" / "Python.app"
            exec_bin = app_dir / "Contents" / "MacOS" / "Python"
            if app_dir.exists() and exec_bin.exists():
                return {
                    "python_app": str(app_dir),
                    "python_exec": str(exec_bin),
                    "exists": "True",
                }
        if not resolved_exec:
            resolved_exec = str(real_bin)

    fallback_app = str(Path(resolved_exec).parent) if resolved_exec else ""
    return {
        "python_app": fallback_app,
        "python_exec": resolved_exec,
        "exists": str(bool(resolved_exec and Path(resolved_exec).exists())),
    }


def get_authorized_python() -> str:
    """返回统一授权的 Python.app 内部可执行文件路径（回退到当前真实 sys.executable）。"""
    env_py = get_env("AUTHORIZED_PYTHON_BIN", "")
    if env_py and Path(env_py).exists():
        return env_py
    resolved = resolve_python_app_paths()
    if resolved.get("python_exec") and Path(resolved["python_exec"]).exists():
        return resolved["python_exec"]
    return os.path.realpath(sys.executable)


# 本地依赖目录（支持把依赖安装到项目内 .py314-deps 或当前虚拟环境，供统一 Python.app 加载）
PY314_DEPS_DIR = Path(get_env("WECHAT_DEPS_DIR", "") or (BASE_DIR / ".py314-deps"))
RION_READER_DIR = get_env("RION_READER_DIR", "") or str(Path.home() / ".local" / "share" / "rion-wechat-cli")
RION_READER_PY = get_env("RION_READER_PY", "") or str(Path(RION_READER_DIR) / "rion_wechat_reader.py")
FFMPEG_BIN = get_env("FFMPEG_BIN", "") or shutil.which("ffmpeg") or "/opt/homebrew/bin/ffmpeg"
SENDER_WORKER_PY = str(BASE_DIR / "sender_worker.py")
VOICE_EXTRACT_WORKER_PY = str(BASE_DIR / "voice_extract_worker.py")


def build_py314_env(
    extra: dict[str, str] | None = None,
    *,
    include_rion: bool = False,
) -> dict[str, str]:
    """构造带本地依赖目录的子进程环境变量，确保所有子进程在同一个 Python.app 下加载依赖。"""
    env = os.environ.copy()
    paths: list[str] = [str(PY314_DEPS_DIR)]
    if include_rion:
        paths.append(RION_READER_DIR)
    old_pp = env.get("PYTHONPATH", "").strip()
    if old_pp:
        paths.append(old_pp)
    env["PYTHONPATH"] = os.pathsep.join(paths)
    if extra:
        env.update(extra)
    return env


build_runtime_env = build_py314_env

# 语音转文字配置（优先零点击本地解码+ASR，失败后才走纯后台微信转文字兜底）
VOICE_LOCAL_DB_RETRIES = (0.0, 1.2, 2.5)
VOICE_ASR_MODELS = ("qwen3.8-omni-flash", "qwen3.5-omni-flash")
VOICE_BG_FALLBACK_MAX_HID_WAITS = 2
VOICE_BG_FALLBACK_HID_WAIT_SECONDS = 2.0

# 延迟档位定义（最低硬下限 6 秒）
MIN_DELAY_FLOOR_SECONDS = 6.0
DELAY_PROFILES = {
    "fast": {
        "label": "现场测试快档（8~15秒）",
        "min_reaction": 8.0,
        "max_reaction": 15.0,
        "chars_per_sec": 4.0,
    },
    "daily": {
        "label": "日常拟人档（15~45秒）",
        "min_reaction": 15.0,
        "max_reaction": 45.0,
        "chars_per_sec": 4.0,
    },
}

# 默认配置（夜间免打扰默认关闭，可在看板实时切换）
DEFAULT_DELAY_PROFILE = get_env("DEFAULT_DELAY_PROFILE", "fast")
if DEFAULT_DELAY_PROFILE not in DELAY_PROFILES:
    DEFAULT_DELAY_PROFILE = "fast"
DEFAULT_GLOBAL_MODE = get_env("DEFAULT_GLOBAL_MODE", "whitelist_auto")  # whitelist_auto | draft_only
DEFAULT_QUIET_HOURS_ENABLED = False
DEFAULT_QUIET_START = get_env("DEFAULT_QUIET_START", "01:00")
DEFAULT_QUIET_END = get_env("DEFAULT_QUIET_END", "08:30")


def get_default_whitelist_contacts() -> list[dict[str, str]]:
    """
    新数据库初始化时的默认白名单：默认为空（安全优先，未显式配置绝不自动回复任何人）。
    可通过环境变量 DEFAULT_AUTO_REPLY_CONTACTS 预置，支持两种格式：
      1. 逗号分隔：好友备注A:wxid_demo_01,好友备注B:wxid_demo_02:draft_only
      2. JSON 数组：[{"chat_name":"好友备注A","talker_id":"wxid_demo_01","policy":"auto_reply"}]
    """
    raw = get_env("DEFAULT_AUTO_REPLY_CONTACTS", "")
    if not raw:
        return []
    result: list[dict[str, str]] = []
    if raw.startswith("["):
        try:
            items = json.loads(raw)
            if isinstance(items, list):
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    name = str(item.get("chat_name") or "").strip()
                    tid = str(item.get("talker_id") or "").strip()
                    policy = str(item.get("policy") or "auto_reply").strip()
                    if policy not in ("auto_reply", "draft_only", "disabled"):
                        policy = "auto_reply"
                    if name and tid:
                        result.append({"chat_name": name, "talker_id": tid, "policy": policy})
                return result
        except Exception:
            return []

    for token in raw.split(","):
        part = token.strip()
        if not part or ":" not in part:
            continue
        pieces = [p.strip() for p in part.split(":")]
        if len(pieces) >= 2 and pieces[0] and pieces[1]:
            policy = pieces[2] if len(pieces) >= 3 and pieces[2] in ("auto_reply", "draft_only", "disabled") else "auto_reply"
            result.append({"chat_name": pieces[0], "talker_id": pieces[1], "policy": policy})
    return result


# 兼容旧引用：新库默认白名单为空
DEFAULT_WHITELIST_CONTACTS: list[dict[str, str]] = get_default_whitelist_contacts()

# 防封控节奏保护参数（遇频率/间隔限制时自动顺延排队发送，不转草稿干等）
PER_CHAT_MIN_INTERVAL_SECONDS = 25.0
GLOBAL_MAX_PER_MINUTE = 2
GLOBAL_MAX_PER_HOUR = 15
GLOBAL_MAX_PER_DAY = 60
DEDUP_WINDOW_SECONDS = 300.0
HID_IDLE_MIN_SECONDS = 3.0
HID_DEFER_SECONDS = 4.0
HID_MAX_DEFERS = 45
SPACE_SWITCH_IDLE_MIN_SECONDS = 30.0
TRANSIENT_DEFER_SECONDS = 12.0
MAX_SIDEBAR_RETRY_DEFERS = 20
MAX_CONSECUTIVE_AI_TURNS = 100
MAX_CONSECUTIVE_SEND_FAILURES = 2

DEFAULT_LLM_BASE_URL = get_env(
    "WECHAT_REPLY_LLM_BASE_URL", "https://api.deepseek.com/v1/chat/completions"
)
DEFAULT_LLM_MODEL = get_env("WECHAT_REPLY_LLM_MODEL", "deepseek-chat")
