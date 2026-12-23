#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
PID_FILE="$DIR/data/server.pid"
WATCHDOG_PID_FILE="$DIR/data/watchdog.pid"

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
UID_NUM="$(id -u)"
DOMAIN="gui/$UID_NUM"
SERVICE="$DOMAIN/$LABEL"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
STOPPED_ANY=0

stop_pid() {
  local pid="$1"
  local name="$2"
  if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
    kill "$pid" 2>/dev/null || true
    for _ in $(seq 1 30); do
      if ! kill -0 "$pid" 2>/dev/null; then
        break
      fi
      sleep 0.2
    done
    if kill -0 "$pid" 2>/dev/null; then
      kill -9 "$pid" 2>/dev/null || true
    fi
    STOPPED_ANY=1
    echo "已停止${name} (PID=$pid)"
  fi
}

# 1. 若已加载 LaunchAgent，优先卸载，避免 KeepAlive 自动顶起
if launchctl print "$SERVICE" >/dev/null 2>&1; then
  launchctl bootout "$SERVICE" 2>/dev/null || launchctl bootout "$DOMAIN" "$PLIST" 2>/dev/null || true
  STOPPED_ANY=1
  for _ in $(seq 1 25); do
    if ! launchctl print "$SERVICE" >/dev/null 2>&1; then
      break
    fi
    sleep 0.2
  done
  echo "已卸载 LaunchAgent 常驻守护 ($SERVICE)，不会再自动重启"
fi

# 2. 停止独立后台守护 watchdog（先停守护，避免自动重拉 server.py）
if [ -f "$WATCHDOG_PID_FILE" ]; then
  WPID="$(cat "$WATCHDOG_PID_FILE" 2>/dev/null || true)"
  stop_pid "$WPID" "独立守护进程"
  rm -f "$WATCHDOG_PID_FILE"
fi

STRAY_WPIDS="$(pgrep -f "$DIR/watchdog.py" || true)"
if [ -n "$STRAY_WPIDS" ]; then
  for wpid in $STRAY_WPIDS; do
    stop_pid "$wpid" "残留守护进程"
  done
fi

# 3. 兜底停止残留的 server.py 实例并清理 PID 文件
if [ -f "$PID_FILE" ]; then
  PID="$(cat "$PID_FILE" 2>/dev/null || true)"
  stop_pid "$PID" "主服务进程"
  rm -f "$PID_FILE"
fi

STRAY_PIDS="$(pgrep -f "$DIR/server.py" || true)"
if [ -n "$STRAY_PIDS" ]; then
  for spid in $STRAY_PIDS; do
    stop_pid "$spid" "残留主服务进程"
  done
fi

if [ "$STOPPED_ANY" -eq 0 ]; then
  echo "服务未在运行"
fi
