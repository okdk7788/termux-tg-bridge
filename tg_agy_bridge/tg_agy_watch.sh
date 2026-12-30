#!/data/data/com.termux/files/usr/bin/bash
# Telegram-agy 브릿지 상시 실행 감시 (중복 실행 방지 + 종료 시 10초 뒤 재시작)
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

normalize_sec() {
    local val="$1" def="$2"
    case "$val" in
        ''|*[!0-9.]*|*.*.*) echo "$def" ;;
        .) echo "$def" ;;
        *) echo "$val" ;;
    esac
}

to_ms() {
    local val="$1" def="$2" sec frac
    val="$(normalize_sec "$val" "$def")"
    if [[ "$val" == *.* ]]; then
        sec="${val%%.*}"
        frac="${val#*.}"
    else
        sec="$val"
        frac=""
    fi
    [ -z "$sec" ] && sec=0
    frac="${frac}000"
    frac="${frac:0:3}"
    echo "$(( 10#$sec * 1000 + 10#$frac ))"
}

now_ms() {
    local ms
    ms="$(date +%s%3N 2>/dev/null)"
    case "$ms" in
        ''|*[!0-9]*) echo "$(( $(date +%s) * 1000 ))" ;;
        *) echo "$ms" ;;
    esac
}

is_alive() {
    local pid="$1"
    kill -0 "$pid" 2>/dev/null || return 1
    if [ -r "/proc/$pid/stat" ]; then
        local stat rest state
        IFS= read -r stat < "/proc/$pid/stat" || return 1
        rest="${stat##*) }"
        state="${rest%% *}"
        [ "$state" = "Z" ] || [ "$state" = "X" ] && return 1
    fi
    return 0
}

STOP_GRACE="$(normalize_sec "${WATCH_STOP_GRACE_SEC:-15}" 15)"
RESTART_DELAY="$(normalize_sec "${WATCH_RESTART_DELAY_SEC:-10}" 10)"
STOP_GRACE_MS="$(to_ms "$STOP_GRACE" 15)"

stop_requested=0
term_sent=0
child_pid=""
sleep_pid=""

on_term() {
    stop_requested=1
    if [ -n "$child_pid" ] && [ "$term_sent" -eq 0 ]; then
        term_sent=1
        kill -TERM "$child_pid" 2>/dev/null || true
    fi
    if [ -n "$sleep_pid" ]; then
        kill -TERM "$sleep_pid" 2>/dev/null || true
    fi
}

terminate_child() {
    local pid="$1"
    [ -z "$pid" ] && return 0
    if [ "$term_sent" -eq 0 ]; then
        term_sent=1
        kill -TERM "$pid" 2>/dev/null || true
    fi
    local deadline=$(( $(now_ms) + STOP_GRACE_MS ))
    while is_alive "$pid"; do
        if [ "$(now_ms)" -ge "$deadline" ]; then
            kill -KILL "$pid" 2>/dev/null || true
            break
        fi
        sleep 0.1 9>&-
    done
    wait "$pid" 2>/dev/null || true
}

trap on_term TERM INT HUP   # nohup으로 띄웠으면 HUP은 계속 무시된다

log "watcher start (pid=$$)"
while [ "$stop_requested" -eq 0 ]; do
    term_sent=0
    python3 -u "$BRIDGE" >> "$LOG" 2>&1 9>&- &
    child_pid=$!
    if [ "$stop_requested" -eq 1 ] && [ "$term_sent" -eq 0 ]; then
        term_sent=1
        kill -TERM "$child_pid" 2>/dev/null || true
    fi

    rc=0
    while [ "$stop_requested" -eq 0 ]; do
        wait "$child_pid"
        rc=$?
        if [ "$stop_requested" -eq 1 ]; then
            break
        fi
        if ! is_alive "$child_pid"; then
            break
        fi
    done

    if [ "$stop_requested" -eq 1 ]; then
        terminate_child "$child_pid"
        child_pid=""
        break
    fi
    child_pid=""

    log "bridge exited (rc=$rc) — restarting in ${RESTART_DELAY}s"
    sleep "$RESTART_DELAY" 9>&- &
    sleep_pid=$!
    if [ "$stop_requested" -eq 1 ]; then
        kill -TERM "$sleep_pid" 2>/dev/null || true
    fi
    while [ "$stop_requested" -eq 0 ]; do
        wait "$sleep_pid" 2>/dev/null || true
        if [ "$stop_requested" -eq 1 ]; then
            break
        fi
        if ! is_alive "$sleep_pid"; then
            break
        fi
    done
    if [ "$stop_requested" -eq 1 ]; then
        kill -TERM "$sleep_pid" 2>/dev/null || true
        wait "$sleep_pid" 2>/dev/null || true
        sleep_pid=""
        break
    fi
    sleep_pid=""
done

log "watcher stop (pid=$$)"
exit 0

# gemini-edited: 2026-12-30 | Gemini Helium (High) | tg_agy_bridge 상시 실행·자동 재시작 워처 작성
# gemini-edited: 2026-12-30 | Gemini Helium (High) | TERM/INT 시 자식 종료·유예 후 KILL·재시작 대기 즉시 종료 및 간격·유예 환경변수 지원
# claude-edited: 2026-12-30 | 독립 검토에서 나온 결함 수정
# claude-verified: 2026-12-30 | 변경 구간 diff 전체 읽기, 단위 시험(n100·Termux) — 화면 표시는 별도 확인
