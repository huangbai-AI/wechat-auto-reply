#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
PID_FILE="$DIR/data/server.pid"
WATCHDOG_PID_FILE="$DIR/data/watchdog.pid"
LOG_FILE="$DIR/data/logs/server.log"

read_env_var() {
  local key="$1"
  local file val
  for file in "$DIR/.env.local" "$DIR/.env"; do
    [ -f "$file" ] || continue
    val="$(awk -F= -v k="$key" '
      /^[[:space:]]*#/ || !/=/ { next }
      {
        line=$0
        sub(/^[[:space:]]*export[[:space:]]+/, "", line)
        idx=index(line, "=")
        name=substr(line, 1, idx-1)
        gsub(/^[[:space:]]+|[[:space:]]+$/, "", name)
        if (name == k) {
          v=substr(line, idx+1)
          gsub(/^[[:space:]]+|[[:space:]]+$/, "", v)
          gsub(/^["\x27]|["\x27]$/, "", v)
          print v
          exit
        }
      }
    ' "$file" 2>/dev/null || true)"
    if [ -n "$val" ]; then
      printf '%s' "$val"
      return 0
    fi
  done
  return 0
}

LABEL="${LAUNCHD_LABEL:-$(read_env_var LAUNCHD_LABEL)}"
LABEL="${LABEL:-com.wechat-auto-reply.daemon}"
HOST="${WECHAT_REPLY_HOST:-$(read_env_var WECHAT_REPLY_HOST)}"
HOST="${HOST:-127.0.0.1}"
PORT="${WECHAT_REPLY_PORT:-$(read_env_var WECHAT_REPLY_PORT)}"
PORT="${PORT:-18660}"
BASE_URL="http://${HOST}:${PORT}"

UID_NUM="$(id -u)"
DOMAIN="gui/$UID_NUM"
SERVICE="$DOMAIN/$LABEL"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

PYTHON_BIN="${AUTHORIZED_PYTHON_BIN:-$(read_env_var AUTHORIZED_PYTHON_BIN)}"
if [ -z "$PYTHON_BIN" ] || [ ! -x "$PYTHON_BIN" ]; then
  if command -v python3 >/dev/null 2>&1; then
    PYTHON_BIN="$(command -v python3)"
  elif [ -x "/opt/homebrew/bin/python3" ]; then
    PYTHON_BIN="/opt/homebrew/bin/python3"
  else
    PYTHON_BIN="/usr/bin/python3"
  fi
fi

USE_LAUNCHD="${USE_LAUNCHD:-0}"
FORCE_RESTART=0
INSTALL_LAUNCHD=0
for arg in "$@"; do
  case "$arg" in
    --launchd) USE_LAUNCHD=1 ;;
    --restart) FORCE_RESTART=1 ;;
    --install-launchd) USE_LAUNCHD=1; INSTALL_LAUNCHD=1 ;;
  esac
done

mkdir -p "$DIR/data/logs"
chmod 700 "$DIR/data"

generate_launchd_plist() {
  mkdir -p "$HOME/Library/LaunchAgents"
  "$PYTHON_BIN" - "$DIR" "$PLIST" "$LABEL" <<'PY'
import os
import plistlib
import sys
from pathlib import Path

base_dir = Path(sys.argv[1]).resolve()
plist_path = Path(sys.argv[2])
label = sys.argv[3]
sys.path.insert(0, str(base_dir))
import config

py_exec = config.get_authorized_python()
home_dir = str(Path.home())
user_name = os.environ.get("USER") or Path.home().name
default_path = f"/opt/homebrew/bin:{home_dir}/.local/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"

plist_data = {
    "Label": label,
    "ProgramArguments": [py_exec, str(base_dir / "server.py")],
    "WorkingDirectory": str(base_dir),
    "EnvironmentVariables": {
        "HOME": home_dir,
        "USER": user_name,
        "LOGNAME": user_name,
        "PATH": default_path,
        "PYTHONUNBUFFERED": "1",
        "LANG": "zh_CN.UTF-8",
        "LC_ALL": "zh_CN.UTF-8",
        "WECHAT_MCP_DELIVERY_MODE": "background",
    },
    "RunAtLoad": True,
    "KeepAlive": True,
    "ThrottleInterval": 5,
    "StandardOutPath": str(base_dir / "data" / "logs" / "server.log"),
    "StandardErrorPath": str(base_dir / "data" / "logs" / "server.log"),
}
with open(plist_path, "wb") as f:
    plistlib.dump(plist_data, f)
os.chmod(plist_path, 0o600)
print(f"已生成 LaunchAgent 配置文件：{plist_path} (Python={py_exec})")
PY
}

wait_for_health() {
  for _ in $(seq 1 35); do
    if curl -sf "$BASE_URL/api/health" >/dev/null 2>&1; then
      if [ -f "$DIR/data/state.db" ]; then
        chmod 600 "$DIR/data/state.db"
      fi
      local pid
      pid="$(curl -sf "$BASE_URL/api/health" | "$PYTHON_BIN" -c 'import sys,json; print(json.load(sys.stdin).get("pid",""))' 2>/dev/null || true)"
      echo "启动成功 (主服务 PID=${pid:-未知}) -> $BASE_URL"
      return 0
    fi
    sleep 0.4
  done
  return 1
}

# 模式 A：显式启用 macOS LaunchAgent（系统 PID 1 独立守护，彻底脱离终端进程树，不掉线）
if [ "$USE_LAUNCHD" = "1" ]; then
  if [ ! -f "$PLIST" ] || [ "$INSTALL_LAUNCHD" = "1" ]; then
    generate_launchd_plist
  fi
  # 若本地 watchdog 或旧 server.py 正在运行，先停掉避免与 launchd 抢锁
  if [ -f "$WATCHDOG_PID_FILE" ]; then
    WPID="$(cat "$WATCHDOG_PID_FILE" 2>/dev/null || true)"
    if [ -n "$WPID" ] && kill -0 "$WPID" 2>/dev/null; then
      kill "$WPID" 2>/dev/null || true
      for _ in $(seq 1 20); do
        kill -0 "$WPID" 2>/dev/null || break
        sleep 0.2
      done
    fi
    rm -f "$WATCHDOG_PID_FILE"
  fi
  STRAY_WPIDS="$(pgrep -f "$DIR/watchdog.py" || true)"
  if [ -n "$STRAY_WPIDS" ]; then
    for wpid in $STRAY_WPIDS; do
      kill "$wpid" 2>/dev/null || true
    done
    sleep 0.5
  fi

  if launchctl print "$SERVICE" >/dev/null 2>&1; then
    NEED_KICKSTART="$FORCE_RESTART"
    if [ "$INSTALL_LAUNCHD" = "1" ]; then
      launchctl bootout "$SERVICE" 2>/dev/null || true
      sleep 0.5
      launchctl enable "$SERVICE" 2>/dev/null || true
      launchctl bootstrap "$DOMAIN" "$PLIST"
    else
      if [ "$NEED_KICKSTART" = "0" ] && curl -sf "$BASE_URL/api/health" >/dev/null 2>&1; then
        PERM_BLOCKED="$(curl -sf "$BASE_URL/api/health" | "$PYTHON_BIN" -c 'import sys,json; print("1" if json.load(sys.stdin).get("permission_blocked") else "0")' 2>/dev/null || echo "1")"
        if [ "$PERM_BLOCKED" = "1" ]; then
          echo "检测到 LaunchAgent 此前处于权限等待态，正在重启使新授权生效..."
          NEED_KICKSTART=1
        else
          CUR_PID="$(curl -sf "$BASE_URL/api/health" | "$PYTHON_BIN" -c 'import sys,json; print(json.load(sys.stdin).get("pid",""))' 2>/dev/null || true)"
          echo "服务已在 LaunchAgent 守护下正常运行 (PID=${CUR_PID:-未知}) -> $BASE_URL"
          "$PYTHON_BIN" "$DIR/doctor.py" --launchd || true
          exit 0
        fi
      else
        NEED_KICKSTART=1
      fi
      if [ "$NEED_KICKSTART" = "1" ]; then
        launchctl enable "$SERVICE" 2>/dev/null || true
        launchctl kickstart -k "$SERVICE"
      fi
    fi
  else
    # 清理可能残留的非 launchd server.py 实例，防止抢单实例锁
    STRAY_SPIDS="$(pgrep -f "$DIR/server.py" || true)"
    if [ -n "$STRAY_SPIDS" ]; then
      for spid in $STRAY_SPIDS; do
        kill "$spid" 2>/dev/null || true
      done
      sleep 0.6
    fi
    launchctl enable "$SERVICE" 2>/dev/null || true
    launchctl bootstrap "$DOMAIN" "$PLIST"
  fi

  if wait_for_health; then
    echo "守护模式：macOS LaunchAgent ($SERVICE)（系统级常驻守护，脱离终端进程树）"
    if "$PYTHON_BIN" "$DIR/doctor.py" --launchd; then
      echo "全部 3 项权限验收通过，微信后台自动回复已正式生效。"
      exit 0
    else
      echo "注意：主服务已进入静默待授权暂停态（不会弹窗刷屏），勾选缺失项后重新执行 ./start.sh --launchd 即可立即生效。" >&2
      exit 2
    fi
  fi
  echo "LaunchAgent 启动超时，请查看日志：$LOG_FILE" >&2
  tail -n 30 "$LOG_FILE" >&2 || true
  exit 1
fi

# 模式 B（默认）：在当前已获系统隐私授权的环境中，通过独立会话 watchdog 守护循环启动
if launchctl print "$SERVICE" >/dev/null 2>&1; then
  if curl -sf "$BASE_URL/api/health" >/dev/null 2>&1; then
    CUR_PID="$(curl -sf "$BASE_URL/api/health" | "$PYTHON_BIN" -c 'import sys,json; print(json.load(sys.stdin).get("pid",""))' 2>/dev/null || true)"
    echo "服务已在 LaunchAgent 守护下运行 (PID=${CUR_PID:-未知}) -> $BASE_URL"
    exit 0
  fi
  launchctl bootout "$SERVICE" 2>/dev/null || true
fi

if [ -f "$WATCHDOG_PID_FILE" ]; then
  OLD_WPID="$(cat "$WATCHDOG_PID_FILE" 2>/dev/null || true)"
  if [ -n "$OLD_WPID" ] && kill -0 "$OLD_WPID" 2>/dev/null; then
    if curl -sf "$BASE_URL/api/health" >/dev/null 2>&1; then
      CUR_PID="$(curl -sf "$BASE_URL/api/health" | "$PYTHON_BIN" -c 'import sys,json; print(json.load(sys.stdin).get("pid",""))' 2>/dev/null || true)"
      echo "服务已在独立守护下运行 (watchdog PID=$OLD_WPID, 主服务 PID=${CUR_PID:-未知}) -> $BASE_URL"
      exit 0
    fi
  fi
  rm -f "$WATCHDOG_PID_FILE"
fi

AUTH_PY="$("$PYTHON_BIN" -c 'import sys; sys.path.insert(0, sys.argv[1]); import config; print(config.get_authorized_python())' "$DIR" 2>/dev/null || printf '%s' "$PYTHON_BIN")"

NEW_WPID="$("$PYTHON_BIN" -c '
import subprocess, sys
log_f = open(sys.argv[2], "ab", buffering=0)
p = subprocess.Popen(
    [sys.argv[3], sys.argv[1]],
    cwd=sys.argv[4],
    stdin=subprocess.DEVNULL,
    stdout=log_f,
    stderr=log_f,
    start_new_session=True,
    close_fds=True,
)
print(p.pid)
' "$DIR/watchdog.py" "$LOG_FILE" "$AUTH_PY" "$DIR")"

if wait_for_health; then
  echo "守护模式：独立后台会话自动重拉守护 (watchdog PID=$NEW_WPID)"
  exit 0
fi

echo "启动超时，请查看日志：$LOG_FILE" >&2
tail -n 30 "$LOG_FILE" >&2 || true
exit 1
