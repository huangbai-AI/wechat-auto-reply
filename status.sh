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
HOST="${WECHAT_REPLY_HOST:-$(read_env_var WECHAT_REPLY_HOST)}"
HOST="${HOST:-127.0.0.1}"
PORT="${WECHAT_REPLY_PORT:-$(read_env_var WECHAT_REPLY_PORT)}"
PORT="${PORT:-18660}"
BASE_URL="http://${HOST}:${PORT}"

UID_NUM="$(id -u)"
SERVICE="gui/$UID_NUM/$LABEL"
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

echo "=== 守护模式状态 ==="
if [ -f "$PLIST" ]; then
  echo "LaunchAgent 配置：已安装 ($PLIST)"
else
  echo "LaunchAgent 配置：未安装 ($PLIST)"
fi

if LAUNCH_OUT="$(launchctl print "$SERVICE" 2>/dev/null)"; then
  L_STATE="$(printf '%s\n' "$LAUNCH_OUT" | awk -F' = ' '/^\tstate = / {print $2; exit}')"
  L_PID="$(printf '%s\n' "$LAUNCH_OUT" | awk -F' = ' '/^\tpid = / {print $2; exit}')"
  L_EXIT="$(printf '%s\n' "$LAUNCH_OUT" | awk -F' = ' '/^\tlast exit code = / {print $2; exit}')"
  echo "LaunchAgent 托管：已加载 ($SERVICE) | state=${L_STATE:-unknown} | launchd PID=${L_PID:-无} | 上次退出码=${L_EXIT:-无}"
else
  echo "LaunchAgent 托管：未加载（完成 macOS 隐私授权后可用 ./start.sh --launchd 切换）"
fi

LIVE_WPIDS="$(pgrep -f "$DIR/watchdog.py" || true)"
if [ -n "$LIVE_WPIDS" ]; then
  WPIDS_ONE_LINE="$(printf '%s' "$LIVE_WPIDS" | tr '\n' ' ' | sed 's/ $//')"
  echo "独立自动重拉守护：运行中 (watchdog PID=${WPIDS_ONE_LINE})"
else
  echo "独立自动重拉守护：未运行"
fi

echo "=== 进程与单实例核验 ==="
LIVE_PIDS="$(pgrep -f "$DIR/server.py" || true)"
if [ -n "$LIVE_PIDS" ]; then
  COUNT="$(printf '%s\n' "$LIVE_PIDS" | wc -l | tr -d ' ')"
  PIDS_ONE_LINE="$(printf '%s' "$LIVE_PIDS" | tr '\n' ' ' | sed 's/ $//')"
  echo "主服务实例：${COUNT} 个 (PID=${PIDS_ONE_LINE})"
else
  echo "主服务实例：0 个（未运行）"
fi

if [ -f "$PID_FILE" ]; then
  FILE_PID="$(cat "$PID_FILE" 2>/dev/null || true)"
  if [ -n "$FILE_PID" ] && kill -0 "$FILE_PID" 2>/dev/null; then
    echo "PID 文件：有效 (PID=$FILE_PID)"
  else
    echo "PID 文件：已过期 (PID=$FILE_PID)"
  fi
fi

echo "=== 本地看板健康状态 ==="
if curl -sf "$BASE_URL/api/health" >/dev/null 2>&1; then
  curl -sf "$BASE_URL/api/status" | "$PYTHON_BIN" -c "
import sys, json
base_url = sys.argv[1]
d = json.load(sys.stdin)['data']
st = d['settings']
h = d['health']
v = d.get('voice') or {}
llm = d.get('llm') or {}
perm_blocked = d.get('permission_blocked', False)
mode_str = '待授权静默暂停' if perm_blocked else ('已急停' if st['paused'] else '运行中')
print(f'看板地址：{base_url} (200 OK)')
print('运行模式：', mode_str, '| 全局模式:', st['global_mode'], '| 延迟档位:', st['delay_profile'], '| 夜间静默:', st.get('quiet_hours_enabled'))
print('微信在线：', h.get('wechat_running'), '| 后台通道:', h.get('ok'), '| 发送模式:', h.get('delivery_mode'))
print('大模型：', llm.get('ok'), llm.get('provider'), llm.get('model'), '| 语音转写:', v.get('ok'), '零点击本地:', v.get('zero_ui_ready'), '纯后台兜底:', v.get('fallback_ready'))
print('白名单：', [(c['chat_name'], c['policy']) for c in d['contacts']])
print('水位线：', [(c['chat_name'], c['last_local_id'], c['last_sort_seq']) for c in d['cursors']])
" "$BASE_URL"
else
  echo "HTTP 接口暂不可达 ($BASE_URL)"
fi

echo ""
"$PYTHON_BIN" "$DIR/doctor.py" --from-status || true
