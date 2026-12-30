#!/data/data/com.termux/files/usr/bin/bash
# Telegram-agy 브릿지 상시 실행 감시 (중복 실행 방지 + 비정상 종료 시 10초 뒤 재시작)
export PATH="/data/data/com.termux/files/usr/bin:$PATH"

STATE_DIR="$HOME/.local/state/tg_agy_bridge"
LOCK="$STATE_DIR/watch.lock"
LOG="$STATE_DIR/bridge.log"
BRIDGE="$HOME/.local/bin/tg_agy_bridge.py"
ENV_FILE="$HOME/.config/tg_agy_bridge/env"

mkdir -p "$STATE_DIR"
exec 9>"$LOCK"
flock -n 9 || exit 0   # 이미 실행 중이면 종료

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') [watch] $*" >> "$LOG"; }

if [ ! -f "$BRIDGE" ] || [ ! -f "$ENV_FILE" ]; then
    log "missing bridge or env file; exiting"
    exit 1
fi

log "watcher start (pid=$$)"
while true; do
    python3 -u "$BRIDGE" >> "$LOG" 2>&1 9>&-
    rc=$?
    log "bridge exited (rc=$rc) — restarting in 10s"
    sleep 10 9>&-
done

# gemini-edited: 2026-12-30 | Gemini Helium (High) | tg_agy_bridge 상시 실행·자동 재시작 워처 작성
